import asyncio
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from backend import app as web
from backend.core import events, fs_security, process_control
from backend.ops import server_ctl, server_runner
from backend.ops import server_runtime as runtime
from backend.runtime import app_mcp
from backend.version import VERSION

REPO = Path(__file__).resolve().parents[1]
RUNNER = [sys.executable, "-m", "backend.ops.server_runner"]
CTL = [sys.executable, "-m", "backend.ops.server_ctl"]
TOKEN = "restart-test-token"
SUBTASK_RUNNER = """
import asyncio
import json
import os
import sys
from pathlib import Path

from backend import app as web
from backend.core import storage
from backend.ops import server_runtime as runtime
from backend.ops.server_runner import Server, main
from backend.runtime import continuations, runners
from backend.runtime.adapters.process import cli_env, managed_process, subtask_env
from backend.safety.broker import get_approval_broker
from backend.safety.policy import get_policy_engine

async def run(task, *args, **kwargs):
    if task["prompt"] != "Schedule a test restart":
        return runners.RunnerResult(text="Queued task ran.")
    continuations.schedule(task["message_id"], continuations.Schedule(
        wait_for_subtask_ids=[task["id"]], instruction="Check the partial result.", trigger_mode="all_done",
    ))
    # Simulate a native CLI shell in the real managed process group.
    env = cli_env({**subtask_env(task["id"]), "PYTHONPATH": os.environ["PYTHONPATH"]})
    for flags, exit_code in [(["--delay", "5", "--detach"], 1), ([], 0)]:
        async with managed_process(
            [sys.executable, "-m", "backend.ops.server_ctl", "restart", *flags],
            os.getcwd(), env, stdout=asyncio.subprocess.PIPE,
        ) as process:
            assert await process.wait() == exit_code
            suggested = json.loads(await process.stdout.read())
            assert suggested["status"] == "restart_suggested"
            assert "No restart was scheduled" in suggested["message"]
            assert ("cannot use --delay" in suggested["message"]) == bool(flags)
    Path("worker-denied").touch()
    decision = get_policy_engine().evaluate("run_command", {"command": "rm -rf ./test-directory"})
    grant = await get_approval_broker().request_and_wait("run_command", decision, ttl_override=12)
    assert grant.approved
    async with asyncio.timeout(30):
        while not Path("subtask-may-finish").exists():
            await asyncio.sleep(0.04)
    return runners.RunnerResult(text=(
        "Restart suggested by test subtask.\\n<closeout>\\nstatus: partial\\nblocker_kind: human_gate\\n"
        "activation: restart_suggested\\nanswer: Restart suggested by test subtask.\\n"
        "verified: pytest 12 passed\\n</closeout>"
    ))

original_startup = Server.startup

async def startup(self, sockets=None):
    await original_startup(self, sockets)
    if self.started:
        path = runtime.agent_home() / "runtime/server.json"
        registration = runtime.read_json(path)
        registration["argv"] = [sys.executable, *sys.orig_argv[1:]]
        runtime.write_json(path, registration)

def reply(turn):
    text = f"Continuation resumed in process {os.getpid()}."
    with storage.database() as db:
        db.execute("UPDATE messages SET reply=? WHERE id=?", (text, turn["id"]))
        storage.sync_message_fts(db, turn["id"])
    yield {"delta": text}

Server.startup = startup
runners.run_subtask = run
web.continuation_reply = reply
main()
"""


def until(check, timeout=30 if process_control.IS_WINDOWS else 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.04)
    pytest.fail("condition did not become true before timeout")


def test_worker_restart_suggestion_uses_authenticated_control_without_scheduling(tmp_path, monkeypatch):
    runtime.write_json(tmp_path / "server.json", {"pid": os.getpid(), "started_at": "test"})
    monkeypatch.setattr(server_ctl, "schedule", lambda *_, **__: pytest.fail("unexpected restart schedule"))

    async def send(secret):
        payload = {
            "action": "restart", "started_at": "test", "control_secret": secret,
            "triggered_by_subtask_id": 42, "wait_idle": 0, "delay": 5, "timeout": 30,
            "force": False, "force_kill": False,
        }
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(payload).encode() + b"\n")
        replies = []

        async def drain():
            pass

        writer = SimpleNamespace(write=replies.append, drain=drain, close=lambda: None)
        await server_ctl.handle_control(tmp_path, ("standalone", []), reader, writer, control_secret=TOKEN)
        return json.loads(replies[0])

    async def run():
        subscription = events.subscribe()
        try:
            assert await send("unauthorized") == {"error": "unauthorized control request"}
            assert subscription[1].empty()
            reply = await send(TOKEN)
            assert reply["status"] == "restart_suggested" and "cannot use --delay" in reply["message"]
            assert await asyncio.wait_for(subscription[1].get(), 1) == {"type": "restart_suggested", "id": 42}
        finally:
            events.unsubscribe(subscription)

    asyncio.run(run())
    assert not server_ctl.restart_status(tmp_path)


