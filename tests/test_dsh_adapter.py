"""DSH contract tests use fake stdio; no CLI or provider account is needed."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from backend.agent import cli_chat, taint_policy
from backend.core import storage
from backend.core.web_search_config import WebSearchConfig
from backend.runtime import aux_llm, providers, runners
from backend.runtime.adapters import dsh, dsh_acp, dsh_config
from backend.runtime.adapters.base import (
    MidLoopSteerHook,
    PendingMessage,
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeTurn,
    SteerMessage,
    TurnControl,
)
from backend.runtime.adapters.process import JsonRpcError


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
    monkeypatch.setattr(dsh_config, "home_path", lambda: tmp_path)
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
    full = _turn(sandbox="danger-full-access", allow_native_tools=True)
    assert not dsh_config.readonly(full)
    assert dsh_config.env(full)["DSH_PERMISSION_MODE"] == full.sandbox
    policy = {row.get("id"): row for row in dsh_config.patch(full, "headless")}
    assert policy["sandbox-policy"]["config"]["mode"] == full.sandbox
    assert policy["permission"]["config"]["defaultPreset"] == full.sandbox
    assert dsh_config.readonly(_turn(sandbox="danger-full-access", allow_native_tools=False))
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
    assert runners.dsh_subtask_sandbox({"task_mode": " Research "}) == "read-only"
    assert runners.dsh_subtask_sandbox({"task_mode": " REVIEW "}) == "read-only"
    assert runners.dsh_subtask_sandbox({"task_mode": "execute", "main": True}) == "read-only"


def test_dsh_readonly_modes_skip_plugin_mcp(monkeypatch):
    async def run(task, *args, **kwargs):
        assert "_plugin_mcp" not in task
        return runners.RunnerResult(text="ok")

    monkeypatch.setattr(runners, "run_claude", run)
    monkeypatch.setattr(runners.plugins, "schemas", lambda: pytest.fail("read-only task queried plugin schemas"))

    async def progress(message):
        pass

    for mode in (" Research ", " REVIEW ", " Design "):
        result = asyncio.run(runners.run_subtask(
            {"target_provider": "dsh", "task_mode": mode}, [], progress, asyncio.Event(),
        ))
        assert result.text == "ok"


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
    assert events[3].meta["context_tokens"] == 3
    assert seen["args"][:3] == ["/tmp/dsh", "--profile", "headless"]
    assert seen["args"][-1] == "-"
    assert seen["args"][seen["args"].index("--permission-mode") + 1] == "read-only"
    assert seen["env"]["DSH_HOME"] == str(tmp_path)
    assert not await asyncio.to_thread(Path(seen["args"][seen["args"].index("--patch") + 1]).exists)


@pytest.mark.parametrize(("name", "source"), [
    ("mcp__neko_app__manage_behavior", None),
    ("mcp__external__manage_behavior", "native:mcp"),
])
def test_headless_tool_start_and_result_preserve_protocol_name(monkeypatch, tmp_path, name, source):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("test", "https://example.org", "openai-compat"))
    monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
    monkeypatch.setattr(dsh_config, "binary", lambda: "dsh-test")
    monkeypatch.setattr(dsh_config.dsh_catalog, "options", lambda: {"worker_profile": "headless"})
    adapter = dsh.DshAdapter()

    async def health():
        return RuntimeHealth(True, "ready")

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield _Process([
            {"type": "session", "sessionId": "sid"},
            {"type": "tool_call", "callId": "tool-1", "tool": name, "input": {"action": "list"}},
            {"type": "tool_result", "callId": "tool-1", "result": "ok", "status": "completed"},
            {"type": "final", "text": "done"},
        ])

    monkeypatch.setattr(adapter, "probe_health", health)
    monkeypatch.setattr(dsh, "managed_process", process)

    async def collect():
        return [event async for event in adapter.stream(_turn()) if event.kind == "step"]

    steps = asyncio.run(collect())
    assert [step.value["status"] for step in steps] == ["running", "done"]
    for step in steps:
        assert step.meta["tool_name"] == name
        assert taint_policy.native_step_source(step.value, step.meta, command_may_network=True) == source


@pytest.mark.parametrize(("name", "expected"), [
    ("mcp__neko_app__manage_behavior", ()),
    ("mcp__external__manage_behavior", ("native:mcp",)),
])
def test_acp_tool_result_keeps_registered_origin_in_main_chat(memory_trust_home, monkeypatch, name, expected):
    adapter = dsh.DshAdapter()

    async def health():
        return RuntimeHealth(True, "ready")

    class Connection:
        session = "sid"
        images = False

        async def select_session(self, sid, cancel):
            return self.session

        def idle_config(self, turn):
            pass

    @asynccontextmanager
    async def fake_connection(turn, cancel):
        yield Connection()

    async def prompt(*args):
        for update in [
            {"sessionUpdate": "tool_call", "toolCallId": "a", "kind": "other", "title": name,
             "status": "in_progress", "rawInput": {"action": "list"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "a", "status": "completed",
             "title": "mcp__neko_app__search_tools"},
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "核对完成。"}},
        ]:
            yield "frame", {"method": "session/update", "params": {"sessionId": "sid", "update": update}}
        yield "result", {"stopReason": "end_turn"}

    monkeypatch.setattr(adapter, "probe_health", health)
    monkeypatch.setattr(dsh_acp, "_connection", fake_connection)
    monkeypatch.setattr(dsh_acp, "_prompt", prompt)
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content, reply, created_at, archived) VALUES('list', '', CURRENT_TIMESTAMP, 0)").lastrowid
    events = list(cli_chat.stream(
        "dsh", "default", [{"role": "user", "content": "list"}], [],
        mcp_turn_ctx={"turn": {"id": mid, "_non_user_turn": False}},
        web_settings=WebSearchConfig.parse({"web_search_mode": "off"}),
    ))
    assert any(event.get("delta") == "核对完成。" for event in events)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == expected
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == bool(expected)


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


@pytest.mark.parametrize("frames", [
    [{"type": "error", "message": "Session NOT FOUND"}],
    [{"type": "final", "reason": {"kind": "ERROR", "message": "cwd does not match"}}],
])
def test_headless_resume_rejection_from_json(monkeypatch, tmp_path, frames):
    async def verify():
        monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
        monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
        monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
        monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")

        @asynccontextmanager
        async def fake_process(args, cwd, env, **kwargs):
            yield _Process(frames)

        monkeypatch.setattr(dsh, "managed_process", fake_process)
        with pytest.raises(dsh.ResumeRejected):
            [event async for event in dsh._stream_headless(_turn(session_id="old"), None)]

    asyncio.run(verify())


def test_adapter_fallbacks_for_acp_and_resume(monkeypatch):
    async def verify():
        adapter = dsh.DshAdapter()

        async def health():
            return RuntimeHealth(True, "ready")

        monkeypatch.setattr(adapter, "probe_health", health)
        monkeypatch.setattr(dsh_config.dsh_catalog, "options", lambda: {"worker_profile": "acp"})

        async def acp_unavailable(turn, cancel):
            yield RuntimeEvent("progress", "starting")
            raise dsh.AcpUnavailable("missing ACP")

        async def headless(turn, cancel):
            yield RuntimeEvent("done", turn.user_text)

        monkeypatch.setattr(dsh_acp, "stream_acp", acp_unavailable)
        monkeypatch.setattr(dsh, "_stream_headless", headless)
        events = [event async for event in adapter.stream(_turn(), None)]
        assert events[-1].value == "hello"

        async def acp_rejected(turn, cancel):
            if turn.session_id:
                raise dsh.ResumeRejected("gone")
            yield RuntimeEvent("done", turn.user_text)

        monkeypatch.setattr(dsh_acp, "stream_acp", acp_rejected)
        events = [event async for event in adapter.stream(_turn(session_id="old", fallback_prompt="complete prompt"), None)]
        assert events[-1].value == "complete prompt"

    asyncio.run(verify())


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


def test_acp_wake_without_pending_keeps_prompt_running():
    async def verify():
        class Channel:
            def __init__(self):
                self.started = asyncio.Event()
                self.finish = asyncio.Event()
                self.cancelled = False

            async def request(self, method, params, **kwargs):
                self.started.set()
                await self.finish.wait()
                return {"stopReason": "end_turn"}

        class Connection:
            channel = Channel()
            session = "sid"

            async def interrupt(self, task):
                self.channel.cancelled = True
                return await task

        wake = asyncio.Event()
        stream = dsh_acp._prompt(Connection(), [], None, wake, lambda: [])
        task = asyncio.create_task(anext(stream))
        await Connection.channel.started.wait()
        wake.set()
        await asyncio.sleep(0.02)
        assert not Connection.channel.cancelled
        assert not task.done()
        Connection.channel.finish.set()
        assert (await asyncio.wait_for(task, 1))[0] == "result"
        await stream.aclose()

    asyncio.run(verify())


@pytest.mark.parametrize("case,expected", [
    ("image", "当前 DSH ACP 模型未公布图片输入能力"),
    ("refusal", "DSH ACP 未能完成本轮回复"),
    ("session", "DSH ACP 没有返回会话 ID"),
    ("backlog", "DSH ACP 流事件积压"),
])
def test_acp_business_failure_is_preserved(monkeypatch, case, expected):
    async def verify():
        class Channel:
            async def request(self, method, params, on_notification=None, **kwargs):
                if case == "backlog":
                    for _ in range(2001):
                        on_notification({"method": "session/update", "params": {"sessionId": "sid"}})
                return {"stopReason": "refusal"}

        class Connection:
            channel = Channel()
            images = False
            broken = False
            session = "sid"

            async def select_session(self, sid, cancel):
                if case == "session":
                    raise RuntimeFailure(expected)
                return "sid"

            def idle_config(self, turn):
                pass

        @asynccontextmanager
        async def fake_connection(turn, cancel):
            yield Connection()

        monkeypatch.setattr(dsh_acp, "_connection", fake_connection)
        turn = _turn(images=[("image/png", b"png")]) if case == "image" else _turn()
        with pytest.raises(RuntimeFailure, match=expected):
            [event async for event in dsh_acp.stream_acp(turn, None)]

    asyncio.run(verify())


def test_is_configured_never_probes_or_writes(monkeypatch, tmp_path):
    from backend.core import config

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(dsh_config, "binary", lambda: "/usr/bin/dsh")
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "health", lambda **kwargs: pytest.fail("blocking probe"))
    assert dsh.DshAdapter().is_configured()
    assert not (tmp_path / "native").exists()
    assert dsh_config.home_path() == tmp_path / "native" / "dsh-local"
    assert not (tmp_path / "native").exists()


def test_full_health_probe_does_not_create_dsh_home(monkeypatch, tmp_path):
    from backend.core import config

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
    monkeypatch.setattr(dsh_config, "_check", lambda args: "v24.22.3" if args[0] == "node" else "1.0.0")
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: True)
    assert dsh_config.health(refresh=True).available
    assert not (tmp_path / "native").exists()


def test_key_unbind_retires_acp_connection(monkeypatch, tmp_path):
    from backend.core import config

    retired = []
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path / "checkout")
    monkeypatch.setattr(config, "read_secrets", lambda: {providers.KEY: "old-key"})
    monkeypatch.setattr(config, "activate_deepseek", lambda value: setattr(config, "DEEPSEEK_API_KEY", value))
    monkeypatch.setattr(providers.quotas, "invalidate", lambda: None)
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: retired.append(True))
    assert providers.persist("")["status"] == "unconfigured"
    assert retired == [True]


def test_aux_dsh_uses_isolated_workdir_and_replace_text(monkeypatch):
    class Adapter:
        supports_auxiliary_cli = True

        async def stream(self, turn, cancel):
            assert turn.workdir != "/"
            assert await asyncio.to_thread(Path(turn.workdir).is_dir)
            assert turn.sandbox == "read-only" and not turn.allow_native_tools and turn.isolated_auxiliary
            assert "user" in turn.user_text
            yield RuntimeEvent("delta", "draft")
            yield RuntimeEvent("replace_text", "final")

    monkeypatch.setattr(aux_llm.adapters, "get_adapter", lambda provider: Adapter())
    text, _, _ = asyncio.run(aux_llm._invoke("dsh", "model", [{"role": "user", "content": "user"}], False, deadline=1))
    assert text == "final"


def test_main_connection_reuse_rebuild_and_retirement(monkeypatch):
    async def verify():
        created = []
        opened = asyncio.Event()
        gate = asyncio.Event()

        class FakeConnection:
            def __init__(self, turn, env, rows):
                class Proc:
                    returncode = None

                    async def wait(self):
                        await asyncio.Event().wait()

                self.channel = type("Channel", (), {"proc": Proc()})()
                self.broken = False
                self.closed = False
                created.append(self)
                opened.set()

            def activate(self, turn):
                pass

            def deactivate(self):
                pass

            async def open(self, turn, cancel):
                pass

            async def close(self):
                self.closed = True

        env = {"key": "first"}
        rows = []
        monkeypatch.setattr(dsh_acp.dsh_config, "env", lambda turn: dict(env))
        monkeypatch.setattr(dsh_acp.dsh_config, "patch", lambda *args, **kwargs: list(rows))
        monkeypatch.setattr(dsh_acp.dsh_config, "binary", lambda: "dsh")
        monkeypatch.setattr(dsh_acp, "Connection", FakeConnection)
        pool = dsh_acp.MainConnection()

        async def first():
            async with pool.lease(_turn(main_session=True), None):
                await gate.wait()

        task = asyncio.create_task(first())
        await asyncio.wait_for(opened.wait(), 1)
        second = asyncio.create_task(pool.lease(_turn(main_session=True), None).__aenter__())
        await asyncio.sleep(0)
        assert len(created) == 1 and not second.done()
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        gate.set()
        await task
        async with pool.lease(_turn(main_session=True), None):
            assert len(created) == 1
        env["key"] = "second"
        async with pool.lease(_turn(main_session=True), None):
            assert len(created) == 2 and created[0].closed
        rows.append({"id": "schema-rev"})
        async with pool.lease(_turn(main_session=True), None):
            assert len(created) == 3 and created[1].closed
        await pool.close()
        assert created[2].closed

    asyncio.run(verify())


def test_main_connection_idle_expiry_and_shutdown(monkeypatch):
    async def verify():
        closed = asyncio.Event()

        class Proc:
            returncode = None

            async def wait(self):
                await asyncio.Event().wait()

        class FakeConnection:
            def __init__(self, turn, env, rows):
                self.channel = type("Channel", (), {"proc": Proc()})()
                self.broken = False

            def activate(self, turn):
                pass

            def deactivate(self):
                pass

            async def open(self, turn, cancel):
                pass

            async def close(self):
                closed.set()

        monkeypatch.setattr(dsh_acp.dsh_config, "env", lambda turn: {})
        monkeypatch.setattr(dsh_acp.dsh_config, "patch", lambda *args, **kwargs: [])
        monkeypatch.setattr(dsh_acp.dsh_config, "binary", lambda: "dsh")
        monkeypatch.setattr(dsh_acp, "Connection", FakeConnection)
        monkeypatch.setattr(dsh_acp, "IDLE_SECONDS", 0.01)
        pool = dsh_acp.bind_main_loop()
        async with pool.lease(_turn(main_session=True), None):
            pass
        await asyncio.wait_for(closed.wait(), 1)
        assert pool.current is None
        closed.clear()
        async with pool.lease(_turn(main_session=True), None):
            pass
        dsh_acp.retire_main_session()
        await asyncio.wait_for(closed.wait(), 1)
        assert pool.current is None
        await dsh_acp.shutdown()
        assert dsh_acp.main_loop() is None

    asyncio.run(verify())


def test_acp_connection_context_reload_and_cleanup(monkeypatch, tmp_path):
    context = tmp_path / "context.json"
    secret = tmp_path / "secret"
    context.write_text(json.dumps({"turn": {"id": 1, "content": "old"}}))
    secret.write_text("secret")
    monkeypatch.setattr(dsh_config, "patch", lambda *args, **kwargs: [])
    turn = _turn(main_session=True, app_mcp_context=str(context), safety_secret_file=str(secret))
    connection = dsh_acp.Connection(turn, {}, [])
    connection.activate(turn)
    assert connection.context.exists() and connection.secret.read_text() == "secret"
    connection.set_steered_context(2, "new")
    assert json.loads(connection.context.read_text())["turn"] == {"id": 2, "content": "new"}
    connection.deactivate()
    assert not connection.context.exists() and not connection.secret.exists()
    asyncio.run(connection.stack.aclose())


def test_acp_patch_enables_dynamic_app_context_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
    turn = _turn(main_session=True, app_mcp_context="/tmp/source-context")
    rows = dsh_config.patch(turn, "acp", app_context="/tmp/live-context", secret_file="/tmp/live-secret")
    mcp = next(item for row in rows for item in row.get("insert", []) if item["id"].startswith("neko-mcp-"))
    assert mcp["config"]["env"]["NEKO_APP_RELOAD_CONTEXT"] == "1"


def test_acp_session_switch_allows_unsupported_close():
    async def verify():
        class Channel:
            async def request(self, method, params, **kwargs):
                if method == "session/close":
                    raise JsonRpcError("unsupported", -32601, "method not found")
                return {"sessionId": "new"}

            def drain_notifications(self):
                pass

        connection = object.__new__(dsh_acp.Connection)
        connection.channel = Channel()
        connection.session = "old"
        connection.cwd = "/tmp"
        assert await connection.select_session("", None) == "new"

    asyncio.run(verify())


def test_headless_steer_resume_rejection_starts_fresh(monkeypatch, tmp_path):
    async def verify():
        monkeypatch.setattr(dsh_config, "home", lambda: tmp_path)
        monkeypatch.setattr(dsh_config, "credentials", lambda: ("key", "https://api.deepseek.com", "deepseek-official"))
        monkeypatch.setattr(dsh_config, "verify_profile", lambda profile: None)
        monkeypatch.setattr(dsh_config, "binary", lambda: "/tmp/dsh")
        calls = []

        @asynccontextmanager
        async def fake_process(args, cwd, env, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                proc = _Process([{"type": "session", "sessionId": "old"}])
                proc.stdout = asyncio.StreamReader()
                proc.stdout.feed_data(b'{"type":"session","sessionId":"old"}\n')
            elif len(calls) == 2:
                proc = _Process([{"type": "error", "message": "Session NOT FOUND"}])
            else:
                proc = _Process([{"type": "session", "sessionId": "new"}, {"type": "final", "text": "updated"}])
            yield proc

        monkeypatch.setattr(dsh, "managed_process", fake_process)
        wake = asyncio.Event()
        messages = [PendingMessage(7, "new request", "steer")]

        async def pop_next():
            wake.clear()
            return messages.pop(0) if messages else None

        async def complete(*args):
            pass

        control = TurnControl(wake, pop_next, complete)
        events = []
        async for event in dsh._stream_headless(_turn(control=control), None):
            events.append(event)
            if event.kind == "session" and event.value == "old":
                wake.set()
        assert events[-1].kind == "done"
        assert any(event.kind == "turn_boundary" for event in events)
        assert calls[1][calls[1].index("--session-id") + 1] == "old"
        assert "--session-id" not in calls[2]

    asyncio.run(verify())


def test_acp_activation_without_secret_clears_previous_grant(tmp_path):
    from backend.runtime.adapters.dsh_acp import Connection

    context, secret = tmp_path / "context.json", tmp_path / "old.secret"
    context.write_text('{}')
    secret.write_text('old-grant')
    conn = Connection(_turn(), {}, [])
    conn.context, conn.secret = tmp_path / "active.json", secret
    conn.activate(_turn(app_mcp_context=str(context)))
    assert conn.context.exists() and not secret.exists()
