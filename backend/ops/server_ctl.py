"""Control a backend started by server_runner, or submit a local event."""

import argparse
import asyncio
import errno
import json
import os
import re
import secrets
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from backend.core import auth_token, events, fs_security, process_control
from backend.ops import restart_suggestion, update_gate
from backend.ops import server_runtime as runtime
from backend.ops.terminal_qr import render_terminal_qr
from backend.safety.secret_detector import redact_secrets

POLL = 0.2
CONTROL_LOCK_TIMEOUT = 2
IDLE_SETTLE = 1.0
WAIT_IDLE = 45
DRAIN_TTL = 120
DRAIN_HEARTBEAT = 30
CANCELLABLE = {"scheduled", "restart_pending", "draining"}
UPDATE_DRAINING = {"draining", "rollback_draining"}
UNSUCCESSFUL = {"failed", "deferred_busy", "rolled_back", "cancelled"}


class RestartError(Exception):
    pass


class RestartCancelled(RestartError):
    pass


def restart_status(path):
    try:
        return runtime.read_json(path / "restart_status.json")
    except FileNotFoundError:
        return {}


def cancel_marker(path, state):
    return path / f'cancel-restart-{state["id"]}'


def check_cancelled(path, state):
    if cancel_marker(path, state).exists():
        raise RestartCancelled("restart cancelled")


def leave_cancellable_phase(path, state, status, **changes):
    # Serialize cancellation with committing to stop or ending the wait.
    deadline = time.monotonic() + CONTROL_LOCK_TIMEOUT
    while True:
        try:
            fd = runtime.lock_file(path / "restart-control.lock")
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    try:
        if state.get("status") in CANCELLABLE:
            check_cancelled(path, state)
        update(path, state, status, **changes)
    finally:
        os.close(fd)


def drain_wake(app):
    if app is None or (scheduler := getattr(app.state, "chat_scheduler", None)) is None:
        return None
    loop = asyncio.get_running_loop()
    return lambda: loop.call_soon_threadsafe(scheduler.kick)


def set_control_drain(path, payload, app):
    drain_id = payload.get("id")
    if not isinstance(drain_id, str) or not drain_id:
        raise RestartError("missing drain identity")
    enabled = payload["enabled"]
    if type(enabled) is not bool:
        raise RestartError("invalid drain state")
    if not enabled:
        events.set_draining(drain_id, False)
        return
    state = restart_status(path)
    tx = update_gate.transaction(path)
    if state.get("id") == drain_id and state["status"] == "draining":
        check_cancelled(path, state)
        reason = "restart"
    elif tx.get("id") == drain_id and tx["status"] in UPDATE_DRAINING:
        reason = "update"
    else:
        raise RestartError("no matching drain in progress")
    ttl = payload.get("ttl", DRAIN_TTL)
    if type(ttl) is not int or not 0 < ttl <= DRAIN_TTL:
        raise RestartError("invalid drain lease")
    if reason == "restart":
        ttl = min(ttl, 15)
    if not events.set_draining(drain_id, True, ttl=ttl, reason=reason, wake=drain_wake(app)):
        raise RestartError("another drain is in progress")
    if reason == "restart":
        # Cancellation may have raced the request after its initial marker check.
        if cancel_marker(path, state).exists():
            events.set_draining(drain_id, False)
            raise RestartCancelled("restart cancelled")
        # Expiration also runs if there is no polling traffic at all.
        asyncio.get_running_loop().call_later(ttl + 0.01, events.drain_info)


def cancel_restart(path, server, restart_id, reason=None):
    fd = runtime.lock_file(path / "restart-control.lock")
    try:
        state = restart_status(path)
        if (
            state.get("id") != restart_id or state.get("status") not in CANCELLABLE
            or not runtime.same_instance(server, {
                "pid": state.get("old_pid"), "started_at": state.get("old_started_at"),
            })
        ):
            raise RestartError("no cancellable restart in progress")
        marker = cancel_marker(path, state)
        if not marker.exists():
            runtime.write_json(marker, {"reason": reason})
        if state.get("change_lock"):
            update_gate.change_lock(path, restart_id)
        events.set_draining(restart_id, False)
    finally:
        os.close(fd)
    events.publish("update_status")
    return {"status": "cancelling", "id": restart_id}


def update(path, state, status, **changes):
    state.update(changes, status=status, timestamp=runtime.timestamp(),
                 phase=update_gate.PHASES.get(status, "FAILED"))
    runtime.write_json(path / "restart_status.json", state)
    if status in runtime.TERMINAL and state.get("change_lock"):
        # A busy database cannot turn a verified switch into a failed one.
        # The lease expires even if this cleanup or the helper itself dies.
        with suppress(sqlite3.Error, OSError):
            update_gate.change_lock(path, state["id"])


def _read_control_secret(secret_file: str) -> str:
    path = Path(secret_file)
    fd = fs_security.open_regular_nofollow(path, os.O_RDONLY)
    with os.fdopen(fd, encoding="utf-8") as handle:
        fs_security.verify_private_path(path, fd=handle.fileno(), secret=True, is_dir=False)
        secret = handle.read().strip()
    if not secret:
        raise RestartError("control secret is empty")
    return secret


def _live_service_registration(server):
    if not runtime.has_identity(server) or not server.get("control_port"):
        return False
    if "control_identity" not in server:  # Older registrations still authenticate started_at.
        return process_control.process_alive(server["pid"])
    identity = server["control_identity"]
    return bool(identity and process_control.process_identity(server["pid"]) == identity)