def test_runner_cli_port_reaches_mcp_callbacks(monkeypatch, tmp_path):
    monkeypatch.setenv("PORT", "8000")
    monkeypatch.delenv("PA_SAFETY_HOOK_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["server_runner", "--host", "127.0.0.1", "--port", "8010"])
    monkeypatch.setattr(runtime, "load_environment", lambda: tmp_path)
    monkeypatch.setattr(server_runner.update_gate, "wait_to_boot", lambda *_: None)
    monkeypatch.setitem(web.app.state._state, "server_launch", None)
    monkeypatch.setitem(web.app.state._state, "auth_token", None)
    monkeypatch.setattr(web, "TOKEN", web.TOKEN)
    monkeypatch.setattr(web, "_SYNCED_TOKEN", web._SYNCED_TOKEN)
    urls = []

    def post(client, url, **kwargs):
        urls.append(url)
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    def run(server):
        assert server.config.port == 8010
        assert web.app.state.server_launch["port"] == 8010
        hook = app_mcp.safety_hook_url()
        urls.append(hook)
        with monkeypatch.context() as child:
            child.setenv("PA_SAFETY_HOOK_URL", hook)
            child.setattr(app_mcp, "_safety_secret", lambda: "synthetic-secret")
            child.setattr(httpx.Client, "post", post)
            app_mcp._plugin_rpc({"operation": "discover"}, timeout=1)

    monkeypatch.setattr(server_runner.Server, "run", run)
    server_runner.main()
    assert urls == [
        "http://127.0.0.1:8010/internal/safety/pre-tool",
        "http://127.0.0.1:8010/internal/plugins/mcp",
    ]


def test_health_is_read_only_and_redacted(monkeypatch):
    monkeypatch.setattr(web, "TOKEN", TOKEN)
    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())

    async def check():
        for peer, host, headers, full in (
            ("127.0.0.1", "localhost", {}, False),
            ("127.0.0.1", "localhost", {"Authorization": f"Bearer {TOKEN}"}, True),
            ("127.0.0.1", "localhost", {"X-Forwarded-For": "198.51.100.1"}, False),
            ("127.0.0.1", "public.example", {}, False),
            ("198.51.100.1", "localhost", {"Authorization": "Bearer wrong"}, False),
            ("198.51.100.1", "public.example", {"Authorization": f"Bearer {TOKEN}"}, True),
        ):
            transport = httpx.ASGITransport(app=web.app, client=(peer, 1234))
            async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as http:
                health = await http.get("/api/health", headers=headers)
                assert health.status_code == 200
                assert health.headers["cache-control"] == "no-store"
                assert health.json()["status"] == "ok"
                if full:
                    assert health.headers["x-neko-build"] == health.json()["build_id"]
                    assert health.json().keys() == {
                        "status", "pid", "version", "started_at", "active_chat", "active_subtasks",
                        "build_id", "db_schema_version", "busy_reasons", "draining_for_restart",
                        "codex_resident", "claude_resident", "agy_resident",
                    }
                    assert health.json()["pid"] == os.getpid()
                    assert health.json()["agy_resident"].keys() == {
                        "enabled", "state", "pid", "turns_served", "rss_mb",
                    }
                    assert health.json()["claude_resident"].keys() == {
                        "enabled", "state", "pid", "turns_served", "rss_mb",
                    }
                    assert health.json()["codex_resident"].keys() == {
                        "enabled", "state", "pid", "thread_id_prefix", "turns_served",
                        "threads_created", "idle_seconds", "rss_mb",
                    }
                else:
                    assert health.json() == {"status": "ok"}
                    assert "x-neko-build" not in health.headers
                if not full:
                    assert (await http.get("/api/context", headers=headers)).status_code == 401
        events.begin_shutdown()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://localhost",
        ) as http:
            health = await http.get("/api/health")
            assert health.status_code == 503
            assert health.json() == {"status": "draining"}

    asyncio.run(check())


@pytest.mark.parametrize("withheld", [False, True])
def test_health_without_master_token_only_trusts_direct_loopback(monkeypatch, withheld):
    monkeypatch.setattr(web, "current_auth_token", lambda app: web.auth_token.TokenConfig("", "none", None))
    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())
    monkeypatch.setattr(web.app.state, "update_withheld", withheld, raising=False)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 1234)),
            base_url="http://localhost",
        ) as http:
            direct = await http.get("/api/health")
            assert direct.json()["pid"] == os.getpid()
            assert {"active_chat", "active_subtasks", "busy_reasons"} <= direct.json().keys()
            assert direct.headers.get("x-neko-build") == (None if withheld else direct.json()["build_id"])

            proxied = await http.get("/api/health", headers={"X-Forwarded-For": "198.51.100.1"})
            assert proxied.json() == {"status": "ok"}
            assert "x-neko-build" not in proxied.headers

    asyncio.run(check())


def test_shutdown_wakes_a_full_sse_queue_and_late_subscriber(monkeypatch):
    from backend.api.events import stream_events

    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())

    async def check():
        stream = (await stream_events()).body_iterator
        assert '"sync"' in await anext(stream)
        for _ in range(256):
            events.publish("message")
        await asyncio.sleep(0)
        events.begin_shutdown()
        # begin_shutdown schedules delivery on the subscriber loop. On Python
        # 3.12 wait_for can read a buffered item without yielding to that loop.
        await asyncio.sleep(0)
        assert '"server_restarting"' in await asyncio.wait_for(anext(stream), 0.5)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        late = (await stream_events()).body_iterator
        assert '"server_restarting"' in await anext(late)
        with pytest.raises(StopAsyncIteration):
            await anext(late)

    asyncio.run(check())


def test_restarting_replaces_a_full_queue_with_one_event():
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait({"type": "message"})
    events._deliver(queue, events.RESTARTING)
    assert queue.get_nowait() is events.RESTARTING
    assert queue.empty()


@pytest.mark.parametrize("shutdown_before_subscribe", [False, True])
def test_sse_shutdown_survives_state_reset(monkeypatch, shutdown_before_subscribe):
    from backend.api.events import stream_events

    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())

    def finish_lifespan():
        events.begin_shutdown()
        events.reset_shutdown()

    async def check():
        stream = (await stream_events()).body_iterator
        if shutdown_before_subscribe:
            events.begin_shutdown()
            subscribe = events.subscribe

            def subscribe_during_shutdown():
                subscriber = subscribe()
                events.reset_shutdown()
                return subscriber

            monkeypatch.setattr(events, "subscribe", subscribe_during_shutdown)
        else:
            assert '"sync"' in await anext(stream)
            pending = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            assert not pending.done()
            await asyncio.to_thread(finish_lifespan)
            assert '"server_restarting"' in await asyncio.wait_for(pending, 0.5)

        frames = []
        async with asyncio.timeout(0.5):
            async for frame in stream:
                frames.append(json.loads(frame.removeprefix("data: ")))
        if shutdown_before_subscribe:
            assert frames == [events.RESTARTING]
        else:
            assert frames == []

    asyncio.run(check())


@pytest.mark.parametrize("closed_loop", [False, True])
def test_early_signal_notifies_shutdown_without_a_running_loop(monkeypatch, closed_loop):
    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())
    server = server_runner.Server(uvicorn.Config(web.app), None, None, None)
    if closed_loop:
        server.loop = asyncio.new_event_loop()
        server.loop.close()
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert events.is_shutting_down()


