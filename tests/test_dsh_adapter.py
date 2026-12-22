"""DSH contract tests use fake stdio; no CLI or provider account is needed."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from backend.runtime import runners
from backend.runtime.adapters import dsh, dsh_acp, dsh_config
from backend.runtime.adapters.base import MidLoopSteerHook, RuntimeTurn, SteerMessage


def _turn(**changes):
    return RuntimeTurn(
        messages=[{"role": "user", "content": "hello"}],
        workdir="/tmp",
        model="deepseek-chat",
        **changes,
    )


def test_health_stages_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: True)
    monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
    monkeypatch.setattr(dsh_config, "binary", lambda: "")
    assert dsh_config.health(refresh=True).status == "not_installed"

    monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
    monkeypatch.setattr(dsh_config, "_check", lambda args: "v22.23.1" if args[0] == "node" else "1.0.0")
    assert "Node.js" in dsh_config.health(refresh=True).detail

    monkeypatch.setattr(dsh_config, "_check", lambda args: "v24.22.3" if args[0] == "node" else "1.0.0")
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("", "https://api.deepseek.com", "deepseek-official"))
    assert dsh_config.health(refresh=True).status == "unconfigured"

    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: False)
    health = dsh_config.health(refresh=True)
    assert health.status == "unavailable" and "沙箱" in health.detail
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: True)
    assert dsh_config.health(refresh=True).available


def test_profile_and_endpoint_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
    monkeypatch.setattr(dsh_config, "_check", lambda args: "v24.22.3" if args[0] == "node" else "1.0.0")
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: True)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "http://remote.example", "openai-compat"))
    assert dsh_config.health(refresh=True).status == "unavailable"
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://remote.example", "openai-compat"))
    (tmp_path / "profiles" / "headless").mkdir(parents=True)
    (tmp_path / "profiles" / "headless" / "package.json").write_text('{"dsh":{"profile":{"bundles":["untrusted"]}}}')
    assert "Profile" in dsh_config.health(refresh=True).detail


def test_readonly_patch_blocks_native_writes_and_shell(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    turn = _turn(sandbox="read-only", allow_native_tools=True)
    rows = dsh_config.patch(turn, "headless")
    by_id = {row.get("id"): row for row in rows}
    assert by_id["sandbox-policy"]["config"]["mode"] == "read-only"
    assert by_id["permission"]["config"]["defaultPreset"] == "read-only"
    assert by_id["tool-fs"]["config"]["write"] is False
    assert by_id["tool-fs"]["config"]["edit"] is False
    assert by_id["tool-bash"]["disabled"] is True
    assert by_id["ptc-runtime"]["disabled"] is True
    assert by_id["tool-subagent"]["disabled"] is True
    assert by_id["session-persistence-jsonl"]["config"]["root"].startswith(str(tmp_path / "read-only"))
    assert "danger-full-access" not in json.dumps(rows)
    no_native = dsh_config.patch(_turn(sandbox="workspace-write", allow_native_tools=False, app_mcp_context="/tmp/context"), "headless")
    assert next(row for row in no_native if row.get("id") == "sandbox-policy")["config"]["mode"] == "read-only"
    assert not any(row.get("insert") for row in no_native)


def test_dsh_worker_sandbox_never_escalates_readonly(monkeypatch):
    monkeypatch.setattr(runners.config, "CODEX_SANDBOX", "read-only")
    assert runners.dsh_subtask_sandbox({"task_mode": "execute"}) == "read-only"
    monkeypatch.setattr(runners.config, "CODEX_SANDBOX", "danger-full-access")
    assert runners.dsh_subtask_sandbox({"task_mode": "execute"}) == "workspace-write"
    assert runners.dsh_subtask_sandbox({"task_mode": "design"}) == "read-only"
    assert runners.dsh_subtask_sandbox({"task_mode": "review"}) == "read-only"
    assert runners.dsh_subtask_sandbox({"task_mode": "research"}) == "read-only"
    assert runners.dsh_subtask_sandbox({"task_mode": "execute", "main": True}) == "read-only"


class _Stdin:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass


class _Process:
    def __init__(self, frames):
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        for frame in frames:
            self.stdout.feed_data(json.dumps(frame).encode() + b"\n")
        self.stdout.feed_eof()
        self.stderr_tail = b""

    async def wait(self):
        return 0


def test_headless_stream_session_unknown_event_usage_and_ephemeral_patch(monkeypatch, tmp_path):
    asyncio.run(_headless_stream(monkeypatch, tmp_path))


async def _headless_stream(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
    monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
    proc = _Process([
        {"type": "session", "sessionId": "sid"},
        {"type": "future_event", "value": 1},
        {"type": "text", "text": "hello"},
        {"type": "usage", "inputTokens": 3, "outputTokens": 1},
        {"type": "final", "text": "hello!"},
    ])
    seen = {}

    @asynccontextmanager
    async def fake_process(args, cwd, env, **kwargs):
        seen["args"] = args
        seen["patch"] = json.loads(await asyncio.to_thread(Path(args[args.index("--patch") + 1]).read_text))
        seen["env"] = env
        yield proc

    monkeypatch.setattr(dsh, "managed_process", fake_process)
    events = [event async for event in dsh._stream_headless(_turn(sandbox="read-only", allow_native_tools=True), None)]
    assert [event.kind for event in events] == ["session", "delta", "delta", "usage", "done"]
    assert events[0].value == "sid"
    assert events[3].meta["input_tokens"] == 3
    assert seen["args"][:3] == ["/tmp/dsh", "--profile", "headless"]
    assert seen["args"][-1] == "-"
    assert seen["args"][seen["args"].index("--permission-mode") + 1] == "read-only"
    assert seen["env"]["DSH_HOME"] == str(tmp_path)
    assert not await asyncio.to_thread(Path(seen["args"][seen["args"].index("--patch") + 1]).exists)


def test_headless_resume_and_cancel(monkeypatch, tmp_path):
    asyncio.run(_headless_resume_and_cancel(monkeypatch, tmp_path))


async def _headless_resume_and_cancel(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
    monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
    args_seen = []

    @asynccontextmanager
    async def fake_process(args, cwd, env, **kwargs):
        args_seen.append(args)
        yield _Process([{"type": "session", "sessionId": "sid"}, {"type": "final", "text": "ok"}])

    monkeypatch.setattr(dsh, "managed_process", fake_process)
    events = [event async for event in dsh._stream_headless(_turn(session_id="sid"), None)]
    assert [event.kind for event in events] == ["session", "delta", "done"]
    assert args_seen[0][args_seen[0].index("--session-id") + 1] == "sid"

    @asynccontextmanager
    async def blocking_process(args, cwd, env, **kwargs):
        proc = _Process([])
        proc.stdout = asyncio.StreamReader()
        yield proc

    monkeypatch.setattr(dsh, "managed_process", blocking_process)
    cancel = asyncio.Event()

    async def drain():
        return [event async for event in dsh._stream_headless(_turn(), cancel)]

    task = asyncio.create_task(drain())
    await asyncio.sleep(0.02)
    cancel.set()
    try:
        await asyncio.wait_for(task, 1)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("headless cancel must interrupt the read")


def test_acp_resume_stream_and_cancel(monkeypatch):
    asyncio.run(_acp_resume_stream(monkeypatch))


async def _acp_resume_stream(monkeypatch):
    class Channel:
        def __init__(self):
            self.calls = []

        async def request(self, method, params, on_notification=None, **kwargs):
            self.calls.append((method, params))
            if method == "session/prompt":
                on_notification({"method": "session/update", "params": {
                    "sessionId": "sid", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "answer"}},
                }})
                return {"stopReason": "end_turn"}
            return {}

    class Connection:
        def __init__(self):
            self.channel = Channel()
            self.session = ""
            self.images = False
            self.broken = False

        async def select_session(self, sid, cancel):
            self.session = sid or "sid"
            await self.channel.request("session/resume" if sid else "session/new", {"sessionId": sid})
            return self.session

        def idle_config(self, turn):
            pass

    connection = Connection()

    @asynccontextmanager
    async def fake_connection(turn, cancel):
        yield connection

    monkeypatch.setattr(dsh_acp, "_connection", fake_connection)
    events = [event async for event in dsh_acp.stream_acp(_turn(session_id="sid", main_session=True), None)]
    assert [event.kind for event in events] == ["session", "delta", "done"]
    assert connection.channel.calls[0][0] == "session/resume"
    assert connection.channel.calls[1][0] == "session/prompt"


def test_acp_prompt_steer_sends_session_cancel():
    asyncio.run(_acp_prompt_steer())


async def _acp_prompt_steer():
    class Channel:
        def __init__(self):
            self.cancelled = asyncio.Event()
            self.methods = []

        async def request(self, method, params, **kwargs):
            self.methods.append(method)
            await self.cancelled.wait()
            return {"stopReason": "cancelled"}

        async def notify(self, method, params):
            self.methods.append(method)
            self.cancelled.set()

    class Connection:
        channel = Channel()
        session = "sid"

        async def interrupt(self, task):
            await self.channel.notify("session/cancel", {"sessionId": self.session})
            return await task

    wake = asyncio.Event()
    stream = dsh_acp._prompt(Connection(), [{"type": "text", "text": "hello"}], None, wake)
    task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    wake.set()
    assert (await asyncio.wait_for(task, 1))[0] == "steer"
    assert Connection.channel.methods == ["session/prompt", "session/cancel"]
    await stream.aclose()


def test_acp_midloop_steer_continues_same_session(monkeypatch):
    asyncio.run(_acp_midloop_steer(monkeypatch))


async def _acp_midloop_steer(monkeypatch):
    pending = []
    started = asyncio.Event()

    class Channel:
        def __init__(self):
            self.prompts = []
            self.cancelled = asyncio.Event()

        async def request(self, method, params, on_notification=None, **kwargs):
            if method != "session/prompt":
                return {"sessionId": "sid"}
            self.prompts.append(params)
            if len(self.prompts) == 1:
                started.set()
                await self.cancelled.wait()
                return {"stopReason": "cancelled"}
            on_notification({"method": "session/update", "params": {
                "sessionId": "sid", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "updated"}},
            }})
            return {"stopReason": "end_turn"}

        async def notify(self, method, params):
            assert method == "session/cancel" and params == {"sessionId": "sid"}
            self.cancelled.set()

    class Connection:
        def __init__(self):
            self.channel = Channel()
            self.session = "sid"
            self.images = False
            self.broken = False
            self.steered = []

        async def select_session(self, sid, cancel):
            return self.session

        def idle_config(self, turn):
            pass

        async def interrupt(self, task):
            await self.channel.notify("session/cancel", {"sessionId": self.session})
            return await task

        def set_steered_context(self, turn_id, value):
            self.steered.append((turn_id, value))

    connection = Connection()

    @asynccontextmanager
    async def fake_connection(turn, cancel):
        yield connection

    monkeypatch.setattr(dsh_acp, "_connection", fake_connection)
    hook = MidLoopSteerHook(
        peek_pending=lambda: list(pending),
        commit_claimed=lambda ids: pending.clear(),
        reply_id=lambda: 12,
    )

    async def drive():
        return [event async for event in dsh_acp.stream_acp(_turn(midloop_steer=hook), None)]

    task = asyncio.create_task(drive())
    await asyncio.wait_for(started.wait(), 1)
    pending.append(SteerMessage(11, "new request"))
    hook.notify()
    events = await asyncio.wait_for(task, 1)
    assert [event.kind for event in events] == ["session", "steered", "delta", "done"]
    assert connection.steered == [(12, "new request")]
    assert connection.channel.prompts[0]["sessionId"] == connection.channel.prompts[1]["sessionId"] == "sid"
    assert connection.channel.prompts[1]["prompt"] == [{"type": "text", "text": "new request"}]
