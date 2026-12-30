import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from backend.core import config
from backend.runtime import app_mcp, codex_catalog, codex_deepseek, quotas
from backend.runtime.adapters import RuntimeTurn, codex
from backend.runtime.adapters.process import JsonRpcError
from backend.runtime.provider_registry import registry


@pytest.mark.parametrize(("name", "label"), [
    ("codex-exampleAPI", "ExampleAPI"), ("custom-bridge", "custom-bridge"), ("codex-", "codex-"),
])
def test_provider_channel_label(name, label):
    channels = {}
    codex_catalog._parse({"models": [{"slug": "gpt-4.1", "visibility": "list"}]}, channels, name)
    assert channels["gpt-4.1"] == {"channel": label, "kind": "provider"}


def test_channel_order_and_overrides(tmp_path, monkeypatch):
    catalog = tmp_path / "models.json"
    entries = [
        {"slug": slug, "visibility": "list", "api_source": {"label": label, "model": " base "}}
        for slug, label in [
            ("remote-a", " A "), ("shared", " "), ("remote-b", "B"),
            ("remote-c", "A"), ("own", None), ("long", "x" * 50),
        ]
    ]
    entries.append({"slug": "hidden", "visibility": "hide"})
    catalog.write_text(json.dumps({"models": entries}))
    provider = {"name": "sample", "model_catalog_json": str(catalog)}
    monkeypatch.setattr(config, "codex_provider", lambda: provider)
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "default")
    monkeypatch.setattr(codex_catalog, "_native_visible", lambda: {"native": ("low",), "shared": ()})
    meta = codex_catalog.channel_meta()
    assert meta["shared"] == {"channel": "sample", "kind": "provider"}
    assert meta["native"]["kind"] == "native"
    assert meta["remote-a"] == {"channel": "A", "kind": "api", "base_model": "base"}
    assert len(meta["long"]["channel"]) == 40
    assert "hidden" not in meta
    assert all(meta[key]["kind"] == "deepseek" for key in codex_deepseek.MODELS)
    choices = codex_catalog.choices()
    assert choices["default"] == ("low",)
    assert list(choices) == [
        "default", "shared", "own", "native", *codex_deepseek.MODELS,
        "remote-a", "remote-c", "remote-b", "long",
    ]
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "remote-b")
    assert list(codex_catalog.choices())[:2] == ["remote-b", "default"]


def test_quota_snapshot_isolation(monkeypatch):
    monkeypatch.setattr(quotas, "_cache", {})
    monkeypatch.setattr(config, "codex_provider", lambda: {"base_url": "http://localhost:9000/"})
    monkeypatch.setattr(quotas, "fetch", lambda key: {"rings": [{"percent": 70}]})
    ring = {"label": "Credits", "percent": 0, "remaining_percent": 0.1, "reset": "2030-01-01"}
    url = "http://127.0.0.1:9000/sources"
    payload = {
        "schemaVersion": 1,
        "provider": {"title": "Bridge", "status": "ready", "rings": [ring, None]},
        "sources": [
            {"id": "a", "title": "Balance", "status": "ready", "manage_url": url,
             "rings": [{"label": "USD", "amount": "12.50"}]},
            {"id": "b", "title": "Other", "status": "error", "manage_url": "https://example.org"},
            None,
        ],
    }

    def get(endpoint, **kwargs):
        assert endpoint == "http://localhost:9000/quotas"
        assert kwargs == {"timeout": 8, "trust_env": False}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", endpoint))

    monkeypatch.setattr(httpx, "get", get)
    published = Event()
    monkeypatch.setattr(quotas.events, "publish", lambda kind: published.set())
    assert quotas.snapshots() == {}
    assert published.wait(2)
    cards = quotas.snapshots()
    assert cards["codex_provider"]["rings"] == [ring]
    assert cards["api_source:a"]["manage_url"] == url
    assert cards["api_source:a"]["rings"][0]["amount"] == "12.50"
    assert cards["api_source:b"]["badge_status"] == "error"
    assert "manage_url" not in cards["api_source:b"]
    assert not quotas.is_runner_quota_exhausted("codex")
    cards["codex"]["rings"][0]["percent"] = 0
    assert quotas.is_runner_quota_exhausted("codex")


