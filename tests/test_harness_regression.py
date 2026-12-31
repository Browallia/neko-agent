"""Offline Harness Regression Suite covering P0, P1, and P2 upgrades (zero network / zero private deps)."""

from __future__ import annotations

import asyncio
import json
import re
import stat
import subprocess
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend.agent import (
    agent,
    cli_chat,
    compaction,
    harness,
    reply_sanitizer,
    tool_schemas,
    tools,
)
from backend.core import config, events, fs_security, storage, telemetry
from backend.knowledge import organizer, wiki, wiki_engine
from backend.runtime import (
    app_mcp,
    aux_llm,
    runners,
    step_summary,
    subtask_review,
    subtasks,
)
from backend.runtime.adapters import agy, claude, codex
from backend.runtime.adapters.base import RuntimeEvent, RuntimeTurn
from backend.runtime.web_routing import prepare_turn


@pytest.fixture()
def isolated_env(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "pa_harness"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    init_test_db()
    return root


def _finish_claimed(tid: int, status: str, result: str | None, error: str | None = None, tokens: int = 50, meta: dict | None = None):
    with storage.database() as db:
        db.execute(
            "UPDATE subtask_messages SET status='processing' WHERE subtask_id=? AND status='pending'",
            (tid,),
        )
    subtasks.finish(tid, 1, status, result, error, tokens, meta or {})


def _chat_message(mid):
    with storage.database() as db:
        db.execute("INSERT INTO messages(id, content, reply, created_at, archived) VALUES (?, '原始请求', '', ?, 0)",
                   (mid, subtasks.now()))



# ===========================================================================
# P0-1: App stdio MCP Server + Explicit Output Channel + Non-blocking + #37
# ===========================================================================


@pytest.mark.parametrize("selection_mode", ["single", "multiple"])
@pytest.mark.parametrize("compact", [True, False])
def test_app_mcp_lists_present_options_and_delivers_body_and_card(isolated_env, monkeypatch, selection_mode, compact):
    _chat_message(1)
    monkeypatch.setenv("NEKO_MCP_COMPACT_RESULT", "1" if compact else "0")
    ctx_file = isolated_env / "mcp_context.json"
    events_file = isolated_env / "mcp_events.jsonl"
    ctx_file.write_text(json.dumps({"turn": {"id": 1}, "events_file": str(events_file)}), encoding="utf-8")
    body = "调研完成，第一阶段可以先验证兼容性。" * 650
    question = "接下来你希望怎么推进？"
    options = [{"label": "先验证兼容性", "recommended": True}, {"label": "直接上线"}]
    card_args = {"body": body, "question": question, "options": options}
    if selection_mode == "multiple":
        card_args.update(selection_mode="multiple", min_select=0, max_select=2, detail_display="inline")
        options[0].update(default_selected=True, group="先做", detail_display="collapsed", detail_meta="见效快")
        options[1]["recommended"] = True

    async def call_present_options():
        params = StdioServerParameters(**app_mcp.app_mcp_server(str(ctx_file)))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}
            assert {"present_options", "invoke_app_tool", "dispatch_subtask"} <= names
            assert {"reply_user", "assign_space"}.isdisjoint(names)
            present_options = next(tool for tool in listed.tools if tool.name == "present_options")
            assert "question + options" in present_options.description and "questions" in present_options.description
            assert "checklist" in present_options.description
            assert present_options.inputSchema["properties"]["selection_mode"]["enum"] == ["single", "multiple"]
            assert "接下来你希望" not in present_options.description
            result = await session.call_tool("present_options", card_args)
            assert not result.isError
            receipt = result.structuredContent
            assert receipt == {
                "ok": True, "delivered": True, "has_options": True, "body_chars": len(body),
                "instruction": "正文和选项已保存到本轮聊天。请用一句非空短句确认交付，不要重复正文或选项，也不要代替用户选择。",
            }
            (text,) = result.content
            assert json.loads(text.text) == receipt
            assert len(text.text.encode("utf-8")) < len(body.encode("utf-8")) / 50
            assert (r"\u" not in text.text) is compact
            if compact:
                assert text.text == json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))

    asyncio.run(call_present_options())
    (event,) = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert event["name"] == "present_options"
    assert event["body"] == body
    assert event["decision"]["status"] == "pending"
    (card_question,) = event["decision"]["questions"]
    assert card_question["prompt"] == question
    assert [(o["label"], o["recommended"]) for o in card_question["options"]] == [
        ("先验证兼容性", True), ("直接上线", selection_mode == "multiple"),
    ]
    if selection_mode == "multiple":
        assert card_question["selection_mode"] == "multiple"
        assert (card_question["min_select"], card_question["max_select"]) == (0, 2)
        assert card_question["detail_display"] == "inline"
        first = card_question["options"][0]
        assert (first["default_selected"], first["group"], first["detail_display"], first["detail_meta"]) == (
            True, "先做", "collapsed", "见效快",
        )
    else:
        assert "selection_mode" not in card_question



def test_app_mcp_keeps_legacy_reply_user_handler(isolated_env):
    _chat_message(1)
    events_file = isolated_env / "mcp_events.jsonl"
    ctx = {
        "turn": {"id": 1, "domain": "work", "content": "看下方案"},
        "core_tools": sorted(tool_schemas.CORE_TOOLS),
        "blocked_tools": [],
        "events_file": str(events_file),
    }
    res = app_mcp.execute_mcp_call(
        "reply_user",
        {
            "body": "调研完成：建议采用 stdio MCP 方案，减少 65% 上下文开销。",
            "title": "选择下一步",
            "question": "希望怎么推进？",
            "options": [
                {"label": "派后台实现", "recommended": True},
                {"label": "先看影响面"},
            ],
        },
        ctx,
    )
    assert res["ok"] is True
    assert res["delivered"] is True
    assert res["has_options"] is True

    lines = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["kind"] == "reply_user"
    assert "stdio MCP" in lines[0]["body"]
    assert lines[0]["decision"]["status"] == "pending"
    assert len(lines[0]["decision"]["questions"][0]["options"]) == 2


def test_p0_1_app_mcp_invoke_secondary_tool_via_search_and_invoke(isolated_env):
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES (NULL,'记一笔支出 35 元','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    ctx = {
        "turn": {"id": mid, "domain": "daily", "content": "记一笔支出 35 元"},
        "core_tools": sorted(tool_schemas.CORE_TOOLS),
        "blocked_tools": [],
        "events_file": str(isolated_env / "events2.jsonl"),
    }
    found = app_mcp.execute_mcp_call("search_tools", {"query": "log_record"}, ctx)
    assert found["ok"] is True
    assert any(item["name"] == "log_record" for item in found["tools"])

    invoked = app_mcp.execute_mcp_call(
        "invoke_app_tool",
        {
            "name": "log_record",
            "arguments": {"domain": "daily", "category": "expense", "content": "午餐 35", "amount": 35},
        },
        ctx,
    )
    assert invoked["ok"] is True


def test_p0_1_codex_and_claude_support_mcp_and_agy_falls_back_gracefully(isolated_env):
    assert codex.CodexAppServerAdapter.supports_mcp is True
    assert claude.ClaudeBareAdapter.supports_mcp is True
    assert agy.AgyAdapter.supports_mcp is False

    ctx_file = str(isolated_env / "ctx.json")
    codex_args = app_mcp.codex_app_mcp_args(ctx_file)
    joined = " ".join(codex_args)
    assert "mcp_servers.neko_app.command=" in joined
    assert "backend.runtime.app_mcp" in joined
    assert "NEKO_APP_CONTEXT_FILE" in joined


