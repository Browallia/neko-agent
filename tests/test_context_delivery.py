"""Offline verification of #635 delivery and bounded context work."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import app as web
from backend.agent import cli_chat, compaction, decisions, delivery, harness, tools
from backend.core import config, storage, telemetry
from backend.runtime import app_mcp, budget_guard, web_routing
from backend.runtime.adapters.base import RuntimeEvent

CARD_ARGS = {"body": "请选择下一步。", "question": "接下来做什么？", "options": ["继续验证", "先暂停"]}


@pytest.fixture
def home(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.delenv("NEKO_CONTEXT_V2", raising=False)
    init_test_db()
    return tmp_path


def new_message(content="给我一张选项卡", *, reply="", callback=None, header=None):
    with storage.database() as db:
        return db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,callback_subtask_id,quoted_text)
               VALUES (?, ?, datetime('now'), 0, ?, ?)""", (content, reply, callback, header),
        ).lastrowid


@pytest.mark.parametrize("failure_mode", ["missing_path", "path_is_directory", "writer_raises", "missing_target", "commit"])
def test_mcp_card_returns_readable_failure_and_never_replays_uncommitted_event(home, monkeypatch, failure_mode):
    mid = new_message()
    path = home / "turn-events.jsonl"
    ctx = {"turn": {"id": mid}, "events_file": str(path)}
    if failure_mode == "missing_path":
        ctx.pop("events_file")
    elif failure_mode == "path_is_directory":
        path.mkdir()
    elif failure_mode == "writer_raises":
        def fail(*args, **kwargs):
            raise OSError("private fixture path")

        monkeypatch.setattr(app_mcp, "_append_event", fail)
    elif failure_mode == "missing_target":
        ctx["turn"]["id"] = mid + 1
    elif failure_mode == "commit":
        database = storage.database

        @contextmanager
        def reject_card_commit():
            with database() as db:
                yield db
                row = db.execute("SELECT decision FROM messages WHERE id=?", (mid,)).fetchone()
                if row["decision"]:
                    raise sqlite3.OperationalError("simulated commit failure")

        monkeypatch.setattr(storage, "database", reject_card_commit)

    result = app_mcp.execute_mcp_call("present_options", CARD_ARGS, ctx)
    assert result["ok"] is False and result["delivered"] is False and result["error"]
    assert "private fixture path" not in json.dumps(result)
    assert app_mcp._mcp_result("present_options", result).isError
    assert delivery.saved_card(mid) == (None, "")
    if path.is_file():
        events, _ = cli_chat._drain_mcp_events(path, 0)
        assert not any(item.get("decision") or item["ok"] for item in events)
    with storage.database() as db:
        metric = "card_delivery_failed" if failure_mode in ("missing_target", "commit") else "card_event_write_failed"
        assert telemetry.event_summary(db)[metric] == 1


def test_chat_record_recovers_delivered_card_if_event_stream_misses_it(home, monkeypatch):
    mid = new_message()
    path = home / "turn-events.jsonl"

    def run(turn, prompt, provider, model, *, images):
        result = app_mcp.execute_mcp_call("present_options", CARD_ARGS, {"turn": turn, "events_file": str(path)})
        assert result["delivered"]
        path.unlink()  # Simulate loss of the live fast path after the durable write.
        yield {"finish": {"reply": "", "tool_calls": [], "decision": None}}

    monkeypatch.setattr(web.agent, "run_turn", run)
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    frames = list(web.generate_events(turn, False, "codex"))
    [card] = [event["decision"] for event in frames if "decision" in event]
    assert delivery.saved_card(mid) == (card, CARD_ARGS["body"])
    assert CARD_ARGS["body"] in [event["delta"] for event in frames if "delta" in event]


@pytest.mark.parametrize("reply, expected", [
    ("请你选择：\n1. 继续验证\n2. 先暂停", "card_recovered"),
    ("好的，已准备。", "card_missing"),
])
def test_explicit_card_request_is_recovered_or_reported(home, monkeypatch, reply, expected):
    mid = new_message()

    def run(*args, **kwargs):
        yield {"finish": {"reply": reply, "tool_calls": [], "decision": None}}

    monkeypatch.setattr(web.agent, "run_turn", run)
    monkeypatch.setattr(web.agent.aux_llm, "complete", lambda *_, **__: pytest.fail("unexpected auxiliary round"))
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    frames = list(web.generate_events(turn, False, "codex"))
    with storage.database() as db:
        assert telemetry.event_summary(db)[expected] == 1
    assert any("decision" in ev for ev in frames) == (expected == "card_recovered")
    if expected == "card_missing":
        assert "未能交付选项卡" in frames[-1]["delta"]
    assert not delivery.expects_card("请解释选项卡", "说明：\n1. 组成\n2. 用法")