def _request_service_stop(path):
    # SCM can request a stop immediately after WinSW starts, before the
    # runner has published its authenticated control endpoint.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with runtime.private_config(path / "server.json") as source:
            server = json.load(source) if source else None
        if _live_service_registration(server):
            try:
                return request(server, {"action": "service_stop"}, deadline=deadline)
            except (ConnectionRefusedError, FileNotFoundError):
                # An old registration or its secret can outlive the listener.
                # Never retry a rejected or already transmitted stop request.
                pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL, remaining))
    raise RestartError("missing WinSW server registration")


def request(server, payload, *, deadline=None):
    def remaining():
        if deadline is None:
            return 5
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise RestartError("WinSW service stop deadline expired")
        return min(5, budget)

    if server.get("control_port"):
        host = str(server.get("control_host") or "127.0.0.1")
        port = server.get("control_port")
        secret_file = server.get("control_secret_file")
        if (
            not auth_token.is_loopback_host(host)
            or type(port) is not int
            or not 1 <= port <= 65535
            or not isinstance(secret_file, str)
            or not secret_file
        ):
            raise RestartError("invalid loopback control endpoint")
        secret = _read_control_secret(secret_file)
        with socket.create_connection((host, port), timeout=remaining()) as connection:
            connection.settimeout(remaining())
            body = {**payload, "started_at": server["started_at"], "control_secret": secret}
            connection.sendall(json.dumps(body).encode() + b"\n")
            with connection.makefile("rb") as stream:
                reply = json.loads(stream.readline(65536))
    else:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(server["control_socket"])
            connection.sendall(json.dumps({**payload, "started_at": server["started_at"]}).encode() + b"\n")
            with connection.makefile("rb") as stream:
                reply = json.loads(stream.readline(65536))
    if "error" in reply:
        raise RestartError(reply["error"])
    return reply


def validated_options(raw):
    options = {}
    triggered_by = raw.get("triggered_by_subtask_id")
    if triggered_by is not None and (type(triggered_by) is not int or not 0 < triggered_by < 2**63
                                     or not isinstance(raw.get("proposal_id"), str) or not raw.get("proposal_id")
                                     or raw.get("force") or raw.get("force_kill")):
        raise RestartError("restart requires user approval; suggest a restart in the main chat")
    if triggered_by is not None:
        if raw.get("delay") or raw.get("expected_version") or len(raw["proposal_id"]) > 128:
            raise RestartError("worker approval covers only an immediate graceful restart")
        options.update(triggered_by_subtask_id=triggered_by, proposal_id=raw["proposal_id"])
    for key, maximum in (("wait_idle", 86400), ("delay", 86400), ("timeout", 3600)):
        value = raw[key]
        if type(value) is not int or not (int(key == "timeout") <= value <= maximum):
            raise RestartError(f"invalid {key}")
        options[key] = value
    for key in ("force", "force_kill"):
        if type(raw[key]) is not bool:
            raise RestartError(f"invalid {key}")
        options[key] = raw[key]
    expected = raw.get("expected_version")
    if expected is not None:
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", expected):
            raise RestartError("invalid expected_version")
        options["expected_version"] = expected
    return options


def format_pair_url(base_url: str, code: str) -> str:
    parts = urlsplit(base_url.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise RestartError("invalid pairing base URL")
    if parts.username is not None or parts.password is not None:
        raise RestartError("pairing base URL must not contain credentials")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "pair"]
    query.append(("pair", code))
    path = parts.path or "/"
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), ""))