def test_codex_app_mcp_approval_is_scoped_to_neko_server(isolated_env):
    args = app_mcp.codex_app_mcp_args(str(isolated_env / "ctx.json"))
    assert args[::2] == ["-c"] * (len(args) // 2)
    overrides = dict(arg.split("=", 1) for arg in args[1::2])
    assert {key: value for key, value in overrides.items() if "approval" in key} == {
        "mcp_servers.neko_app.default_tools_approval_mode": '"approve"',
    }


def _assert_private_file(path):
    if fs_security.IS_WINDOWS:
        fs_security.verify_private_path(path)
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_app_mcp_passes_safety_secret_by_private_file(isolated_env, monkeypatch):
    path = isolated_env / "safety.secret"
    secret = "test-fixture-only"
    app_mcp.write_safety_secret_file(path, secret)
    options = {
        "safety_hook_url": "http://127.0.0.1:8000/internal/safety/pre-tool",
        "safety_secret_file": str(path),
    }
    server = app_mcp.app_mcp_server("context.json", **options)
    codex_args = app_mcp.codex_app_mcp_args("context.json", **options)
    assert secret not in json.dumps(server)
    assert all(secret not in arg for arg in codex_args)
    assert json.dumps(str(path)) in " ".join(codex_args)
    _assert_private_file(path)
    monkeypatch.setenv("PA_SAFETY_SECRET", "legacy-fixture-only")
    monkeypatch.setenv("PA_SAFETY_SECRET_FILE", server["env"]["PA_SAFETY_SECRET_FILE"])
    assert app_mcp._safety_secret() == secret
    if fs_security.IS_WINDOWS:
        subprocess.run(["icacls.exe", str(path), "/grant", "*S-1-5-18:R"], check=True, capture_output=True)
    else:
        path.chmod(0o644)
    assert app_mcp._safety_secret() == ""
    path.unlink()
    assert app_mcp._safety_secret() == ""
    target = isolated_env / "target.secret"
    app_mcp.write_safety_secret_file(target, secret)
    try:
        path.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:  # No symlink privilege.
            raise
        from backend.ops.win_junction import create_junction

        create_junction(path, isolated_env / "memory")
    assert app_mcp._safety_secret() == ""
    monkeypatch.delenv("PA_SAFETY_SECRET_FILE")
    assert app_mcp._safety_secret() == "legacy-fixture-only"


@pytest.mark.parametrize("tool_name", ["present_options", "reply_user"])
def test_cli_chat_mcp_mode_delivers_card_and_uses_tool_body(isolated_env, monkeypatch, tool_name):
    _chat_message(10)
    seen_turns: list[RuntimeTurn] = []

    class FakeMcpCodex:
        name = "codex"
        supports_mcp = True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            seen_turns.append(turn)
            assert turn.safety_secret_file
            await asyncio.to_thread(_assert_private_file, Path(turn.safety_secret_file))
            ctx = json.loads(await asyncio.to_thread(Path(turn.app_mcp_context).read_text, encoding="utf-8"))
            app_mcp.execute_mcp_call(
                tool_name,
                {
                    "body": "这是通过显式通道交付的纯净正文。",
                    "question": "下一步？",
                    "options": [{"label": "继续", "recommended": True}, {"label": "暂停"}],
                },
                ctx,
            )
            yield RuntimeEvent("session", "00000000-0000-0000-0000-000000000111", {"resumed": False})
            yield RuntimeEvent("step", {"kind": "mcp", "status": "done", "title": tool_name})
            yield RuntimeEvent("delta", "接下来你希望：\n1. 继续\n2. 暂停", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda p: FakeMcpCodex())
    events_out = list(
        cli_chat.stream(
            "codex",
            "default",
            [
                {"role": "system", "content": "STATIC_PART" + harness.DYNAMIC_SEP + "DYNAMIC_PART"},
                {"role": "user", "content": "帮我调研一下"},
            ],
            tool_schemas.TOOLS,
            prefix_hash="abc12345",
            mcp_turn_ctx={"turn": {"id": 10}, "core_tools": sorted(tool_schemas.CORE_TOOLS), "blocked_tools": []},
        )
    )
    assert len(seen_turns) == 1
    sent = seen_turns[0]
    assert sent.app_mcp_context != ""
    assert not Path(sent.safety_secret_file).exists()
    assert sent.allow_native_tools is True
    assert sent.sandbox == "read-only"
    assert '"calls"' not in sent.user_text
    assert '"tools"' not in sent.user_text
    assert sent.workdir == str(config.router_workspace())
    assert sent.is_idle_paused is not None
    assert not sent.is_idle_paused()

    mcp_evts = [e["mcp_tool_event"] for e in events_out if "mcp_tool_event" in e]
    assert len(mcp_evts) == 1
    assert mcp_evts[0]["name"] == tool_name
    assert mcp_evts[0]["decision"]["status"] == "pending"
    assert [e["delta"] for e in events_out if "delta" in e] == ["这是通过显式通道交付的纯净正文。"]
    round_end = events_out[-1]["round_end"]
    assert round_end["content"] == "这是通过显式通道交付的纯净正文。"
    assert round_end["explicit_reply"] is True


def test_main_chat_requires_present_options_for_next_step_choices():
    rules = harness.CORE_RULES
    assert "2–3 next steps, branching choices, confirmation or clarification" in rules
    assert "use `present_options`, not text-only choices" in rules
    assert "Send body and options together without duplication" in rules
    assert "Otherwise reply directly" in rules
    assert "`recommended: true`" in rules
    assert "reply_user" not in rules
    assert cli_chat._MCP_PROTOCOL.count("\n") == 0
    assert all(name in cli_chat._MCP_PROTOCOL for name in ("neko_app", "search_tools", "invoke_app_tool"))
    assert "present_options" not in cli_chat._MCP_PROTOCOL


@pytest.mark.parametrize(("name", "server", "args", "exempt"), [
    ("present_options", app_mcp.APP_MCP_NAME, {}, True),
    ("mcp__neko_app__invoke_app_tool", None, {"name": "present_options"}, True),
    ("mcp_neko_app_present_options", None, {}, True),
    ("neko_app-present_options", None, {}, True),
    ("present_options", "external", {}, False),
    ("mcp__neko_app__search_tools", None, {"name": "present_options"}, False),
])
def test_main_chat_budget_exempts_only_host_decision_tools(name, server, args, exempt):
    decision_tool = step_summary.is_decision_card_tool(name, server=server, arguments=args)
    assert decision_tool is exempt
    step = {"kind": "mcp", "status": "done"}
    assert step_summary.completed_tool_step(step)  # Background accounting is unchanged.
    assert step_summary.counts_for_main_chat_budget(step, {"decision_card_tool": decision_tool}) is not exempt
    assert "up to 6 tool steps" in harness.CORE_RULES
    assert "`present_options` does not count" in harness.CORE_RULES


def test_api_main_chat_keeps_decision_card_on_final_round(isolated_env, monkeypatch):
    _chat_message(1)
    with storage.database() as db:
        turn = storage.fetch_turn(db, 1)
    seen = []
    args = {"body": "Review complete.", "question": "What next?", "options": [
        {"label": "Continue"}, {"label": "Stop"},
    ]}

    def stream(provider, model, messages, tools, effort, **kwargs):
        seen.append({schema["function"]["name"] for schema in tools or []})
        if len(seen) < agent.MAX_TOOL_ROUNDS:
            yield {"round_end": {"tool_calls": [], "tool_errors": [{"error": "retry"}]}}
        else:
            yield {"round_end": {"tool_calls": [{"function": {
                "name": "present_options", "arguments": json.dumps(args),
            }}]}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    result = list(agent.run_turn(turn, turn["content"], "deepseek", "test-model"))
    assert len(seen) == agent.MAX_TOOL_ROUNDS and seen[-1] == {"present_options"}
    assert result[-1]["finish"]["decision"]["status"] == "pending"


def test_p0_1_main_chat_nonblocking_code_build_test_rule_and_id37_sanitizer(isolated_env):
    static = harness.build_static_prefix()
    assert "any code edit, repo write, build, test suite" in static
    assert "immediately call `dispatch_subtask`" in static

    leaked = "构建已通过，无需重启后端。现在简洁回复用户即可。按钮样式已经修好了。"
    assert reply_sanitizer.sanitize_reply(leaked) == "按钮样式已经修好了。"


# ===========================================================================
# P0-2: Prompt Slimming + KV Cache Fix + Real Bug Fixes
# ===========================================================================


def test_p0_2_runner_catalog_block_under_350_bytes(isolated_env, monkeypatch):
    many_codex = [f"model-{i}" for i in range(35)]
    monkeypatch.setattr(
        subtasks,
        "routes",
        lambda: {
            "codex": many_codex,
            "claude": ["default"],
            "agy": ["default"],
            "deepseek": ["deepseek-chat"],
            "ollama": ["qwen2.5:14b"],
        },
    )
    block = harness._runner_catalog_block()
    assert len(block.encode("utf-8")) <= 350
    assert "codex" in block and "claude" in block


def test_p0_2_kv_cache_day_level_date_and_web_routing_preserves_static_prefix(isolated_env):
    with storage.database() as db:
        env = harness.assemble_prompt(
            db, domain="work", turn={"id": 1, "domain": "work", "content": "hi"}, text_for_model="hi"
        )
    # Day-level date (YYYY-MM-DD), no HH:MM clock tearing KV cache
    assert env.scope.startswith("Date: ")
    assert not re.search(r"\d{2}:\d{2}", env.scope)

    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "test"}],
        system_static="STATIC_RULES",
        system_dynamic="DYNAMIC_TODAY",
    )
    prepared = prepare_turn(turn, "builtin")
    assert "STATIC_RULES" in prepared.system_static
    assert "web_search" in prepared.system_static
    assert prepared.system_dynamic == "DYNAMIC_TODAY"
    assert prepared.system_prompt.index("web_search") < prepared.system_prompt.index("DYNAMIC_TODAY")


