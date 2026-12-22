"""Schedule and inspect a restart of a backend started by server_runner."""

import argparse
import asyncio
import errno
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from backend.core import auth_token, events, network_addresses
from backend.ops import server_runtime as runtime
from backend.ops import update_gate
from backend.ops.terminal_qr import render_terminal_qr
from backend.safety.secret_detector import redact_secrets

POLL = 0.2
IDLE_SETTLE = 1.0


class RestartError(Exception):
    pass


def update(path, state, status, **changes):
    state.update(changes, status=status, timestamp=runtime.timestamp())
    runtime.write_json(path / "restart_status.json", state)


def request(server, payload):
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


async def handle_control(path, policy, reader, writer, app=None):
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
        if payload.get("action") == "restart":
            options = validated_options(payload)
            response = await schedule(path, server, policy, options)
        elif payload.get("action") == "quiesce":
            transaction = update_gate.transaction(path)
            if transaction.get("id") != payload.get("id") or transaction["status"] not in {
                "draining", "rollback_draining", "cutover", "rolling_back", "failed",
            }:
                raise RestartError("no matching update in progress")
            events.set_quiesced(payload["enabled"] is True)
            response = {"status": "ok"}
        elif payload.get("action") == "stop":
            state = runtime.read_json(path / "restart_status.json")
            stop = state["status"] == "stopping" and state["id"] == payload.get("id")
            if not stop:
                raise RestartError("no matching stop in progress")
            response = {"status": "stopping"}
        elif payload.get("action") == "pair":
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
            os.kill(os.getpid(), signal.SIGTERM)


async def schedule(path, server, policy, options):
    if update_gate.withheld(path):
        raise RestartError("an update cutover requires recovery")
    try:
        fd = runtime.lock_file(path / "restart.lock")
    except BlockingIOError as exc:
        raise RestartError("another restart is in progress") from exc
    state = {
        "id": uuid.uuid4().hex, "old_pid": server["pid"], "old_started_at": server["started_at"],
        "new_pid": None, "mode": server["managed_by"], "error": None,
    }
    try:
        update(path, state, "scheduled")
        if policy[0] == "requires_policy":
            raise RestartError("set NEKO_RESTART_CMD or explicitly configure NEKO_RESTART_MODE=supervised")
        with runtime.append_log(path / "restart.log") as log:
            # The inherited lock remains held when the server and its caller exit.
            await asyncio.create_subprocess_exec(
                server["python_executable"], "-m", "backend.ops.server_ctl",
                "_helper", str(fd), json.dumps(options),
                cwd=server["cwd"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, close_fds=True, pass_fds=(fd,),
                env={**os.environ, "_NEKO_RESTART_POLICY": json.dumps(policy)},
            )
    except (OSError, ValueError, RestartError) as exc:
        error = str(exc) if isinstance(exc, RestartError) else "could not launch restart helper"
        update(path, state, "failed", error=error)
        raise RestartError(error) from exc
    finally:
        os.close(fd)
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


def is_idle(health):
    return (
        health.get("active_chat") is False and health.get("active_subtasks") == 0
        and not health.get("busy_reasons")
    )


def wait_idle(client, server, seconds, *, cancelled=lambda: False, root=None):
    deadline = time.monotonic() + seconds
    idle_since = None
    while True:
        if cancelled():
            raise RestartError("update cancelled")
        health = probe(client, server, root)
        if not runtime.same_instance(health, server):
            raise RestartError("old server failed its identity or health check")
        now = time.monotonic()
        if is_idle(health):
            idle_since = now if idle_since is None else idle_since
            if not seconds or now - idle_since >= IDLE_SETTLE:
                return True
        else:
            idle_since = None
        if now >= deadline:
            return False
        time.sleep(POLL)


def process_identity(pid):
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
        stdout=subprocess.PIPE, text=True, check=False, env={**os.environ, "LC_ALL": "C"},
    ).stdout.strip()
    fields = result.split(maxsplit=1)
    return fields[1] if len(fields) == 2 and not fields[0].startswith("Z") else None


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
            and (child is None or server["pid"] == child.pid)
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
            stderr=log, start_new_session=True, close_fds=True,
            env={**os.environ, **old["update_env"]} if "update_env" in old else None,
        )
    try:
        update(path, state, "verifying", new_pid=child.pid)
        return replacement(client, path, old, timeout, child, **expected)
    except (OSError, ValueError, KeyError, RestartError):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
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
        if options["force_kill"] and (pidfd is None or not hasattr(signal, "pidfd_send_signal")):
            raise RestartError("--force-kill requires Linux pidfd support")
        if pidfd is not None:
            def exited():
                return bool(select.select([pidfd], [], [], 0)[0])
        else:
            identity = process_identity(old["pid"])
            if identity is None:
                raise RestartError("could not identify the old server process")

            def exited():
                return process_identity(old["pid"]) != identity

        update(path, state, "stopping")
        request(old, {"action": "stop", "id": state["id"]})
        if not wait_stopped(old, exited, timeout):
            if not options["force_kill"] or exited():
                raise RestartError("old server or listening port did not stop before the deadline")
            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            if not wait_stopped(old, exited, timeout):
                raise RestartError("old server or listening port did not release after SIGKILL")