def test_quota_refresh_is_single_flight_and_drops_invalidated_observations(monkeypatch):
    entered, release, published = Event(), Event(), Event()
    previous = {"codex": {"rings": [{"percent": 0}]}}
    monkeypatch.setattr(quotas, "_cache", {"data": previous})
    monkeypatch.setattr(quotas, "fetch", lambda key: {})
    probes = []

    def extras():
        probes.append(1)
        if len(probes) == 1:
            entered.set()
            assert release.wait(2)
            return {"old-account": {}}
        return {"new-account": {}}

    def notify(_):
        if "until" in quotas._cache:
            published.set()

    monkeypatch.setattr(quotas, "custom_codex_quotas", extras)
    monkeypatch.setattr(quotas.events, "publish", notify)
    try:
        assert quotas.is_runner_quota_exhausted("codex")
        assert entered.wait(2)
        assert quotas.snapshots() is previous
        quotas.invalidate()
        assert quotas.snapshots() == {}
    finally:
        release.set()
        assert published.wait(2)
    assert len(probes) == 2
    cards = quotas.snapshots()
    assert "new-account" in cards and "old-account" not in cards


def test_profile_dispatch_does_not_schedule_quota_probes(monkeypatch):
    monkeypatch.setattr(quotas, "snapshots", lambda: pytest.fail("unrelated CLI quota probe"))
    assert not quotas.is_runner_quota_exhausted("example-profile")


def test_interrupted_quota_refresh_releases_single_flight(monkeypatch):
    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(quotas, "_cache", {})
    monkeypatch.setattr(quotas, "_refreshing", True)
    monkeypatch.setattr(quotas, "fetch", interrupt)
    monkeypatch.setattr(quotas, "custom_codex_quotas", lambda: {})
    with pytest.raises(KeyboardInterrupt):
        quotas._refresh(quotas._generation)
    assert not quotas._refreshing
    assert quotas._cache == {}


def test_running_quota_probe_does_not_block_process_exit():
    subprocess.run([sys.executable, "-c", """
from threading import Event
from backend.runtime import quotas

entered, release = Event(), Event()

def blocked_probe():
    entered.set()
    release.wait()
    return {}

quotas.fetch = lambda key: {}
quotas.custom_codex_quotas = blocked_probe
quotas.snapshots()
assert entered.wait(5)
"""], check=True, timeout=10)


@pytest.mark.parametrize("url", [
    "http://localhost:0/path", "http://localhost:65536/path", "http://localhost/path",
    "http://localhost:80@example.org/path", "http://127.0.0.1.example.org:80/path",
    "https://localhost:8080/path", "javascript:alert(1)",
])
def test_reject_unsafe_links(url):
    assert "manage_url" not in quotas._extra_card({"title": "test", "manage_url": url})


def test_missing_or_legacy_bridge(monkeypatch):
    monkeypatch.setattr(config, "codex_provider", lambda: None)
    assert quotas.custom_codex_quotas() == {}
    monkeypatch.setattr(config, "codex_provider", lambda: {"base_url": "http://localhost:9000"})
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(404))
    assert quotas.custom_codex_quotas() == {}


_THREAD = "e212012d-c0be-475c-993c-527a847f5e09"
_TOOL_CALL = {"id": "call", "method": "item/tool/call", "params": {
    "threadId": _THREAD, "turnId": "t1", "namespace": "neko_app", "tool": "list_subtasks",
    "arguments": {"limit": 1},
}}


