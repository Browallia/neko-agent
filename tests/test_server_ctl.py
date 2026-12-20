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

import httpx
import pytest

from backend import app as web
from backend.core import events
from backend.ops import server_ctl
from backend.ops import server_runtime as runtime

REPO = Path(__file__).resolve().parents[1]
RUNNER = [sys.executable, "-m", "backend.ops.server_runner"]
CTL = [sys.executable, "-m", "backend.ops.server_ctl"]
TOKEN = "restart-test-token"
SUBTASK_RUNNER = """
import asyncio
import os
import sys
from pathlib import Path

from backend.ops.server_runner import main
from backend.runtime import runners
from backend.runtime.adapters.process import cli_env, managed_process, subtask_env

async def run(task, *args, **kwargs):
    # Simulate a native CLI shell in the real managed process group.
    env = cli_env({**subtask_env(task["id"]), "PYTHONPATH": os.environ["PYTHONPATH"]})
    async with managed_process(
        [sys.executable, "-m", "backend.ops.server_ctl", "restart", "--wait-idle", "8"],
        os.getcwd(), env,
    ) as process:
        assert (await process.stdout.readline()).startswith(b'{"status": "scheduled"')
        async with asyncio.timeout(6):
            while not Path("subtask-may-finish").exists():
                await asyncio.sleep(0.04)
    return runners.RunnerResult(text="Restart scheduled by test subtask.")

runners.run_subtask = run
main()
"""


def until(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.04)
    pytest.fail("condition did not become true before timeout")


def test_health_is_read_only_and_redacted(monkeypatch):
    monkeypatch.setattr(web, "TOKEN", TOKEN)
    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())

    async def check():
        for peer, host, headers, full in (
            ("127.0.0.1", "localhost", {}, True),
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
                    assert health.json().keys() == {
                        "status", "pid", "version", "started_at", "active_chat", "active_subtasks",
                    }
                    assert health.json()["pid"] == os.getpid()
                else:
                    assert health.json() == {"status": "ok"}
                if not full:
                    assert (await http.get("/api/context", headers=headers)).status_code == 401
        events.begin_shutdown()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://localhost",
        ) as http:
            health = await http.get("/api/health")
            assert health.status_code == 503
            assert health.json()["status"] == "draining"

    asyncio.run(check())


def test_shutdown_wakes_a_full_sse_queue_and_late_subscriber(monkeypatch):
    from backend.api.events import stream_events

    monkeypatch.setattr(events, "shutdown_event", type(events.shutdown_event)())

    async def check():
        stream = (await stream_events()).body_iterator
        assert '"sync"' in await anext(stream)
        for _ in range(64):
            events.publish("message")
        await asyncio.sleep(0)
        events.begin_shutdown()
        assert '"server_restarting"' in await asyncio.wait_for(anext(stream), 0.5)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        late = (await stream_events()).body_iterator
        assert '"server_restarting"' in await anext(late)
        with pytest.raises(StopAsyncIteration):
            await anext(late)

    asyncio.run(check())