@pytest.mark.parametrize("text", [
    "不要记住这条规则", "请记住：只限这次先独立评审", "> 请记住：先复审", "请记住刚才那条",
    "例句：\n请记住：先验证", "请记住：\"其他人说过的话\"", "Please remember only for this turn: check logs",
])
def test_memory_obligation_ignores_non_authoritative_requests(text):
    assert not delivery.memory_requests(text)


@pytest.mark.parametrize("result", ["written_on_retry", "missing", "already_exists", "conflict"])
def test_explicit_memory_uses_specific_readback_not_generic_success(home, result):
    # Beyond the rejected 180-char proposal; retain all conditions and details.
    entry = "以后合入前先独立复审，例外：" + "保留原方案的适用范围与条件，" * 18 + "不改变水位"
    prompt = f"{entry}，帮我记住。"
    turn = {"id": new_message(prompt)}
    requests = delivery.memory_requests(prompt)
    assert requests == (("", entry),)
    assert len(entry) > 180
    attempts = []
    if result == "already_exists":
        storage.write_behavior(f"- {entry}\n")

    def run(prompt):
        attempts.append(prompt)
        trace = [{"name": "manage_behavior", "arguments": {"action": "add", "content": "无关条目"}, "ok": True}]
        card = None
        if result == "conflict":
            card, _ = decisions.normalize_decision({"preference_conflict": "这次和原规则冲突"})
        if len(attempts) == 2 and result == "written_on_retry":
            assert "[Host verification]" in prompt
            assert tools.execute_tool("manage_behavior", {"action": "add", "content": entry}, turn)[0]
        yield {"delta": "好的，以后会注意。", "live": True}
        yield {"finish": {"reply": "好的，以后会注意。", "tool_calls": trace, "decision": card}}

    output = list(web.guarded_stream(run, prompt, memory_requests=lambda: requests))
    assert not any("delta" in event for event in output)
    retry = result in ("written_on_retry", "missing")
    assert len(attempts) == (2 if retry else 1)
    assert ("未能确认" in output[-1]["finish"]["reply"]) == (result == "missing")
    with storage.database() as db:
        counts = telemetry.event_summary(db)
    assert counts.get("memory_retry", 0) == int(retry)
    assert counts.get("memory_missing", 0) == int(result == "missing")
    assert counts.get("memory_verified", 0) == int(result in ("written_on_retry", "already_exists"))


def test_callback_status_only_skips_unchanged_body_and_keeps_substantive_edit(home):
    body = "本次提交的完整测试结论。" * 48
    anchor = new_message("执行测试")
    with storage.database() as db:
        db.execute("""INSERT INTO subtasks(id,message_id,title,prompt,target_provider,target_model,created_at,status)
                      VALUES (7,?,'测试回传','执行测试','codex','default',datetime('now'),'done')""", (anchor,))
    cb = new_message("", reply=body, callback=7, header="测试回传")
    first = new_message("下一步")
    cards, seen = cli_chat._collect_pending_callbacks(last_mid=0, current_mid=first, seen_cb_revs={}, compact=True)
    assert body in cards[0]["content"]
    card, _ = decisions.normalize_decision(CARD_ARGS)
    card.update(status="resolved", resolution={"summary": "选择继续验证"})
    second = new_message("继续")
    with storage.database() as db:
        db.execute("UPDATE messages SET decision=?, reply=? WHERE id=?", (json.dumps(card), body + "\n", cb))
    cards, seen = cli_chat._collect_pending_callbacks(last_mid=first, current_mid=second, seen_cb_revs=seen, compact=True)
    [update] = [c["content"] for c in cards]
    assert "#7 状态更新" in update and "用户已确认：选择继续验证" in update
    assert body not in update
    third = new_message("有变更吗")
    assert not cli_chat._collect_pending_callbacks(last_mid=second, current_mid=third, seen_cb_revs=seen, compact=True)[0]
    card["resolution"] = {"mode": "dismiss", "summary": "已关闭"}
    with storage.database() as db:
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), cb))
    cards, seen = cli_chat._collect_pending_callbacks(last_mid=second, current_mid=third, seen_cb_revs=seen, compact=True)
    assert "已关闭，未选择" in cards[0]["content"] and "用户已确认" not in cards[0]["content"]
    with storage.database() as db:
        db.execute("UPDATE messages SET quoted_text='后台任务失败 · 测试回传', reply=? WHERE id=?", (body + "失败", cb))
    cards, _ = cli_chat._collect_pending_callbacks(last_mid=second, current_mid=third, seen_cb_revs=seen, compact=True)
    assert "正文更新" in cards[0]["content"] and "失败" in cards[0]["content"]
    assert "交付状态：failed" in cards[0]["content"]