class Backend:
    def __init__(self, tmp_path):
        self.cwd = tmp_path
        self.home = tmp_path / "home"
        fs_security.ensure_private_dir(self.home)
        self.runtime = self.home / "runtime"
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            self.port = port.getsockname()[1]
        self.env = {
            "NEKO_TEST_INSTANCE": "1", "HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": str(REPO),
            "PERSONAL_AGENT_HOME": str(self.home), "PERSONAL_AGENT_TOKEN": TOKEN,
            "NEKO_RESTART_MODE": "standalone", "PORT": str(self.port), "AGY_BIN": "",
            "CODEX_BIN": "", "CLAUDE_BIN": "", "OLLAMA_FAST_MODEL": "test-model",
            "TEST_RESTART_ENV": "spaces & quotes \" and $variables",
        }
        if process_control.IS_WINDOWS:
            # Winsock needs SystemRoot even in a deliberately minimal environment.
            self.env.update(
                SYSTEMROOT=os.environ["SYSTEMROOT"], USERPROFILE=str(tmp_path), PYTHONUTF8="1",
                TEMP=str(tmp_path), TMP=str(tmp_path), HOST="127.0.0.1", NEKO_NO_BANNER="1",
            )
        self.job = process_control.ProcessJob()
        self.auth = {"Authorization": f"Bearer {TOKEN}"}
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}", timeout=2, trust_env=False,
        )
        self.old = None

    def start(self, command=RUNNER, **env):
        self.env.update(env)
        with (self.cwd / "initial.log").open("ab") as log:
            self.old = subprocess.Popen(
                command, env=self.env, cwd=self.cwd,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                **process_control.subprocess_isolation_kwargs(suspended=True),
            )
        if process_control.IS_WINDOWS:
            self.job.start_suspended(self.old.pid)
        try:
            health = until(self.health)
        except BaseException:
            print((self.cwd / "initial.log").read_text())
            raise
        assert process_control.is_same_or_descendant(health["pid"], self.old.pid)
        return health

    def health(self):
        with suppress(httpx.TransportError):
            result = self.http.get("/api/health", headers=self.auth)
            if result.status_code == 200:
                return result.json()
        return None

    def ctl(self, *args, **env):
        return subprocess.run(
            [*CTL, *args], env={**self.env, **env}, cwd=self.cwd,
            capture_output=True, text=True, timeout=45 if process_control.IS_WINDOWS else 15, check=False,
        )

    def status(self):
        with suppress(FileNotFoundError):
            return runtime.read_json(self.runtime / "restart_status.json")
        return {}

    def phase(self, *statuses, **wait_options):
        def reached():
            state = self.status()
            return state if state.get("status") in statuses else None

        try:
            return until(reached, **wait_options)
        except pytest.fail.Exception:
            pytest.fail(f"did not reach {statuses}; last restart state: {self.status()}")

    def detached_groups(self):
        # Do not rely on the HTTP endpoint still being up. Both records live
        # under this test's private HOME and replacements start new sessions.
        for filename, fields in (("restart_status.json", ("helper_pid", "new_pid")), ("server.json", ("pid",))):
            try:
                record = runtime.read_json(self.runtime / filename)
            except (OSError, ValueError):
                continue
            for field in fields:
                pid = record.get(field)
                if type(pid) is not int or pid <= 1:
                    continue
                # /proc can disappear or become unreadable during process exit.
                with suppress(OSError):
                    if sys.platform == "linux":
                        env = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
                        if f"PERSONAL_AGENT_HOME={self.home}".encode() not in env or b"NEKO_TEST_INSTANCE=1" not in env:
                            continue
                    if os.getpgid(pid) == pid:
                        yield pid

    def close(self):
        groups = {self.old.pid} if self.old else set()
        try:
            if process_control.IS_WINDOWS:
                if self.old:
                    process_control.terminate_process_tree(self.old.pid, job=self.job, force=True)
                return
            for sig in (signal.SIGTERM, signal.SIGKILL):
                # Always reap known groups, even if a helper disappears while
                # inspecting it. Recheck after TERM for a late replacement.
                try:
                    groups.update(self.detached_groups())
                finally:
                    for group in groups:
                        with suppress(ProcessLookupError, PermissionError):
                            os.killpg(group, sig)
                if sig == signal.SIGTERM:
                    time.sleep(0.35)
        finally:
            self.job.close()
            self.http.close()
            if self.old:
                if not process_control.IS_WINDOWS and self.old.poll() is None:
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(self.old.pid, signal.SIGKILL)
                self.old.wait(timeout=3)


@pytest.fixture
def backend(tmp_path):
    service = Backend(tmp_path)
    try:
        yield service
    finally:
        service.close()


def test_sigterm_releases_real_sse_connection(backend):
    if process_control.IS_WINDOWS:
        backend.env.update(NEKO_SERVICE_MANAGER="winsw", NEKO_RESTART_CMD="Restart-Service neko-agent")
    backend.start([*RUNNER, "--timeout-graceful-shutdown", "30"])
    with backend.http.stream("GET", "/api/events", headers=backend.auth) as stream:
        events = stream.iter_lines()
        assert json.loads(next(events).removeprefix('data: '))['type'] == 'sync'
        assert next(events) == ""
        start = time.monotonic()
        if process_control.IS_WINDOWS:
            server_ctl._request_service_stop(backend.runtime)
        else:
            backend.old.terminate()
        # A due schedule may publish between the initial sync and SIGTERM.
        # The terminal notification still has to be the last complete frame.
        assert list(events)[-2:] == ['data: {"type":"server_restarting"}', ""]
        assert backend.old.wait(timeout=2) == 0
        assert time.monotonic() - start < 2
    assert not (backend.runtime / "server.json").exists()
    assert "timeout graceful shutdown exceeded" not in (backend.cwd / "initial.log").read_text()