async def handle_control(path, policy, reader, writer, app=None, *, control_secret=None, on_stop=None):
    stop = False
    try:
        payload = json.loads(await asyncio.wait_for(reader.readline(), 2))
        if not isinstance(payload, dict):
            raise RestartError("invalid control request")
        server = runtime.read_json(path / "server.json")
        if (
            not runtime.has_identity(server)
            or server["pid"] != os.getpid()
            or payload.get("started_at") != server["started_at"]
        ):
            raise RestartError("the server instance changed")
        expected_secret = control_secret
        if expected_secret is None and server.get("control_secret_file"):
            expected_secret = _read_control_secret(server["control_secret_file"])
        if expected_secret is not None:
            provided = payload.get("control_secret")
            if not isinstance(provided, str) or not secrets.compare_digest(
                provided.encode("utf-8"), expected_secret.encode("utf-8")
            ):
                raise RestartError("unauthorized control request")
        if payload.get("action") == "announce_switch":
            state = restart_status(path)
            if state.get("status") != "stopping" or state.get("id") != payload.get("id"):
                raise RestartError("no matching switch in progress")
            events.publish("server_restarting")
            await asyncio.sleep(0.05)
            response = {"status": "switching"}
        elif payload.get("action") == "restart":
            tid = payload.get("triggered_by_subtask_id")
            if (type(tid) is int and 0 < tid < 2**63 and payload.get("proposal_id") is None
                    and not (payload.get("force") or payload.get("force_kill") or payload.get("expected_version"))):
                # This branch never schedules a restart or grants approval.
                options = validated_options({**payload, "triggered_by_subtask_id": None})
                events.publish(restart_suggestion.STATUS, tid)
                await asyncio.to_thread(restart_suggestion.record, path, tid, payload.get("subtask_attempt"))
                message = "Restart suggested in the web UI. No restart was scheduled; the user must initiate it."
                if options["delay"]:
                    message = "Subtasks cannot use --delay. " + message
                response = {"status": restart_suggestion.STATUS, "message": message}
            else:
                options = validated_options(payload)
                response = await schedule(path, server, policy, options, app=app)
        elif payload.get("action") == "drain":
            set_control_drain(path, payload, app)
            response = {"status": "ok"}
        elif payload.get("action") == "cancel_restart":
            reason = payload.get("reason")
            if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                raise RestartError("invalid cancellation reason")
            response = cancel_restart(path, server, payload.get("id"), reason)
        elif payload.get("action") == "quiesce":
            transaction = update_gate.transaction(path)
            if transaction.get("id") != payload.get("id") or transaction["status"] not in {
                "draining", "rollback_draining", "cutover", "rolling_back", "failed",
            }:
                raise RestartError("no matching update in progress")
            enabled = payload["enabled"] is True
            events.set_quiesced(enabled)
            if not enabled and (wake := drain_wake(app)) is not None:
                wake()
            response = {"status": "ok"}
        elif payload.get("action") == "service_stop":
            # WinSW's stop executable runs for both Stop-Service and Restart-Service.
            # A normal service stop has no restart transaction to authenticate it.
            if not (
                process_control.IS_WINDOWS and os.getenv("NEKO_SERVICE_MANAGER") == "winsw"
                and policy[0] == "hook" and control_secret and on_stop is not None
            ):
                raise RestartError("not a WinSW-managed server")
            stop = True
            response = {"status": "stopping"}
        elif payload.get("action") == "stop":
            state = runtime.read_json(path / "restart_status.json")
            stop = (
                state["status"] == "stopping" and state["id"] == payload.get("id")
                and not cancel_marker(path, state).exists()
            )
            if not stop:
                raise RestartError("no matching stop in progress")
            events.publish("server_restarting")
            await asyncio.sleep(0.05)
            response = {"status": "stopping"}
        elif payload.get("action") == "pair":
            from backend.core import network_addresses

            target_app = app
            if target_app is None:
                from backend.app import app as default_app

                target_app = default_app
            token, lan = target_app.state.device_auth()
            if not token:
                raise RestartError("pairing requires token authentication mode")
            addresses = network_addresses.pairing_addresses(
                getattr(target_app.state, "server_launch", None), token=True, lan=lan,
            )
            has_override_url = bool(payload.get("has_override_url"))
            code_only = bool(payload.get("code_only"))
            if (
                addresses["listen_restricted"]
                and not addresses["endpoints"]
                and not has_override_url
                and not code_only
            ):
                raise RestartError(
                    f"No external address is available because Neko is bound to loopback "
                    f"({addresses['bind_host']}). Pass --url <https://your-proxy/>, "
                    "--code-only, or bind HOST=0.0.0.0."
                )
            issued = target_app.state.devices.issue()
            response = {
                "status": "ok",
                "code": issued["code"],
                "ttl_seconds": issued["ttl_seconds"],
                "endpoints": addresses["endpoints"],
                "listen_restricted": addresses["listen_restricted"],
                "bind_host": addresses["bind_host"],
            }
        else:
            raise RestartError("unknown control action")
    except RestartError as exc:
        response = {"error": str(exc)}
    except (OSError, ValueError, KeyError, TimeoutError):
        response = {"error": "invalid request or unavailable server runtime"}
    try:
        writer.write(json.dumps(response).encode() + b"\n")
        await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()
        if stop:
            if on_stop is not None:
                on_stop()
            else:
                os.kill(os.getpid(), signal.SIGTERM)


def _handoff_active(path: Path) -> bool:
    """Return True while a freshly spawned Windows helper is alive and acquiring restart.lock."""
    handoff = path / "restart.handoff.json"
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