def test_p0_2_core_tools_slimming_and_claude_whitelist(isolated_env, monkeypatch):
    assert "assign_space" not in tool_schemas.CORE_TOOLS
    assert "manage_space" not in tool_schemas.CORE_TOOLS
    assert "manage_schedule" not in tool_schemas.CORE_TOOLS
    assert len(tool_schemas.CORE_TOOLS) <= 15

    dispatch_schema = next(t for t in tool_schemas.TOOLS if t["function"]["name"] == "dispatch_subtask")
    assert dispatch_schema["function"]["parameters"]["properties"]["target_provider"]["type"] == "string"
    assert "enum" not in dispatch_schema["function"]["parameters"]["properties"]["target_provider"]
    route_schema = next(t for t in tool_schemas.TOOLS if t["function"]["name"] == "manage_routing_rule")
    assert route_schema["function"]["parameters"]["properties"]["provider"]["type"] == "string"
    assert "enum" not in route_schema["function"]["parameters"]["properties"]["provider"]

    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("claude", "default", None))
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda p: False)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','评审代码','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    ok, payload, _, row = tools.execute_tool(
        "dispatch_subtask",
        {"prompt": "评审 PR", "target_provider": "claude"},
        {"id": mid, "domain": "work"},
    )
    assert ok is True
    assert row["target_provider"] == "claude"
    assert payload["target_provider"] == "claude"


