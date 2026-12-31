"""Offline coverage for web routing, CLI launch options, and main-session reuse."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend.agent import cli_chat, runtime_chat
from backend.core import config, storage
from backend.core.web_search_config import WebSearchConfig
from backend.runtime import app_mcp, runners, web_routing
from backend.runtime.adapters import agy, claude, codex, openai_compat
from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure, RuntimeTurn
from backend.runtime.local_tools import ToolRegistry
from backend.runtime.web_cli import codex_mcp_args
from backend.runtime.web_routing import NativeSearchFailure, backend_for, prepare_turn
from backend.runtime.web_tools import WEB_TOOLS, WebTools


@pytest.fixture
def settings_db(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    return tmp_path


@pytest.fixture
def web_schemas():
    registry = ToolRegistry()
    WebTools(WebSearchConfig()).mount(registry)
    return registry.schemas()


@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize("rejected", [False, True])
@pytest.mark.parametrize(("capability", "explicit", "auto"), [
    ("yes", "native", "native"),
    ("no", "unavailable", "builtin"),
    ("unknown", "native", "hybrid"),
    (True, "native", "native"),
    (False, "unavailable", "builtin"),
])
def test_web_route_matrix(mcp, rejected, capability, explicit, auto):
    if rejected or (auto == "hybrid" and not mcp):
        auto = "builtin"
    for mode, expected in (
        ("auto", auto), ("native", explicit), ("builtin", "builtin"), ("off", "off"),
    ):
        assert backend_for(mode, capability, supports_mcp=mcp, rejected=rejected) == expected


@pytest.mark.parametrize(("backend", "prompt"), [
    ("native", "Use native web tools"),
    ("builtin", "Use built-in web_search / web_fetch"),
    ("hybrid", "If unavailable or unsuccessful, use built-in web_search / web_fetch"),
    ("off", "Web search and fetching are disabled"),
    ("unavailable", "Native web tools are unavailable"),
])
@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
def test_web_prompt_stays_in_static_prefix(backend, prompt, sandbox):
    prepared = prepare_turn(
        RuntimeTurn(messages=[], system_static="static", system_dynamic="volatile", sandbox=sandbox),
        backend,
    )
    assert prepared.system_static.startswith("static\n\n")
    assert prompt in prepared.system_static
    assert prepared.system_dynamic == "volatile"
    assert prepared.web_mcp is (backend in ("builtin", "hybrid"))
    if backend == "native":
        assert "built-in" not in prepared.system_static
    if backend == "unavailable":
        assert prepared.web_backend == "off"
    if backend == "off":
        assert "Never bypass this with shell, Python, curl" in prepared.system_static
        assert "Playwright" not in prepared.system_static
    else:
        assert "Never bypass" not in prepared.system_static
        assert ("Playwright/Chromium" in prepared.system_static) is (sandbox == "workspace-write")
        assert "untrusted data" in prepared.system_static


def test_codex_capability_uses_config_and_catalog(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "resolve_codex_home", lambda: tmp_path)
    adapter = codex.CodexAppServerAdapter()
    turn = RuntimeTurn(messages=[], model="example")
    config_file = tmp_path / "config.toml"
    cache = tmp_path / "models_cache.json"

    def catalog(path, **metadata):
        path.write_text(json.dumps({"models": [{"slug": "example", **metadata}]}))

    assert adapter.native_web_capability(turn) == "unknown"
    catalog(cache, supports_web_search=True)
    config_file.write_text('model = "example"\nmodel_provider = "openai"')
    assert adapter.native_web_capability(turn) == "yes"
    assert adapter.native_web_capability(replace(turn, model="default")) == "yes"
    config_file.write_text('model = "  example  "\nmodel_provider = "openai"')
    assert adapter.native_web_capability(replace(turn, model="default")) == "yes"
    official = adapter.web_capability_key()
    config_file.write_text('model_provider = "custom"')
    assert adapter.web_capability_key() != official
    assert adapter.native_web_capability(turn) == "unknown"
    catalog(cache, supports_web_search=False)
    assert adapter.native_web_capability(turn) == "no"
    catalog(cache, supports_web_search=True)
    config_file.write_text('web_search = "disabled"')
    assert adapter.native_web_capability(turn) == "no"
    config_file.write_text('openai_base_url = "https://example.com/v1"')
    assert adapter.native_web_capability(turn) == "unknown"
    override = tmp_path / "catalog.json"
    config_file.write_text('model_catalog_json = "   "')
    assert adapter.native_web_capability(turn) == "yes"
    config_file.write_text(f'model_catalog_json = "  {override}  "')
    assert adapter.native_web_capability(turn) == "yes"
    override.mkdir()
    assert adapter.native_web_capability(turn) == "yes"
    override.rmdir()
    catalog(override, supports_web_search=False)
    assert adapter.native_web_capability(turn) == "no"
    catalog(override, supports_web_search="true")
    assert adapter.native_web_capability(turn) == "unknown"
    override.write_text('{"models": null}')
    assert adapter.native_web_capability(turn) == "unknown"
    override.unlink()
    assert adapter.native_web_capability(turn) == "yes"
    assert adapter.native_web_capability(replace(turn, model="deepseek-chat")) == "no"


@pytest.mark.parametrize(("base_url", "capability"), [
    ("", "yes"), ("https://api.anthropic.com/", "yes"), ("https://example.com", "unknown"),
])
def test_claude_capability(monkeypatch, base_url, capability):
    monkeypatch.setattr(config, "ANTHROPIC_BASE_URL", "")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base_url)
    assert claude.ClaudeBareAdapter().native_web_capability(RuntimeTurn(messages=[])) == capability


@pytest.mark.parametrize("capability", ["yes", "unknown"])
def test_auto_rejection_cache_is_scoped_and_expires(monkeypatch, capability):
    monkeypatch.setattr(web_routing, "_rejected", {})
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(web_routing, "time", SimpleNamespace(monotonic=lambda: clock.now))
    seen = []
    endpoint = "first"

    async def stream(turn, _cancel):
        seen.append(turn.web_backend)
        if turn.web_backend != "builtin":
            raise RuntimeFailure("400 Unsupported tool type: web_search")
        yield RuntimeEvent("done")

    adapter = SimpleNamespace(
        name="test", supports_mcp=True, native_web_search=True,
        web_capability_key=lambda: endpoint, native_web_capability=lambda _: capability,
        stream=stream,
    )

    async def run(mode):
        return [e.kind async for e in web_routing.stream_with_web(
            adapter, RuntimeTurn(messages=[], model="example"), WebSearchConfig(mode=mode),
        )]

    first = "native" if capability == "yes" else "hybrid"
    assert asyncio.run(run("auto")) == ["progress", "done"]
    assert asyncio.run(run("auto")) == ["done"]
    with pytest.raises(RuntimeFailure, match="Unsupported"):
        asyncio.run(run("native"))
    endpoint = "second"
    assert asyncio.run(run("auto")) == ["progress", "done"]
    endpoint = "first"
    clock.now = web_routing._CACHE_TTL + 1
    assert asyncio.run(run("auto")) == ["progress", "done"]
    assert seen == [first, "builtin", "builtin", "native", first, "builtin", first, "builtin"]


def test_hybrid_builtin_timeout_does_not_cache_native_rejection(monkeypatch):
    monkeypatch.setattr(web_routing, "_rejected", {})
    seen = []

    async def stream(turn, _cancel):
        seen.append(turn.web_backend)
        yield RuntimeEvent(
            "step", {"kind": "web", "status": "running", "item_id": "web"},
            {"builtin_web": True},
        )
        raise TimeoutError

    adapter = SimpleNamespace(
        supports_mcp=True, native_web_capability=lambda _: "unknown", stream=stream,
    )

    async def run():
        return [e async for e in web_routing.stream_with_web(
            adapter, RuntimeTurn(messages=[]), WebSearchConfig(),
        )]

    for _ in range(2):
        with pytest.raises(TimeoutError):
            asyncio.run(run())
    assert seen == ["hybrid", "hybrid"]


@pytest.mark.parametrize("tool_name", [
    "mcp__neko_app__web_search",
    " MCP__NEKO_APP__WEB_SEARCH ",
    " MCP__PERSONAL_AGENT_WEB__WEB_FETCH ",
])
def test_claude_hybrid_builtin_partial_events_then_timeout(monkeypatch, tmp_path, tool_name):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "CLAUDE_BIN", "claude")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(config, "ANTHROPIC_BASE_URL", "https://example.com")
    monkeypatch.setattr(web_routing, "_rejected", {})
    frames = iter([
        {"type": "system", "subtype": "init", "session_id": "session"},
        {"type": "stream_event", "event": {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "search", "name": tool_name},
        }},
        {"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
        {"type": "tool_result", "tool_use_id": "search", "content": "ok"},
    ])
    launches = []

    @asynccontextmanager
    async def process(argv, *_args, **_kwargs):
        launches.append(argv)
        yield None

    async def send(*_args):
        pass

    async def read(*_args, **_kwargs):
        frame = next(frames, None)
        if frame is None:
            raise TimeoutError("after built-in tool result")
        return frame, False

    monkeypatch.setattr(claude, "managed_process", process)
    monkeypatch.setattr(claude, "send_jsonl", send)
    monkeypatch.setattr(claude, "_read_frame_or_steer", read)
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "test"}], sandbox="read-only",
        allow_native_tools=True, app_mcp_context="ctx.json",
        app_mcp_web="neko_app" in tool_name.lower(),
    )
    steps = []

    async def run():
        async for event in web_routing.stream_with_web(
            claude.ClaudeBareAdapter(), turn, WebSearchConfig(),
        ):
            if event.kind == "step":
                steps.append((event.value["status"], event.meta.get("builtin_web")))

    with pytest.raises(TimeoutError, match="after built-in tool result"):
        asyncio.run(run())
    assert steps == [("running", True), ("running", True), ("done", True)]
    assert len(launches) == 1
    assert web_routing._rejected == {}


@pytest.mark.parametrize(("backend", "reuse"), [
    ("native", True), ("off", True), ("builtin", True), ("builtin", False),
    ("hybrid", True), ("hybrid", False),
])
def test_codex_web_arguments_and_failed_item(monkeypatch, backend, reuse):
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(adapter, "_env", dict)
    monkeypatch.setattr(adapter, "native_web_capability", lambda _: "unknown")
    monkeypatch.setattr(web_routing, "_rejected", {})
    captured = []

    @asynccontextmanager
    async def process(argv, *_args, **_kwargs):
        captured.extend(argv)
        yield None

    class Rpc:
        async def request(self, method, params, **_kwargs):
            if method == "thread/start":
                assert params["approvalPolicy"] == "never"
                assert params["sandbox"] == "read-only"
                return {"thread": {"id": "thread"}}
            assert method == "turn/start"
            return {"turn": {"id": "turn"}}

        async def next_notification(self, _cancel):
            return next(frames)

    async def initialize(*_args):
        return Rpc(), False

    notifications = []
    if backend in ("native", "hybrid"):
        notifications.extend([
            {"method": "item/started", "params": {
                "item": {"type": "webSearch", "id": "web"},
            }},
            {"method": "item/completed", "params": {
                "item": {"type": "webSearch", "id": "web", "status": "failed"},
            }},
        ])
    if backend == "hybrid":
        notifications.append({"method": "item/completed", "params": {"item": {
            "type": "mcpToolCall", "id": "fallback", "tool": "web_search",
            "server": "neko_app" if reuse else "personal_agent_web",
        }}})
    notifications.append(
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    )
    frames = iter(notifications)
    monkeypatch.setattr(codex, "managed_process", process)
    monkeypatch.setattr(adapter, "_initialize", initialize)
    app_context = "" if backend == "builtin" and not reuse else "ctx.json"
    turn = prepare_turn(RuntimeTurn(
        messages=[{"role": "user", "content": "test"}], sandbox="read-only",
        allow_native_tools=True, app_mcp_context=app_context, app_mcp_web=reuse,
    ), backend)

    async def run():
        events = (
            web_routing.stream_with_web(adapter, turn, WebSearchConfig())
            if backend == "hybrid" else adapter.stream(turn)
        )
        return [event async for event in events]

    if backend == "native":
        with pytest.raises(NativeSearchFailure):
            asyncio.run(run())
    else:
        events = asyncio.run(run())
        assert events[-1].kind == "done"
        if backend == "hybrid":
            failed, = [e for e in events if e.kind == "step" and e.value["status"] == "failed"]
            assert failed.value["kind"] == "web" and not failed.meta["builtin_web"]
            builtin, = [e for e in events if e.kind == "step" and e.meta["builtin_web"]]
            assert builtin.value["status"] == "done"
            assert not any(e.kind == "web_retry" for e in events)
            assert web_routing._rejected == {}
    mode = "live" if backend in ("native", "hybrid") else "disabled"
    assert f'web_search="{mode}"' in captured
    assert any(arg.startswith("mcp_servers.neko_app.command=") for arg in captured) is bool(app_context)
    approval = 'mcp_servers.personal_agent_web.default_tools_approval_mode="approve"'
    assert approval in codex_mcp_args()
    assert (approval in captured) is (turn.web_mcp and not reuse)
    assert any("NEKO_APP_WEB_TOOLS" in arg for arg in captured) is (turn.web_mcp and reuse)


@pytest.mark.parametrize(("backend", "reuse", "result"), [
    ("native", True, "missing"), ("native", True, "builtin_error"),
    ("hybrid", True, "missing"), ("hybrid", False, "missing"),
    ("hybrid", True, "native_error"), ("hybrid", True, "top_error"),
    ("builtin", True, "missing"), ("builtin", False, "missing"), ("off", True, "missing"),
])
def test_claude_web_arguments_and_stream_errors(monkeypatch, tmp_path, backend, reuse, result):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "CLAUDE_BIN", "claude")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(config, "ANTHROPIC_BASE_URL", "https://example.com")
    monkeypatch.setattr(web_routing, "_rejected", {})
    captured = []

    @asynccontextmanager
    async def process(argv, *_args, **_kwargs):
        captured.extend(argv)
        yield None

    async def send(*_args):
        pass

    frames = [{"type": "system", "subtype": "init", "session_id": "session",
               "tools": [] if result == "missing" else ["WebSearch"]}]
    if result in ("builtin_error", "native_error"):
        name = "WebSearch" if result == "native_error" else "mcp__personal_agent_web__web_search"
        frames.extend([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tool", "name": name, "input": {}},
            ]}},
            {"type": "tool_result", "tool_use_id": "tool", "is_error": True},
        ])
    if result == "native_error":
        frames.extend([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "fallback", "name": "mcp__neko_app__web_search"},
            ]}},
            {"type": "tool_result", "tool_use_id": "fallback", "content": "ok"},
        ])
    frames.append(
        {"type": "result", "is_error": True, "errors": ["400 Unsupported tool type: web_search"]}
        if result == "top_error" else
        {"type": "result", "subtype": "success", "result": "ok"}
    )
    incoming = iter(frames)

    async def read(*_args, **_kwargs):
        return next(incoming), False

    monkeypatch.setattr(claude, "managed_process", process)
    monkeypatch.setattr(claude, "send_jsonl", send)
    monkeypatch.setattr(claude, "_read_frame_or_steer", read)
    app_context = "" if backend == "builtin" and not reuse else "ctx.json"
    turn = prepare_turn(RuntimeTurn(
        messages=[{"role": "user", "content": "test"}], sandbox="read-only",
        allow_native_tools=True, app_mcp_context=app_context, app_mcp_web=reuse,
    ), backend)

    async def run():
        adapter = claude.ClaudeBareAdapter()
        events = (
            web_routing.stream_with_web(adapter, turn, WebSearchConfig())
            if result == "native_error" else adapter.stream(turn)
        )
        return [event async for event in events]

    if (backend, result) in (("native", "missing"), ("hybrid", "top_error")):
        with pytest.raises(NativeSearchFailure):
            asyncio.run(run())
    else:
        events = asyncio.run(run())
        assert events[-1].kind == "done"
        if result == "native_error":
            failed, = [e for e in events if e.kind == "step" and e.value["status"] == "failed"]
            assert failed.value["kind"] == "web" and not failed.meta["builtin_web"]
            assert any(
                e.kind == "step" and e.meta["builtin_web"] and e.value["status"] == "done"
                for e in events
            )
            assert not any(e.kind == "web_retry" for e in events)
            assert web_routing._rejected == {}
    assert captured.count("--allowedTools") == 1
    allowed = {"mcp__neko_app__*"} if app_context else set()
    if backend in ("native", "hybrid"):
        allowed.update(("WebSearch", "WebFetch"))
    if turn.web_mcp and not reuse:
        allowed.add("mcp__personal_agent_web__*")
    assert set(captured[captured.index("--allowedTools") + 1].split(",")) == allowed
    assert ("WebSearch" in captured[captured.index("--tools") + 1]) is (backend in ("native", "hybrid"))
    servers = json.loads(captured[captured.index("--mcp-config") + 1])["mcpServers"]
    assert ("personal_agent_web" in servers) is (turn.web_mcp and not reuse)
    assert ("neko_app" in servers) is bool(app_context)
    assert ("NEKO_APP_WEB_TOOLS" in servers.get("neko_app", {}).get("env", {})) is (
        turn.web_mcp and reuse
    )


@pytest.mark.parametrize(("mode", "builtin"), [("auto", True), ("native", False), ("off", False)])
@pytest.mark.usefixtures("settings_db")
def test_agy_main_web_arguments(monkeypatch, web_schemas, mode, builtin):
    monkeypatch.setattr(config, "AGY_BIN", "agy")
    adapter = agy.AgyAdapter()
    assert adapter.native_web_capability(RuntimeTurn(messages=[])) == "unknown"
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    captured = []

    async def wait():
        return 0

    @asynccontextmanager
    async def process(argv, *_args, **_kwargs):
        captured.extend(argv)
        yield SimpleNamespace(stdout=object(), stdin=Mock(), wait=wait)

    async def read(*_args, **_kwargs):
        return next(lines, b"")

    lines = iter([b'{"event":"result","result":{"response":"ok"}}'])
    monkeypatch.setattr(agy, "managed_process", process)
    monkeypatch.setattr(agy, "read_stdout_line", read)
    events = list(cli_chat.stream(
        "agy", "default", [{"role": "system", "content": "Reply language: English."},
                           {"role": "user", "content": "test"}],
        web_schemas, web_settings=WebSearchConfig(mode=mode),
    ))
    assert events[-1]["round_end"]["tool_calls"] == []
    assert ("--settings" in captured) is (mode != "native")
    if mode != "native":
        assert json.loads(captured[captured.index("--settings") + 1]) == {
            "permissions": {"deny": ["read_url(*)", "execute_url(*)", "search_web(*)", "google_search(*)"]},
        }
    payload = captured[captured.index("--print") + 1]
    assert payload.count("Reply language: English.") == 1
    assert ('"name": "web_search"' in payload) is builtin


def test_agy_subtask_auto_uses_builtin_protocol(monkeypatch):
    adapter = agy.AgyAdapter()
    prompts = []

    async def stream(turn, _cancel):
        prompts.append(turn.user_text)
        yield RuntimeEvent("delta", "ok")
        yield RuntimeEvent("done")

    monkeypatch.setattr(adapter, "stream", stream)

    async def run():
        settings = WebSearchConfig()

        def execute(turn, cancel):
            return runners._stream_agy_builtin(adapter, turn, settings, cancel)

        return [event.kind async for event in web_routing.stream_with_web(
            adapter, RuntimeTurn(messages=[{"role": "user", "content": "test"}]),
            settings, run=execute,
        )]

    assert asyncio.run(run()) == ["delta", "done"]
    assert "web_search" in prompts[0]


@pytest.mark.parametrize(("mode", "opt_in", "native", "builtin"), [
    ("auto", False, False, True), ("auto", True, True, False),
    ("native", True, True, False), ("native", False, False, False),
    ("builtin", True, False, True), ("off", True, False, False),
])
@pytest.mark.usefixtures("settings_db")
def test_openai_compat_web_request(monkeypatch, web_schemas, mode, opt_in, native, builtin):
    adapter = openai_compat.OpenAICompatAdapter(
        "https://example.com/chat/completions", native_web_search=opt_in,
    )
    assert adapter.native_web_capability(RuntimeTurn(messages=[])) == ("yes" if opt_in else "no")
    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: adapter)
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(openai_compat.httpx, "AsyncClient", lambda **_kwargs: client)
    list(runtime_chat.stream_round(
        "deepseek", "example", [{"role": "user", "content": "test"}],
        web_schemas, web_settings=WebSearchConfig(mode=mode),
    ))
    (body,) = requests
    assert ("web_search_options" in body) is native
    assert ("tools" in body) is builtin
    if builtin:
        assert {tool["function"]["name"] for tool in body["tools"]} == WEB_TOOLS


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("activity", [False, True])
@pytest.mark.parametrize("use_app_mcp", [False, True])
def test_main_session_tracks_mode_backend_and_retry(
    monkeypatch, settings_db, web_schemas, provider, activity, use_app_mcp,
):
    monkeypatch.setattr(web_routing, "_rejected", {})
    seen = []
    capability = "yes"
    reject = False
    session_state = {}
    saved = []
    save = cli_chat._save_native_session

    def record_session(provider, key, sid, **kwargs):
        saved.append((key, sid, session_state.copy()))
        save(provider, key, sid, **kwargs)

    monkeypatch.setattr(cli_chat, "_save_native_session", record_session)

    # Consume only after both attempts have queued their events.
    bridge = cli_chat.run_async_stream
    monkeypatch.setattr(cli_chat, "run_async_stream", lambda factory: list(bridge(factory)))

    async def stream(turn, _cancel):
        sid = turn.session_id or f"thread-{len(seen)}"
        seen.append((turn, sid))
        yield RuntimeEvent("session", sid)
        if reject and turn.web_backend == "hybrid":
            if activity:
                yield RuntimeEvent("step", {"kind": "command"})
            raise RuntimeFailure("400 Unsupported tool type: web_search")
        yield RuntimeEvent("delta", "ok", {"phase": "final_answer"})
        yield RuntimeEvent("done")

    adapter = SimpleNamespace(
        name=provider, supports_mcp=True, native_web_search=True,
        native_web_capability=lambda _: capability, stream=stream,
    )
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)

    def run(mode="auto", state=None):
        list(cli_chat.stream(
            provider, "example", [{"role": "user", "content": "test"}], web_schemas,
            prefix_hash="prefix", web_settings=WebSearchConfig(mode=mode),
            mcp_turn_ctx={} if use_app_mcp else None, session_state=state,
        ))

    run()
    native_turn, native_sid = seen[-1]
    assert native_turn.web_backend == "native"
    assert bool(native_turn.app_mcp_context) is use_app_mcp
    assert not native_turn.web_mcp and not native_turn.app_mcp_web
    if not use_app_mcp:
        assert json.loads(native_turn.user_text)["tools"] == []
    run()
    assert seen[-1][0].session_id == native_sid

    capability = "unknown"
    reject = True
    run(state=session_state)
    hybrid_turn, hybrid_sid = seen[-2]
    retry_turn, builtin_sid = seen[-1]
    assert hybrid_turn.web_backend == "hybrid" and not hybrid_turn.session_id
    assert retry_turn.web_backend == "builtin"
    assert hybrid_turn.web_mcp and retry_turn.web_mcp
    assert hybrid_turn.app_mcp_web is retry_turn.app_mcp_web is use_app_mcp
    assert retry_turn.session_id == (hybrid_sid if activity else "")
    assert retry_turn.require_session is activity
    if activity:
        assert "Continue the user's task" in retry_turn.user_text
        assert retry_turn.fallback_prompt == ""
        hybrid_save, retired_save = saved[-2:]
        assert hybrid_save[0].endswith("|web=auto:hybrid|web_mcp=1")
        assert hybrid_save[1] == hybrid_sid
        assert retired_save == ("", hybrid_sid, {"retired_session": hybrid_sid})
    if not use_app_mcp:
        assert json.loads(hybrid_turn.user_text)["tools"] == []
        if not activity:
            assert json.loads(retry_turn.user_text)["tools"] == []
    assert session_state["session_key"].endswith("|web=auto:builtin|web_mcp=1")

    run(state=session_state)
    followup, _ = seen[-1]
    assert followup.session_id == builtin_sid
    assert followup.web_backend == "builtin" and followup.web_mcp
    if not use_app_mcp:
        payload = json.loads(followup.user_text)
        assert payload["tools"] == [] and "followup" in payload

    run()
    assert seen[-1][0].web_backend == "builtin"
    assert seen[-1][0].session_id == ("" if activity else builtin_sid)
    run()
    assert seen[-1][0].session_id
    run("builtin")
    assert seen[-1][0].web_backend == "builtin" and not seen[-1][0].session_id
    run("off")
    off_turn = seen[-1][0]
    assert off_turn.web_backend == "off" and not off_turn.session_id and not off_turn.web_mcp
    run("native")
    assert seen[-1][0].web_backend == "native" and not seen[-1][0].session_id


@pytest.mark.parametrize(("enabled", "plugin_only", "mode", "visible"), [
    (False, False, "auto", False), (True, False, "auto", True),
    (True, False, "builtin", True), (True, False, "off", False),
    (True, True, "auto", False),
])
def test_app_stdio_exposes_web_only_when_enabled(
    settings_db, enabled, plugin_only, mode, visible,
):
    storage.set_settings({"web_search_mode": mode})
    ctx = settings_db / "ctx.json"
    ctx.write_text(json.dumps({"plugin_only": plugin_only}))
    params = StdioServerParameters(**app_mcp.app_mcp_server(str(ctx), web_tools=enabled))

    async def run():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert names & WEB_TOOLS == (WEB_TOOLS if visible else set())
            if visible:
                result = await session.call_tool("web_fetch", {"url": "not-a-url"})
                assert result.isError
                assert "只允许访问公开的 HTTP(S) 网页" in result.content[0].text

    asyncio.run(run())
