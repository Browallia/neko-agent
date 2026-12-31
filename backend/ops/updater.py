"""Manually apply, inspect or roll back a verified Neko Release."""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread

import httpx

from backend.core import fs_security, process_control, storage
from backend.core.public_network import PublicNetworkError
from backend.ops import release, server_ctl, update_deploy, update_gate, win_junction
from backend.ops import server_runtime as runtime
from backend.ops.release import UpdateError
from backend.version import VERSION

TERMINAL = {"verified", "rolled_back", "cancelled", "failed"}
CANCELLABLE = {"downloading", "staged", "draining"}
TIMEOUT = 30
HANDOFF_TIMEOUT = 5.0
HANDOFF = "update.handoff.json"
WAIT_IDLE = 86400
ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, server_ctl.RestartError)


def save(path, tx, status, **changes):
    tx.update(status=status, updated_at=runtime.timestamp(), **changes)
    runtime.write_json(path / update_gate.TRANSACTION, tx)


@contextmanager
def lock(path, name, *, timeout=0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = runtime.lock_file(path / name)
            break
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                raise UpdateError(f"{name} is held by another process") from exc
            time.sleep(server_ctl.POLL)
    try:
        yield fd
    finally:
        os.close(fd)


def active_server(path):
    try:
        server = runtime.read_json(path / "server.json")
    except FileNotFoundError:
        return None
    return server if runtime.has_identity(server) else None


def restart_state(path, old):
    state = {
        "id": uuid.uuid4().hex, "mode": old["managed_by"], "old_pid": old["pid"],
        "old_started_at": old["started_at"], "new_pid": None, "error": None,
    }
    server_ctl.update(path, state, "stopping")
    return state


def cancelled(path, tx):
    return (path / f'cancel-{tx["id"]}').exists()


def quiesce(client, path, tx, old, *, rollback=False):
    if not rollback and cancelled(path, tx):
        raise UpdateError("update cancelled")
    save(path, tx, "rollback_draining" if rollback else "draining")

    def check_cancel():
        return not rollback and cancelled(path, tx)

    lease = server_ctl.DrainLease(old, tx["id"], WAIT_IDLE)
    try:
        if not server_ctl.wait_idle(client, old, WAIT_IDLE, cancelled=check_cancel, root=path.parent, lease=lease):
            raise UpdateError("server did not become idle before the deadline")
        server_ctl.request(old, {"action": "quiesce", "id": tx["id"], "enabled": True})
    finally:
        lease.release()
    if not server_ctl.wait_idle(client, old, TIMEOUT, cancelled=check_cancel, root=path.parent):
        raise UpdateError("active requests did not finish draining")


def release_admission(path, tx, old):
    if old and runtime.same_instance(active_server(path), old):
        try:
            server_ctl.request(old, {"action": "quiesce", "id": tx["id"], "enabled": False})
        except (OSError, ValueError, server_ctl.RestartError):
            pass


def snapshot(path, tx, name):
    try:
        backups = fs_security.ensure_private_dir(path.parent / "backups")
    except ValueError as exc:
        raise UpdateError("upgrade backups require a private directory") from exc
    dst = backups / f'{name}-{tx["id"]}.sqlite3'
    storage.backup_database(dst)
    return str(dst)


def stop(path, old, policy, state):
    if old is not None:
        if policy[0] == "standalone":
            server_ctl.stop_standalone(path, old, state, {"timeout": TIMEOUT, "force_kill": False})
        else:
            server_ctl.request(old, {"action": "stop", "id": state["id"]})


@contextmanager
def stop_for_cutover(path, old, policy, state, *, launch):
    if policy[0] != "hook":
        stop(path, old, policy, state)
        yield
        return
    try:
        hook = subprocess.Popen(
            policy[1], cwd=launch["cwd"], stdin=subprocess.DEVNULL,
            **process_control.subprocess_isolation_kwargs(),
        )
    except OSError:
        raise UpdateError("could not execute configured restart hook") from None
    try:
        if old is not None:
            deadline = time.monotonic() + TIMEOUT
            while runtime.same_instance(active_server(path), old):
                if hook.poll() not in (None, 0) or time.monotonic() >= deadline:
                    raise UpdateError("restart hook did not stop the server")
                time.sleep(server_ctl.POLL)
        yield
        try:
            if hook.wait(timeout=TIMEOUT):
                raise UpdateError("configured restart hook failed")
        except subprocess.TimeoutExpired:
            raise UpdateError("configured restart hook timed out") from None
    finally:
        if hook.poll() is None:
            hook.kill()
            hook.wait()


def verify(client, path, reference, policy, launch, state, *, version, build=None):
    expected = {"expected_version": version, "expected_build": build}
    if policy[0] == "standalone":
        pid = server_ctl.start_replacement(client, path, launch, state, TIMEOUT, **expected)
    else:
        server_ctl.update(path, state, "verifying")
        pid = server_ctl.replacement(client, path, reference, TIMEOUT, **expected)
    server_ctl.update(path, state, "verified", new_pid=pid)
    return pid


def require_rollbackable(tx):
    if tx.get("git_already_at_target"):
        raise UpdateError("此次更新前本地 Git 已位于目标提交，不支持自动回退源码；"
                          "请手动检出旧版本并按需恢复 backups/ 下的数据库快照")


def recover_in_place(path, tx, current, old, policy, db):
    # The running old version has no corresponding checkout to launch. Stop any
    # candidate and restore data while holding server.lock, then allow normal boot.
    state = restart_state(path, current or old)
    message = ("本地 Git 在更新前已位于目标提交，已恢复原前端产物"
               + ("和数据库快照" if tx["restore_snapshot"] else "")
               + "，但无法自动回退源码；请手动切回旧提交后重启")
    # Recovery does not actively relaunch the same candidate (including via a hook).
    with ExitStack() as offline:
        try:
            stop(path, current, policy, state)
        except ERRORS as stop_error:
            # SIGKILL leaves server.json behind. Probe the runner's lock without
            # waiting, and keep it through recovery if the runner has exited.
            try:
                offline.enter_context(lock(path, "server.lock"))
            except UpdateError:
                if (runtime.same_instance(active_server(path), current)
                        and server_ctl.process_identity(current["pid"]) is not None):
                    raise stop_error from None
                # The runner may be exiting or another instance may hold the
                # lock. Never restore until we have exclusive access.
                offline.enter_context(lock(path, "server.lock", timeout=TIMEOUT))
        else:
            offline.enter_context(lock(path, "server.lock", timeout=TIMEOUT))

        if runtime.same_instance(active_server(path), current):
            (path / "server.json").unlink(missing_ok=True)
        update_deploy.switch(tx, forward=False)
        if tx["restore_snapshot"]:
            storage.restore_database(tx["backup_path"], db)
    # A waiting supervisor should not start until the recovery lock is free.
    save(path, tx, "failed", boot_blocked=False, withhold=False, rollback_error=message)
    server_ctl.update(path, state, "failed", error=message)
    cleanup_unapplied(tx)


def restore(client, path, tx, *, manual=False):
    if manual:
        require_rollbackable(tx)
    old = tx["old_server"]
    policy = tx["policy"]
    current = active_server(path)
    db = path.parent / "agent.sqlite3"
    if manual:
        if current is None:
            raise UpdateError("the active Release is not running")
        quiesce(client, path, tx, current, rollback=True)
        restore_snapshot = storage.schema_version(db) > tx["old_schema"]
        if restore_snapshot:
            tx["displaced_backup"] = snapshot(path, tx, "pre-rollback")
        tx["restore_snapshot"] = restore_snapshot
    elif "restore_snapshot" not in tx:
        tx["restore_snapshot"] = bool(tx.get("candidate_started"))
    save(path, tx, "rolling_back", boot_blocked=True, withhold=True)
    old_healthy = (
        not tx.get("candidate_started") and runtime.same_instance(current, old)
        and server_ctl.matches_health(
            server_ctl.probe(client, old, path.parent), old, tx["old_version"], tx.get("old_build"),
        )
    )
    if tx.get("git_already_at_target") and not old_healthy:
        recover_in_place(path, tx, current, old, policy, db)
        return
    # Validate and select the old code before asking an external manager to relaunch.
    update_deploy.switch(tx, forward=False)
    if old_healthy:
        release_admission(path, tx, old)
        save(path, tx, "rolled_back", boot_blocked=False, withhold=False, new_pid=old["pid"])
        cleanup_unapplied(tx)
        return
    state = restart_state(path, current or old)
    launch = update_deploy.target_launch(tx, old, forward=False)
    # A crashed or force-terminated candidate can leave server.json behind.
    # Skip the stop request for a dead PID, but still require server.lock before
    # touching registration or SQLite (including if identity cannot be read).
    running = current if current and server_ctl.process_identity(current["pid"]) else None
    with stop_for_cutover(path, running, policy, state, launch=launch):
        with lock(path, "server.lock", timeout=TIMEOUT):
            if runtime.same_instance(active_server(path), current) and not server_ctl.process_identity(current["pid"]):
                (path / "server.json").unlink(missing_ok=True)
            if tx["restore_snapshot"]:
                storage.restore_database(tx["backup_path"], db)
        save(path, tx, "rollback_verifying", boot_blocked=False)
    pid = verify(
        client, path, current or old, policy, launch, state,
        version=tx["old_version"], build=tx.get("old_build"),
    )
    save(path, tx, "rolled_back", new_pid=pid, withhold=False)
    cleanup_unapplied(tx)


def apply(client, path, root, tx, old, expected_version):
    manifest, _ = release.discover()
    target = manifest["version"]
    old_health = server_ctl.probe(client, old, path.parent)
    if not runtime.same_instance(old_health, old):
        raise UpdateError("running server did not pass its health check")
    old_version = old_health["version"]
    if version_not_newer(target, old_version):
        raise UpdateError("no newer stable Release is available")
    if expected_version and expected_version != target:
        raise UpdateError("Release changed since the last check")
    if Path(old["project_root"]).resolve() != root.resolve():
        raise UpdateError("run the updater from the registered server installation")
    old = dict(old)
    python = Path(old["python_executable"])
    if python.is_absolute():
        python = python.parent.resolve() / python.name
        old.update(python_executable=str(python), argv=[str(python), *old["argv"][1:]])
    policy = old["policy"]
    if policy[0] not in {"standalone", "supervised", "hook"}:
        raise UpdateError("configure the server restart policy before applying updates")
    save(path, tx, "downloading", target_version=target, old_version=old_version,
         old_build=old_health.get("build_id"), old_server=old, policy=policy)
    changes, build = update_deploy.stage(root, path, manifest, tx["id"], allow_current_commit=True)
    save(path, tx, "staged", target_build=build, **changes)
    quiesce(client, path, tx, old)
    update_deploy.validate_checkout(tx, forward=True)
    db_schema = storage.schema_version(path.parent / "agent.sqlite3")
    if manifest["db_schema_version"] < db_schema:
        raise UpdateError("Release database schema is older than the current database")
    backup = snapshot(path, tx, f"pre-upgrade-v{old_version}-to-v{target}")
    with lock(path, "update-control.lock", timeout=2):
        if cancelled(path, tx):
            Path(backup).unlink(missing_ok=True)
            raise UpdateError("update cancelled")
        save(path, tx, "cutover", backup_path=backup, old_schema=db_schema,
             boot_blocked=True, withhold=True)
    update_deploy.switch(tx, forward=True)
    state = restart_state(path, old)
    launch = update_deploy.target_launch(tx, old)
    with stop_for_cutover(path, old, policy, state, launch=launch):
        with lock(path, "server.lock", timeout=TIMEOUT):
            pass
        save(path, tx, "verifying", boot_blocked=False, candidate_started=True)
    pid = verify(client, path, old, policy, launch, state,
                 version=target, build=build)
    if storage.schema_version(path.parent / "agent.sqlite3") != manifest["db_schema_version"]:
        raise UpdateError("replacement SQLite schema does not match the Release")
    save(path, tx, "verified", new_pid=pid, withhold=False)
    try:
        prune(path, tx)
    except OSError:
        pass


def version_not_newer(target, current):
    return release.version_key(target) <= release.version_key(current)


def safe_error(exc):
    if isinstance(exc, (UpdateError, server_ctl.RestartError, PublicNetworkError)):
        return str(exc)
    return f"update failed ({type(exc).__name__})"


def cleanup_unapplied(tx):
    if tx.get("deploy_mode") == "git":
        shutil.rmtree(tx["staging"], ignore_errors=True)
    elif tx.get("deploy_mode") == "release_slot":
        slot = Path(tx["new"])
        current = slot.parent.parent / "current"
        if current.is_dir() and current.resolve() != slot.resolve():
            # Allow a just-exited launcher or scanner to release the directory.
            # If a terminal still holds the slot, leave it for later pruning.
            for delay in (0, 0.1, 0.2, 0.4, 0.8):
                if delay:
                    time.sleep(delay)
                try:
                    win_junction.remove_slot(slot)
                    break
                except OSError as exc:
                    if not process_control.IS_WINDOWS or getattr(exc, "winerror", None) not in (5, 32, 33):
                        break


def prune(path, tx):
    # Keep the current snapshot and two earlier upgrade images.
    backups = path.parent / "backups"
    images = sorted(backups.glob("pre-upgrade-v*-to-v*-*.sqlite3"), key=lambda image: image.stat().st_mtime)
    for image in [image for image in images if str(image) != tx["backup_path"]][:-2]:
        image.unlink(missing_ok=True)
    previous = tx.get("previous_verified")
    if previous and previous.get("deploy_mode") == "git":
        shutil.rmtree(previous["staging"], ignore_errors=True)
    if tx["deploy_mode"] == "release_slot":
        current = Path(tx["new"]).resolve()
        previous = Path(tx["old"]).resolve()
        for slot in current.parent.iterdir():
            if (
                not fs_security.is_symlink_or_reparse(slot) and slot.resolve() not in {current, previous}
                and slot.is_dir() and (slot / "RELEASE_META.json").is_file()
                and re.fullmatch("v" + release.VERSION_PATTERN, slot.name)
            ):
                win_junction.remove_slot(slot)
        venvs = current.parent.parent / "venvs"
        keep = {(slot / ".venv").resolve() for slot in (current, previous)}
    else:
        venvs = path / "venvs"
        old_dist = Path(tx["staging"]) / "old-dist"
        keep = {
            Path(tx["python"]).parent.parent.resolve(),
            (old_dist / ".neko-venv").resolve(),
            Path(tx["old_server"]["python_executable"]).parent.parent.resolve(),
        }
    if venvs.is_dir() and not fs_security.is_symlink_or_reparse(venvs):
        for venv in venvs.iterdir():
            if (release.SHA256.fullmatch(venv.name) and not fs_security.is_symlink_or_reparse(venv)
                    and venv.resolve() not in keep):
                fs_security._retry_sharing(shutil.rmtree, venv)


def perform(path, root, tx, command, expected_version):
    root = root.resolve()
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(timeout=1, trust_env=False))
        stack.enter_context(lock(path, "restart.lock"))
        old = active_server(path)
        try:
            update_gate.change_lock(path, tx["id"], repo=root, seconds=WAIT_IDLE + 600)
            stack.callback(update_gate.change_lock, path, tx["id"])
            checkout = Path(tx["root"]) if command == "rollback" else root
            installation = update_deploy.windows_installation(checkout)
            if installation:
                stack.enter_context(lock(installation, "update.lock"))
                update_deploy.recover_current(installation)
            elif tx.get("deploy_mode") == "release_slot" or update_deploy.deployment(checkout) == "release_slot":
                stack.enter_context(lock(checkout.parent.parent, "update.lock"))
            update_deploy.require_managed_update(installation / "current" if installation and command == "rollback" else root)
            if command == "rollback":
                restore(client, path, tx, manual=tx["status"] == "verified")
            else:
                if old is None:
                    raise UpdateError("start the deployment with server_runner first")
                apply(client, path, root, tx, old, expected_version)
        except ERRORS as exc:
            error = safe_error(exc)
            if command == "apply" and tx.get("withhold"):
                save(path, tx, tx["status"], error=error)
                try:
                    restore(client, path, tx)
                except ERRORS as rollback_error:
                    save(path, tx, "failed", error=error, rollback_error=safe_error(rollback_error))
            elif not tx.get("withhold"):
                release_admission(path, tx, old)
                if command == "apply":
                    cleanup_unapplied(tx)
                    save(path, tx, "cancelled" if cancelled(path, tx) else "failed", error=error)
                else:
                    save(path, tx, "verified", error=error)
            else:
                save(path, tx, "failed", error=error)
    return tx