class Backend:
    def __init__(self, tmp_path):
        self.cwd = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.runtime = self.home / "runtime"
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            self.port = port.getsockname()[1]
        self.env = {
            "HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": str(REPO),
            "PERSONAL_AGENT_HOME": str(self.home), "PERSONAL_AGENT_TOKEN": TOKEN,
            "NEKO_RESTART_MODE": "standalone", "PORT": str(self.port), "AGY_BIN": "",
            "CODEX_BIN": "", "CLAUDE_BIN": "", "OLLAMA_FAST_MODEL": "test-model",
            "TEST_RESTART_ENV": "spaces & quotes \" and $variables",
        }
        self.auth = {"Authorization": f"Bearer {TOKEN}"}
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}", timeout=2, trust_env=False,
        )
        self.old = None

    def start(self, command=RUNNER, **env):
        self.env.update(env)
        with (self.cwd / "initial.log").open("ab") as log:
            self.old = subprocess.Popen(
                command, env=self.env, cwd=self.cwd, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        try:
            health = until(self.health)
        except BaseException:
            print((self.cwd / "initial.log").read_text())
            raise
        assert health["pid"] == self.old.pid
        return health

    def health(self):
        with suppress(httpx.TransportError):
            result = self.http.get("/api/health")
            if result.status_code == 200:
                return result.json()
        return None

    def ctl(self, *args, **env):
        return subprocess.run(
            [*CTL, *args], env={**self.env, **env}, cwd=self.cwd,
            capture_output=True, text=True, timeout=15, check=False,
        )

    def status(self):
        with suppress(FileNotFoundError):
            return runtime.read_json(self.runtime / "restart_status.json")
        return {}

    def phase(self, *statuses):
        return until(lambda: self.status() if self.status().get("status") in statuses else None)

    def close(self):
        record = self.runtime / "server.json"
        if record.exists() and (health := self.health()):
            with suppress(ProcessLookupError):
                os.kill(health["pid"], signal.SIGTERM)
            deadline = time.monotonic() + 3
            while record.exists() and time.monotonic() < deadline:
                time.sleep(0.04)
            if record.exists() and self.health() is None:
                with suppress(ProcessLookupError):
                    os.kill(health["pid"], signal.SIGKILL)
        if self.old is not None:
            if self.old.poll() is None:
                self.old.terminate()
            try:
                self.old.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.old.kill()
                self.old.wait(timeout=3)
        self.http.close()


@pytest.fixture
def backend(tmp_path):
    service = Backend(tmp_path)
    try:
        yield service
    finally:
        service.close()


def test_sigterm_releases_real_sse_connection(backend):
    backend.start([*RUNNER, "--timeout-graceful-shutdown", "30"])
    with backend.http.stream("GET", "/api/events", headers=backend.auth) as stream:
        events = stream.iter_lines()
        assert next(events) == 'data: {"type":"sync"}'
        assert next(events) == ""
        start = time.monotonic()
        backend.old.terminate()
        assert list(events) == ['data: {"type":"server_restarting"}', ""]
        assert backend.old.wait(timeout=2) == 0
        assert time.monotonic() - start < 2
    assert not (backend.runtime / "server.json").exists()
    assert "timeout graceful shutdown exceeded" not in (backend.cwd / "initial.log").read_text()


def test_subtask_restart_waits_for_completion_and_retains_runtime(backend):
    old = backend.start([sys.executable, "-c", SUBTASK_RUNNER])
    response = backend.http.post(
        "/api/subtasks", headers=backend.auth,
        json={"prompt": "Schedule a test restart", "target_provider": "ollama"},
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    draining = backend.phase("draining")
    assert os.getsid(draining["helper_pid"]) == draining["helper_pid"]
    assert os.getpgid(draining["helper_pid"]) != os.getpgid(old["pid"])
    assert backend.health()["active_subtasks"] == 1
    duplicate = backend.ctl("restart", "--detach")
    assert duplicate.returncode == 1
    assert "another restart is in progress" in duplicate.stderr
    (backend.cwd / "subtask-may-finish").touch()
    status = backend.phase("verified", "failed")
    assert status["status"] == "verified", status
    assert status["mode"] == "standalone"
    assert status["new_pid"] != old["pid"]
    assert backend.http.get("/api/context", headers=backend.auth).status_code == 200
    task = backend.http.get(f"/api/subtasks/{task_id}", headers=backend.auth).json()
    assert (task["status"], task["attempt"]) == ("done", 1)
    messages = backend.http.get("/api/messages", headers=backend.auth).json()["messages"]
    message = next(turn for turn in messages if turn["id"] == task["message_id"])
    assert "Restart scheduled by test subtask." in message["reply"]
    record = runtime.read_json(backend.runtime / "server.json")
    assert record["cwd"] == str(backend.cwd)
    assert TOKEN not in json.dumps(record)
    assert (backend.runtime / "server.json").stat().st_mode & 0o777 == 0o600
    assert (backend.runtime / "restart_status.json").stat().st_mode & 0o777 == 0o600
    if sys.platform == "linux":
        proc = Path("/proc") / str(status["new_pid"])
        variables = dict(
            field.decode().split("=", 1)
            for field in (proc / "environ").read_bytes().split(b"\0") if field
        )
        assert variables["TEST_RESTART_ENV"] == backend.env["TEST_RESTART_ENV"]
        assert variables["PERSONAL_AGENT_HOME"] == str(backend.home)
        assert variables["PERSONAL_AGENT_TOKEN"] == TOKEN


def test_hook_runs_detached_and_can_replace_server(backend):
    hook = backend.cwd / "hook with spaces.py"
    hook.write_text("""
import fcntl
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

path = Path(os.environ["PERSONAL_AGENT_HOME"])
record = json.loads((path / "runtime/server.json").read_text())
(path / "hook.json").write_text(json.dumps([os.getsid(0), sys.argv[1], os.getcwd(),
                                           os.environ["TEST_RESTART_ENV"]]))
os.kill(record["pid"], signal.SIGTERM)
with (path / "runtime/server.lock").open("rb") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
with (path / "server.log").open("ab") as log:
    subprocess.Popen(record["argv"], cwd=record["cwd"], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=log, start_new_session=True)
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


def test_failed_replacement_preserves_log_and_can_roll_back(backend):
    config = backend.home / "server.env"
    config.write_text('NEKO_TEST_CONFIG="test from server.env"\n')
    config.chmod(0o600)
    old = backend.start(NEKO_ROLLBACK_CMD=shlex.join([
        sys.executable, "-c", "import os, sys; os.chmod(sys.argv[1], 0o600)", str(config),
    ]))
    assert backend.ctl("restart", "--delay", "1", "--force", "--detach").returncode == 0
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
    monkeypatch.delenv("NEKO_RESTART_MODE", raising=False)
    assert runtime.launch_policy(tmp_path) == ("requires_policy", [])
    monkeypatch.setenv("NEKO_RESTART_MODE", "supervised")
    assert runtime.launch_policy(tmp_path) == ("supervised", [])


def test_external_restart_resumes_after_supervisor_stops_helper(tmp_path, monkeypatch):
    path = runtime.runtime_dir(tmp_path)
    state = {
        "mode": "external", "status": "stopping", "old_pid": 1, "old_started_at": "old",
        "verify_by": time.time() + 30,
    }
    server = {"pid": 1, "started_at": "new"}
    runtime.write_json(path / "server.json", server)
    runtime.write_json(path / "restart_status.json", state)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: server)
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