def test_service_stop_waits_for_live_registration_and_never_retries_denial(tmp_path, monkeypatch):
    path = tmp_path / "server.json"
    old = {"pid": 11, "started_at": "stale", "control_port": 101}
    new = {"pid": 12, "started_at": "fresh", "control_port": 102, "control_identity": "live"}
    runtime.write_json(path, old)
    waits, attempts = [], []

    def sleep(duration):
        waits.append(duration)
        if len(waits) == 2:
            runtime.write_json(path, {**new, "control_identity": "reused-pid"})
        elif len(waits) == 3:
            runtime.write_json(path, new)

    def request(record, payload, *, deadline):
        attempts.append(record)
        assert payload == {"action": "service_stop"} and deadline == 15
        if record == old:
            raise ConnectionRefusedError
        return {"status": "stopping"}

    monkeypatch.setattr(server_ctl, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=sleep))
    monkeypatch.setattr(process_control, "process_alive", lambda pid: pid == 12 or not waits)
    monkeypatch.setattr(process_control, "process_identity", lambda pid: "live" if pid == 12 else None)
    monkeypatch.setattr(server_ctl, "request", request)
    assert server_ctl._request_service_stop(tmp_path) == {"status": "stopping"}
    assert attempts == [old, new] and len(waits) == 3

    def denied(*args, **kwargs):
        raise server_ctl.RestartError("unauthorized")

    monkeypatch.setattr(server_ctl, "request", denied)
    with pytest.raises(server_ctl.RestartError, match="unauthorized"):
        server_ctl._request_service_stop(tmp_path)
    assert len(waits) == 3


def test_missing_registration_pid_prevents_restart_and_is_cleaned_on_shutdown(backend):
    old = backend.start()
    record_path = backend.runtime / "server.json"
    record = runtime.read_json(record_path)
    del record["pid"]
    runtime.write_json(record_path, record)

    result = backend.ctl("restart", "--force")
    assert result.returncode == 1
    assert "missing a valid process identity" in result.stderr
    assert backend.status() == {}
    assert backend.health()["pid"] == old["pid"]

    if not process_control.IS_WINDOWS:
        backend.old.terminate()
        assert backend.old.wait(timeout=3) == 0
        assert not record_path.exists()


def test_registration_with_missing_pid_is_cleaned_on_shutdown(tmp_path):
    # A damaged registration cannot authenticate a Windows control-channel stop.
    record_path = tmp_path / "runtime" / "server.json"
    with runtime.registration(tmp_path, {}, "test"):
        record = runtime.read_json(record_path)
        del record["pid"]
        runtime.write_json(record_path, record)
    assert not record_path.exists()


def test_idle_control_connection_does_not_block_other_clients(backend):
    backend.start()
    record = runtime.read_json(backend.runtime / "server.json")
    payload = {"action": "unknown", "started_at": record["started_at"]}
    if record.get("control_port"):
        family, address = socket.AF_INET, (record["control_host"], record["control_port"])
        payload["control_secret"] = server_ctl._read_control_secret(record["control_secret_file"])
    else:
        family, address = socket.AF_UNIX, record["control_socket"]
    with socket.socket(family, socket.SOCK_STREAM) as idle:
        idle.settimeout(5)
        idle.connect(address)
        with pytest.raises(server_ctl.RestartError, match="unknown control action"):
            server_ctl.request(record, {"action": "unknown"})
        idle.sendall(json.dumps(payload).encode() + b"\n")
        assert json.loads(idle.recv(4096)) == {"error": "unknown control action"}


@pytest.mark.slow
def test_busy_restart_records_deferral_and_returns_failure(backend):
    old = backend.start([sys.executable, "-c", """
from backend.ops.server_runner import main
from backend.runtime import subtasks

subtasks.active_count = lambda: 1
main()
"""])
    assert old["active_subtasks"] == 1
    result = backend.ctl("restart", "--wait-idle", "0")
    assert result.returncode == 1
    state = backend.status()
    assert json.loads(result.stdout.splitlines()[-1]) == state
    assert state["status"] == "deferred_busy"
    assert state["old_pid"] == old["pid"]
    assert state["new_pid"] is None
    assert backend.ctl("status").returncode == 1
    assert backend.health()["started_at"] == old["started_at"]
    assert not backend.health()["draining_for_restart"]
    notice = backend.http.get("/api/version", headers=backend.auth).json()["restart_status"]
    assert notice["status"] == "deferred_busy"
    assert notice["active_subtasks"] == 1



def test_expired_drain_wakes_chat_and_allows_admission(monkeypatch):
    now = 100.0
    monkeypatch.setattr(events, "monotonic", lambda: now)

    async def check():
        nonlocal now
        sub = events.subscribe()
        wake = asyncio.Event()
        try:
            assert events.set_draining("restart", True, ttl=12, wake=wake.set, reason="restart")
            assert (await sub[1].get())["type"] == "update_status"
            with events.activity("subtask_dispatch", start_work=True) as admitted:
                assert not admitted
            with events.activity("active_request") as admitted:
                assert admitted
            now += 12
            with events.activity("subtask_dispatch", start_work=True) as admitted:
                assert admitted
            assert wake.is_set() and events.drain_info() is None
            assert (await sub[1].get())["type"] == "restart_watchdog_recovered"
            assert (await sub[1].get())["type"] == "update_status"
        finally:
            events.set_draining("restart", False)
            events.unsubscribe(sub)

    asyncio.run(check())