@pytest.mark.parametrize("mode", ["fresh", "resume", "old_cli", "disabled", "blocked"])
def test_c1_registration_and_dispatch(mode, memory_trust_home, monkeypatch, tmp_path):
    seen = []
    responses = []
    issues = [
        {**_TOOL_CALL, "id": "wrong_turn", "params": {**_TOOL_CALL["params"], "turnId": "old"}},
        {**_TOOL_CALL, "id": "write", "params": {**_TOOL_CALL["params"], "tool": "manage_behavior"}},
        _TOOL_CALL,
        {"method": "item/agentMessage/delta", "params": {"itemId": "m1", "delta": "完成", "phase": "final_answer"}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ]
    events_file = tmp_path / "events.jsonl"
    ctx = {"events_file": str(events_file)}
    if mode == "blocked":
        ctx["blocked_tools"] = ["list_subtasks"]
    forwarded = mode in ("fresh", "resume")
    monkeypatch.setattr(config, "CODEX_BIN", "codex-fake")
    monkeypatch.setenv("NEKO_CODEX_LIST_SUBTASKS_C1", "0" if mode == "disabled" else "1")

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield object()

    class Rpc:
        async def request(self, method, params, *, cancel_event):
            assert cancel_event is cancel
            seen.append((method, dict(params)))
            if method in ("thread/start", "thread/resume"):
                if mode == "old_cli" and "dynamicTools" in params:
                    raise JsonRpcError("unsupported dynamicTools", -32602, None)
                return {"thread": {"id": _THREAD}}
            if method == "turn/start":
                return {"turn": {"id": "t1"}}
            assert method == "mcpServer/tool/call"
            assert params == {"threadId": _THREAD, "server": "neko_app", "tool": "list_subtasks",
                              "arguments": {"limit": 1}}
            result = await asyncio.to_thread(app_mcp.execute_mcp_call, params["tool"], params["arguments"], ctx)
            return {"structuredContent": result, "content": [{"type": "text", "text": json.dumps(result)}]}

        async def next_notification(self, cancel_event):
            return issues.pop(0)

        async def reject(self, packet):
            responses.append((packet["id"], None))

        async def respond(self, packet, result):
            responses.append((packet["id"], result))

    async def initialize(*args):
        assert args[-1] is (mode not in ("disabled", "blocked"))
        return Rpc(), args[-1]

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    monkeypatch.setattr(adapter, "_initialize", initialize)
    monkeypatch.setattr(adapter, "_env", dict)
    monkeypatch.setattr(codex, "managed_process", process)

    async def run():
        nonlocal cancel
        cancel = asyncio.Event()
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "看最近的任务"}],
            app_mcp_context=str(tmp_path / "ctx.json"),
            app_mcp_list_subtasks=app_mcp.advertises_list_subtasks(ctx),
            session_id=_THREAD if mode == "resume" else "",
        )
        return [event async for event in adapter.stream(turn, cancel)]

    cancel = None
    asyncio.run(run())
    assert responses[:2] == [("wrong_turn", None), ("write", None)]
    assert (responses[2][1] or {}).get("success", False) is forwarded
    assert events_file.exists() is forwarded
    if forwarded:
        audit = json.loads(events_file.read_text())
        assert audit["name"] == "list_subtasks" and audit["ok"]
    start = [params for method, params in seen if method in ("thread/start", "thread/resume")]
    if mode in ("fresh", "old_cli"):
        namespace, = start[0]["dynamicTools"]
        tool, = namespace["tools"]
        assert tool["name"] == "list_subtasks" and tool["deferLoading"] is False
        assert tool["inputSchema"] == next(
            tool.inputSchema for tool in app_mcp.list_mcp_tools({}) if tool.name == "list_subtasks"
        )
    if mode != "fresh":
        assert "dynamicTools" not in start[-1]
    assert sum(method == "turn/start" for method, _ in seen) == 1


def test_c1_cancels_without_forwarding():
    async def run():
        cancel = asyncio.Event()
        cancel.set()
        with pytest.raises(asyncio.CancelledError):
            await codex._forward_list_subtasks(None, _TOOL_CALL, _THREAD, "t1", cancel)

    asyncio.run(run())


_TURN_END = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
_MCP_RESULT = {"structuredContent": {"ok": True}, "content": [{"type": "text", "text": "任务列表"}]}