def worker(path, root, command, expected):
    tx = update_gate.transaction(path)
    try:
        perform(path, root, tx, command, expected)
    except ERRORS as exc:
        save(path, tx, "verified" if command == "rollback" and tx["status"] == "verified" else "failed",
             error=safe_error(exc))
    finally:
        (path / f'cancel-{tx["id"]}').unlink(missing_ok=True)
    return int(tx["status"] != ("rolled_back" if command == "rollback" else "verified"))


def _update_handoff_active(path) -> bool:
    """Return True while a freshly spawned Windows update worker is acquiring update.lock."""
    handoff = path / HANDOFF
    if not handoff.is_file():
        return False
    try:
        data = runtime.read_json(handoff)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    ident = data.get("identity")
    if type(pid) is not int or pid <= 0 or not isinstance(ident, str) or not ident:
        return False
    if process_control.process_identity(pid) == ident:
        return True
    handoff.unlink(missing_ok=True)
    return False


def launch(path, root, command, *, expected=None, wait=False):
    installation = update_deploy.windows_installation(root)
    if installation is None:
        update_deploy.require_managed_update(root)
    root = root.resolve()
    with lock(path, "update.lock") as fd:
        if _update_handoff_active(path):
            raise UpdateError("an update is already in progress")
        previous = update_gate.transaction(path)
        if installation and not os.path.lexists(installation / "current"):
            with lock(installation, "update.lock"):
                update_deploy.recover_current(installation)
        # An interrupted cutover can leave current on the other slot. Only
        # allow explicit rollback from this physical installation in that case.
        interrupted = (installation and command == "rollback" and previous.get("withhold")
                       and update_deploy.windows_installation(Path(previous["root"])) == installation)
        update_deploy.require_managed_update(installation / "current" if interrupted else root)
        old = active_server(path)
        if command == "apply":
            if not release.discovery_enabled():
                raise UpdateError("version discovery is disabled")
            if previous.get("withhold"):
                raise UpdateError("resolve the previous update with updater rollback")
            if previous.get("status") in {"staged", "draining", "rollback_draining"}:
                release_admission(path, previous, old)
                if previous.get("status") == "rollback_draining":
                    save(path, previous, "verified")
                else:
                    cleanup_unapplied(previous)
                    save(path, previous, "failed", error="previous update worker exited")
            if not old or not old.get("policy"):
                raise UpdateError("start this version with server_runner before applying an update")
            if update_deploy.deployment(root) == "external":
                raise UpdateError("deployment is managed externally")
            tx = {"id": uuid.uuid4().hex, "error": None, "status": "downloading"}
            rollback_target = previous if previous.get("status") == "verified" else previous.get("previous_verified")
            if rollback_target:
                tx["previous_verified"] = {key: value for key, value in rollback_target.items() if key != "previous_verified"}
        else:
            tx = previous
            if not previous.get("withhold") and previous.get("status") != "verified":
                tx = previous.get("previous_verified")
                if not tx:
                    raise UpdateError("no update is available to roll back")
            if tx["status"] == "verified":
                require_rollbackable(tx)

        env = {**os.environ, "PERSONAL_AGENT_HOME": str(path.parent), "PYTHONPATH": str(root)}
        spawn = {**process_control.subprocess_isolation_kwargs(detached=True), "close_fds": True}
        if process_control.IS_WINDOWS:
            # Pin the interpreter to the cache, not a junction that will switch.
            interpreter = str(Path(sys.executable).resolve(strict=True))
            fd_arg = "reacquire"
            env["PYTHONUTF8"] = "1"
        else:
            interpreter = sys.executable
            fd_arg = str(fd)
            spawn["pass_fds"] = (fd,)
        with runtime.append_log(path / "update.log") as log:
            if command == "apply" or tx is not previous:
                save(path, tx, tx["status"])
            try:
                child = subprocess.Popen(
                    [interpreter, "-m", "backend.ops.updater", "_worker", fd_arg, command, expected or "", str(root)],
                    cwd=path, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, **spawn,
                )
                if process_control.IS_WINDOWS:
                    try:
                        identity = process_control.process_identity(child.pid)
                        if not identity:
                            raise OSError("could not identify update worker")
                        runtime.write_json(path / HANDOFF, {"pid": child.pid, "identity": identity, "id": tx["id"]})
                    except OSError:
                        # No worker may proceed on an unpublished handoff.
                        raise UpdateError("could not publish update worker handoff") from None
            except (OSError, UpdateError):
                if command == "apply":
                    save(path, tx, "failed", error="could not start update worker")
                raise
    if wait:
        child.wait()
        return status(path)
    Thread(target=child.wait, daemon=True).start()
    return tx


