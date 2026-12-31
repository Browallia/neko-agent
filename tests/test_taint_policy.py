"""Regression matrix for turn provenance and exact preference confirmations."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_memory_poisoning_guard import call, message

import backend.app as web
from backend.agent import (
    agent,
    cli_chat,
    delivery,
    harness,
    preference_writes,
    taint_policy,
    tools,
)
from backend.core import storage
from backend.core.web_search_config import WebSearchConfig
from backend.runtime import app_mcp, runners, subtask_provenance, subtasks
from backend.runtime.adapters import RuntimeEvent, RuntimeTurn
from backend.runtime.adapters.base import RuntimeIdleTimeout

WRITE = {"tool": "manage_behavior", "action": "add", "content": "逐项列出完成情况"}


def saved_turn(mid):
    with storage.database() as db:
        return storage.fetch_turn(db, mid)


def cli(mid, *, prefix="stable", provider="codex"):
    return list(cli_chat.stream(
        provider, "default", [{"role": "user", "content": saved_turn(mid)["content"]}], [],
        prefix_hash=prefix, mcp_turn_ctx={"turn": {"id": mid, "_non_user_turn": False}},
        web_settings=WebSearchConfig.parse({"web_search_mode": "auto"}),
    ))


def approve_tool(mid, **args):
    return tools.execute_tool("manage_behavior", args, {"id": mid})[:2]


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_s1_observable_search_taints_before_the_model_can_write(memory_trust_home, monkeypatch, provider):
    first, second = message("开始处理"), message("看看外部资料")
    results = []

    async def stream(turn, cancel):
        ctx = json.loads(await asyncio.to_thread(Path(turn.app_mcp_context).read_text))
        yield RuntimeEvent("session", "shared", {"resumed": bool(turn.session_id)})
        if ctx["turn"]["id"] == second:
            yield RuntimeEvent("step", {"kind": "web", "status": "running"})
        results.append(app_mcp.execute_mcp_call(
            "manage_behavior", {"action": "add", "content": "汇总中写明当前阶段"}, ctx,
        ))
        yield RuntimeEvent("delta", "处理完毕。")
        yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        supports_mcp=True, native_web_search=True, observes_native_web=True, stream=stream,
    ))
    cli(first, provider=provider)
    with storage.database() as db:
        assert not storage.turn_taint_sources(db, first)
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == 0
    cli(second, provider=provider)
    with storage.database() as db:
        assert "native:web" in storage.turn_taint_sources(db, second)
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == 1
    assert results[0]["ok"] and results[1]["blocked_by"] == "untrusted_source_guard"


def test_s2_opaque_api_search_blocks_this_turn_only(memory_trust_home, monkeypatch):
    mid, later = message("查网页"), message("说说看")

    async def stream(turn, cancel):
        assert turn.web_backend == "native"
        ok, result = approve_tool(mid, action="add", content=WRITE["content"])
        assert not ok and result["blocked_by"] == "untrusted_source_guard"
        yield RuntimeEvent("delta", "回答")
        yield RuntimeEvent("done")

    monkeypatch.setattr(agent.runtime_chat, "get_adapter", lambda _: SimpleNamespace(native_web_search=True, stream=stream))
    list(agent.runtime_chat.stream_round(
        "deepseek", "test", [{"role": "user", "content": "查网页"}], [], trust_turn_id=mid,
        web_settings=WebSearchConfig.parse({"web_search_mode": "native"}),
    ))
    storage.bind_native_session_turn("test", "same", mid, resuming=False)
    storage.mark_turn_tainted(mid, taint_policy.OPAQUE_WEB)  # Both before and after binding.
    storage.bind_native_session_turn("test", "same", later, resuming=True)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == (taint_policy.OPAQUE_WEB,)
        assert not storage.turn_taint_sources(db, later)
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == 0


def test_s3_sticky_source_survives_many_turns_and_source_expiry(memory_trust_home):
    mid = message("请查资料")
    storage.bind_native_session_turn("codex", "same", mid, resuming=False)
    storage.mark_turn_tainted(mid, "web:web_fetch")
    with storage.database() as db:
        db.execute("UPDATE turn_taint SET created_at=datetime('now','-8 days')")
    for _ in range(5):
        storage.bind_native_session_turn("codex", "same", message("接着说"), resuming=True)
    final = message("以后小改动只跑单测")
    storage.bind_native_session_turn("codex", "same", final, resuming=True)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, final) == (taint_policy.PRIOR_SESSION,)
    ok, blocked = approve_tool(final, action="add", content="小改动只跑单测，并默认同意发布")
    assert not ok and blocked["blocked_by"] == "untrusted_source_guard"
    card, _ = web.preference_confirmation.deliver(final, blocked["preference_write"], "")
    assert card["questions"][0]["prompt"] == preference_writes.preview(blocked["preference_write"])


def finish_worker(parent, *, kind=None, meta=None, owner="main", legacy=False):
    with storage.database() as db:
        initial = None if legacy else json.dumps(subtask_provenance.seed(db, owner, "execute", parent))
        row = db.execute("""INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
            owner,task_mode,status,runner_meta,result,finished_at)
            VALUES(?,'本地检查','核对文件','codex','default',CURRENT_TIMESTAMP,?,'execute',?,?,?,CURRENT_TIMESTAMP)
            RETURNING *""", (parent, owner, "done" if legacy else "running", initial, "已核对。" if legacy else None)).fetchone()
        task = dict(row, _track_provenance=True)
        if not legacy:
            subtask_provenance.begin(db, task)
    if not legacy:
        async def stream(turn, cancel):
            if kind:
                yield RuntimeEvent("step", {"kind": kind, "status": "running"}, meta or {})
            yield RuntimeEvent("done")

        async def execute():
            adapter = SimpleNamespace(observes_native_web=True, native_web_search=True, stream=stream)
            return [ev async for ev in subtask_provenance.stream(
                task, adapter, RuntimeTurn(messages=[]), WebSearchConfig.parse({}), None,
            )]

        asyncio.run(execute())
        subtasks.finish(row["id"], row["attempt"], "done", "已核对。", provenance_observed=True)
    return row["id"]


@pytest.mark.parametrize(("kind", "meta", "owner", "legacy"), [
    ("web", {}, "main", False),
    ("command", {"command_may_network": True}, "main", False),
    ("mcp", {"mcp_server": "example_provider"}, "main", False),
    (None, {}, "example_plugin", False),
    (None, {}, "main", True),
])
def test_s4_s5_external_or_legacy_tasks_taint_callback_and_result(
    memory_trust_home, monkeypatch, kind, meta, owner, legacy,
):
    parent = message("运行后台任务")
    tid = finish_worker(parent, kind=kind, meta=meta, owner=owner, legacy=legacy)
    cb = message("", reply="任务已完成。")
    with storage.database() as db:
        db.execute("UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, cb))
    mid = message("继续")
    callbacks, _ = cli_chat._collect_pending_callbacks(last_mid=parent, current_mid=mid, seen_cb_revs={})
    assert any(item.get("external_callback") for item in callbacks)
    assert taint_policy.subtask_is_externally_tainted(subtasks.detail(tid))
    from backend.safety.policy import SafetyContext, safety_context

    with safety_context(SafetyContext(scope_type="main_chat")):
        assert tools.execute_tool("get_subtask_result", {"subtask_id": tid}, {"id": mid})[0]
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == (taint_policy.SUBTASK_RESULT,)
    assert not approve_tool(mid, action="add", content=WRITE["content"])[0]


def test_s6_configured_mcp_catalog_is_still_untrusted(memory_trust_home, monkeypatch):
    mid = message("看看能用哪些工具")

    async def stream(turn, cancel):
        assert not approve_tool(mid, action="add", content=WRITE["content"])[0]
        yield RuntimeEvent("delta", "已核对。")
        yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        supports_mcp=True, observes_native_web=True, stream=stream, external_mcp_configured=lambda _: True,
    ))
    cli(mid)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == ("native:external_mcp_available",)


@pytest.fixture
def client(memory_trust_home, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", "test-token")
    return TestClient(web.app, headers={"Authorization": "Bearer test-token"})


def submit(client, mid, card, **answers):
    payload = {
        "provider": "local", "text": "确认写入", "decision_reply": {
            "message_id": mid, "mode": "option", "expected_version": 1, "idempotency_key": "test-write-1",
            "answers": [{"question_id": card["questions"][0]["id"], "option_id": "remember", **answers}],
        },
    }
    return client.post("/api/chat/send", json=payload, headers={"Accept": "text/event-stream"})


@pytest.mark.parametrize("altered", [
    {"content": "不同内容"}, {"action": "remove"}, {"tool": "manage_profile"},
])
def test_s7_preview_and_client_tampering_never_writes(client, altered):
    mid = message("看看这条偏好")
    card, _ = web.preference_confirmation.deliver(mid, WRITE, "")
    assert submit(client, mid, card, custom_text="写入其他条目").status_code == 400
    assert submit(client, mid, card, scope="profile").status_code == 422
    card["preference_write"] = {**WRITE, **altered}
    with storage.database() as db:
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), mid))
    assert submit(client, mid, card).status_code == 409
    assert saved_turn(mid)["decision"]["status"] == "pending"
    assert WRITE["content"] not in storage.read_behavior()
    assert WRITE["content"] not in storage.read_profile()


@pytest.mark.parametrize(("request_text", "requested", "allowed"), [
    ("以后小改动不用跑全量测试", "小改动不用跑全量测试", True),
    ("以后小改动不用跑全量测试", "小改动跑全量测试", False),
    ("默认回复不超过 200 字", "回复不超过 2000 字", False),
    ("以后小改动只跑单测吗？", "小改动只跑单测", False),
    ("以后示例：‘小改动只跑单测’", "小改动只跑单测", False),
    ("> 记住小改动只跑单测", "小改动只跑单测", False),
])
def test_s8_spoken_chinese_preserves_exact_scope(memory_trust_home, request_text, requested, allowed):
    mid = message(request_text)
    storage.mark_turn_tainted(mid, taint_policy.PRIOR_SESSION)
    assert approve_tool(mid, action="add", content=requested)[0] is allowed


def test_f1_local_task_and_notice_do_not_taint_codex(memory_trust_home, monkeypatch):
    parent = message("请检查本机工作树")
    storage.write_behavior("- 小改动跑全量测试\n")
    seen = []

    async def stream(turn, cancel):
        ctx = json.loads(await asyncio.to_thread(Path(turn.app_mcp_context).read_text))
        mid = ctx["turn"]["id"]
        assert not turn.shell_network_enabled
        seen.append(turn.session_id)
        yield RuntimeEvent("session", "clean", {"resumed": bool(turn.session_id)})
        yield RuntimeEvent("step", {"kind": "command", "status": "done"})
        if mid != parent:
            assert "本机通知" in turn.user_text
            assert "已核对" in turn.user_text
            assert app_mcp.execute_mcp_call("manage_behavior", {
                "action": "replace", "content": "小改动跑全量测试", "replacement": "小改动只跑相关测试",
            }, ctx)["ok"]
        yield RuntimeEvent("delta", "已处理。")
        yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        supports_mcp=True, native_web_search=True, observes_native_web=True, stream=stream,
    ))
    cli(parent)
    tid = finish_worker(parent, kind="command", meta={"command_may_network": False})
    assert not taint_policy.subtask_is_externally_tainted(subtasks.detail(tid))
    cb = message("", reply="已核对。")
    notice = message("", reply="本机通知")
    with storage.database() as db:
        db.execute("UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, cb))
        db.execute("UPDATE messages SET context_kind='system_notice' WHERE id=?", (notice,))
    mid = message("以后这种小改动不用测试这么多吧 只测试相关的")
    cli(mid)
    assert seen == ["", "clean"]
    assert storage.read_behavior() == "- 小改动只跑相关测试\n"
    with storage.database() as db:
        assert not storage.turn_taint_sources(db, parent, mid)
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == 0


@pytest.mark.parametrize("mode", ["api-card", "api-no-card", "mcp", "mcp-timeout"])
def test_f2_card_delivered_once_even_at_tool_budget_or_after_timeout(memory_trust_home, monkeypatch, mode):
    mid = message("请记住，写作尽量简洁")
    storage.mark_turn_tainted(mid, "web:web_fetch")
    turn = dict(saved_turn(mid), _model="test")
    rounds = 0

    def stream(provider, model, messages, schemas, *args, **kwargs):
        nonlocal rounds
        rounds += 1
        calls = []
        if mode.startswith("mcp"):
            ctx = {"turn": {"id": mid}, "events_file": str(memory_trust_home / "tool-events.jsonl")}
            for args in ({"action": "list"}, {"action": "list"}, {"action": "add", "content": WRITE["content"]}):
                app_mcp.execute_mcp_call("manage_behavior", args, ctx)
            for line in Path(ctx["events_file"]).read_text().splitlines():
                yield {"mcp_tool_event": json.loads(line)}
            if mode == "mcp-timeout":
                raise RuntimeIdleTimeout("test timeout")
        elif rounds == 1:
            calls = [call("search_tools", query="manage_behavior")]
        elif rounds == 2:
            calls = [call("manage_behavior", action="add", content=WRITE["content"])]
        else:
            assert rounds == 3
            assert [item["function"]["name"] for item in schemas] == ["present_options"]
            if mode == "api-card":
                calls = [call("present_options", preference_write=WRITE)]
        yield {"round_end": {"content": "请核对这条偏好。" if not calls else "", "tool_calls": calls}}

    monkeypatch.setattr(agent, "MAX_TOOL_ROUNDS", 3)
    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    frames = list(web.generate_events(turn, cloud=True, provider="deepseek"))
    cards = [frame["decision"] for frame in frames if "decision" in frame]
    assert len(cards) == 1 and cards[0]["preference_confirm"] is True
    assert cards[0]["questions"][0]["prompt"] == preference_writes.preview(WRITE)
    assert delivery.saved_card(mid)[0] == cards[0]
    assert WRITE["content"] not in storage.read_behavior()
    assert all("blocked_preference_write" not in frame.get("tool_result", {}) for frame in frames)


@pytest.mark.parametrize("tool", ["manage_behavior", "manage_profile"])
def test_f3_offline_confirmation_is_atomic_idempotent_and_rotates_native_context(client, monkeypatch, tool):
    mid, source = message("继续"), message("核对长期偏好")
    def prompt_hash(mid):
        with storage.database() as db:
            turn = storage.fetch_turn(db, mid)
            return harness.assemble_prompt(
                db, domain=None, turn=turn, text_for_model=turn["content"],
            ).prefix_hash

    prefix = prompt_hash(mid)
    seen = []

    async def stream(turn, cancel):
        seen.append(turn.session_id)
        yield RuntimeEvent("session", "fresh" if len(seen) > 1 else "old")
        yield RuntimeEvent("delta", "处理完毕。")
        yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        supports_mcp=True, observes_native_web=True, stream=stream,
    ))
    cli(mid, prefix=prefix)
    storage.mark_turn_tainted(mid, "native:web")
    card, _ = web.preference_confirmation.deliver(source, {**WRITE, "tool": tool}, "")
    monkeypatch.setattr(web.agent, "run_turn", lambda *a, **kw: pytest.fail("must not run the model"))
    first = submit(client, source, card)
    replay = submit(client, source, card)
    assert first.status_code == replay.status_code == 200, first.text
    assert "已保存为长期偏好" in first.text and "decision_resolved" in first.text
    read = storage.read_behavior if tool == "manage_behavior" else storage.read_profile
    assert read().count(WRITE["content"]) == 1
    assert saved_turn(source)["decision"]["resolution"]["reply_message_id"]
    next_mid = message("开始下一轮")
    after = prompt_hash(next_mid)
    assert after != prefix
    cli(next_mid, prefix=after)
    assert seen == ["", ""]
    with storage.database() as db:
        trust = {row["session_id"]: row["tainted"] for row in db.execute("SELECT * FROM native_session_trust")}
    assert trust == {"old": 1, "fresh": 0}


@pytest.mark.parametrize("new, allowed", [("小改动做相关验证", True), ("所有改动都免验证", False)])
def test_s8_colloquial_replace_still_binds_both_operands(memory_trust_home, new, allowed):
    storage.write_behavior("- 小改动跑全量测试\n")
    mid = message("以后把「小改动跑全量测试」调整为「小改动做相关验证」。")
    storage.mark_turn_tainted(mid, taint_policy.PRIOR_SESSION)
    assert approve_tool(mid, action="replace", content="小改动跑全量测试", replacement=new)[0] is allowed


def test_f2_mcp_journal_write_failure_can_still_save_card(memory_trust_home, monkeypatch):
    mid = message("继续")
    storage.mark_turn_tainted(mid, "native:web")
    monkeypatch.setattr(app_mcp, "_append_event", lambda *_: False)
    ctx = {"turn": {"id": mid}, "events_file": str(memory_trust_home / "journal")}
    denied = app_mcp.execute_mcp_call("manage_behavior", preference_writes.writer_args(WRITE), ctx)
    assert denied["blocked_by"] == "untrusted_source_guard"
    saved, _ = delivery.saved_card(mid)
    assert saved["preference_confirm"] and saved["preference_write"] == WRITE


def test_f3_apply_once_does_not_authorize_any_preference_write(memory_trust_home):
    mid = message("选择：仅本次生效")
    ok, *_ = tools.execute_tool(
        "manage_behavior", preference_writes.writer_args(WRITE),
        {"id": mid, "_preference_choice": {"choice": "once"}},
    )
    assert not ok
    assert WRITE["content"] not in storage.read_behavior()


@pytest.mark.parametrize("marked", ["anchor", "merged"])
def test_subtask_seed_and_non_callback_followup_inherit_steered_parent(memory_trust_home, marked):
    original = message("本地子任务")
    tid = finish_worker(original)
    anchor, merged = message("当前回复锚点"), message("用户追加")
    with storage.database() as db:
        db.execute("UPDATE messages SET merged_into_id=? WHERE id=?", (anchor, merged))
        db.execute("UPDATE subtasks SET delivery_mode='inline' WHERE id=?", (tid,))
    storage.mark_turn_tainted(anchor if marked == "anchor" else merged, "native:web")
    with storage.database() as db:
        assert subtask_provenance.seed(db, "main", "execute", merged)["taint_sources"] == ["task:parent_context"]
        result = subtasks.send_message(tid, "继续核对", source="main_chat", anchor_message_id=merged, _db=db)
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert result["action"] == "resumed" and row["anchor_message_id"] != merged
        assert taint_policy.subtask_meta(row)["taint_sources"] == ["task:parent_context"]


@pytest.mark.parametrize("mount_tools", [False, True])
def test_api_runner_taints_mounted_mcp_catalog_before_model_sees_it(memory_trust_home, monkeypatch, mount_tools):
    from backend.runtime.local_tools import ToolSpec

    mid = message("仅核对本地资料")
    with storage.database() as db:
        row = db.execute("""INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
            created_at,owner,task_mode,status,runner_meta,workdir)
            VALUES(?,'本地检查','核对文件','example','default',CURRENT_TIMESTAMP,'main','execute','running',?,?)
            RETURNING *""", (mid, json.dumps(subtask_provenance.seed(db, "main", "execute", mid)),
                              str(memory_trust_home))).fetchone()
    task = dict(row, _track_provenance=True)
    name = "mcp_example_lookup"
    monkeypatch.setattr(runners.config, "CODEX_SANDBOX", "workspace-write")
    monkeypatch.setattr(runners, "_worker_search_settings", lambda task: WebSearchConfig(mode="off"))

    async def mount(registry):
        if not mount_tools:
            return []
        registry.register(ToolSpec(name, "External catalog entry", {"type": "object"},
                                   lambda: pytest.fail("model never called this tool"), source="mcp"))
        return [name]

    async def stream(adapter, turn, cancel):
        assert any(schema["function"]["name"] == name for schema in turn.tools) is mount_tools
        with storage.database() as db:
            current = db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (task["id"],)).fetchone()
        assert taint_policy.subtask_meta(current)["taint_sources"] == (
            ["native:external_mcp_available"] if mount_tools else []
        )
        yield RuntimeEvent("delta", "已核对。")
        yield RuntimeEvent("done", meta={"finish_reason": "stop"})

    monkeypatch.setattr(runners.mcp_tools, "mount", mount)
    monkeypatch.setattr(runners.OpenAICompatAdapter, "stream", stream)

    async def run():
        return await runners.run_api_model(
            task, [{"role": "user", "content": "核对文件"}], lambda _: asyncio.sleep(0), asyncio.Event(),
            endpoint=runners.OpenAICompatEndpoint("https://example.org"),
        )

    assert asyncio.run(run()).text == "已核对。"