def run_restart(client, path, old, state, options, policy, *, expected_version=None):
    timeout = options["timeout"]
    try:
        rollback = runtime.rollback_command()
    except ValueError as exc:
        raise RestartError(str(exc)) from exc
    time.sleep(options["delay"])
    old_health = probe(client, old, path.parent)
    if not runtime.same_instance(old_health, old):
        raise RestartError("old server failed its identity or health check")
    if not options["force"]:
        update(path, state, "draining")
        if not wait_idle(client, old, options["wait_idle"], root=path.parent):
            update(path, state, "deferred_busy", error="application did not become idle")
            return
    if policy[0] == "standalone":
        stop_standalone(path, old, state, options)

    def restart(reference, version):
        if policy[0] == "standalone":
            return start_replacement(client, path, old, state, timeout, expected_version=version)
        update(
            path, state, "stopping", verify_by=time.time() + 2 * timeout,
            expected_version=version, rollback_verification=rolled_back,
        )
        if policy[0] == "hook":
            run_hook(policy[1], old, timeout)
        elif runtime.has_identity(reference):
            request(reference, {"action": "stop", "id": state["id"]})
        update(path, state, "verifying")
        return replacement(client, path, reference or old, timeout, expected_version=version)

    rolled_back = False
    try:
        pid = restart(old, expected_version)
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
    return int(state["status"] in {"failed", "deferred_busy", "rolled_back"})


def reconcile_status(path):
    try:
        fd = runtime.lock_file(path / "restart.lock")
    except BlockingIOError:
        return
    try:
        state = runtime.read_json(path / "restart_status.json")
        if state["status"] in runtime.TERMINAL:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    restart = commands.add_parser("restart")
    restart.add_argument("--detach", action="store_true")
    restart.add_argument("--wait-idle", type=int, default=60)
    restart.add_argument("--delay", type=int, default=0)
    restart.add_argument("--timeout", type=int, default=30)
    restart.add_argument("--expected-version")
    restart.add_argument("--force", action="store_true", help="skip waiting for idle")
    restart.add_argument("--force-kill", action="store_true", help="allow SIGKILL after a stop timeout")
    commands.add_parser("status")
    pair_cmd = commands.add_parser("pair")
    pair_cmd.add_argument("--json", action="store_true", dest="as_json", help="output pairing details as JSON")
    pair_cmd.add_argument("--url", help="override base URL for the pairing link")
    pair_cmd.add_argument(
        "--code-only", action="store_true", help="issue a one-time pairing code even without an external URL",
    )
    if sys.argv[1:2] == ["_helper"]:
        fd, options = sys.argv[2:]
        try:
            return worker(runtime.runtime_dir(runtime.agent_home()), json.loads(options))
        finally:
            os.close(int(fd))

    args = parser.parse_args()
    try:
        path = runtime.runtime_dir(runtime.load_environment())
        status_file = path / "restart_status.json"
        if args.command == "status":
            reconcile_status(path)
            result = runtime.read_json(status_file)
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
            options = validated_options(vars(args))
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
        return int(result["status"] in {"failed", "deferred_busy", "rolled_back"})
    except RestartError as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
    except FileNotFoundError:
        print(json.dumps({"status": "failed", "error": "server runtime or restart status is missing"}), file=sys.stderr)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error": f"server runtime unavailable ({type(exc).__name__})"}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