@pytest.mark.parametrize("keep, expected", [(1, 1), (2, 1), (4, 3), (7, 6)])
def test_precompute_interval_keeps_slack_for_a_staged_tail(monkeypatch, keep, expected):
    monkeypatch.setattr(compaction, "KEEP_RECENT_TURNS", keep)
    state = {"session_mode": "native_thread", "context_tokens": 77, "rotate_limit_tokens": 100}
    assert compaction._prewrite_interval(state, None) == 1
    assert compaction._prewrite_interval(state, True) == expected
    assert compaction._prewrite_interval(state | {"context_tokens": 95}, True) == 1
    assert compaction._prewrite_interval(state | {"session_mode": "stateless_window", "auto_compact_turns": 2}, True) == 1


def test_thread_handoff_keeps_latest_user_constraint_with_oversized_reply(home):
    mid = new_message("继续")
    with storage.database() as db:
        env = harness.assemble_prompt(db, domain=None, turn={"id": mid}, text_for_model="继续")
    history = [{"role": "user", "content": "先独立复审，不要重启。"},
               {"role": "assistant", "content": "长文内容。" * 1800 + "最后决定仍待确认。"}]
    boot, _, _ = cli_chat._native_bootstrap(cli_chat.NativePrompt(env), history, env.ledger, handoff=True)
    assert "不要重启" in boot and "最后决定仍待确认" in boot and "Thread handoff" in boot
    assert len(boot) <= cli_chat._BOOTSTRAP_CHARS


def test_runtime_summary_uses_only_observed_main_context_and_cache(home):
    with storage.database() as db:
        for depth, cached, subtask in ((10, 10, None), (30, None, None), (500, 0, 3)):
            trace = telemetry.Trace()
            trace.add_usage({"input_tokens": 40, "cached_input_tokens": cached, "context_tokens": depth})
            trace.save(db, "codex", "default", "ok", subtask_id=subtask)
        [summary] = telemetry.summary(db)
    assert summary["main_context_p50"] == 10 and summary["main_context_p95"] == 30
    assert summary["main_avg_uncached_input_tokens"] == 30


def chat_events(mid):
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    return list(web.generate_events(turn, False, "codex"))


def stored_reply(mid):
    with storage.database() as db:
        return db.execute("SELECT reply FROM messages WHERE id=?", (mid,)).fetchone()[0]


@pytest.mark.parametrize("request_text, entry, preexisting", [
    ("帮我记住：我喜欢喝美式。", "饮品偏好：喜欢喝美式", True),
    ("帮我保存到个人画像：我喜欢喝美式！", "**饮品偏好：** 用户喜欢喝美式。", False),
    ("Please remember that I prefer concise replies.", "I prefer concise replies", True),
    ("Please remember that I prefer concise replies!", "Reply preference: User prefers concise replies.", False),
])
def test_memory_normalized_readback_preserves_reply(home, request_text, entry, preexisting):
    turn = {"id": new_message(request_text)}
    attempts = []
    reply = "已保存画像。之后会按这个偏好处理，也可以随时调整。"
    if preexisting:
        storage.write_profile(f"- {entry}\n")

    def run(prompt):
        attempts.append(prompt)
        trace = []
        if not preexisting:
            args = {"action": "add", "content": entry}
            ok, _, summary, _ = tools.execute_tool("manage_profile", args, turn)
            assert ok
            trace = [{"name": "manage_profile", "ok": ok, "arguments": args, "summary": summary}]
        yield {"finish": {"reply": reply, "tool_calls": trace, "decision": None}}

    frames = list(web.guarded_stream(run, request_text, memory_requests=lambda: delivery.memory_requests(request_text)))
    assert attempts == [request_text]
    assert frames[-1]["finish"]["reply"] == reply
    with storage.database() as db:
        assert telemetry.event_summary(db) == {"memory_verified": 1}