def cancel(path):
    with lock(path, "update-control.lock"):
        tx = update_gate.transaction(path)
        if tx.get("status") not in CANCELLABLE:
            raise UpdateError("no cancellable update is in progress")
        marker = path / f'cancel-{tx["id"]}'
        runtime.write_json(marker, {})
    return {"status": "cancelling"}


def status(path, *, current_version=None):
    tx = update_gate.transaction(path)
    if current_version and tx.get("status") in {"failed", "cancelled", "rolled_back", "interrupted"}:
        try:
            if version_not_newer(tx.get("target_version"), current_version):
                return {}
        except UpdateError:
            pass
    if tx and tx.get("status") not in TERMINAL and (path / "update.lock").is_file():
        try:
            with lock(path, "update.lock"):
                if _update_handoff_active(path):
                    return tx
                return {**tx, "status": "interrupted", "error": "update worker exited"}
        except UpdateError:
            pass
    return tx


def worker_main(args):
    fd_arg, command, expected, *project = args
    root = Path(project[0]) if project else Path.cwd()  # Older POSIX launchers.
    rt = runtime.runtime_dir(runtime.agent_home())
    if fd_arg == "reacquire":
        try:
            with lock(rt, "update.lock", timeout=HANDOFF_TIMEOUT):
                handoff = runtime.read_json(rt / HANDOFF)
                # The venv redirector can be our parent rather than this PID.
                pid = handoff.get("pid") if isinstance(handoff, dict) else None
                if type(pid) is not int or not process_control.is_same_or_descendant(os.getpid(), pid):
                    return 1
                (rt / HANDOFF).unlink()
                if handoff.get("id") != update_gate.transaction(rt).get("id"):
                    return 1
                return worker(rt, root, command, expected)
        except (OSError, ValueError):
            return 1
    if process_control.IS_WINDOWS:
        return 1
    try:
        return worker(rt, root, command, expected)
    finally:
        os.close(int(fd_arg))