@pytest.fixture
def codex_wire(monkeypatch, tmp_path):
    """Fake only the app-server transport; use real JSON-RPC reads and dispatch."""
    from backend.runtime.adapters import process

    runtime = codex.CodexAppServerAdapter()
    monkeypatch.setattr(config, "CODEX_BIN", "codex-fake")
    monkeypatch.setenv("NEKO_CODEX_LIST_SUBTASKS_C1", "1")
    monkeypatch.setattr(runtime, "is_configured", lambda: True)
    monkeypatch.setattr(runtime, "_env", dict)
    packets = []

    def setup(handle):
        @asynccontextmanager
        async def managed(*args, **kwargs):
            yield SimpleNamespace(stdout=asyncio.StreamReader(), returncode=None)

        async def send(proc, packet):
            packets.append(json.loads(json.dumps(packet)))

            def feed(*frames):
                for frame in frames:
                    proc.stdout.feed_data(json.dumps(frame).encode() + b"\n")

            def reply(result):
                feed({"id": packet["id"], "result": result})

            if not handle(packet, feed, reply):
                match packet.get("method"):
                    case "initialize":
                        reply({})
                    case "initialized":
                        pass
                    case "thread/start":
                        reply({"thread": {"id": _THREAD}})
                    case "turn/start":
                        reply({"turn": {"id": "t1"}})
                    case "mcpServer/tool/call":
                        reply(_MCP_RESULT)
                    case _:
                        pytest.fail(f"unexpected packet: {packet}")

        monkeypatch.setattr(codex, "managed_process", managed)
        monkeypatch.setattr(process, "send_jsonl", send)
        return runtime, packets

    async def run(runtime, **kwargs):
        turn = RuntimeTurn(
            messages=[], timeout=5, app_mcp_context=str(tmp_path / "ctx.json"),
            app_mcp_list_subtasks=True, **kwargs,
        )
        return [event async for event in runtime.stream(turn)]

    return setup, run


@pytest.mark.parametrize("main,steps,expected", [(True, 5, 0), (True, 6, 1), (False, 7, 0)])
def test_main_tool_budget_steers_once_without_claiming_user_input(codex_wire, main, steps, expected):
    setup, run = codex_wire

    def handle(packet, feed, reply):
        if packet.get("method") == "turn/start":
            reply({"turn": {"id": "t1"}})
            for tool, arguments in (("present_options", {}), ("invoke_app_tool", {"name": "present_options"})):
                feed({"method": "item/completed", "params": {"item": {
                    "type": "mcpToolCall", "id": tool, "server": codex.APP_MCP_NAME,
                    "tool": tool, "arguments": arguments,
                }}})
            for index in range(steps):
                for method, kind in [("item/completed", "reasoning"), ("item/started", "commandExecution"),
                                     ("item/completed", "commandExecution")]:
                    feed({"method": method, "params": {"item": {"type": kind, "id": f"{kind}{index}"}}})
            if not expected:
                feed(_TURN_END)
        elif packet.get("method") == "turn/steer":
            assert packet["params"]["expectedTurnId"] == "t1"
            guidance = packet["params"]["input"][0]["text"]
            assert "6 tool steps" in guidance and "dispatch_subtask" in guidance
            assert "still use present_options" in guidance
            reply({"turnId": "t1"})
            # Later tools must not trigger another nudge.
            feed({"method": "item/completed", "params": {"item": {"type": "fileRead", "id": "last"}}}, _TURN_END)
        else:
            return False
        return True

    runtime, packets = setup(handle)
    events = asyncio.run(run(runtime, main_session=main, allow_native_tools=True))
    assert sum(p.get("method") == "turn/steer" for p in packets) == expected
    assert not any(e.kind == "steered" for e in events)
    assert [e.value["item_id"] for e in events if e.meta.get("decision_card_tool")] == [
        "present_options", "invoke_app_tool",
    ]
    assert events[-1].kind == "done"