@pytest.mark.parametrize("request_text, scope, entry", [
    ("帮我记住：我喜欢喝美式。", "profile", "饮品偏好：用户不喜欢喝美式"),
    ("帮我记住：我喜欢喝美式。", "profile", "仅周一：喜欢喝美式"),
    ("帮我记住：我喜欢喝美式，除了晚上。", "profile", "饮品偏好：喜欢喝美式"),
    ("帮我保存到个人画像：我喜欢喝美式。", "behavior", "饮品偏好：喜欢喝美式"),
    ("Please remember that I prefer concise replies.", "profile", "User prefers concise replies in emergencies only"),
    ("Please remember that I prefer room 120.", "profile", "User prefers room 102"),
])
def test_memory_readback_does_not_match_contradictions_conditions_or_wrong_scope(home, request_text, scope, entry):
    getattr(storage, f"write_{scope}")(f"- {entry}\n")
    requests = delivery.memory_requests(request_text)
    assert requests and delivery.missing_memories(requests) == requests


@pytest.mark.parametrize("verified_elsewhere", [False, True])
def test_memory_readback_handles_unreadable_file(home, monkeypatch, verified_elsewhere):
    requests = delivery.memory_requests("请记住：我喜欢喝美式。")

    def unreadable():
        raise OSError("unreadable fixture")

    monkeypatch.setattr(storage, "read_behavior", unreadable)
    if verified_elsewhere:
        storage.write_profile("- 饮品偏好：喜欢喝美式\n")
    assert delivery.missing_memories(requests) == (() if verified_elsewhere else requests)


def fake_native(monkeypatch, *, capability="yes", on_turn=None):
    seen = []

    async def stream(turn, cancel):
        seen.append(turn)
        yield RuntimeEvent("session", turn.session_id or f"thread-{len(seen)}", {"resumed": bool(turn.session_id)})
        if on_turn:
            on_turn(turn)
        yield RuntimeEvent("delta", "收到。", {"phase": "final_answer"})
        yield RuntimeEvent("done")

    monkeypatch.setattr(web_routing, "_rejected", {})
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        name="codex", supports_mcp=True, native_web_capability=lambda _: capability, stream=stream,
    ))
    return seen


def add_callback_burst(anchor, start, tag):
    ids = []
    for tid in range(start, start + 10):
        with storage.database() as db:
            db.execute("""INSERT INTO subtasks(id,message_id,title,prompt,target_provider,target_model,created_at,status)
                          VALUES (?,?,'测试回传','验证','codex','default',datetime('now'),'done')""", (tid, anchor))
        ids.append(new_message("", reply=f"{tag}-{tid}:" + "结果。" * 200, callback=tid, header="测试回传"))
    return ids


def test_native_cold_baseline_avoids_old_burst_replay_but_defers_live_burst(home, monkeypatch):
    seen = fake_native(monkeypatch)
    anchor = new_message("执行测试", reply="已派发。")
    history = add_callback_burst(anchor, 100, "old-callback")
    first = new_message("开始会话")
    chat_events(first)
    key = storage.get_settings()[storage.native_thread_key("codex", "key")]
    _, last_mid, baseline = cli_chat._load_native_session_meta("codex", key)
    assert last_mid == first and set(baseline) == set(history)
    assert all(state.get("body") and not state.get("deferred") for state in baseline.values())

    chat_events(new_message("继续会话"))
    assert seen[1].session_id == "thread-1"
    assert "old-callback" not in seen[1].user_text and "普通回传待展开" not in seen[1].user_text

    add_callback_burst(anchor, 200, "live-callback")
    chat_events(new_message("看看新回传"))
    _, _, revisions = cli_chat._load_native_session_meta("codex", key)
    assert "普通回传待展开" in seen[2].user_text
    assert any(state.get("deferred") for state in revisions.values())
    for _ in range(3):
        chat_events(new_message("展开剩余回传"))
    assert all("old-callback" not in turn.user_text for turn in seen[2:])
    _, _, revisions = cli_chat._load_native_session_meta("codex", key)
    assert not any(state.get("deferred") for state in revisions.values())
    for tid in range(200, 210):
        marker = f"live-callback-{tid}:"
        assert sum(marker in turn.user_text for turn in seen[2:]) == 1