def main():
    if sys.argv[1:2] == ["_worker"]:
        return worker_main(sys.argv[2:])

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "apply", "rollback", "status"))
    parser.add_argument("--detach", action="store_true")
    args = parser.parse_args()
    try:
        home = runtime.load_environment()
        root = runtime.PROJECT_ROOT
        if args.command == "check":
            if not release.discovery_enabled():
                raise UpdateError("version discovery is disabled")
            manifest, _ = release.discover()
            result = {
                "current_version": VERSION, "latest_version": manifest["version"],
                "update_available": not version_not_newer(manifest["version"], VERSION),
                "deploy_mode": update_deploy.deployment(root),
            }
        elif args.command == "status":
            result = status(home / "runtime") or {"status": "idle"}
        else:
            path = runtime.runtime_dir(home)
            if process_control.IS_WINDOWS:
                os.chdir(path)  # The waiting CLI must not pin a slot during rollback.
            result = launch(path, root, args.command, wait=not args.detach)
        print(json.dumps(result))
        if not args.detach and args.command in {"apply", "rollback"}:
            return int(result.get("status") != ("verified" if args.command == "apply" else "rolled_back"))
        return int(result.get("status") in {"failed", "cancelled", "interrupted"})
    except ERRORS as exc:
        print(json.dumps({"status": "failed", "error": safe_error(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