@pytest.mark.parametrize("timing", ["parallel", "steer", "timeout_then_parallel"])
def test_c1_dispatches_server_calls_received_while_waiting(codex_wire, monkeypatch, timing):
    setup, run = codex_wire
    forwarded = []
    second_id = None
    late_reply = None

    def handle(packet, feed, reply):
        nonlocal second_id, late_reply
        method = packet.get("method")
        if method == "turn/start":
            reply({"turn": {"id": "t1"}})
            if timing != "steer":
                feed(_TOOL_CALL)
        elif method == "turn/steer":
            assert packet["params"]["expectedTurnId"] == "t1"
            feed(_TOOL_CALL)
            reply({"turnId": "t1"})
        elif method == "mcpServer/tool/call":
            forwarded.append(packet["params"]["arguments"])
            if timing != "steer" and len(forwarded) == 1:
                # Server and client IDs have independent scopes on the same wire.
                second_id = packet["id"]
                feed({**_TOOL_CALL, "id": second_id,
                      "params": {**_TOOL_CALL["params"], "arguments": {"limit": 2}}})
                if timing == "timeout_then_parallel":
                    late_reply = reply
                    return True
            reply(_MCP_RESULT)
            if late_reply is not None:
                late_reply(_MCP_RESULT)
        elif method is None:
            if timing == "steer" or packet["id"] == second_id:
                feed(_TURN_END)
        else:
            return False
        return True

    runtime, packets = setup(handle)
    if timing == "timeout_then_parallel":
        monkeypatch.setattr(codex, "_LIST_SUBTASKS_TIMEOUT", 0.1)

    async def scenario():
        wake = asyncio.Event()
        pending = [SimpleNamespace(id=8, text="补充", images=[])]
        wake.set()

        def commit(ids):
            assert ids == [8]
            pending.clear()

        steer = SimpleNamespace(wake_event=lambda: wake, peek_pending=lambda: pending, commit_claimed=commit)
        return await run(runtime, midloop_steer=steer if timing == "steer" else None)

    events = asyncio.run(scenario())
    assert events[-1].kind == "done"
    assert any(evt.kind == "steered" for evt in events) is (timing == "steer")
    assert forwarded == ([{"limit": 1}] if timing == "steer" else [{"limit": 1}, {"limit": 2}])
    responses = [packet for packet in packets if "method" not in packet]
    assert [packet["id"] for packet in responses] == (["call"] if timing == "steer" else ["call", second_id])
    for index, packet in enumerate(responses):
        assert "error" not in packet
        assert packet["result"]["success"] is (index > 0 or timing != "timeout_then_parallel")
    if timing == "timeout_then_parallel":
        assert "regular MCP list_subtasks" in responses[0]["result"]["contentItems"][0]["text"]


@pytest.mark.parametrize("code", [-32600, -32601, -32602])
def test_c1_initialize_downgrade_disables_registration_and_dispatch(codex_wire, code):
    setup, run = codex_wire

    def handle(packet, feed, reply):
        if packet.get("method") == "initialize" and "capabilities" in packet["params"]:
            feed({"id": packet["id"], "error": {"code": code, "message": "unsupported"}})
        elif packet.get("method") == "turn/start":
            reply({"turn": {"id": "t1"}})
            feed(_TOOL_CALL, _TURN_END)
        elif "method" not in packet:
            assert packet["id"] == "call" and packet["error"]["code"] == -32601
        else:
            return False
        return True

    runtime, packets = setup(handle)
    asyncio.run(run(runtime))
    init = [p["params"] for p in packets if p.get("method") == "initialize"]
    assert len(init) == 2
    assert init[0]["capabilities"] == {"experimentalApi": True}
    assert init[1] == {"clientInfo": init[0]["clientInfo"]}
    start, = [p["params"] for p in packets if p.get("method") == "thread/start"]
    assert "dynamicTools" not in start
    assert not any(p.get("method") == "mcpServer/tool/call" for p in packets)
    assert sum(p.get("id") == "call" for p in packets) == 1