@pytest.mark.slow
@pytest.mark.parametrize("end", ["cancel", "crash", "chat"])
def test_restart_api_cancels_or_recovers_from_helper_crash(backend, end):
    backend.start([sys.executable, "-c", """
from backend import app as web
from backend.ops.server_runner import main
from backend.runtime import runners, subtasks

async def run(*args, **kwargs):
    return runners.RunnerResult(text="Queue resumed.")

def reply(*args, **kwargs):
    yield {"delta": "Chat resumed."}

runners.run_subtask = run
web.queued_chat_reply = reply
subtasks.active_count = lambda: 1
main()
"""])
    start = backend.http.post("/api/system/restart", headers=backend.auth)
    assert start.status_code == 202, start.text
    state = backend.phase("restart_pending")
    assert state["wait_idle"] == 45
    assert start.json()["id"] == state["id"]
    task = backend.http.post("/api/subtasks", headers=backend.auth,
                            json={"prompt": "Wait until admission opens", "target_provider": "ollama"})
    assert task.status_code == 201
    url = f"/api/subtasks/{task.json()['id']}"
    assert not backend.health()["draining_for_restart"]
    if end == "chat":
        chat = backend.http.post("/api/chat/send", headers=backend.auth,
                                 json={"text": "Wait for the restart", "provider": "ollama"})
        assert chat.status_code == 200, chat.text
        chat_id = chat.json()["turn"]["id"]
        expected = "cancelled"
    elif end == "cancel":
        stale = backend.http.post("/api/system/restart/cancel", headers=backend.auth, json={"id": "old"})
        assert stale.status_code == 409
        result = backend.http.post("/api/system/restart/cancel", headers=backend.auth, json={"id": state["id"]})
        assert result.status_code == 202, result.text
        expected = "cancelled"
    else:
        if process_control.IS_WINDOWS:
            assert state["helper_pid"] in backend.job.process_ids()
            process_control.terminate_process_tree(state["helper_pid"], force=True)
        else:
            os.kill(state["helper_pid"], signal.SIGKILL)
        expected = "failed"

    until(lambda: not backend.health()["draining_for_restart"], timeout=7)
    backend.phase(expected)
    status = backend.http.get("/api/version", headers=backend.auth).json()["restart_status"]
    assert status["status"] == expected
    until(lambda: backend.http.get(url, headers=backend.auth).json()["status"] == "done")

    def chat_completed():
        messages = backend.http.get("/api/messages", headers=backend.auth).json()["messages"]
        return any(turn["id"] == chat_id and turn["steer_status"] == "done" for turn in messages)

    if end == "chat":
        until(chat_completed)


def test_restart_build_drift_and_status_are_broadcast(monkeypatch, tmp_path):
    from backend.api import updates

    async def check():
        path = runtime.runtime_dir(tmp_path)
        monkeypatch.setattr(web.config, "ROOT", tmp_path)
        monkeypatch.setattr(web.config, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(updates, "CHECK_WATCH_INTERVAL", 0.03)
        dist = tmp_path / "frontend/dist"
        dist.mkdir(parents=True)
        monkeypatch.setitem(web.app.state._state, "build_id", f"{VERSION}+source")
        started_at = web.app.state.started_at
        sub = events.subscribe()
        watcher = asyncio.create_task(updates.Discovery().watch_transaction())
        try:
            await asyncio.sleep(0)
            (dist / "index.html").write_text("New build")
            assert (await asyncio.wait_for(sub[1].get(), 2))["type"] == "update_status"
            server = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(transport=server, base_url="http://localhost") as client:
                async def version():
                    response = await client.get("/api/version")
                    assert response.status_code == 200
                    return response.json()

                assert (await version())["build_drift"]
                version_source = tmp_path / "backend/version.py"
                version_source.parent.mkdir()
                schema = (await version())["db_schema_version"]
                version_source.write_text(f"DB_SCHEMA_VERSION = {schema + 1}\n")
                assert (await asyncio.wait_for(sub[1].get(), 2))["type"] == "update_status"
                assert (await version())["schema_drift"]
                server_ctl.update(path, {"id": "restart", "old_pid": os.getpid(),
                                         "old_started_at": started_at}, "deferred_busy")
                assert (await asyncio.wait_for(sub[1].get(), 2))["type"] == "update_status"
                assert (await version())["restart_status"]["status"] == "deferred_busy"
                monkeypatch.setitem(web.app.state._state, "started_at", "replacement")
                assert (await version())["restart_status"] is None
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
            events.unsubscribe(sub)

    asyncio.run(check())


@pytest.mark.slow
def test_force_kill_replaces_a_server_that_ignores_sigterm(backend):
    pidfd = server_ctl.open_pidfd(os.getpid())
    if pidfd is not None:
        os.close(pidfd)
    if pidfd is None or not hasattr(signal, "pidfd_send_signal"):
        pytest.skip("requires Linux pidfd support")
    old = backend.start([sys.executable, "-c", """
import signal
from backend.ops.server_runner import Server, main

handle_exit = Server.handle_exit

def ignore_sigterm(self, sig, frame):
    if sig != signal.SIGTERM:
        handle_exit(self, sig, frame)

Server.handle_exit = ignore_sigterm
main()
"""])
    result = backend.ctl("restart", "--force", "--force-kill", "--timeout", "3")
    assert result.returncode == 0, result.stdout + result.stderr
    assert backend.old.wait(timeout=2) == -signal.SIGKILL
    assert backend.status()["status"] == "verified"
    assert backend.health()["pid"] != old["pid"]


def test_force_kill_without_pidfd_never_requests_stop(tmp_path, monkeypatch):
    record = {"pid": 99, "started_at": "original"}
    monkeypatch.delenv("NEKO_ROLLBACK_CMD", raising=False)
    monkeypatch.setattr(server_ctl, "open_pidfd", lambda _: None)
    monkeypatch.setattr(server_ctl, "process_identity", lambda _: None)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: record)
    monkeypatch.setattr(server_ctl, "request", lambda *_: pytest.fail("unexpected stop request"))
    options = {"delay": 0, "timeout": 1, "force": True, "force_kill": True}
    reason = "could not identify the old server" if process_control.IS_WINDOWS else "requires Linux pidfd support"
    with pytest.raises(server_ctl.RestartError, match=reason):
        server_ctl.run_restart(None, tmp_path, record, {}, options, ("standalone", []))


