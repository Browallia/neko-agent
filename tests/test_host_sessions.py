import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from test_lead_runtime import access_for

from backend.agent import cli_chat, runtime_chat
from backend.core import storage
from backend.plugins import manager
from backend.plugins.sdk import RuntimeExecutionPort
from backend.runtime import adapters, session_input
from backend.runtime.adapters import RuntimeEvent


async def run_session(home, provider, *, direct=True, cancel=None, on_step=None, on_delta=None, **options):
    access = access_for(manager.PluginManager(home))
    port = RuntimeExecutionPort(_owners=access)
    rid, text = str(uuid4()), "检查本机环境"
    if direct:
        with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["note"]):
            assert port.bind_session_input("note", rid, text)
    task = dict(owner_id="note", request_id=rid, input_text=text, prompt=text, target_provider=provider,
                target_model="example", workdir=str(home), **options)
    return await port.run_turn(task, [], None, cancel or asyncio.Event(), on_step=on_step, on_delta=on_delta)


@pytest.mark.parametrize("provider", ["codex", "claude", "dsh", "agy"])
@pytest.mark.parametrize("permission", ["standard", "full_access"])
def test_native_session(memory_trust_home, monkeypatch, provider, permission):
    from backend.api.settings import SettingsPatch, update_settings

    update_settings(SettingsPatch(execution_permission_mode=permission))
    turns = []

    class Adapter:
        supports_mcp = True

        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            turns.append(turn)
            yield RuntimeEvent("delta", "已检查")
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: Adapter())
    result = asyncio.run(run_session(memory_trust_home, provider))
    assert result.text == "已检查", result.error
    list(runtime_chat.stream_round(
        provider, "example", [{"role": "user", "content": "检查"}], [],
        mcp_turn_ctx={"turn": {"_non_user_turn": False}}, web_settings=storage.web_search_settings(),
    ))
    turn, personal = turns
    assert turn.sandbox == personal.sandbox
    assert turn.allow_native_tools == personal.allow_native_tools
    assert turn.shell_network_enabled == personal.shell_network_enabled
    assert Path(turn.workdir) == memory_trust_home.resolve()
    assert turn.main_session and turn.subtask_id is None
    assert turn.sandbox == ("danger-full-access" if storage.web_search_settings().full_access else "read-only")
    assert not turn.auxiliary


@pytest.mark.parametrize("direct", [True, False])
def test_api_scope(memory_trust_home, monkeypatch, direct):
    seen = []

    class Adapter:
        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            seen.append({s["function"]["name"] for s in turn.tools or []})
            yield RuntimeEvent("delta", "已检查")
            yield RuntimeEvent("done")

    monkeypatch.setattr(adapters, "get_adapter", lambda name: Adapter() if name == "ollama" else None)
    result = asyncio.run(run_session(memory_trust_home, "ollama", direct=direct))
    assert result.text == "已检查", result.error
    assert ({"dispatch_subtask", "read_file", "run_command"} <= seen[0]) if direct else not seen[0]


@pytest.mark.parametrize("case", ["connect", "partial", "quota", "persistent"])
def test_owner_request_recovery(memory_trust_home, monkeypatch, case):
    import httpx

    from backend.runtime.request_errors import runtime_request_failure

    calls = []

    class Adapter:
        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            calls.append(1)
            if case == "quota":
                raise runtime_request_failure("unexpected status 402: exceeded your monthly quota, url: private")
            if case == "partial":
                yield RuntimeEvent("step", {"kind": "file_edit", "title": "已写入"})
            if len(calls) == 1 or case == "persistent":
                raise httpx.ConnectError("private")
            yield RuntimeEvent("delta", "已检查")
            yield RuntimeEvent("done")

    monkeypatch.setattr(adapters, "get_adapter", lambda name: Adapter() if name == "ollama" else None)
    result = asyncio.run(run_session(memory_trust_home, "ollama"))
    assert len(calls) == (2 if case in ("connect", "persistent") else 1)
    if case == "connect":
        assert result.text == "已检查"
    else:
        assert "private" not in result.error
        assert result.meta["failure_kind"] == ("quota_exhausted" if case == "quota" else "temporary")


def test_api_resets_preview_before_replaying_clean_answer(memory_trust_home, monkeypatch):
    frames, steps = [], []
    prefix = "先核对项目的当前记录。" * 6

    class Adapter:
        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            yield RuntimeEvent("step", {"kind": "thinking", "title": "内部推理"})
            yield RuntimeEvent("step", {"kind": "file_read", "title": "查阅文档"})
            yield RuntimeEvent("delta", prefix)
            yield RuntimeEvent("delta", "<think>内部内容</think>完成")
            yield RuntimeEvent("done")

    async def delta(value):
        frames.append(value)

    async def step(value):
        steps.append(value)

    monkeypatch.setattr(adapters, "get_adapter", lambda name: Adapter() if name == "ollama" else None)
    result = asyncio.run(run_session(memory_trust_home, "ollama", on_delta=delta, on_step=step))
    assert frames == [prefix, "", prefix + "完成"]
    assert result.text == frames[-1]
    assert steps == [{"title": "查阅文档", "kind": "file_read"}]