@pytest.mark.parametrize("capability, backend", [("yes", "native"), ("unknown", "hybrid"), ("no", "builtin")])
def test_memory_retry_resumes_same_native_thread_with_web_disabled(home, monkeypatch, capability, backend):
    storage.set_settings({"web_search_mode": "auto"})
    mid = new_message("请保存到个人画像：我喜欢喝美式。")
    key_name = storage.native_thread_key("codex", "key")
    id_name = storage.native_thread_key("codex", "id")
    before_retry = {}

    def on_turn(turn):
        ctx = json.loads(Path(turn.app_mcp_context).read_text())
        if not ctx["memory_delivery_retry"]:
            return
        assert 'Missing entries (scope, content): [["profile", "我喜欢喝美式"]]' in turn.user_text
        before_retry.update(storage.get_settings())
        assert "web_search" in ctx["blocked_tools"]
        result = app_mcp.execute_mcp_call("manage_profile", {"action": "add", "content": "饮品偏好：喜欢喝美式"}, ctx)
        assert result["ok"]

    seen = fake_native(monkeypatch, capability=capability, on_turn=on_turn)
    chat_events(mid)
    assert len(seen) == 2 and before_retry[id_name] == "thread-1"
    assert before_retry[key_name].endswith(f"|web=auto:{backend}|web_mcp={int(backend in ('builtin', 'hybrid'))}")
    assert storage.get_settings()[key_name] == before_retry[key_name]
    assert storage.get_settings()[id_name] == before_retry[id_name]
    assert seen[1].web_backend == "off" and not seen[1].allow_native_tools
    assert not seen[1].app_mcp_web and not seen[1].web_mcp
    assert stored_reply(mid) == "收到。"
    chat_events(new_message("继续聊天"))
    # The retry stays on the same thread with web off. The committed profile
    # revision invalidates that thread for the next ordinary turn.
    assert [turn.session_id for turn in seen] == ["", "thread-1", ""]
    assert [turn.web_backend for turn in seen] == [backend, "off", backend]
    assert storage.get_settings()[key_name] != before_retry[key_name]
    with storage.database() as db:
        counts = telemetry.event_summary(db)
    assert counts["memory_retry"] == counts["memory_verified"] == 1
    assert {event: n for event, n in counts.items() if event.startswith("thread_rebuilt_")} == {
        "thread_rebuilt_cold_start": 1,
        "thread_rebuilt_static_prefix": 1,
    }


@pytest.mark.parametrize("separator", ["\n", "\n\n", "\n说明完毕。\n"])
def test_numbered_progress_and_open_followup_do_not_create_card(home, monkeypatch, separator):
    request = "请汇报验证情况"
    reply = "验证结果：\n1. 静态检查通过\n2. 单测全部通过" + separator + "接下来你希望怎么推进？"
    assert not delivery.expects_card(request, reply)
    assert delivery.card_from_choice_text(reply) is None

    def run(*args, **kwargs):
        yield {"finish": {"reply": reply, "tool_calls": [], "decision": None}}

    monkeypatch.setattr(web.agent, "run_turn", run)
    monkeypatch.setattr(web.agent.aux_llm, "complete", lambda *_, **__: pytest.fail("not an option list"))
    mid = new_message(request)
    assert chat_events(mid) == [{"delta": reply}]
    assert delivery.saved_card(mid) == (None, reply)


@pytest.mark.parametrize("reply", [
    "结果：\n1. 验证通过\n2. 无失败\n\n请选择：\n1. 继续验证\n2. 先暂停",
    "后续方案：\nA. 继续验证\nB. 先暂停\n\n你想选哪项？",
])
def test_choice_card_uses_only_adjacent_contiguous_options(reply):
    assert delivery.expects_card("下一步", reply)
    card = delivery.card_from_choice_text(reply)
    assert [opt["label"] for opt in card["questions"][0]["options"]] == ["继续验证", "先暂停"]


@pytest.mark.parametrize("reply", [
    "请选择：\n1. 继续验证\n正文说明\n2. 先暂停",
    "请选择：\n```\n1. 继续验证\n2. 先暂停\n```",
    "1. 继续验证\n2. 先暂停\n> 旧消息\n你选哪项？",
    "请选择：\n1. 继续验证\n2. 继续验证",
    "请选择：\n1.5 秒\n2.5 秒",
])
def test_card_rejects_split_quoted_or_duplicate_options(reply):
    assert delivery.card_from_choice_text(reply) is None