@pytest.mark.parametrize("outcome", [
    JsonRpcError("unsupported", -32601, None),
    {**_MCP_RESULT, "isError": True},
    {**_MCP_RESULT, "structuredContent": {"ok": False}},
])
def test_c1_forwarding_failures_return_fallback_hint(outcome):
    async def request(*args, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def respond(packet, result):
        assert packet == _TOOL_CALL
        assert result == {
            "success": False,
            "contentItems": [{"type": "inputText", "text": "Fast path unavailable; use the regular MCP list_subtasks."}],
        }

    async def scenario():
        rpc = SimpleNamespace(request=request, respond=respond)
        assert await codex._forward_list_subtasks(rpc, _TOOL_CALL, _THREAD, "t1", None)

    asyncio.run(scenario())


@pytest.mark.parametrize("item_type", ["dynamicToolCall", "dynamic_tool_call"])
def test_c1_dynamic_step_drives_main_chat_boundary_and_audit(
    codex_wire, memory_trust_home, monkeypatch, item_type,
):
    from backend.agent import cli_chat
    from backend.core import storage
    from backend.core.web_search_config import WebSearchConfig

    setup, _ = codex_wire
    item = {"id": "tool-1", "type": item_type, "namespace": "neko_app", "tool": "list_subtasks"}
    ctx = {}
    steps = []
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES ('查任务','',CURRENT_TIMESTAMP,0)").lastrowid

    def handle(packet, feed, reply):
        if packet.get("method") == "turn/start":
            reply({"turn": {"id": "t1"}})
            feed(
                {"method": "item/agentMessage/delta", "params": {"itemId": "draft", "delta": "执行前草稿"}},
                {"method": "item/started", "params": {"item": item}},
                _TOOL_CALL,
            )
        elif packet.get("method") == "mcpServer/tool/call":
            result = app_mcp.execute_mcp_call("list_subtasks", {"limit": 1}, ctx)
            assert result["ok"]
            reply({"structuredContent": result, "content": [{"type": "text", "text": json.dumps(result)}]})
        elif packet.get("id") == "call":
            assert packet["result"]["success"]
            feed({"method": "item/completed", "params": {"item": {**item, "arguments": {"limit": 1}}}}, _TURN_END)
        else:
            return False
        return True

    runtime, _ = setup(handle)
    original = runtime.stream

    async def capture(turn, cancel):
        ctx.update(json.loads(await asyncio.to_thread(Path(turn.app_mcp_context).read_text)))
        async for evt in original(turn, cancel):
            if evt.kind == "step":
                steps.append(evt)
            yield evt

    monkeypatch.setattr(runtime, "stream", capture)
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: runtime)
    out = list(cli_chat.stream(
        "codex", "default", [{"role": "user", "content": "查任务"}], [],
        mcp_turn_ctx={"turn": {"id": mid}}, web_settings=WebSearchConfig(mode="off"),
    ))
    assert [(evt.value["kind"], evt.value["status"], evt.meta["mcp_server"]) for evt in steps] == [
        ("mcp", "running", "neko_app"), ("mcp", "done", "neko_app"),
    ]
    assert all("neko_app.list_subtasks" in evt.value["title"] for evt in steps)
    progress = [i for i, row in enumerate(out) if "neko_app.list_subtasks" in row.get("status", "")]
    audit, = [i for i, row in enumerate(out) if row.get("mcp_tool_event", {}).get("name") == "list_subtasks"]
    assert len(progress) == 2 and progress[0] < audit < progress[1]
    assert out[-1]["round_end"]["content"] == ""  # Pre-tool draft must not become the final reply.
    with storage.database() as db:
        assert not storage.turn_taint_sources(db, mid)


