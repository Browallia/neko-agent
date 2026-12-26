"""Offline verification of #635 delivery and bounded context work."""

import json
import sqlite3
from contextlib import contextmanager

import pytest

from backend import app as web
from backend.agent import cli_chat, compaction, decisions, delivery, harness, tools
from backend.core import config, storage, telemetry
from backend.runtime import app_mcp

CARD_ARGS = {"body": "请选择下一步。", "question": "接下来做什么？", "options": ["继续验证", "先暂停"]}


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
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
            assert "系统核验" in prompt
            assert tools.execute_tool("manage_behavior", {"action": "add", "content": entry}, {})[0]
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
    assert "不要重启" in boot and "最后决定仍待确认" in boot and "线程交接" in boot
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