def test_p0_2_run_codex_filters_commentary_phase_from_subtask_result(isolated_env, monkeypatch):
    class FakeCodexSubtask:
        name = "codex"
        native_web_search = False

        def is_configured(self):
            return True

        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent("delta", "我先查一下文件再决定怎么答…", {"message_id": "m1", "phase": "commentary"})
            yield RuntimeEvent("step", {"kind": "file_read", "status": "done", "title": "read app.py"})
            yield RuntimeEvent("delta", "这是干净的最终子任务报告。", {"message_id": "m2", "phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(config, "CODEX_BIN", "codex-fake")
    monkeypatch.setattr(runners.adapters, "get_adapter", lambda name: FakeCodexSubtask())

    async def ignore(_):
        pass

    res = asyncio.run(
        runners.run_codex(
            {"id": 1, "title": "check", "target_provider": "codex", "target_model": "default", "prompt": "check", "workdir": str(isolated_env)},
            [],
            ignore,
            asyncio.Event(),
        )
    )
    assert res.error is None
    assert res.text == "这是干净的最终子任务报告。"
    assert "我先查一下" not in res.text


# ===========================================================================
# P0-3: Persistent Native Session + Fixed Workspace + Disk Uploads
# ===========================================================================


def test_codex_mcp_streams_unphased_deltas_without_commentary(isolated_env, monkeypatch):
    class Adapter:
        name = "codex"
        supports_mcp = True

        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent("delta", "internal", {"phase": "commentary", "message_id": "a"})
            yield RuntimeEvent("delta", "hello", {"message_id": "b"})
            yield RuntimeEvent("delta", " world", {"message_id": "b"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda p: Adapter())
    output = list(cli_chat.stream(
        "codex", "default", [{"role": "user", "content": "hi"}], [],
        mcp_turn_ctx={"turn": {"id": 1}, "core_tools": [], "blocked_tools": []},
    ))
    assert [e for e in output if "delta" in e] == [
        {"delta": "hello", "live": True}, {"delta": " world", "live": True},
    ]
    assert output[-1]["round_end"]["content"] == "hello world"


def test_p0_3_persistent_native_session_resume_and_invalidation(isolated_env, monkeypatch):
    seen: list[RuntimeTurn] = []

    class FakePersistAdapter:
        name = "codex"
        supports_mcp = True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            seen.append(turn)
            tid = turn.session_id or "00000000-0000-0000-0000-000000000222"
            yield RuntimeEvent("session", tid, {"resumed": bool(turn.session_id)})
            yield RuntimeEvent("delta", "ok", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda p: FakePersistAdapter())
    mcp_ctx = {"turn": {"id": 1}, "core_tools": sorted(tool_schemas.CORE_TOOLS), "blocked_tools": []}

    # Turn 1: starts fresh thread and persists thread ID
    list(cli_chat.stream("codex", "m1", [{"role": "system", "content": "S"}, {"role": "user", "content": "first"}], [], prefix_hash="h1", mcp_turn_ctx=mcp_ctx))
    assert seen[0].session_id == ""

    # Turn 2 (same model + prefix_hash): resumes thread with incremental user message + fallback_prompt
    list(
        cli_chat.stream(
            "codex",
            "m1",
            [
                {"role": "system", "content": "S"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
            [],
            prefix_hash="h1",
            mcp_turn_ctx=mcp_ctx,
        )
    )
    assert seen[1].session_id == "00000000-0000-0000-0000-000000000222"
    assert "<turn_context>" in seen[1].user_text
    assert seen[1].user_text.endswith("second")
    assert "first" in seen[1].fallback_prompt

    # Turn 3 (prefix_hash changed, e.g. behavior.md edited): automatically starts fresh thread
    list(cli_chat.stream("codex", "m1", [{"role": "system", "content": "S2"}, {"role": "user", "content": "third"}], [], prefix_hash="h2", mcp_turn_ctx=mcp_ctx))
    assert seen[2].session_id == ""


def test_p0_3_fixed_router_workspace_replaces_random_tmpdir(isolated_env):
    ws1 = config.router_workspace()
    ws2 = config.router_workspace()
    assert ws1 == ws2 == isolated_env / "router_workspace"
    assert ws1.is_dir()
    for name in ("memory", "uploads"):
        assert (ws1 / name).samefile(isolated_env / name)


def test_p0_3_attachments_persisted_to_uploads_and_exposed_in_context(isolated_env):
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    with storage.database() as db:
        mid1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily','看这张图','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        saved_path = storage.save_upload_file(mid1, "shot.png", png_bytes)
        db.execute(
            "INSERT INTO attachments(message_id, name, mime, data, file_path) VALUES (?,?,?,?,?)",
            (mid1, "shot.png", "image/png", png_bytes, saved_path),
        )
        mid2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily','用图里的角色配对','',?,0)",
            (subtasks.now(),),
        ).lastrowid

        p = Path(saved_path)
        assert p.is_file()
        _assert_private_file(p)
        assert p.read_bytes() == png_bytes

        msgs = storage.context_messages(db, "SYS", "用图里的角色配对", "daily", mid2)
        history_user = next(m["content"] for m in msgs if m["role"] == "user" and "看这张图" in m["content"])
        assert saved_path in history_user
        assert "［附件：shot.png，路径：" in history_user

        # Interrupted image turn is carried forward automatically for immediate follow-up
        assert storage.previous_interrupted_images(db, mid2) == [("image/png", png_bytes)]


# ===========================================================================
# P1-1: Subtask Inspection + Configurable Post-Subtask Router Review
# ===========================================================================


def test_p1_1_get_subtask_result_returns_steps_live_buffer_files_report_closeout(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','排查 bug','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "排查 bug", title="排查 bug", target_provider="codex")
    tid = task["id"]
    subtasks.claim()
    subtasks.record_step(
        tid,
        1,
        {"item_id": "s1", "kind": "file_edit", "status": "done", "title": "修改 backend/app.py", "summary": "已修复"},
    )
    closeout_body = (
        "已完成排查。\n\n<closeout>\n"
        "status: done\n"
        "did: 修复 bug\n"
        "verified: pytest 通过\n"
        "artifacts: backend/app.py\n"
        "next: 部署重启\n"
        "</closeout>"
    )
    _finish_claimed(tid, "done", closeout_body, None, 100, {"exit_code": 0})

    ok, payload, _, _ = tools.execute_tool(
        "get_subtask_result",
        {"subtask_id": tid, "include_steps": True, "tail_live_chars": 1000},
        {"id": mid, "_known_tasks": {tid}},
    )
    assert ok is True
    sub = payload["subtask"]
    assert len(sub["steps"]) >= 1
    assert sub["steps"][-1]["kind"] == "file_edit"
    assert "backend/app.py" in sub["files_touched"]
    assert sub["closeout"]["did"] == "修复 bug"
    assert "report_path" in sub


@pytest.mark.parametrize("scenario", ["data_migration", "compound_and_truncated", "unrecovered_shell_steps"])
def test_p1_1_clean_done_never_false_alarms_regardless_of_failed_shell_steps(
    isolated_env, monkeypatch, scenario
):
    """A clean structured delivery (task=done, closeout=done, no risk/verification failure/next)
    must never trigger review warnings, decision cards, or attention notifications, even when
    intermediate shell steps failed (including compound && commands or truncated quotes).
    """
    delivered = []
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: delivered.append((event, data)))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','交付任务','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "交付任务", title="交付任务", target_provider="codex")
    tid = task["id"]
    subtasks.claim()

    if scenario == "data_migration":
        steps = [
            step_summary.summarize_step("command", {"id": "s1", "command": 'sqlite3 app.db "SELECT count(*) FROM missing_tbl"', "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "s2", "command": "python scripts/migrate_records.py", "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "s3", "command": "ss -tlnp | grep :8000", "exit_code": 1}, status="done"),
        ]
    elif scenario == "compound_and_truncated":
        long_pattern = "|".join(f"tok_{i:02d}" for i in range(18)) + "|sync|_chat_handler"
        steps = [
            step_summary.summarize_step("command", {"id": "c1", "command": "cd frontend && npm run build && .venv/bin/pytest -q", "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "c2", "command": f'rg -n "{long_pattern}" backend/', "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "c3", "command": "git push origin main", "exit_code": 128}, status="done"),
        ]
    else:
        steps = [
            step_summary.summarize_step("command", {"id": "u1", "command": ".venv/bin/pytest -q", "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "u2", "command": ".venv/bin/ruff check backend", "exit_code": 1}, status="done"),
            step_summary.summarize_step("command", {"id": "u3", "command": "npm run build", "exit_code": 2}, status="done"),
        ]

    for st in steps:
        subtasks.record_step(tid, 1, st)

    body = (
        "改动已完成并通过最终校验。\n\n<closeout>\n"
        "status: done\n"
        "answer: 已完成全部改动并通过最终验证。\n"
        "verified: pytest 全部通过；npm run build 成功\n"
        "</closeout>"
    )
    _finish_claimed(tid, "done", body, None, 100, {"exit_code": 0})

    cb_mid = subtasks.detail(tid)["result_message_id"]
    [(event, data)] = delivered
    assert event == "subtask.completed"
    assert data["needs_attention"] is False
    assert data["attention_reason"] == ""
    assert subtask_review.review_subtask(tid, cb_mid, use_llm=False) is None
    with storage.database() as db:
        row = db.execute("SELECT reply, decision FROM messages WHERE id=?", (cb_mid,)).fetchone()
    assert "主控验收提示" not in row["reply"]
    assert row["decision"] is None


@pytest.mark.parametrize(
    ("status", "cstatus", "verified", "next_step", "expected_label", "expected_prompt_sub"),
    [
        ("done", "done", "pytest 全部通过", "", None, ""),
        ("done", "done", "pytest 全部通过", "重启后端服务", "重启后端服务", "子任务已交付，是否继续推进下一步？"),
        ("done", "partial", "pytest 通过", "", None, ""),
        ("done", "partial", "", "核验实机同步", "核验实机同步", "尚有收尾项待确认"),
        ("done", "done", "pytest 12 passed, 1 failed", "", "核查验证失败并修复", "交付验证未通过"),
        ("done", "done", "pytest 12 passed, 1 failed", "修复测试并重跑", "核查验证失败并修复", "交付验证未通过"),
        ("done", "partial", "`npm run build` 退出码 1", "", "核查验证失败并修复", "交付验证未通过"),
        ("done", "blocked", "", "", "重试该子任务", "未顺利完成"),
        ("done", "failed", "", "", "重试该子任务", "未顺利完成"),
        ("failed", "", "", "", "用当前模型重试任务", ""),
    ],
)
def test_p1_1_review_and_notification_agree(
    isolated_env,
    monkeypatch,
    status,
    cstatus,
    verified,
    next_step,
    expected_label,
    expected_prompt_sub,
):
    events_seen = []
    monkeypatch.setattr(organizer, "submit", lambda _: None)
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: events_seen.append((event, data)))
    # A review model must not inject options or warning text outside the structured contract.
    monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])
    llm_payloads = []

    def mock_complete(messages, **kwargs):
        llm_payloads.append(json.loads(messages[1]["content"]))
        return {
            "reply": "已验收。",
            "options": [{"label": "不应被采用的模型选项", "recommended": True}],
        }

    monkeypatch.setattr(aux_llm, "complete", mock_complete)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','准备发布','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "准备发布", title="准备发布", target_provider="codex")
    tid = task["id"]
    subtasks.claim()
    # Even if an intermediate command failed, only the structured closeout/task status governs review.
    subtasks.record_step(tid, 1, {
        "item_id": "cmd1", "kind": "command", "status": "failed", "title": "npm run build", "summary": "exit code 1",
    })
    body = (
        "代码已提交。\n\n<closeout>\n"
        f"status: {cstatus}\nanswer: 代码已提交。\nverified: {verified}\nnext: {next_step}\n"
        "</closeout>"
    ) if cstatus else None
    _finish_claimed(tid, status, body, "runner failed" if status == "failed" else None)
    [(event, data)] = events_seen
    cb_mid = subtasks.detail(tid)["result_message_id"]
    review = subtask_review.review_subtask(tid, cb_mid)
    with storage.database() as db:
        row = db.execute("SELECT reply, quoted_text, decision FROM messages WHERE id=?", (cb_mid,)).fetchone()

    assert "主控验收提示" not in row["reply"]
    if status == "failed":
        assert event == "subtask.failed"
        assert review is None  # The failure card was already delivered; polish made no changes.
        assert llm_payloads and len(llm_payloads[0]["failed_steps"]) == 1
        assert json.loads(row["decision"])["questions"][0]["options"][0]["label"].startswith(expected_label)
        return

    assert event == "subtask.completed"
    assert data["needs_attention"] is bool(expected_label)
    if cstatus == "partial":
        assert row["quoted_text"].startswith("后台任务部分完成 ·")
    if not expected_label:
        assert len(llm_payloads) == 1
        assert review is None
        assert not row["decision"]
        assert not data["attention_reason"]
        return

    assert review is not None
    assert "已验收。" not in row["reply"]
    question = json.loads(row["decision"])["questions"][0]
    labels = [opt["label"] for opt in question["options"]]
    assert labels[0] == expected_label
    assert expected_prompt_sub in question["prompt"]
    assert "不应被采用的模型选项" not in labels
    if cstatus == "done" and next_step and expected_label == next_step:
        # Clean done + closeout.next should not attach failed_steps to LLM context or emit abnormal warnings.
        assert llm_payloads and llm_payloads[0]["failed_steps"] == []
        assert data["attention_reason"] == next_step
    elif expected_label == "核查验证失败并修复":
        if next_step:
            assert labels == ["核查验证失败并修复", next_step]
        assert data["attention_reason"]
    else:
        assert data["attention_reason"] == expected_label