@pytest.mark.slow
def test_subtask_restart_waits_for_completion_and_retains_runtime(backend):
    old = backend.start([sys.executable, "-c", SUBTASK_RUNNER])
    response = backend.http.post(
        "/api/subtasks", headers=backend.auth,
        json={"prompt": "Schedule a test restart", "target_provider": "ollama"},
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    until(lambda: (backend.cwd / "worker-denied").exists())
    assert not backend.status() and not backend.health()["draining_for_restart"]
    assert backend.health()["pid"] == old["pid"]
    # A proposal ID cannot authorize a delayed worker restart, and a forged
    # proposal never starts the helper even without --delay.
    record = runtime.read_json(backend.runtime / "server.json")
    payload = {
        "action": "restart", "wait_idle": 0, "delay": 5, "timeout": 30,
        "force": False, "force_kill": False, "triggered_by_subtask_id": task_id,
        "proposal_id": "not-approved",
    }
    with pytest.raises(server_ctl.RestartError, match="immediate graceful restart"):
        server_ctl.request(record, payload)
    with pytest.raises(server_ctl.RestartError, match="worker approval missing"):
        server_ctl.request(record, {**payload, "delay": 0})
    assert not backend.status()

    def approvals():
        response = backend.http.get("/api/approvals", headers=backend.auth, params={"status": "pending"})
        assert response.status_code == 200
        return response.json()["items"]

    approval = until(approvals)[0]

    def waiting_for_approval():
        detail = backend.http.get(f"/api/subtasks/{task_id}", headers=backend.auth)
        assert detail.status_code == 200
        return detail.json()["status"] == "waiting_approval"

    until(waiting_for_approval, timeout=8)
    assert backend.health()["active_subtasks"] == 0
    resolved = backend.http.post(f"/api/approvals/{approval['id']}/resolve", headers=backend.auth,
                                 json={"decision": "once"})
    assert resolved.status_code == 200, resolved.text
    until(lambda: backend.health()["active_subtasks"] == 1)
    idle_timeout, phase_timeout = 20, 20
    restart = backend.ctl("restart", "--detach", "--wait-idle", str(idle_timeout), "--timeout", str(phase_timeout))
    assert restart.returncode == 0, restart.stdout + restart.stderr
    pending = backend.phase("restart_pending")
    if process_control.IS_WINDOWS:
        assert pending["helper_pid"] != old["pid"] and pending["helper_pid"] in backend.job.process_ids()
    else:
        assert os.getsid(pending["helper_pid"]) == pending["helper_pid"]
        assert os.getpgid(pending["helper_pid"]) != os.getpgid(old["pid"])
    (backend.cwd / "subtask-may-finish").touch()
    # The helper has separate deadlines for idleness, shutdown and replacement.
    # Observe every terminal outcome rather than masking a deferral as a timeout.
    status = backend.phase(*runtime.TERMINAL, timeout=idle_timeout + 2 * phase_timeout + 5)
    assert status["status"] == "verified", status
    assert status["mode"] == "standalone"
    assert status["new_pid"] != old["pid"]
    assert backend.http.get("/api/context", headers=backend.auth).status_code == 200
    assert backend.http.get("/api/version", headers=backend.auth).json()["restart_status"] is None
    task = backend.http.get(f"/api/subtasks/{task_id}", headers=backend.auth).json()
    assert (task["status"], task["attempt"]) == ("done", 1)
    execution = backend.http.get(f"/api/subtasks/{task_id}/execution", headers=backend.auth)
    assert execution.status_code == 200 and execution.json()["delivery_status"] == "done"
    assert execution.json()["blocker_kind"] == "none"
    messages = backend.http.get("/api/messages", headers=backend.auth).json()["messages"]
    message = next(turn for turn in messages if turn["id"] == task["message_id"])
    assert "Restart suggested by test subtask." in message["reply"]
    assert message["decision"] is None

    def continued():
        turns = backend.http.get("/api/messages", headers=backend.auth).json()["messages"]
        return [turn for turn in turns if (turn.get("continuation_meta") or {}).get("completed_at")]

    continuation, = until(continued)
    assert any(f"Continuation resumed in process {pid}." in continuation["reply"]
               for pid in (old["pid"], status["new_pid"]))
    record = runtime.read_json(backend.runtime / "server.json")
    assert record["cwd"] == str(backend.cwd)
    assert TOKEN not in json.dumps(record)
    for filename in ("server.json", "restart_status.json"):
        path = backend.runtime / filename
        if process_control.IS_WINDOWS:
            fs_security.verify_private_path(path)
        else:
            assert path.stat().st_mode & 0o777 == 0o600
    if sys.platform == "linux":
        proc = Path("/proc") / str(status["new_pid"])
        variables = dict(
            field.decode().split("=", 1)
            for field in (proc / "environ").read_bytes().split(b"\0") if field
        )
        assert variables["TEST_RESTART_ENV"] == backend.env["TEST_RESTART_ENV"]
        assert variables["PERSONAL_AGENT_HOME"] == str(backend.home)
        assert variables["PERSONAL_AGENT_TOKEN"] == TOKEN


@pytest.mark.slow
def test_hook_runs_detached_and_can_replace_server(backend):
    hook = backend.cwd / "hook with spaces.py"
    hook.write_text("""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from backend.core import file_lock, process_control

path = Path(os.environ["PERSONAL_AGENT_HOME"])
record = json.loads((path / "runtime/server.json").read_text())
if process_control.IS_WINDOWS:
    from backend.ops import server_ctl
    state = json.loads((path / "runtime/restart_status.json").read_text())
    helper = state["helper_pid"]
    assert process_control.is_same_or_descendant(os.getpid(), helper)
    server_ctl.request(record, {"action": "stop", "id": state["id"]})
else:
    helper = os.getsid(0)
    os.kill(record["pid"], signal.SIGTERM)
(path / "hook.json").write_text(json.dumps([helper, sys.argv[1], os.getcwd(), os.environ["TEST_RESTART_ENV"]]))
with (path / "runtime/server.lock").open("rb") as lock:
    file_lock.lock_fd(lock.fileno())
with (path / "server.log").open("ab") as log:
    subprocess.Popen(record["argv"], cwd=record["cwd"], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=log, **process_control.subprocess_isolation_kwargs(detached=True))
""")
    arg = "$HOME;literal"
    old = backend.start(NEKO_RESTART_CMD=shlex.join([sys.executable, str(hook), arg]))
    result = backend.ctl("restart", "--force")
    assert result.returncode == 0, result.stdout + result.stderr
    status = backend.status()
    assert status["status"] == "verified"
    assert status["mode"] == "external"
    assert status["new_pid"] != old["pid"]
    assert runtime.read_json(backend.home / "hook.json") == [
        status["helper_pid"], arg, str(backend.cwd), backend.env["TEST_RESTART_ENV"],
    ]


def test_hook_failure_records_exit_and_leaves_old_server(backend):
    old = backend.start(NEKO_RESTART_CMD=shlex.join([sys.executable, "-c", "raise SystemExit(7)"]))
    result = backend.ctl("restart", "--force")
    assert result.returncode == 1
    assert backend.status()["status"] == "failed"
    assert backend.status()["error"] == "configured command exited with status 7"
    assert backend.health()["pid"] == old["pid"]


@pytest.mark.slow
def test_failed_replacement_preserves_log_and_can_roll_back(backend):
    config = backend.home / "server.env"
    content = 'NEKO_TEST_CONFIG="test from server.env"\n'
    fs_security.atomic_write_text(config, content, private=True)
    old = backend.start(NEKO_ROLLBACK_CMD=shlex.join([
        sys.executable, "-c", "import sys; from pathlib import Path; from backend.core import fs_security; "
        "fs_security.protect_private_path(Path(sys.argv[1]))", str(config),
    ]))
    assert backend.ctl("restart", "--delay", "1", "--force", "--detach").returncode == 0
    if process_control.IS_WINDOWS:
        # The test data root is private, so explicitly add a non-owner reader.
        subprocess.run(["icacls.exe", str(config), "/grant", "*S-1-5-18:R"], check=True, capture_output=True)
    else:
        config.chmod(0o644)
    status = backend.phase("rolled_back", "failed")
    assert status["status"] == "rolled_back", status
    assert "replacement exited" in status["error"]
    assert backend.health()["pid"] != old["pid"]
    assert Path(status["log_file"]).is_file()


def test_idle_and_instance_checks(monkeypatch):
    record = {"pid": 9, "started_at": "original"}
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {
        **record, "active_chat": False, "active_subtasks": 1,
    })
    assert not server_ctl.wait_idle(None, record, 0)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {**record, "started_at": "replacement"})
    with pytest.raises(server_ctl.RestartError, match="identity"):
        server_ctl.wait_idle(None, record, 0)