def test_runtime_summary_has_one_snapshot_across_concurrent_provider_insert(home):
    def save(provider):
        trace = telemetry.Trace()
        trace.add_usage({"input_tokens": 30, "cached_input_tokens": 8, "context_tokens": 42})
        with storage.database() as writer:
            trace.save(writer, provider, "default", "ok")

    save("codex")
    with storage.database() as db:
        class ConcurrentReader:
            inserted = False

            def execute(self, sql):
                cursor = db.execute(sql)
                if not self.inserted and "FROM runtime_traces" in sql:
                    self.inserted = True
                    save("claude")
                return cursor

        reader = ConcurrentReader()
        [before] = telemetry.summary(reader)
        assert reader.inserted and before["provider"] == "codex"
        assert before["main_context_p95"] == 42 and before["main_avg_uncached_input_tokens"] == 22
        claude, codex = telemetry.summary(db)
        assert [claude["provider"], codex["provider"]] == ["claude", "codex"]
        assert claude["main_context_p50"] == 42 and claude["main_avg_uncached_input_tokens"] == 22


def test_handoff_counts_rule_fallback_only_when_creating_rule_summary(home):
    new_message("第一轮", reply="处理完毕。")
    with storage.database() as db:
        first = compaction.prepare_handoff("codex", "default", "claude", "default", db)
    assert first["compaction_id"] is None
    new_message("第二轮", reply="也已处理。")
    with storage.database() as db:
        second = compaction.prepare_handoff("claude", "default", "codex", "default", db)
        assert db.execute("SELECT quality FROM session_compactions WHERE id=?", (second["compaction_id"],)).fetchone()[0] == "rule"
        assert telemetry.event_summary(db) == {"context_rotated_model": 2, "summary_rule_fallback": 1}


def test_memory_retry_hides_plugin_and_unrelated_builtin_discovery(home, monkeypatch):
    discoveries = []

    def plugin_schemas():
        discoveries.append(True)
        return [{"function": {"name": "sample_plugin", "description": "Sample plugin", "parameters": {}}}]

    monkeypatch.setattr(app_mcp, "_plugin_schemas", plugin_schemas)
    def search(query, ctx):
        return app_mcp.execute_mcp_call("search_tools", {"query": query}, ctx)["tools"]

    assert search("sample_plugin", {})[0]["name"] == "sample_plugin"
    ctx = {"memory_delivery_retry": True}
    assert not search("sample_plugin", ctx)
    assert not search("dispatch_subtask", ctx)
    assert search("manage_profile", ctx)[0]["name"] == "manage_profile"
    assert discoveries == [True]
    assert "dispatch_subtask" not in {tool.name for tool in app_mcp.list_mcp_tools(ctx)}
    assert not app_mcp.execute_mcp_call("invoke_app_tool", {"name": "sample_plugin"}, ctx)["ok"]


def test_streamed_model_error_precedes_missing_card_warning(home, monkeypatch):
    mid = new_message()

    def fail(*args, **kwargs):
        yield {"delta": "已经完成部分验证。", "live": True}
        raise TimeoutError("simulated")

    monkeypatch.setattr(web.agent, "run_turn", fail)
    frames = chat_events(mid)
    assert not any("decision" in event for event in frames)
    streamed = "".join(event["delta"] for event in frames if "delta" in event)
    assert streamed == stored_reply(mid)
    assert streamed.index("模型调用超时") < streamed.index("本轮未能交付选项卡")
    with storage.database() as db:
        assert telemetry.event_summary(db)["card_missing"] == 1


def test_native_tool_followup_keeps_deferred_callback_checkpoint(home, monkeypatch):
    seen = fake_native(monkeypatch)
    anchor = new_message("执行测试", reply="已派发。")
    callback, *_ = add_callback_burst(anchor, 300, "queued-callback")
    mid = new_message("工具调用续轮")
    with storage.database() as db:
        envelope = harness.assemble_prompt(db, domain=None, turn={"id": mid}, text_for_model="工具调用续轮")
    prefix = envelope.prefix_hash
    key = f"codex|default||{prefix}|mcp=1"
    state = {"session_id": "thread-1", "session_key": key}
    revisions = {callback: {"deferred": True}}
    cli_chat._save_native_session("codex", key, "thread-1", mid, revisions)

    list(cli_chat.stream(
        "codex", "default", [{"role": "system", "content": envelope.static_prefix},
                             {"role": "user", "content": "工具调用续轮"}], [],
        prefix_hash=prefix, session_state=state, mcp_turn_ctx={"turn": {"id": mid}},
        native_prompt=cli_chat.NativePrompt(envelope, mid=mid),
    ))
    assert seen[0].session_id == "thread-1" and "queued-callback" not in seen[0].user_text
    assert cli_chat._load_native_session_meta("codex", key)[2] == revisions


