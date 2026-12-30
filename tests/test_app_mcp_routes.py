import json
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.chat import ChatExecution
from backend.api.plugins import router
from backend.core import config, storage
from backend.plugins import manager
from backend.plugins.sdk import (
    ModelDescriptor,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderHealth,
)
from backend.runtime import app_mcp, subtasks
from backend.runtime.provider_registry import (
    RegisteredProvider,
    RuntimeProviderRegistry,
    registry,
)
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext


@pytest.fixture
def bridge(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) "
            "VALUES ('work','test','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    host = RuntimeProviderRegistry()
    model = ModelDescriptor("sample", reasoning_efforts=("low", "high"))
    host._entries["example-worker"] = RegisteredProvider(
        plugin_id="example-plugin",
        descriptor=ProviderDescriptor(
            "example-worker",
            "Example",
            default_model="sample",
            capabilities=ProviderCapabilities(supports_main_chat=False),
        ),
        provider=None,
        adapter=None,
        models=(model,), model_by_id={model.id: model},
        health=ProviderHealth(True, "ready", "private diagnostic"),
        profiles=object(),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.chat_execution = ChatExecution(mid, mid, None, safety=SafetyContext(scope_type="main_chat"))
    client = TestClient(app, client=("127.0.0.1", 50000))
    calls = []

    def rpc(payload, *, timeout):
        if payload["operation"] == "main_task":
            calls.append(payload)
            with monkeypatch.context() as m:
                m.setattr(registry, "_entries", host._entries)
                response = client.post(app_mcp.PLUGIN_BRIDGE_PATH, json=payload, headers={
                    "X-PA-Safety-Secret": get_approval_broker().hook_secret,
                })
            response.raise_for_status()
            return response.json()
        assert payload == {"operation": "routing_snapshot"} and timeout <= 2
        calls.append(payload)
        return host.routing_snapshot()

    monkeypatch.setattr(manager, "host", lambda: None)
    monkeypatch.setattr(app_mcp, "_plugin_rpc", rpc)
    with client:
        yield host, calls, {"turn": {"id": mid, "domain": "work", "_known_tasks": []}}


def test_remote_dispatch_and_retry(bridge):
    host, calls, ctx = bridge
    result = app_mcp.execute_mcp_call(
        "dispatch_subtask",
        {
            "prompt": "verify",
            "target_provider": "example-worker",
            "target_model": "sample",
            "target_effort": "high",
        },
        ctx,
    )
    assert result["ok"], result
    assert result["target_model"] == "sample" and result["target_effort"] == "high"
    assert len(calls) == 1 and registry.get("example-worker") is None
    tid = result["subtask_id"]
    assert calls[0]["operation"] == "main_task" and tid in ctx["turn"]["_known_tasks"]
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='failed' WHERE id=?", (tid,))
    args = {"subtask_id": tid, "target_model": "new-model"}
    assert not app_mcp.execute_mcp_call("retry_subtask", args, ctx)["ok"]
    host._entries["example-worker"] = replace(
        host.get("example-worker"), models=(ModelDescriptor("new-model"),)
    )
    result = app_mcp.execute_mcp_call("retry_subtask", args, ctx)
    assert result["ok"], result
    assert subtasks.detail(tid)["target_model"] == "new-model"
    assert len(calls) == 3 and registry.get("example-worker") is None


def test_dispatch_requires_active_non_event_turn(bridge):
    _, calls, ctx = bridge
    args = {"prompt": "verify", "target_provider": "example-worker"}
    with storage.database() as db:
        db.execute("UPDATE messages SET context_kind='plugin_event' WHERE id=?", (ctx["turn"]["id"],))
    # A normal-looking client context cannot override the host's stored origin.
    with pytest.raises(httpx.HTTPStatusError) as denied:
        app_mcp.execute_mcp_call("dispatch_subtask", args, ctx)
    assert denied.value.response.status_code == 403 and len(calls) == 1
    with storage.database() as db:
        assert db.execute("SELECT COUNT(*) FROM subtasks").fetchone()[0] == 0


def test_remote_routing_rule(bridge):
    host, calls, ctx = bridge

    def upsert(key):
        return app_mcp.execute_mcp_call(
            "invoke_app_tool",
            {
                "name": "manage_routing_rule",
                "arguments": {
                    "action": "upsert",
                    "key": key,
                    "provider": "example-worker",
                    "model": "sample",
                },
            },
            ctx,
        )

    assert not upsert("main")["ok"]
    assert upsert("code")["rules"]["code"] == ("example-worker", "sample")
    host._entries["example-worker"] = replace(
        host.get("example-worker"), health=ProviderHealth(False, "unavailable")
    )
    assert not upsert("code")["ok"]
    assert len(calls) == 3 and registry.get("example-worker") is None


def test_snapshot_isolation_and_fallback(bridge, monkeypatch):
    host, calls, ctx = bridge
    snapshot = host.routing_snapshot()
    assert snapshot["providers"]["example-worker"] == {
        "available": True,
        "supports_main_chat": False,
        "supports_auxiliary": False,
        "supports_subtasks": True,
        "execution_kind": "api",
        "default_model": "sample",
        "models": {"sample": ["low", "high"]},
    }
    with registry.remote_routes(lambda: snapshot):
        assert registry.get_descriptor("example-worker").default_model == "sample"
        assert not registry.main_selectable("example-worker")
        with registry.remote_routes(lambda: {}):
            assert registry.get("example-worker") is None
        assert registry.supported_efforts("example-worker", "sample") == ("low", "high")
    app_mcp.execute_mcp_call("list_subtasks", {}, ctx)
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    args = {"prompt": "test", "target_provider": "ollama"}
    # A denied/unavailable host must never fall back to local dispatch.
    monkeypatch.setattr(app_mcp, "_plugin_rpc", lambda *a, **kw: {})
    assert not app_mcp.execute_mcp_call("dispatch_subtask", args, ctx)["ok"]
    assert not calls


def test_mcp_transport_uses_compact_utf8_and_keeps_small_structured_values(monkeypatch):
    monkeypatch.delenv("NEKO_MCP_COMPACT_RESULT", raising=False)
    payload = {"ok": True, "result": {"内容": "一段中文结果" * 100, "id": 26}}
    result = app_mcp._mcp_result("read_wiki", payload, policy="exact")
    (text,) = result.content
    assert result.structuredContent == payload
    assert result.meta == {"neko.output_policy": "exact"}
    assert text.text == json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert r"\u" not in text.text
    assert len(text.text.encode()) < len(json.dumps(payload, indent=2).encode()) * 0.55

    monkeypatch.setenv("NEKO_MCP_COMPACT_RESULT", "0")
    assert app_mcp._mcp_result("read_wiki", payload) is payload
    discovery = app_mcp._mcp_result("search_tools", {"ok": True})
    assert discovery.content[0].text == '{"ok":true}'
    assert discovery.structuredContent == {"ok": True}


def test_manage_behavior_acknowledges_verified_change_without_echoing_memory(bridge):
    _, _, ctx = bridge
    first = "写技术总结时保留边界条件。"
    storage.write_behavior(f"# 交互规则\n- {first}\n")
    args = {"action": "add", "content": "列出验证命令。"}

    result = app_mcp.execute_mcp_call("manage_behavior", args, ctx)
    updated = storage.read_behavior()
    assert updated == f"# 交互规则\n- {first}\n- {args['content']}\n"
    assert result == {
        "ok": True, "scope": "behavior", "verified": True, "changed": True,
        "entry_count": 2, "total_chars": len(updated),
    }
    assert app_mcp.execute_mcp_call("manage_behavior", args, ctx) == {
        "ok": True, "scope": "behavior", "verified": True, "changed": False,
    }
    assert app_mcp.execute_mcp_call("manage_behavior", {"action": "list"}, ctx) == {
        "ok": True, "scope": "behavior", "entries": [first, args["content"]],
    }


def test_mcp_advertises_only_the_configured_front_page_and_discovers_cold_tools():
    from backend.agent import tool_schemas

    names = {tool.name for tool in app_mcp.list_mcp_tools({})}
    assert len(names) == 11
    assert {"search_memory", "read_wiki", "read_skill", "search_tools", "invoke_app_tool"} <= names
    assert names.isdisjoint(tool_schemas.MCP_DISCOVERY_TOOLS)
    assert {tool.name for tool in app_mcp.list_mcp_tools({"core_tools": []})} == {"invoke_app_tool"}

    for name in tool_schemas.MCP_DISCOVERY_TOOLS | {"cancel_subtask"}:
        found = app_mcp._search_secondary_tools(name, set(), plugin_schemas=[])
        assert found[0]["name"] == name
        blocked = app_mcp._search_secondary_tools(name, {name}, plugin_schemas=[])
        assert name not in {tool["name"] for tool in blocked}


@pytest.mark.parametrize("has_task", [False, True])
def test_native_core_catalog_is_fixed_across_unrelated_tool_intents(memory_trust_home, monkeypatch, has_task):
    from backend.agent import agent
    from backend.agent.tool_schemas import CORE_TOOLS
    from backend.runtime.tool_output import encode

    advertised = []

    def stream(*args, mcp_turn_ctx=None, **kwargs):
        assert mcp_turn_ctx["core_tools"] == sorted(CORE_TOOLS)
        assert bool(mcp_turn_ctx["turn"]["_known_tasks"]) is has_task
        advertised.append([
            tool.model_dump(mode="json", by_alias=True, exclude_none=True)
            for tool in app_mcp.list_mcp_tools(mcp_turn_ctx)
        ])
        yield {"round_end": {"content": "好。", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    if has_task:
        with storage.database() as db:
            anchor = db.execute(
                "INSERT INTO messages(content,reply,created_at,archived) VALUES ('之前的任务','',CURRENT_TIMESTAMP,0)"
            ).lastrowid
            db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status,native_session_id)
                   VALUES (?,'历史任务','测试','codex','default',CURRENT_TIMESTAMP,'done','test-session')""", (anchor,),
            )
    for text in ("你好", "提醒我看预览图，然后记住我的格式偏好", "把对话归类到新空间，设置定时早报，再取消任务"):
        with storage.database() as db:
            mid = db.execute(
                "INSERT INTO messages(content,reply,created_at,archived) VALUES (?,'',CURRENT_TIMESTAMP,0)",
                (text,),
            ).lastrowid
            turn = storage.fetch_turn(db, mid)
        list(agent.run_turn(turn, text, "codex", "test"))

    first, *others = advertised
    assert all(first == current for current in others)
    names = {tool["name"] for tool in first}
    assert {"list_subtasks", "search_memory", "read_wiki"} <= names
    assert ("get_subtask_result" in names) is has_task
    assert len(first) == (11 if has_task else 10)
    card = next(tool for tool in first if tool["name"] == "present_options")
    fields = card["inputSchema"]["properties"]
    # Budget the new, single exact-write field separately; do not relax
    # the existing baseline for other tools or unrelated card fields.
    exact_write = fields.pop("preference_write")
    assert len(encode(exact_write)) < 420
    assert set(exact_write["required"]) == {"tool", "action", "content"}
    assert len(encode(first)) < (8300 if has_task else 8100)
    assert len(encode(card)) < 3400
    assert {"body", "questions", "options", "preference_conflict", "selection_mode"} <= fields.keys()
    assert fields["questions"]["items"]["properties"]["options"] == fields["options"]


def test_remote_dispatch_replays_original_request_even_if_provider_goes_offline(bridge):
    host, _, ctx = bridge
    args = {"prompt": "verify", "target_provider": "example-worker"}
    first = app_mcp.execute_mcp_call("dispatch_subtask", args, ctx, request_id=42)
    assert first["ok"]
    tid = first["subtask_id"]
    with storage.database() as db:
        row = db.execute("UPDATE subtasks SET status='done' WHERE id=? RETURNING dispatch_key", (tid,)).fetchone()
        assert row[0] == f"main:{ctx['turn']['id']}:{app_mcp._DISPATCH_PROCESS}:{ctx['_dispatch_epoch']}:42"
    another_connection = {"turn": ctx["turn"].copy()}
    other = app_mcp.execute_mcp_call("dispatch_subtask", args, another_connection, request_id=42)
    assert other["subtask_id"] != tid
    host._entries.clear()
    replay = app_mcp.execute_mcp_call("dispatch_subtask", args, ctx, request_id=42)
    assert (replay["subtask_id"], replay["status"]) == (tid, "done")