@pytest.mark.parametrize(
    ("risk_text", "expect_attention"),
    [
        ("存在 3 条历史数据异常需人工复核", False),
        ("验证未通过：索引结果不一致", True),
        ("仅 /tmp/work 临时目录未清理", False),
    ],
)
def test_p1_1_callback_attention_and_review_consistent_on_closeout_risk(
    isolated_env, monkeypatch, risk_text, expect_attention
):
    delivered = []
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: delivered.append((event, data)))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','核对数据','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "核对数据", title="核对数据", target_provider="codex")
    tid = task["id"]
    subtasks.claim()

    body = (
        "核对完成。\n\n<closeout>\n"
        "status: done\n"
        "answer: 已完成全量数据核对。\n"
        f"risk: {risk_text}\n"
        "</closeout>"
    )
    _finish_claimed(tid, "done", body, None, 60, {"exit_code": 0})
    cb_mid = subtasks.detail(tid)["result_message_id"]
    [(event, data)] = delivered
    assert event == "subtask.completed"
    assert data["needs_attention"] is expect_attention

    review = subtask_review.review_subtask(tid, cb_mid, use_llm=False)
    with storage.database() as db:
        row = db.execute("SELECT reply, decision FROM messages WHERE id=?", (cb_mid,)).fetchone()
    assert "主控验收提示" not in row["reply"]
    if expect_attention:
        assert data["attention_reason"] == risk_text
        assert f"**交付风险**：{risk_text}" in row["reply"]
        assert review and row["decision"]
    else:
        assert data["attention_reason"] == ""
        assert review is None


@pytest.mark.parametrize(
    "ambiguous_next",
    [
        # Real-world reproduction (#73 -> MSG #262 -> MSG #263)
        "确认是否直接将 feat/morning-briefing-feed 合入 main 并发布上线，或先补修上述 P2 项",
        # Chinese meta-confirmation / meta-decision phrasing
        "确认是否合并分支到 main",
        "决定是否开启灰度发布",
        "选择是否保留旧接口",
        "询问用户下一步需求",
        "由用户决定发布时间",
        "与用户确认发布窗口",
        "请确认是否上线",
        "请决定采用方案 A 还是方案 B",
        "待确认上线窗口",
        "上线窗口待确认",
        "合并前确认是否合入 main",
        "核对日志并决定是否回滚",
        # English meta-confirmation / meta-decision phrasing
        "confirm whether to merge PR #42",
        "Confirm if we should deploy now",
        "decide whether to keep legacy API",
        "Decide between option A and option B",
        "ask user before pushing to main",
        "choose whether to backfill historical rows",
        "awaiting user confirmation for release",
        # Interrogative forms (ZH & EN)
        "是否直接合入 main？",
        "要不要先修复 P2 问题?",
        "需不需要重启后端服务",
        "能否先发布灰度环境",
        "whether to merge feat/x into main",
        "should we deploy to production",
        "Deploy to staging now?",
        # Mutually exclusive multi-branch expressions packed into one option (ZH & EN)
        "合入 main 并发布上线，或先补修上述 P2 项",
        "直接上线，或者先观察 24 小时",
        "合入 main 还是先修 P2",
        "合入还是不合入",
        "要么立即回滚，要么热修复",
        "先修复单测或直接跳过",
        "发布上线或回滚",
        "合并分支或保留在当前分支",
        "合入 main；或先修复 P2",
        "方案 A 或方案 B",
        "merge to main, or fix the P2 items first",
        "Deploy to staging or wait for QA sign-off",
        "Either rollback now or patch forward",
        "Merge PR now or postpone until tomorrow",
        "Run full suite or skip slow tests",
        "Option A or Option B",
        "Deploy now or not",
    ],
)
def test_p1_1_review_filters_meta_confirmation_questions_and_multibranch_next(ambiguous_next):
    """Decision card buttons must be single concrete executable actions, never meta-questions or A-or-B hybrids."""
    assert subtask_review._action_label(ambiguous_next) == ""
    assert subtask_review._extract_actions({"next": ambiguous_next}) == []
    assert subtask_review._default_options({"status": "done"}, {"status": "done", "next": ambiguous_next}) is None