def system_notice(kind, *, marker="chat", hidden=False, briefing=None, content="", title="后台提示"):
    card, _ = decisions.normalize_decision({"title": title, "question": "接下来怎么做？", "options": [
        {"id": "stop", "label": "停下"}, {"id": "resume", "label": "继续"},
    ]})
    card[kind] = {"revision": 0}
    with storage.database() as db:
        return db.execute(
            """INSERT INTO messages(content,reply,created_at,context_kind,decision,system_record,morning_briefing,archived)
               VALUES(?,?,datetime('now'),?,?,?,?,0)""",
            (content, f"通知正文:{kind}", marker, json.dumps(card, ensure_ascii=False), int(hidden), briefing),
        ).lastrowid


@pytest.mark.parametrize(("choice", "receipt"), [("grant_once", "已追加本次额度"), ("stop", "已停下后续步骤")])
def test_hot_session_syncs_budget_pause_and_resolution_update(home, monkeypatch, choice, receipt):
    seen = fake_native(monkeypatch)
    chat_events(new_message("开始会话"))
    key_field = storage.native_thread_key("codex", "key")
    session_key = storage.get_settings()[key_field]
    hit = budget_guard.LimitHit("daily", budget_guard.local_day(), "tokens", 40_000_000, 40_000_000)
    with storage.database() as db:
        pause_mid = budget_guard._publish_pause(db, hit, "subtask", 101)
    hot = new_message("有什么进展？")
    chat_events(hot)
    delta = seen[-1].user_text.split("<turn_delta>", 1)[1].split("</turn_delta>", 1)[0]
    assert "【系统通知 · 今日后台任务已暂停】" in delta and "等待确认：1 项子任务" in delta
    with storage.database() as db:
        # Host-generated budget notices are not external subtask results.
        assert "system:callback_context" not in storage.turn_taint_sources(db, hot)
    chat_events(new_message("还在吗？"))
    assert "【系统通知" not in seen[-1].user_text

    with storage.database() as db:
        assert budget_guard._publish_pause(db, hit, "subtask", 102) == pause_mid
        card = storage.fetch_turn(db, pause_mid)["decision"]
    chat_events(new_message("还有其他任务吗？"))
    assert "【系统通知更新" in seen[-1].user_text and "等待确认：2 项子任务" in seen[-1].user_text
    assert web.respond(SimpleNamespace(headers={}), "选择", "auto", None, None, decision_reply=web.DecisionReply(
        message_id=pause_mid, mode="option", revision=card["budget_pause"]["revision"],
        answers=[web.DecisionAnswer(question_id="q1", option_id=choice)],
    ))["turn"]["decision"]["status"] == "resolved"
    chat_events(new_message("确认结果是什么？"))
    assert "【系统通知更新 · 今日后台任务已暂停】" in seen[-1].user_text
    assert receipt in seen[-1].user_text and "用户已确认：" in seen[-1].user_text
    chat_events(new_message("明白了"))
    assert "【系统通知" not in seen[-1].user_text
    assert storage.get_settings()[key_field] == session_key
    assert all(turn.system_static == seen[0].system_static for turn in seen)
    assert all(turn.session_id == "thread-1" for turn in seen[1:])


