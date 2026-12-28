import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from backend.core import config
from backend.runtime import app_mcp, codex_catalog, codex_deepseek, quotas
from backend.runtime.adapters import RuntimeTurn, codex
from backend.runtime.adapters.process import JsonRpcError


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
    cards = quotas.snapshots()
    assert cards["codex_provider"]["rings"] == [ring]
    assert cards["api_source:a"]["manage_url"] == url
    assert cards["api_source:a"]["rings"][0]["amount"] == "12.50"
    assert cards["api_source:b"]["badge_status"] == "error"
    assert "manage_url" not in cards["api_source:b"]
    assert not quotas.is_runner_quota_exhausted("codex")
    cards["codex"]["rings"][0]["percent"] = 0
    assert quotas.is_runner_quota_exhausted("codex")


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
        return Rpc()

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