def test_distinct_provider_selection(tmp_path, monkeypatch):
    from backend.runtime.adapters.codex import CodexAppServerAdapter

    catalog = tmp_path / "models.json"
    catalog.write_text(json.dumps({"models": [
        {"slug": "shared", "context_window": 983040, "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}], "input_modalities": ["text"]},
        {"slug": "extra", "visibility": "list"},
        {"slug": "hidden", "visibility": "hide"},
    ]}))
    provider = dict(name="codex-example", base_url="http://127.0.0.1:9999",
                    model_catalog_json=str(catalog), separate_models=True)
    monkeypatch.setattr(config, "read_toml_config", lambda: {"runtimes": {"codex": {"provider": provider}}})
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(codex_catalog, "_native_visible", lambda: {"shared": ("low",)})
    key = "provider/codex-example/shared"
    assert codex_catalog.channel_meta()[key] == dict(channel="Example", kind="provider", base_model="shared")
    assert codex_catalog.channel_meta()["shared"]["kind"] == "native"
    assert codex_catalog.choices()[key] == ("high",)
    assert codex_catalog.choices()["shared"] == ("low",)
    assert codex_catalog.context_window(key) == 983040
    assert codex_catalog.context_window("provider/missing/shared") is None
    assert codex_catalog.provider_for("shared") is None
    assert codex_catalog.upstream_model(key, codex_catalog.provider_for(key)) == "shared"
    assert set(codex_catalog.provider_models(provider)) == {"shared", "extra"}
    assert "provider/codex-example/hidden" not in codex_catalog.visible()
    adapter = CodexAppServerAdapter()
    assert 'model_provider="codex-example"' in adapter._command(model=key)
    assert 'model_provider="codex-example"' not in adapter._command(model="shared")
    assert registry.supports_vision("codex", key) is False
    assert registry.supports_vision("codex", "shared") is True
    with pytest.raises(ValueError):
        codex_catalog.upstream_model(key, None)


def test_builtin_vision_uses_catalog_precedence_and_invalidates_cache(monkeypatch):
    home = config.resolve_codex_home()
    home.mkdir()
    monkeypatch.setattr(config, "codex_provider", lambda: None)
    cache = home / "models_cache.json"
    cache.write_text('{"models":[{"slug":"sample","input_modalities":["text","image"]}]}')
    conf = home / "config.toml"
    conf.write_text('model = "sample"\n')
    assert registry.supports_vision("codex", "default") is True

    override = home / "override.json"
    override.write_text('{"models":[{"slug":"sample","input_modalities":["text"]}]}')
    conf.write_text(f'model = "sample"\nmodel_catalog_json = {json.dumps(str(override))}\n')
    assert registry.supports_vision("codex", "default") is False
    assert codex_catalog.supports_vision(home, {"model_catalog_json": str(override)}, "unknown") is None

    replacement = home / "replacement.json"
    replacement.write_text('{"models":[{"slug":"sample","input_modalities":["image"]}]}')
    replacement.replace(override)
    assert registry.supports_vision("codex", "sample") is True
    # Keep the in-place rewrite detectable by size even when mtime/ctime do not advance.
    override.write_text('{"models":[{"slug":"sample","input_modalities":["text","audio"]}]}')
    assert registry.supports_vision("codex", "sample") is False
    override.write_text('{"models":[{"slug":"sample","input_modalities":[null]}]}')
    assert registry.supports_vision("codex", "sample") is True

    assert registry.supports_vision("codex", "deepseek-chat") is False
    assert all(registry.supports_vision(pid) for pid in ("agy", "claude", "dsh", "ollama"))
    assert not any(registry.supports_vision(pid) for pid in ("deepseek", "local", "unknown"))


def test_shared_catalog_is_used_without_per_turn_mutation(tmp_path, monkeypatch):

    from backend.runtime.adapters.codex import CodexAppServerAdapter

    source = tmp_path / "shared.json"
    entry = dict(slug="sample", visibility="list", supports_search_tool=True, context_window=123456)
    source.write_text(json.dumps({"models": [entry]}))
    original = source.read_bytes()
    provider = dict(name="fixture", base_url="http://127.0.0.1:9999",
                    model_catalog_json=str(source), separate_models=True)
    monkeypatch.setattr(config, "read_toml_config", lambda: {"runtimes": {"codex": {"provider": provider}}})
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    adapter = CodexAppServerAdapter()
    model = "provider/fixture/sample"
    normal = adapter._command(model=model)
    assert f'model_catalog_json="{source}"' in normal
    assert source.read_bytes() == original and normal == adapter._command(model=model)
    assert not (tmp_path / "models.json").exists()