def test_hot_session_syncs_circuit_break_and_keeps_priority_on_burst(home, monkeypatch):
    anchor = new_message("开始会话")
    seen = fake_native(monkeypatch)
    chat_events(anchor)
    latest = breaker = None

    async def steer_stream(turn, cancel):
        nonlocal latest, breaker
        yield RuntimeEvent("session", turn.session_id, {"resumed": True})
        breaker = system_notice("circuit_break", title="自动续跑已熔断")
        for start in range(100, 140, 10):
            add_callback_burst(anchor, start, "crossed-callback")
        latest = new_message("调整执行方向")
        yield RuntimeEvent("steered")
        yield RuntimeEvent("delta", "收到。", {"phase": "final_answer"})
        yield RuntimeEvent("done")

    mid = new_message("开始另一轮")
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: SimpleNamespace(
        name="codex", supports_mcp=True, native_web_capability=lambda _: "yes", stream=steer_stream,
    ))
    events = list(web.agent.run_turn(
        turn, turn["content"], "codex", seen[0].model, steer_hook=SimpleNamespace(reply_id=lambda: latest),
    ))
    assert any("调整执行方向" in event.get("status", "") for event in events)
    key = storage.get_settings()[storage.native_thread_key("codex", "key")]
    _, watermark, tracked = cli_chat._load_native_session_meta("codex", key)
    assert watermark == latest and tracked[breaker]["pending"] == 1 and tracked[breaker]["deferred"]
    assert len(tracked) == 33
    seen = fake_native(monkeypatch)
    chat_events(new_message("刚才收到什么通知？"))
    assert "【系统通知 · 自动续跑已熔断】" in seen[0].user_text
    assert "普通回传待展开" in seen[0].user_text
    _, _, tracked = cli_chat._load_native_session_meta("codex", key)
    assert tracked[breaker]["pending"] == 1 and "deferred" not in tracked[breaker]


def test_hot_session_excludes_system_records_and_attachment_only_turns(home):
    first = new_message("原始轮次")
    for kind in ("attention_source", "delivery_event", "morning_briefing", "ui_cards", "budget_pause"):
        system_notice(kind, marker="system_notice", hidden=True)
    system_notice("briefing", marker="system_notice", briefing="{}")
    system_notice("circuit_break", content="用户正文")
    attachment = new_message("", reply="普通附件轮次")
    with storage.database() as db:
        db.execute("INSERT INTO attachments(message_id,name,mime,data) VALUES(?, 'note.txt', 'text/plain', X'31')",
                   (attachment,))
        db.execute("UPDATE messages SET decision='invalid-legacy-json' WHERE id=?", (attachment,))
    notice = system_notice("other", marker="system_notice", title="显式系统通知")
    latest = new_message("下一轮")
    callbacks, tracked = cli_chat._collect_pending_callbacks(last_mid=first, current_mid=latest, seen_cb_revs={})
    assert set(tracked) == {notice}
    assert len(callbacks) == 1 and "【系统通知 · 显式系统通知】" in callbacks[0]["content"]


def test_cold_bootstrap_renders_budget_pause_as_assistant_not_attachment(home, monkeypatch):
    seen = fake_native(monkeypatch)
    pause = system_notice("budget_pause", title="旧版暂停卡")
    first = new_message("新会话")
    with storage.database() as db:
        messages = storage.context_messages(db, "system", "新会话", None, before=first)
    assert [msg["role"] for msg in messages] == ["system", "assistant", "user"]
    assert "【系统通知 · 旧版暂停卡】" in messages[1]["content"]
    assert all("［附件］" not in msg["content"] for msg in messages)
    chat_events(first)
    key = storage.get_settings()[storage.native_thread_key("codex", "key")]
    _, watermark, tracked = cli_chat._load_native_session_meta("codex", key)
    assert watermark == first and tracked[pause]["kind"] == "notice"
    assert "【系统通知 · 旧版暂停卡】" in seen[0].user_text
    chat_events(new_message("继续会话"))
    assert seen[1].session_id == "thread-1" and "【系统通知" not in seen[1].user_text


def test_native_checkpoint_keeps_latest_32_plus_four_pending_notices(home):
    def state(fields):
        return dict.fromkeys(fields, "ffeeddccbbaa0123")

    base = 10**14
    revisions = {base + i: {"kind": "notice", "pending": int(i < 6), **state(cli_chat._NOTICE_SIGNATURES)}
                 for i in range(7)}
    revisions.update({base + i: {"rev": 3, **state(cli_chat._CALLBACK_SIGNATURES)} for i in range(7, 39)})
    cli_chat._save_native_session("codex", "test-key", "thread", cb_revs=revisions)
    saved = storage.get_settings()[storage.native_thread_key("codex", "cb_revs")]
    assert len(saved.encode()) < 4500
    expected = {mid: state for mid, state in revisions.items() if 2 <= mid - base <= 5 or mid - base >= 7}
    assert len(expected) == 36 and cli_chat._parse_cb_revs(saved) == expected
    legacy = {1: 4, 2: {"rev": 5, **state(cli_chat._CALLBACK_SIGNATURES)}}
    assert cli_chat._parse_cb_revs(json.dumps(legacy)) == legacy