@pytest.mark.parametrize(
    "actionable_next",
    [
        "合并分支并发布上线",
        "修复超时或直接重试网关",
        "检查权限或仅读接口",
        "打开日志排查报告里的报错细节",
        "查看完整报告并确认",
        "Evaluate whether to migrate to PostgreSQL",
        "Check whether Redis is reachable",
        "评估是否升级到 Python 3.12",
        "check whether staging is ready",
        "判断是否需要重构认证模块",
        "评估是否升级依赖版本",
        "修复 3 项 P2 建议",
        "运行全量回归测试",
        "Deploy to staging",
        "重启后端服务",
        "核验实机同步",
        "实现 Bearer Token 鉴权",
        "支持 HTTP/2 或 HTTP/3 协议",
        "兼容 JSON 或 YAML 配置",
        "修复登录或注册超时问题",
        "验证失败或回滚逻辑",
        "更新待确认订单状态",
        "Support JSON or YAML input",
        "Fix retry or rollback logic",
        "Clean stale cache or temp files",
    ],
)
def test_p1_1_review_preserves_concrete_single_actions_without_false_positives(actionable_next):
    """Concrete single-action next steps (including unambiguous technical 'or' nouns) must remain intact."""
    assert subtask_review._action_label(actionable_next) == actionable_next
    opts = subtask_review._default_options({"status": "done"}, {"status": "done", "next": actionable_next})
    assert opts is not None
    assert opts[1] == [{"label": actionable_next, "recommended": True}]


def test_p1_1_review_splits_distinct_next_actions_into_separate_buttons():
    """Multiple concrete actions separated by semicolon/newline become separate direct-execution buttons."""
    closeout_data = {
        "status": "done",
        "next": "合并 feat/morning-briefing-feed 到 main 并发布上线；修复 3 项 P2 建议",
    }
    opts = subtask_review._default_options({"status": "done"}, closeout_data)
    assert opts is not None
    assert opts[1] == [
        {"label": "合并 feat/morning-briefing-feed 到 main 并发布上线", "recommended": True},
        {"label": "修复 3 项 P2 建议", "recommended": False},
    ]


def test_p1_1_partial_without_actions_skips_empty_decision_card(isolated_env, monkeypatch):
    """A partial closeout with empty next (and no risk) must not emit an empty '检查收尾状态' card."""
    delivered = []
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: delivered.append((event, data)))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('stock','深度财报研报','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "stock", "深度财报研报", title="深度财报研报", target_provider="codex")
    tid = task["id"]
    subtasks.claim()

    body = (
        "深度研报已整理完毕。\n\n<closeout>\n"
        "status: partial\n"
        "answer: 营收同比增长 58%，HBM3E 产能已售罄，估值测算区间 135-160 美元。\n"
        "did: 汇总财报与估值测算\n"
        "verified: 公开财报数据交叉核对通过\n"
        "</closeout>"
    )
    _finish_claimed(tid, "done", body, None, 80, {"exit_code": 0})
    cb_mid = subtasks.detail(tid)["result_message_id"]

    [(event, data)] = delivered
    assert event == "subtask.completed"
    assert data["closeout_status"] == "partial"
    assert data["needs_attention"] is False
    assert data["attention_reason"] == ""

    assert subtask_review._default_options({"status": "done"}, {"status": "partial"}) is None
    assert subtask_review.review_subtask(tid, cb_mid, use_llm=False) is None
    with storage.database() as db:
        msg = db.execute("SELECT reply, decision FROM messages WHERE id=?", (cb_mid,)).fetchone()
    assert "**部分完成**" in msg["reply"]
    assert msg["decision"] is None

    # When concrete actions ARE present on partial, up to 2 options are emitted.
    partial_with_actions = {
        "status": "partial",
        "next": "补采下季度指引口径；补充同业毛利率对比；第三条截断",
    }
    opts = subtask_review._default_options({"status": "done"}, partial_with_actions)
    assert opts is not None
    assert "尚有收尾项待确认" in opts[0]
    assert opts[1] == [
        {"label": "补采下季度指引口径", "recommended": True},
        {"label": "补充同业毛利率对比", "recommended": False},
    ]


def test_p1_1_callback_attention_and_review_consistent_when_next_is_filtered_meta_question(
    isolated_env, monkeypatch
):
    """When closeout.next only contains a meta-confirmation/A-or-B prompt, both callback attention and review stay quiet."""
    delivered = []
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: delivered.append((event, data)))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','发布评审','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "发布评审", title="发布评审", target_provider="codex")
    tid = task["id"]
    subtasks.claim()

    meta_next = "确认是否直接将 feat/morning-briefing-feed 合入 main 并发布上线，或先补修上述 P2 项"
    body = (
        "已完成分支核验与 P2 梳理。\n\n<closeout>\n"
        "status: done\n"
        "answer: 分支功能与回归测试全部通过，另梳理出 3 项非阻塞 P2 建议。\n"
        "verified: pytest 全部通过\n"
        f"next: {meta_next}\n"
        "</closeout>"
    )
    _finish_claimed(tid, "done", body, None, 80, {"exit_code": 0})
    cb_mid = subtasks.detail(tid)["result_message_id"]

    [(event, data)] = delivered
    assert event == "subtask.completed"
    assert data["needs_attention"] is False
    assert data["attention_reason"] == ""

    with storage.database() as db:
        row_task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert (
            subtask_review.callback_attention_reason(
                db, row_task, {"status": "done", "next": meta_next}, review_callback=True
            )
            == ""
        )

    assert subtask_review.review_subtask(tid, cb_mid, use_llm=False) is None
    with storage.database() as db:
        msg = db.execute("SELECT decision FROM messages WHERE id=?", (cb_mid,)).fetchone()
    assert msg["decision"] is None


def test_p1_1_post_subtask_review_respects_off_setting(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    storage.set_settings({"post_subtask_review": "off"})
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','task','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "task", title="task", target_provider="codex")
    subtasks.claim()
    _finish_claimed(task["id"], "failed", None, "boom", 10, {})
    cb_mid = subtasks.detail(task["id"])["result_message_id"]
    assert subtask_review.review_subtask(task["id"], cb_mid, use_llm=False) is None


# ===========================================================================
# P1-2: Pointer-Based Layered Memory
# ===========================================================================