def test_recognized_supervisor_requires_an_explicit_restart_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "example")
    monkeypatch.delenv("NEKO_RESTART_CMD", raising=False)
    monkeypatch.delenv("NEKO_ROLLBACK_CMD", raising=False)
    monkeypatch.delenv("NEKO_RESTART_MODE", raising=False)
    assert runtime.launch_policy(tmp_path) == ("requires_policy", [])
    monkeypatch.setenv("NEKO_RESTART_MODE", "supervised")
    assert runtime.launch_policy(tmp_path) == ("supervised", [])


@pytest.mark.parametrize("key", ["NEKO_RESTART_CMD", "NEKO_ROLLBACK_CMD"])
@pytest.mark.parametrize("raw", ["", " \t ", '""', "'unclosed"])
def test_invalid_environment_command_is_rejected(tmp_path, monkeypatch, key, raw):
    monkeypatch.delenv("NEKO_RESTART_CMD", raising=False)
    monkeypatch.delenv("NEKO_ROLLBACK_CMD", raising=False)
    monkeypatch.setenv(key, raw)
    with pytest.raises(ValueError, match=key):
        runtime.launch_policy(tmp_path)


@pytest.mark.parametrize(("content", "error"), [
    ('server = ["not a table"]', "server must be a table"),
    ('[server]\nrestart_cmd = ["not a string"]', r"server\.restart_cmd must be a command string"),
    ('[server]\nrestart_cmd = "   "', r"server\.restart_cmd requires a nonempty executable"),
])
def test_invalid_server_config_is_rejected(tmp_path, content, error):
    config = tmp_path / "config.toml"
    fs_security.atomic_write_text(config, content, private=True)
    with pytest.raises(ValueError, match=error):
        runtime.launch_policy(tmp_path)


@pytest.mark.parametrize(("old_pid", "new_pid"), [(1, 1), (42, 43)])
def test_replacement_waits_for_new_registration_and_matching_health(
    tmp_path, monkeypatch, old_pid, new_pid,
):
    old = {"pid": old_pid, "started_at": "old"}
    new = {"pid": new_pid, "started_at": "new"}
    records = [{"started_at": "new"}, old, {**old, "pid": new_pid}]
    if old_pid != 1:
        records.append({**new, "pid": old_pid})
    registrations = iter([*records, new, new])
    health = iter([old, new])
    monkeypatch.setattr(runtime, "read_json", lambda _: next(registrations))
    monkeypatch.setattr(server_ctl, "probe", lambda *_: next(health))
    monkeypatch.setattr(server_ctl, "POLL", 0)
    assert server_ctl.replacement(None, tmp_path, old, 1) == new_pid


def test_missing_replacement_pid_times_out_and_cleans_up_child_group(tmp_path, monkeypatch):
    log = tmp_path / "server.log"
    old = {
        "pid": 42, "started_at": "old", "argv": ["runner"],
        "cwd": str(tmp_path), "log_file": str(log),
    }
    runtime.write_json(tmp_path / "server.json", {"started_at": "new"})
    signals = []
    waits = []

    class Child:
        pid = 43

        def poll(self):
            return None

        def wait(self, timeout=None):
            waits.append(timeout)
            if timeout is not None:
                raise subprocess.TimeoutExpired(old["argv"], timeout)

    monkeypatch.setattr(server_ctl, "POLL", 0.001)
    monkeypatch.setattr(subprocess, "Popen", lambda *_, **__: Child())
    if process_control.IS_WINDOWS:
        monkeypatch.setattr(process_control, "terminate_process_tree", lambda pid, *, force: signals.append((pid, force)))
    else:
        monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    state = {}
    with pytest.raises(server_ctl.RestartError, match="replacement did not pass"):
        server_ctl.start_replacement(None, tmp_path, old, state, 0.03)
    assert signals == (
        [(43, False), (43, True)] if process_control.IS_WINDOWS else [(43, signal.SIGTERM), (43, signal.SIGKILL)]
    )
    assert waits == [0.03, None]
    assert state["log_tail"] == []