async def schedule(path, server, policy, options, *, app=None):
    if options.get("triggered_by_subtask_id") is not None and not options.get("proposal_id"):
        raise RestartError("worker restart requires user approval")
    if update_gate.withheld(path):
        raise RestartError("an update cutover requires recovery")
    try:
        fd = runtime.lock_file(path / "restart.lock")
    except BlockingIOError as exc:
        raise RestartError("another restart is in progress") from exc
    try:
        if _handoff_active(path):
            raise RestartError("another restart is in progress")
        state = {
            "id": uuid.uuid4().hex, "old_pid": server["pid"], "old_started_at": server["started_at"],
            "new_pid": None, "mode": server["managed_by"], "error": None,
            "wait_idle": options["wait_idle"],
            "deadline_at": datetime.fromtimestamp(
                time.time() + options["wait_idle"] + options["delay"], UTC,
            ).isoformat(),
            "triggered_by_subtask_id": options.get("triggered_by_subtask_id"),
        }
        if "triggered_by" in options:
            state["triggered_by"] = options["triggered_by"]
    except BaseException:
        os.close(fd)
        raise
    try:
        await asyncio.to_thread(update_gate.change_lock, path, state["id"], pending=True,
                                seconds=options["wait_idle"] + options["delay"] + 4 * options.get("timeout", 30) + 30,
                                worker=options.get("triggered_by_subtask_id"), proposal=options.get("proposal_id"))
        state["change_lock"] = True
        update(path, state, "scheduled")
        if policy[0] == "requires_policy":
            raise RestartError("set NEKO_RESTART_CMD or explicitly configure NEKO_RESTART_MODE=supervised")
        with runtime.append_log(path / "restart.log") as log:
            if process_control.IS_WINDOWS:
                helper_arg = "reacquire"
                spawn_kwargs = {
                    **process_control.subprocess_isolation_kwargs(detached=True),
                    "close_fds": True,
                }
            else:
                # The inherited lock remains held when the server and its caller exit.
                helper_arg = str(fd)
                spawn_kwargs = {
                    "start_new_session": True,
                    "close_fds": True,
                    "pass_fds": (fd,),
                }
            child = await asyncio.to_thread(
                subprocess.Popen,
                [
                    server["python_executable"], "-m", "backend.ops.server_ctl",
                    "_helper", helper_arg, json.dumps(options),
                ],
                cwd=server["cwd"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={**os.environ, "_NEKO_RESTART_POLICY": json.dumps(policy)},
                **spawn_kwargs,
            )
            if process_control.IS_WINDOWS:
                ident = process_control.process_identity(child.pid)
                if ident:
                    runtime.write_json(
                        path / "restart.handoff.json",
                        {"pid": child.pid, "identity": ident, "id": state["id"]},
                    )
    except (OSError, ValueError, RestartError, sqlite3.Error) as exc:
        if not state.get("change_lock"):
            raise RestartError("change unavailable or worker approval missing") from exc
        error = str(exc) if isinstance(exc, RestartError) else "could not launch restart helper"
        update(path, state, "failed", error=error)
        raise RestartError(error) from exc
    finally:
        os.close(fd)
    events.publish("update_status")
    return {"status": "scheduled", "id": state["id"], "status_file": str(path / "restart_status.json")}


def probe(client, server, root=None):
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(server["host"], server["host"])
    if ":" in host:
        host = f"[{host}]"
    token = auth_token.read_probe_token(root)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        reply = client.get(f"http://{host}:{server['port']}/api/health", headers=headers)
        if reply.status_code == 200:
            data = reply.json()
            if isinstance(data, dict) and data.get("status") == "ok":
                return data
    except (httpx.HTTPError, ValueError):
        pass
    return None


def is_idle(health, *, restart=True):
    return (
        health.get("active_chat") is False and health.get("active_subtasks") == 0
        and not (set(health.get("busy_reasons") or []) - ({"waiting_approval"} if restart else set()))
    )


class DrainLease:
    def __init__(self, server, drain_id, seconds):
        self.server = server
        self.drain_id = drain_id
        self.deadline = time.monotonic() + seconds
        self.renew_at = float("-inf")
        self.supported = True

    def renew(self):
        now = time.monotonic()
        if not self.supported or now < self.renew_at:
            return
        ttl = min(DRAIN_TTL, max(2 * DRAIN_HEARTBEAT, int(self.deadline - now) + DRAIN_HEARTBEAT))
        try:
            request(self.server, {"action": "drain", "id": self.drain_id, "enabled": True, "ttl": ttl})
        except RestartError as exc:
            # A newly installed controller can still restart a server running the previous release.
            if self.renew_at != float("-inf") or str(exc) != "unknown control action":
                raise
            self.supported = False
        self.renew_at = now + DRAIN_HEARTBEAT

    def release(self):
        if self.supported:
            with suppress(OSError, ValueError, RestartError):
                request(self.server, {"action": "drain", "id": self.drain_id, "enabled": False})


def wait_idle(client, server, seconds, *, cancelled=lambda: False, root=None, lease=None, observe=None, restart=False):
    deadline = time.monotonic() + seconds
    idle_since = None
    while True:
        if cancelled():
            raise RestartError("update cancelled")
        if lease is not None:
            lease.renew()
        health = probe(client, server, root)
        if not runtime.same_instance(health, server):
            raise RestartError("old server failed its identity or health check")
        if observe is not None:
            observe(health)
        now = time.monotonic()
        if is_idle(health, restart=restart):
            idle_since = now if idle_since is None else idle_since
            if not seconds or now - idle_since >= IDLE_SETTLE:
                return True
        else:
            idle_since = None
        if now >= deadline:
            return False
        time.sleep(POLL)


def process_identity(pid):
    return process_control.process_identity(pid)


def port_available(server):
    addresses = socket.getaddrinfo(
        server["host"], server["port"], type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE,
    )
    with ExitStack() as stack:
        listeners = []
        for family, kind, proto, _, address in dict.fromkeys(addresses):
            try:
                listener = stack.enter_context(socket.socket(family, kind, proto))
            except OSError as exc:
                if exc.errno in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}:
                    continue
                return False
            try:
                # Winsock's SO_REUSEADDR can bind over an active listener.
                if not process_control.IS_WINDOWS:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                listener.bind(address)
            except OSError:
                return False
            listeners.append(listener)
        for listener in listeners:
            try:
                listener.listen(1)
            except OSError:
                return False
        return bool(listeners)