def test_p1_2_harness_uses_space_topics_and_live_sql_active_ledger(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    stamp = subtasks.now()
    with storage.database() as db:
        db.execute(
            """INSERT INTO space_topics(space_slug, slug, title, progress, status, created_at, updated_at, last_activity_at)
               VALUES ('work', 'harness-v3', 'Harness 架构升级', '正在推进 P1 记忆改造', 'active', ?, ?, ?)""",
            (stamp, stamp, stamp),
        )
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily','继续啊 又断了','ok',?,0)",
            (stamp,),
        ).lastrowid
        todo_mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived,filed,system_record) VALUES ('work','提交周报','已加入待办。',?,1,1,1)",
            (stamp,),
        ).lastrowid
        db.execute("INSERT INTO tasks(source_msg_id, status) VALUES (?, 'todo')", (todo_mid,))
        db.execute(
            """INSERT INTO decision_echoes(message_id, space_slug, decision_quote, due_date, status, created_at)
               VALUES (?, 'work', '复盘新缓存策略效果', date('now', 'localtime', '+2 days'), 'pending', ?)""",
            (m1, stamp),
        )
    subtasks.enqueue_for_message(m1, "work", "调研 MCP", title="调研 MCP", target_provider="codex")

    with storage.database() as db:
        env = harness.assemble_prompt(
            db, domain="work", turn={"id": todo_mid + 1, "domain": "work", "content": "进度如何"}, text_for_model="进度如何"
        )
    dyn = env.dynamic_suffix
    assert "Harness 架构升级" in dyn
    assert "正在推进 P1 记忆改造" in dyn
    assert "继续啊 又断了" not in dyn  # Noisy fragment topic is gone!
    assert "Open items (live)" in dyn
    assert "调研 MCP" in dyn
    assert "提交周报" in dyn
    assert "复盘新缓存策略效果" in dyn


def test_p1_2_compaction_and_context_strip_ghost_subtasks(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    stamp = subtasks.now()
    with storage.database() as db:
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','继续调研','收到',?,1)",
            (stamp,),
        ).lastrowid
    task = subtasks.enqueue_for_message(m1, "work", "旧任务", title="已取消的幽灵任务", target_provider="codex")
    subtasks.cancel(task["id"])

    with storage.database() as db:
        rows = db.execute("SELECT * FROM messages WHERE id=?", (m1,)).fetchall()
        summary = compaction._deterministic_summary(db, "", rows, "")
        assert "未完事项与待跟进" not in summary
        assert "已取消的幽灵任务" not in summary

        # Legacy persisted summary with ghost section is stripped on read
        legacy = "### 关键事实与已确认信息\n- 已确认方案 A\n\n### 未完事项与待跟进\n- 进行中子任务 #3：幽灵任务"
        db.execute(
            """INSERT INTO session_compactions(upto_message_id, source_count, char_count_before, summary, mode, created_at)
               VALUES (?, 1, 100, ?, 'manual', ?)""",
            (m1, legacy, stamp),
        )
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','新问题','',?,0)",
            (stamp,),
        ).lastrowid
        msgs = storage.context_messages(db, "SYS", "新问题", "work", m2, include_subtasks=False)
        assert "已确认方案 A" in msgs[0]["content"]
        assert "幽灵任务" not in msgs[0]["content"]


def test_p1_2_short_deictic_query_expands_wiki_recall_and_exports_notes_index(isolated_env):
    stamp = subtasks.now()
    with storage.database() as db:
        wiki.compile_to_wiki(
            db,
            space_slug="stock",
            title="长桥 CLI 接入笔记",
            content="使用长桥 OpenAPI 查询港美股实时报价与历史 K 线。",
            offline=True,
        )
    notes_index = isolated_env / "memory" / "notes" / "index.md"
    assert notes_index.is_file()
    idx_text = notes_index.read_text(encoding="utf-8")
    assert "长桥 CLI 接入笔记" in idx_text
    assert "../wiki/stock/" in idx_text

    with storage.database() as db:
        db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('stock','长桥 CLI 怎么查港股报价','已查',?,1)",
            (stamp,),
        )
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('stock','继续分析','',?,0)",
            (stamp,),
        ).lastrowid
        env = harness.assemble_prompt(
            db, domain="stock", turn={"id": m2, "domain": "stock", "content": "继续分析"}, text_for_model="继续分析"
        )
        assert "长桥 CLI 接入笔记" in env.dynamic_suffix


def test_p1_2_system_record_todos_excluded_from_dialogue_context(isolated_env):
    with storage.database() as db:
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily','提醒我周五买高铁票','好的',?,1)",
            (subtasks.now(),),
        ).lastrowid
    ok, _, _, _ = tools.execute_tool(
        "manage_todo",
        {"action": "create", "content": "周五买高铁票"},
        {"id": m1, "domain": "daily"},
    )
    assert ok is True

    with storage.database() as db:
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily','还有别的事吗','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        msgs = storage.context_messages(db, "SYS", "还有别的事吗", "daily", m2, include_subtasks=False)
        assistant_replies = [m["content"] for m in msgs if m["role"] == "assistant"]
        assert "已加入待办。" not in assistant_replies


# ===========================================================================
# P1-3: True Streaming TTFT & Post-Write Verification
# ===========================================================================


def test_p1_3_true_streaming_emits_live_deltas_before_finish_and_post_verifies_writes(isolated_env):
    from backend import app as web_app

    def fake_live_run(prompt):
        yield {"delta": "已为你", "live": True}
        yield {"delta": "已加入待办。", "live": True}
        yield {"finish": {"reply": "已为你已加入待办。", "tool_calls": []}}

    emitted = list(web_app.guarded_stream(fake_live_run, "帮我加待办"))
    # First events MUST be live deltas BEFORE finish (true streaming TTFT!)
    assert emitted[0] == {"delta": "已为你", "live": True}
    assert emitted[1] == {"delta": "已加入待办。", "live": True}
    # Deterministic post-write verification appends warning suffix since no write tool ran
    assert "系统核验提示" in emitted[2]["delta"]
    assert emitted[-1]["finish"]["streamed_live"] is True
    assert "系统核验提示" in emitted[-1]["finish"]["reply"]


# ===========================================================================
# P2-1: Subtask DAG (depends_on) & Two-Stage Watchdog
# ===========================================================================