@pytest.mark.parametrize(("bound", "host"), [
    ("0.0.0.0", "0.0.0.0"),
    ("127.0.0.1", "localhost"),
])
def test_port_available_requires_listener_release(bound, host):
    # macOS permits SO_REUSEADDR listeners on wildcard and loopback addresses
    # at the same port. Exercise restart on the address actually in use.
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((bound, 0))
        listener.listen(1)
        server = {"host": host, "port": listener.getsockname()[1]}
        assert not server_ctl.port_available(server)
    assert server_ctl.port_available(server)


def test_external_restart_resumes_after_supervisor_stops_helper(tmp_path, monkeypatch):
    path = runtime.runtime_dir(tmp_path)
    state = {
        "mode": "external", "status": "stopping", "old_pid": 1, "old_started_at": "old",
        "verify_by": time.time() + 30,
    }
    server = {"pid": 1, "started_at": "new"}
    runtime.write_json(path / "restart_status.json", state)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: server)
    runtime.write_json(path / "server.json", {"started_at": "new"})
    server_ctl.reconcile_status(path)
    assert runtime.read_json(path / "restart_status.json") == state
    runtime.write_json(path / "server.json", server)
    server_ctl.reconcile_status(path)
    assert runtime.read_json(path / "restart_status.json")["status"] == "verified"

    state["verify_by"] = time.time() - 1
    runtime.write_json(path / "restart_status.json", state)
    server_ctl.reconcile_status(path)
    assert runtime.read_json(path / "restart_status.json")["status"] == "failed"


def test_failed_startup_diagnostics_limit_and_redact(tmp_path, monkeypatch):
    log = tmp_path / "server.log"
    monkeypatch.setenv("PERSONAL_AGENT_TOKEN", TOKEN)
    log.write_text("unrelated prior output\n" + "".join(f"line {i} {TOKEN}\n" for i in range(32)))
    tail = server_ctl.startup_diagnostics(log, len("unrelated prior output\n"))
    assert len(tail) == 30
    assert tail[0] == "line 2 [已脱敏]"
    assert tail[-1] == "line 31 [已脱敏]"


@pytest.mark.parametrize("force, launch_fails", [(False, False), (False, True), (True, False)])
def test_schedule_keeps_admission_open_and_releases_on_launch_failure(
    tmp_path, monkeypatch, force, launch_fails,
):
    server = {
        "pid": os.getpid(), "started_at": "original", "managed_by": "standalone",
        "python_executable": sys.executable, "cwd": str(tmp_path),
    }
    options = {"force": force, "delay": 3, "wait_idle": 10}
    monkeypatch.setattr(events, "monotonic", lambda: 100.0)

    def launch(*args, **kwargs):
        assert not events.is_draining()
        if launch_fails:
            raise OSError("fake spawn failure")
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(subprocess, "Popen", launch)
    try:
        if launch_fails:
            with pytest.raises(server_ctl.RestartError, match="could not launch restart helper"):
                asyncio.run(server_ctl.schedule(tmp_path, server, ("standalone", []), options))
            assert server_ctl.restart_status(tmp_path)["status"] == "failed"
            assert not events.is_draining()
            with events.activity("subtask_dispatch", start_work=True) as admitted:
                assert admitted
        else:
            reply = asyncio.run(server_ctl.schedule(tmp_path, server, ("standalone", []), options))
            assert reply["status"] == "scheduled"
            assert not events.is_draining()
    finally:
        if state := server_ctl.restart_status(tmp_path):
            events.set_draining(state["id"], False)


def test_restart_checkpoint_excludes_waiting_approval(monkeypatch):
    server = {"pid": 10, "started_at": "a", "active_chat": False, "active_subtasks": 0}
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {**server, "busy_reasons": ["waiting_approval"]})
    assert server_ctl.wait_idle(None, server, 0, restart=True)


def test_teardown_reaps_ignoring_group_even_if_helper_identity_is_unreadable(tmp_path, monkeypatch):
    service = Backend(tmp_path)
    service.runtime.mkdir()
    service.old = subprocess.Popen(
        [sys.executable, "-c", "import signal, time; from pathlib import Path; "
         "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path('ready').touch(); time.sleep(12)"],
        env=service.env, cwd=tmp_path, start_new_session=True,
    )
    try:
        until(lambda: (tmp_path / "ready").exists())
        runtime.write_json(service.runtime / "restart_status.json", {"helper_pid": service.old.pid})
        read_bytes = Path.read_bytes

        def disappearing(path):
            if path.name == "environ":
                raise PermissionError("test helper exiting")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", disappearing)
    finally:
        service.close()
    if process_control.IS_WINDOWS:
        assert not process_control.process_alive(service.old.pid)
    else:
        assert service.old.returncode == -signal.SIGKILL
        with pytest.raises(ProcessLookupError):
            os.killpg(service.old.pid, 0)


def test_schedule_detached_helper_survives_event_loop_shutdown_and_gc(tmp_path, monkeypatch):
    """Detached restart helper must survive parent asyncio loop teardown (Windows ProactorEventLoop)."""
    import gc

    server = {
        "pid": os.getpid(), "started_at": "original", "managed_by": "standalone",
        "python_executable": sys.executable, "cwd": str(tmp_path),
    }
    options = {"force": True, "delay": 0, "wait_idle": 0}
    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen] = []

    def launch_sleeper(argv, *args, **kwargs):
        assert argv[1:4] == ["-m", "backend.ops.server_ctl", "_helper"]
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(15)"], *args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", launch_sleeper)
    try:
        reply = asyncio.run(server_ctl.schedule(tmp_path, server, ("standalone", []), options))
        assert reply["status"] == "scheduled"
        assert len(spawned) == 1
        # Event loop from asyncio.run() is now closed; force GC to ensure no transport __del__ kills the helper.
        gc.collect()
        time.sleep(0.2)
        assert spawned[0].poll() is None
    finally:
        for proc in spawned:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        if state := server_ctl.restart_status(tmp_path):
            events.set_draining(state["id"], False)