def wait_stopped(server, exited, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if exited() and port_available(server):
            return True
        time.sleep(POLL)
    return False


def run_hook(command, server, timeout):
    try:
        subprocess.run(
            command, cwd=server["cwd"], stdin=subprocess.DEVNULL, shell=False,
            timeout=timeout, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RestartError(f"configured command exited with status {exc.returncode}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RestartError("configured command timed out") from exc
    except OSError as exc:
        raise RestartError("could not execute configured command") from exc


def is_replacement(server, old_pid, old_started_at):
    return (
        runtime.has_identity(server)
        and server["started_at"] != old_started_at
        and (server["pid"] != old_pid or old_pid == 1)
    )


def matches_health(health, server, expected_version=None, expected_build=None):
    return (
        runtime.same_instance(health, server)
        and (expected_version is None or health.get("version") == expected_version)
        and (expected_build is None or health.get("build_id") == expected_build)
    )


def replacement(client, path, old, timeout, child=None, *, expected_version=None, expected_build=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            raise RestartError(f"replacement exited with status {child.returncode}")
        try:
            server = runtime.read_json(path / "server.json")
        except FileNotFoundError:
            time.sleep(POLL)
            continue
        if (
            is_replacement(server, old["pid"], old["started_at"])
            and (
                child is None
                or process_control.is_same_or_descendant(server["pid"], child.pid)
            )
        ):
            if matches_health(probe(client, server, path.parent), server, expected_version, expected_build):
                return server["pid"]
        time.sleep(POLL)
    raise RestartError("replacement did not pass /api/health before the deadline")


def start_replacement(client, path, old, state, timeout, **expected):
    update(path, state, "starting")
    with runtime.append_log(old["log_file"]) as log:
        offset = os.fstat(log.fileno()).st_size
        child = subprocess.Popen(
            old["argv"], cwd=old["cwd"], stdin=subprocess.DEVNULL, stdout=log,
            stderr=log, close_fds=True,
            env={**os.environ, **old["update_env"]} if "update_env" in old else None,
            **process_control.subprocess_isolation_kwargs(detached=True),
        )
    try:
        update(path, state, "verifying", new_pid=child.pid)
        return replacement(client, path, old, timeout, child, **expected)
    except (OSError, ValueError, KeyError, RestartError):
        if child.poll() is None:
            process_control.terminate_process_tree(child.pid, force=False)
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process_control.terminate_process_tree(child.pid, force=True)
                child.wait()
        state["log_file"] = old["log_file"]
        state["log_tail"] = startup_diagnostics(old["log_file"], offset, path.parent)
        raise


def startup_diagnostics(path, offset, root=None):
    with open(path, "rb") as log:
        log.seek(max(offset, os.fstat(log.fileno()).st_size - 16_384))
        lines = log.read(16_384).decode("utf-8", errors="replace").splitlines()[-30:]
    values = auth_token.known_secret_values(root)
    tail = "\n".join(lines)
    for value in sorted(values, key=len, reverse=True):
        tail = tail.replace(value, "[已脱敏]")
    return redact_secrets(tail).splitlines()


def open_pidfd(pid):
    if not hasattr(os, "pidfd_open"):
        return None
    try:
        return os.pidfd_open(pid)
    except OSError as exc:
        if exc.errno not in {errno.ENOSYS, errno.EINVAL, errno.EPERM, errno.EACCES}:
            raise
        return None


def stop_standalone(path, old, state, options):
    timeout = options["timeout"]
    with ExitStack() as stack:
        pidfd = open_pidfd(old["pid"])
        if pidfd is not None:
            stack.callback(os.close, pidfd)
        if options["force_kill"] and not process_control.IS_WINDOWS and (
            pidfd is None or not hasattr(signal, "pidfd_send_signal")
        ):
            raise RestartError("--force-kill requires Linux pidfd support")
        identity = None
        if pidfd is not None:
            def exited():
                return bool(select.select([pidfd], [], [], 0)[0])
        else:
            identity = process_identity(old["pid"])
            if identity is None:
                raise RestartError("could not identify the old server process")

            def exited():
                return process_identity(old["pid"]) != identity

        leave_cancellable_phase(path, state, "stopping")
        request(old, {"action": "stop", "id": state["id"]})
        if not wait_stopped(old, exited, timeout):
            if not options["force_kill"] or exited():
                raise RestartError("old server or listening port did not stop before the deadline")
            if process_control.IS_WINDOWS:
                if identity is None or not process_control.force_kill_verified_pid(old["pid"], identity):
                    raise RestartError("could not force-terminate verified old server process")
            else:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            if not wait_stopped(old, exited, timeout):
                raise RestartError("old server or listening port did not release after SIGKILL")


def run_restart(client, path, old, state, options, policy, *, expected_version=None):
    lease = None if options["force"] else DrainLease(old, state["id"], options["delay"] + options["wait_idle"])
    try:
        try:
            rollback = runtime.rollback_command()
        except ValueError as exc:
            raise RestartError(str(exc)) from exc
        return restart_with_lease(client, path, old, state, options, policy, rollback, expected_version, lease)
    except RestartCancelled:
        marker = cancel_marker(path, state)
        update(path, state, "cancelled", cancel_reason=runtime.read_json(marker).get("reason"))
    finally:
        if lease is not None:
            lease.release()


def restart_with_lease(client, path, old, state, options, policy, rollback, expected_version, lease):
    timeout = options["timeout"]

    def check_cancel():
        if state.get("status") in CANCELLABLE:
            check_cancelled(path, state)
        return False

    delay_until = time.monotonic() + options["delay"]
    while True:
        check_cancel()
        remaining = delay_until - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL, remaining))

    old_health = probe(client, old, path.parent)
    if not runtime.same_instance(old_health, old):
        raise RestartError("old server failed its identity or health check")
    if lease is not None:
        update(path, state, "restart_pending", deadline_at=datetime.fromtimestamp(
            time.time() + options["wait_idle"], UTC,
        ).isoformat())

        def observe(health):
            busy = {key: health.get(key) for key in ("active_subtasks", "busy_reasons")}
            if any(state.get(key) != value for key, value in busy.items()):
                update(path, state, "restart_pending", **busy)

        if not wait_idle(client, old, options["wait_idle"], root=path.parent,
                         cancelled=check_cancel, observe=observe, restart=True):
            leave_cancellable_phase(path, state, "deferred_busy", error="application did not become idle")
            return
        # Close admission only for the final identity and idle checkpoint.
        check_cancel()
        update(path, state, "draining")
        try:
            lease.renew()
        except RestartError:
            check_cancel()  # marker can win while the control RPC is in flight
            raise
        check_cancel()
        health = probe(client, old, path.parent)
        if not runtime.same_instance(health, old) or not is_idle(health):
            leave_cancellable_phase(path, state, "deferred_busy", error="work arrived during cutover")
            return
    # Lock the repository only at cutover: the proposing worker may own it until idle.
    if state.get("change_lock"):
        try:
            fd = runtime.lock_file(path / "restart-control.lock")
            try:
                check_cancel()
                update_gate.change_lock(path, state["id"], repo=old.get("cwd"), seconds=4 * timeout + 30)
            finally:
                os.close(fd)
        except (ValueError, sqlite3.Error, BlockingIOError):
            leave_cancellable_phase(path, state, "deferred_busy", error="deployment resource still busy")
            return
    if policy[0] == "standalone":
        stop_standalone(path, old, state, options)

    def restart(reference, version):
        if policy[0] == "standalone":
            return start_replacement(client, path, old, state, timeout, expected_version=version)
        leave_cancellable_phase(
            path, state, "stopping", verify_by=time.time() + 2 * timeout,
            expected_version=version, rollback_verification=rolled_back,
        )
        if policy[0] == "hook":
            if runtime.has_identity(reference):
                with suppress(OSError, ValueError, RestartError):
                    request(reference, {"action": "announce_switch", "id": state["id"]})
            run_hook(policy[1], old, timeout)
        elif runtime.has_identity(reference):
            request(reference, {"action": "stop", "id": state["id"]})
        update(path, state, "verifying")
        return replacement(client, path, reference or old, timeout, expected_version=version)

    rolled_back = False
    try:
        pid = restart(old, expected_version)
    except RestartCancelled:
        raise
    except (OSError, ValueError, KeyError, RestartError) as exc:
        if rollback is None:
            raise
        error = str(exc) if isinstance(exc, RestartError) else "could not start replacement"
        update(path, state, "rolling_back", error=error)
        run_hook(rollback, old, timeout)
        rolled_back = True
        try:
            reference = runtime.read_json(path / "server.json")
        except FileNotFoundError:
            reference = None
        pid = restart(reference, old_health.get("version"))
        update(path, state, "rolled_back", new_pid=pid)
    else:
        update(path, state, "verified", new_pid=pid)


def worker(path, options):
    state = runtime.read_json(path / "restart_status.json")
    try:
        old = runtime.read_json(path / "server.json")
        update(path, state, "scheduled", helper_pid=os.getpid())
        if not runtime.same_instance(old, {
            "pid": state["old_pid"], "started_at": state["old_started_at"],
        }):
            raise RestartError("the server instance changed before the restart began")
        # Use the original server's environment and resolved policy. The helper's parent may be gone.
        policy = json.loads(os.environ.pop("_NEKO_RESTART_POLICY"))
        with httpx.Client(timeout=1, trust_env=False) as client:
            run_restart(
                client, path, old, state, options, policy,
                expected_version=options.get("expected_version"),
            )
    except (OSError, ValueError, KeyError, RestartError) as exc:
        error = str(exc) if isinstance(exc, RestartError) else f"restart failed ({type(exc).__name__})"
        update(path, state, "failed", error=error)
        return 1
    finally:
        cancel_marker(path, state).unlink(missing_ok=True)
    return int(state["status"] in UNSUCCESSFUL)


def reconcile_status(path):
    try:
        fd = runtime.lock_file(path / "restart.lock")
    except BlockingIOError:
        return
    try:
        if _handoff_active(path):
            return
        drain = events.drain_info()
        if drain is not None and drain["reason"] == "restart":
            events.publish("restart_watchdog_recovered")
            events.set_draining(drain["id"], False)
        state = restart_status(path)
        if not state or state["status"] in runtime.TERMINAL:
            return
        if state["status"] in CANCELLABLE and cancel_marker(path, state).exists():
            marker = cancel_marker(path, state)
            update(path, state, "cancelled", cancel_reason=runtime.read_json(marker).get("reason"))
            marker.unlink(missing_ok=True)
            return
        if "verify_by" not in state:
            update(path, state, "failed", error="restart helper exited before completing the restart")
            return
        if time.time() >= state["verify_by"]:
            update(path, state, "failed", error="external restart verification expired")
            return
        server = runtime.read_json(path / "server.json")
        if not is_replacement(server, state["old_pid"], state["old_started_at"]):
            return
        with httpx.Client(timeout=1, trust_env=False) as client:
            if matches_health(probe(client, server, path.parent), server, state.get("expected_version")):
                result = "rolled_back" if state.get("rollback_verification") else "verified"
                update(path, state, result, new_pid=server["pid"])
    except FileNotFoundError:
        pass
    finally:
        os.close(fd)


async def resume_external(path):
    if (path / "restart_status.json").exists():
        await asyncio.to_thread(reconcile_status, path)



def trigger_payload(args, stdin):
    from backend.api.triggers import MAX_BODY_CHARS, MAX_STDIN, Trigger

    values = {key: getattr(args, key) for key in ('title', 'body', 'source', 'severity', 'action', 'delivery',
                                                 'space', 'topic', 'dedup_key') if getattr(args, key) is not None}
    if args.as_json and stdin.isatty():
        raise RestartError('--json requires a JSON object on stdin')
    if not stdin.isatty():
        blob = stdin.buffer.read(MAX_STDIN + 1)
        if args.as_json:
            if len(blob) > MAX_STDIN:
                raise RestartError('trigger JSON stdin exceeds 16 KiB')
            try:
                obj = json.loads(blob)
                if not isinstance(obj, dict):
                    raise ValueError
            except ValueError:
                raise RestartError('trigger stdin must contain a JSON object') from None
            values = {**obj, **values}
        elif blob:
            text = blob[:MAX_STDIN].decode('utf-8', errors='replace')
            merged = '\n'.join(filter(None, (values.get('body'), text)))
            if len(blob) > MAX_STDIN or len(merged) > MAX_BODY_CHARS:
                tail = '\n...[已截断]'
                merged = merged[:MAX_BODY_CHARS - len(tail)] + tail
            values['body'] = merged
    try:
        return Trigger.model_validate(values).model_dump()
    except ValueError:
        raise RestartError('invalid trigger input (title, body or options)') from None


def send_trigger(path, payload):
    from backend.api.triggers import MAX_REQUEST, PATH

    with runtime.private_config(path / 'server.json') as source:
        if source is None:
            raise RestartError('server runtime registration is missing')
        server = json.load(source)
    if not runtime.has_identity(server):
        raise RestartError('server registration is missing a valid process identity')
    host, port = server.get('host'), server.get('port')
    if not isinstance(host, str):
        raise RestartError('invalid trigger listener host')
    host = {'0.0.0.0': '127.0.0.1', '::': '::1', '[::]': '::1', 'localhost': '127.0.0.1'}.get(host, host)
    if (host not in ('127.0.0.1', '::1') or not auth_token.is_loopback_host(host)
        or type(port) is not int or not 1 <= port <= 65535):
        raise RestartError('trigger requires a registered loopback or wildcard listener')
    token = auth_token.read_probe_token(path.parent)
    if not token:
        raise RestartError('trigger requires the master token')
    content = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
    if len(content) > MAX_REQUEST:
        raise RestartError('trigger request exceeds 32 KiB')
    address = f'http://{f"[{host}]" if ":" in host else host}:{port}'
    auth = {'Authorization': f'Bearer {token}'}
    try:
        with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = client.get(address + '/api/health', headers=auth)
            if response.status_code != 200 or not runtime.same_instance(response.json(), server):
                raise RestartError('local server did not pass its identity check')
            response = client.post(address + PATH, headers={**auth, 'Content-Type': 'application/json'}, content=content)
            if response.status_code != 200:
                raise RestartError(f'local trigger rejected (HTTP {response.status_code})')
            result = response.json()
            if not isinstance(result, dict) or result.get('status') != 'accepted':
                raise RestartError('invalid local trigger receipt')
            # Never print arbitrary response fields from the listener.
            return {key: result.get(key) for key in ('status', 'gate_decision_id', 'disposition',
                                                      'reason', 'message_id', 'subtask_id')}
    except (httpx.HTTPError, ValueError):
        raise RestartError('could not reach the registered local trigger endpoint') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    restart = commands.add_parser("restart")
    restart.add_argument("--proposal-id")
    restart.add_argument("--detach", action="store_true")
    restart.add_argument("--wait-idle", type=int, default=WAIT_IDLE)
    restart.add_argument("--delay", type=int, default=0)
    restart.add_argument("--timeout", type=int, default=30)
    restart.add_argument("--expected-version")
    restart.add_argument("--force", action="store_true", help="skip waiting for idle")
    restart.add_argument("--force-kill", action="store_true", help="allow SIGKILL after a stop timeout")
    commands.add_parser("status")
    if process_control.IS_WINDOWS:
        commands.add_parser("service-stop", help="request a graceful WinSW service shutdown")
    doctor_cmd = commands.add_parser("doctor", help="run read-only system diagnostics")
    output = doctor_cmd.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", dest="as_json")
    output.add_argument("--copy-prompt", action="store_true")
    doctor_cmd.add_argument("--offline", action="store_true")
    cancel = commands.add_parser("cancel")
    cancel.add_argument("--reason")
    pair_cmd = commands.add_parser("pair")
    pair_cmd.add_argument("--json", action="store_true", dest="as_json", help="output pairing details as JSON")
    pair_cmd.add_argument("--url", help="override base URL for the pairing link")
    pair_cmd.add_argument(
        "--code-only", action="store_true", help="issue a one-time pairing code even without an external URL",
    )
    trigger = commands.add_parser('trigger', help='submit a loopback-only local event; never executes commands')
    trigger.add_argument('--title')
    trigger.add_argument('--body')
    trigger.add_argument('--source')
    trigger.add_argument('--severity', choices=('info', 'normal', 'warning', 'urgent'))
    trigger.add_argument('--action', choices=('notify', 'analyze'))
    trigger.add_argument('--delivery', choices=('auto', 'push_now', 'feed_only', 'morning_only'))
    trigger.add_argument('--space')
    trigger.add_argument('--topic', type=int)
    trigger.add_argument('--dedup-key')
    trigger.add_argument('--json', action='store_true', dest='as_json', help='read a JSON object from stdin')
    if sys.argv[1:2] == ["_helper"]:
        fd_arg, options = sys.argv[2:]
        rt = runtime.runtime_dir(runtime.agent_home())
        if fd_arg == "reacquire":
            deadline = time.monotonic() + CONTROL_LOCK_TIMEOUT
            while True:
                try:
                    lock_fd = runtime.lock_file(rt / "restart.lock")
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return 1
                    time.sleep(0.02)
            (rt / "restart.handoff.json").unlink(missing_ok=True)
        else:
            lock_fd = int(fd_arg)
        try:
            return worker(rt, json.loads(options))
        finally:
            os.close(lock_fd)

    args = parser.parse_args()
    try:
        root = runtime.load_environment()
        if args.command == "doctor":
            from backend.ops import doctor

            return doctor.cli(args, root)
        path = runtime.runtime_dir(root)
        status_file = path / "restart_status.json"
        if args.command == 'trigger':
            print(json.dumps(send_trigger(path, trigger_payload(args, sys.stdin)), ensure_ascii=False))
            return 0
        if args.command == "status":
            reconcile_status(path)
            result = runtime.read_json(status_file)
        elif args.command == "service-stop":
            result = _request_service_stop(path)
        elif args.command == "cancel":
            server = runtime.read_json(path / "server.json")
            result = request(server, {
                "action": "cancel_restart", "id": restart_status(path).get("id"), "reason": args.reason,
            })
        elif args.command == "pair":
            if args.url:
                format_pair_url(args.url, "AAAAAAAA")
            server = runtime.read_json(path / "server.json")
            if not runtime.has_identity(server):
                raise RestartError("server registration is missing a valid process identity")
            reply = request(
                server,
                {
                    "action": "pair",
                    "has_override_url": bool(args.url),
                    "code_only": bool(args.code_only),
                },
            )
            endpoints = reply.get("endpoints") or []
            base_url = None if args.code_only and not args.url else (args.url or (endpoints[0]["url"] if endpoints else None))
            pair_url = format_pair_url(base_url, reply["code"]) if base_url else None
            output = {
                "code": reply["code"],
                "ttl_seconds": reply["ttl_seconds"],
                "url": pair_url,
                "endpoints": endpoints,
                "listen_restricted": reply.get("listen_restricted", False),
                "bind_host": reply.get("bind_host", ""),
            }
            if args.as_json:
                print(json.dumps(output))
            else:
                minutes = max(1, int(reply["ttl_seconds"]) // 60)
                if pair_url:
                    print(render_terminal_qr(pair_url))
                    print(f"Pairing URL:  {pair_url}")
                    print(f"Pairing Code: {reply['code']} (one-time, expires in {minutes} min)")
                else:
                    print(f"Pairing Code: {reply['code']} (one-time, expires in {minutes} min)")
                    if reply.get("listen_restricted"):
                        print(
                            f"No external address is available because Neko is bound to loopback "
                            f"({reply.get('bind_host')}). Pass --url <https://your-proxy/> or bind HOST=0.0.0.0."
                        )
                    else:
                        print("No reachable external address detected. Pass --url <base-url> to render a QR code.")
            return 0
        else:
            subtask_id = os.getenv("NEKO_SUBTASK_ID", "")
            options = validated_options(vars(args))
            if subtask_id:
                if not re.fullmatch(r"[0-9]{1,19}", subtask_id):
                    raise RestartError("invalid worker identity")
                options["triggered_by_subtask_id"] = int(subtask_id)
                options["proposal_id"] = args.proposal_id
                attempt = os.getenv("NEKO_SUBTASK_ATTEMPT", "")
                if re.fullmatch(r"[0-9]{1,19}", attempt):
                    options["subtask_attempt"] = int(attempt)
            server = runtime.read_json(path / "server.json")
            if not runtime.has_identity(server):
                raise RestartError("server registration is missing a valid process identity")
            result = request(server, {"action": "restart", **options})
            if not (args.detach or os.getenv("NEKO_SUBTASK_ID")):
                print(json.dumps(result), flush=True)
                restart_id = result["id"]
                while True:
                    result = runtime.read_json(status_file)
                    if result["id"] != restart_id:
                        raise RestartError("restart status was superseded")
                    if result["status"] in runtime.TERMINAL:
                        break
                    reconcile_status(path)
                    time.sleep(POLL)
        print(json.dumps(result))
        if args.command == "restart" and result["status"] == restart_suggestion.STATUS:
            return int(bool(args.delay))
        return int(result["status"] in UNSUCCESSFUL)
    except RestartError as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
    except FileNotFoundError:
        print(json.dumps({"status": "failed", "error": "server runtime or restart status is missing"}), file=sys.stderr)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error": f"server runtime unavailable ({type(exc).__name__})"}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