def test_p2_1_subtask_dag_serial_execution_and_upstream_closeout_injection(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','并行调研再汇总','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    task_a = subtasks.enqueue_for_message(mid, "work", "调研方案 A", title="调研 A", target_provider="codex")
    task_b = subtasks.enqueue_for_message(mid, "work", "调研方案 B", title="调研 B", target_provider="codex")
    task_c = subtasks.enqueue_for_message(
        mid,
        "work",
        "综合 A 和 B 产出对比报告",
        title="汇总 C",
        target_provider="codex",
        depends_on=[task_a["id"], task_b["id"]],
    )

    # First two claims pick A and B; third claim returns None because C waits on A & B
    c1 = subtasks.claim()
    c2 = subtasks.claim()
    assert {c1["id"], c2["id"]} == {task_a["id"], task_b["id"]}
    assert subtasks.claim() is None

    # Finish A only -> C still waits on B
    _finish_claimed(
        task_a["id"],
        "done",
        "方案 A 报告。\n<closeout>\nstatus: done\ndid: 完成方案A成本测算\nartifacts: a.md\n</closeout>",
        None,
        50,
        {},
    )
    assert subtasks.claim() is None

    # Finish B -> C becomes claimable and gets upstream closeout digest injected!
    _finish_claimed(
        task_b["id"],
        "done",
        "方案 B 报告。\n<closeout>\nstatus: done\ndid: 完成方案B性能基准\nartifacts: b.md\n</closeout>",
        None,
        60,
        {},
    )
    c3 = subtasks.claim()
    assert c3 is not None and c3["id"] == task_c["id"]

    with storage.database() as db:
        msgs = subtasks.task_messages(db, c3)
    sys_msg = msgs[0]["content"]
    assert "前置依赖子任务交付摘要" in sys_msg
    assert "完成方案A成本测算" in sys_msg
    assert "完成方案B性能基准" in sys_msg


def test_p2_1_subtask_dag_on_dep_fail_policies(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','dag fail test','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    up = subtasks.enqueue_for_message(mid, "work", "上游", title="上游", target_provider="codex")
    down_fail = subtasks.enqueue_for_message(mid, "work", "下游fail", title="下游fail", target_provider="codex", depends_on=[up["id"]], on_dep_fail="fail")
    down_skip = subtasks.enqueue_for_message(mid, "work", "下游skip", title="下游skip", target_provider="codex", depends_on=[up["id"]], on_dep_fail="skip")
    down_cont = subtasks.enqueue_for_message(mid, "work", "下游cont", title="下游cont", target_provider="codex", depends_on=[up["id"]], on_dep_fail="continue")

    claimed_up = subtasks.claim()
    assert claimed_up["id"] == up["id"]
    _finish_claimed(up["id"], "failed", None, "上游异常", 10, {})

    claimed_next = subtasks.claim()
    assert claimed_next is not None and claimed_next["id"] == down_cont["id"]
    assert subtasks.detail(down_fail["id"])["status"] == "failed"
    assert subtasks.detail(down_skip["id"])["status"] == "cancelled"


def test_p2_1_two_stage_watchdog_180s_warning_and_fallback_chain(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["default"], "claude": ["default"], "deepseek": ["deepseek-chat"]})
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda p: False)
    (isolated_env / "config.toml").write_text('[subtasks]\nfallback_chain = ["claude", "deepseek"]\n', encoding="utf-8")
    assert subtasks.next_fallback_provider("codex") == "claude"
    assert subtasks.next_fallback_provider("claude") == "deepseek"

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','watchdog','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    subtasks.enqueue_for_message(mid, "work", "long job", title="长任务", target_provider="codex")
    claimed = subtasks.claim()
    published: list[tuple[str, int | None]] = []
    orig_pub = events.publish
    monkeypatch.setattr(events, "publish", lambda kind, subject=None: (published.append((kind, subject)), orig_pub(kind, subject)))

    async def fake_run_subtask(t, msgs, on_progress, cancel_event, *args, **kwargs):
        with storage.database() as db:
            db.execute("UPDATE subtasks SET last_activity_at='original' WHERE id=?", (t["id"],))
        subtasks.record_step(t["id"], t["attempt"], {"kind": "file_read", "title": "Read code"}, activity=False)
        await t["_on_idle"](120.0)
        await t["_on_idle"](185.0)
        await t["_on_idle"](245.0)
        await t["_on_idle"](305.0)
        assert subtasks.detail(t["id"])["last_activity_at"] == "original"
        await on_progress("The model resumed")
        await t["_on_idle"](185.0)
        await t["_on_idle"](245.0)
        return runners.RunnerResult(text="recovered ok", tokens=10, meta={})

    monkeypatch.setattr(subtasks.runners, "run_subtask", fake_run_subtask)
    asyncio.run(subtasks.execute(claimed))

    assert published.count(("subtask_stalled_warning", claimed["id"])) == 2
    steps = subtasks.execution(claimed["id"])["steps"]
    warnings = [s for s in steps if s["kind"] == "watchdog"]
    assert len(warnings) == 2
    assert all(s["summary"].partition("最近步骤：")[2] == "Read code" for s in warnings)


# ===========================================================================
# P2-2: Subtask <closeout> Auto-Wiki Compilation via generic aux_llm
# ===========================================================================


def test_p2_2_subtask_closeout_auto_compiles_into_wiki_via_aux_llm(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','调研 sqlite WAL','',?,1)",
            (subtasks.now(),),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, "work", "调研 sqlite WAL", title="SQLite WAL 调研", target_provider="codex")
    subtasks.claim()
    _finish_claimed(
        task["id"],
        "done",
        (
            "已完成 SQLite WAL 并发读写调研。\n\n<closeout>\n"
            "status: done\n"
            "did: 验证 WAL 模式下并发读不阻塞写\n"
            "verified: 压测通过\n"
            "artifacts: bench.py\n"
            "pitfalls: 短事务写锁需设 busy_timeout\n"
            "</closeout>"
        ),
        None,
        80,
        {},
    )

    monkeypatch.setattr(
        aux_llm,
        "complete",
        lambda *a, **kw: {
            "should_save": True,
            "title": "SQLite WAL 并发实践",
            "entities": ["SQLite", "WAL"],
            "conclusion": "开启 WAL 模式可让读操作与单写并发进行，显著降低主线程延迟。",
            "discipline_rule": "所有写连接必须设置 timeout>=15s 并保持事务短小。",
        },
    )

    page = organizer.compile_subtask_closeout_to_wiki(task["id"])
    assert page is not None
    with storage.database() as db:
        hits = wiki_engine.search_wiki(db, "SQLite WAL", space=None, limit=4)
    assert any(h["title"] == "SQLite WAL 并发实践" for h in hits)
    assert "SQLite WAL 并发实践" in (isolated_env / "memory" / "notes" / "index.md").read_text(encoding="utf-8")


# ===========================================================================
# P2-3: Harness Telemetry Health Metrics
# ===========================================================================


def test_p2_3_telemetry_records_harness_health_metrics(isolated_env):
    trace = telemetry.Trace()
    with telemetry.track(trace):
        trace.delta()
        telemetry.usage(
            {
                "input_tokens": 10000,
                "output_tokens": 400,
                "cached_input_tokens": 8500,
                "first_step_input_tokens": 5000,
                "first_step_cached_input_tokens": 4000,
            }
        )
        telemetry.record_harness(
            app_tool_rounds=1,
            sanitizer_hit=True,
            native_session_resumed=True,
        )
    with storage.database() as db:
        trace.save(db, "codex", "default", "ok", turn_id=1)
        rows = telemetry.summary(db)

    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "codex"
    assert row["avg_first_step_cache_ratio"] == pytest.approx(0.8, abs=1e-4)
    assert row["app_tool_rounds"] == 1
    assert row["sanitizer_hits"] == 1
    assert row["native_session_resumes"] == 1


def test_continuation_routing_preserves_static_prompt_and_tool_budgets(isolated_env):
    prefix = harness.build_static_prefix(behavior="")
    assert harness.CORE_RULES in prefix
    # Baseline CORE_RULES is 2230 chars; continuation routing may add at most 72.
    assert len(harness.CORE_RULES) <= 2302
    routing = next(line for line in prefix.splitlines() if line.startswith("- Chain dependencies"))
    assert all(term in routing for term in (
        "schedule_continuation", "authorized multi-step", "all_succeeded", "fan-in synthesis",
        "single checks awaiting next-step approval", "callback review cards",
    ))
    schema = next(entry["function"] for entry in tool_schemas.TOOLS if entry["function"]["name"] == "schedule_continuation")
    description = schema["description"]
    # Baseline is 113 chars; allow at most 45 for the fan-in clarification.
    assert len(description) <= 158
    assert all(term in description for term in ("authorized follow-up", "call present_options", "Never exceed scope"))