def test_api_investigation_and_dispatch(memory_trust_home, monkeypatch):
    """Run both real tool handlers, including the host's principal and workdir checks."""
    from backend.safety.policy import get_policy_engine, get_safety_context

    (memory_trust_home / "marker.txt").write_text("local-marker-731")
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "example")
    observed = []
    engine = get_policy_engine()
    evaluate = engine.evaluate

    def checked(name, *args, **kwargs):
        ctx = get_safety_context()
        observed.append((name, ctx.scope_type, ctx.subtask_id))
        return evaluate(name, *args, **kwargs)

    monkeypatch.setattr(engine, "evaluate", checked)

    class Adapter:
        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            replies = [m["content"] for m in turn.messages if m["role"] == "tool"]
            if not replies:
                yield RuntimeEvent("tool_calls", [
                    {"id": "a", "function": {"name": "read_file", "arguments": {"path": "marker.txt"}}},
                    {"id": "b", "function": {"name": "dispatch_subtask", "arguments": {
                        "prompt": "核查仓库", "target_provider": "ollama", "task_mode": "review",
                    }}},
                ])
            else:
                assert "local-marker-731" in replies[0], replies[0]
                assert "subtask_id" in replies[1], replies[1]
                yield RuntimeEvent("delta", "核查已派发")
            yield RuntimeEvent("done")

    monkeypatch.setattr(adapters, "get_adapter", lambda name: Adapter() if name == "ollama" else None)
    result = asyncio.run(asyncio.wait_for(run_session(memory_trust_home, "ollama"), 5))
    assert result.text == "核查已派发", result.error
    assert ("read_file", "main_chat", None) in observed
    assert ("dispatch_subtask", "main_chat", None) in observed
    with storage.database() as db:
        assert db.execute("SELECT owner FROM subtasks").fetchone()[0].endswith("/note")


@pytest.mark.parametrize("provider", ["codex", "ollama"])
def test_cancel_stops_session_stream(memory_trust_home, monkeypatch, provider):
    import threading

    started, stopped = threading.Event(), threading.Event()

    class Adapter:
        supports_mcp = True

        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            started.set()
            try:
                await cancel.wait()
                yield RuntimeEvent("done")
            finally:
                stopped.set()

    async def check():
        cancel = asyncio.Event()
        work = asyncio.create_task(run_session(memory_trust_home, provider, cancel=cancel))
        assert await asyncio.to_thread(started.wait, 2)
        cancel.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(work, 3)
        assert stopped.is_set()

    monkeypatch.setattr(cli_chat if provider == "codex" else adapters, "get_adapter", lambda _: Adapter())
    asyncio.run(check())


def test_bound_session_reuses_only_previous_committed_route(memory_trust_home, monkeypatch):
    seen = []

    class Adapter:
        supports_mcp = True

        def native_web_capability(self, turn):
            return "no"

        async def stream(self, turn, cancel):
            seen.append(turn.session_id)
            yield RuntimeEvent("session", turn.session_id or str(uuid4()))
            yield RuntimeEvent("delta", "已核查")
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: Adapter())

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        port = RuntimeExecutionPort(_owners=access)
        session = port.live_session("p")
        issued = []
        for seq, model in enumerate(["first", "first", "next"], 1):
            rid, text = str(uuid4()), f"继续核查 {seq}"
            with session_input.incoming(access.generation.package, {"request_id": rid, "text": text},
                                        ["p"], source="user"):
                session.prepare(rid, text)
            session.confirm(rid, seq=seq, message_id=seq)
            ticket = session.start([{"request_id": rid, "text": text}])
            task = dict(owner_id="p", request_id=rid, execution_id=ticket["execution_id"], prompt=text,
                        target_model=model, target_provider="claude", workdir=str(memory_trust_home))
            result = await port.run_turn(task, [], None, asyncio.Event())
            with session.finish(ticket["execution_id"]):
                issued.append(result.meta["thread_id"])
        assert seen == ["", issued[0], ""]
        assert issued[0] == issued[1] != issued[2]

    asyncio.run(run())


def test_resident_tool_catalog_requires_matching_grant(tmp_path, monkeypatch):
    import json

    from backend.runtime import app_mcp

    path = tmp_path / "context.json"
    secret = tmp_path / "secret"
    monkeypatch.setenv("PA_SAFETY_SECRET_FILE", str(secret))
    ctx = dict(turn={}, active=True, turn_nonce="one", steer_seq=0, session_tools={})
    app_mcp.write_private_atomic(path, json.dumps(ctx).encode())
    app_mcp.write_private_atomic(secret, b"session:temporary")
    cache = app_mcp.ReloadingContext(path)
    assert cache.active()
    app_mcp.write_private_atomic(secret, b"personal")
    assert cache.active() is None
    assert app_mcp.ReloadingContext(path).active() is None
    ctx.pop("session_tools")
    app_mcp.write_private_atomic(path, json.dumps(ctx).encode())
    assert cache.active()
    app_mcp.write_private_atomic(secret, b"session:temporary")
    assert cache.active() is None
