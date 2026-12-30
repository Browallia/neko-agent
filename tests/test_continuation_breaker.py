import json
import sqlite3
import threading
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_continuations import callbacks, finish, get_plan, new_source, schedule, task
from test_continuations import source as source

from backend import app as web
from backend.agent import decisions
from backend.api import messages
from backend.core import events, storage
from backend.runtime import continuations, subtask_review, subtasks

pytestmark = pytest.mark.phase2_breaker


def blocker(tid, kind, *, risk="依赖条件不满足", state="failed", **fields):
    fields = {"status": "blocked", "blocker_kind": kind, "risk": risk, **fields}
    answer = "<closeout>\n" + "\n".join(f"{key}: {value}" for key, value in fields.items()) + "\n</closeout>"
    subtasks.finish(tid, 1, state, answer, auto_fallback=False, meta={"sandbox": "read-only"})


def next_turn(plan):
    pid, turn = continuations.next_turn()
    assert pid == plan["id"]
    return turn


def deliver(turn):
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='已汇总前置结果。' WHERE id=?", (turn["id"],))
    continuations.finish_delivery(turn["continuation_meta"]["plan_id"], turn["id"])


def start_chain(source, kind="code"):
    tid = task(source)
    plan = schedule(source, tid)
    blocker(tid, kind)
    turn = next_turn(plan)
    assert get_plan(plan["id"])["no_progress_streak"] == 1
    assert "连续零进展 1 跳" in web.model_text(turn)
    assert f"blocker_kind）：{kind}" in web.model_text(turn)
    deliver(turn)
    return tid, turn["id"]


def read_snapshot(pid):
    with storage.database() as db:
        raw = db.execute("SELECT progress_snapshot FROM continuation_plans WHERE id=?", (pid,)).fetchone()[0]
        return json.loads(raw) if raw else None


@pytest.mark.real_storage_init
def test_migrate_existing_columns_only_once_without_rewriting_subtasks(source):
    old_tid = task(source, status="done")
    old = schedule(source, old_tid)
    turn = next_turn(old)
    deliver(turn)
    child_tid = task(source)
    child = schedule(turn["id"], child_tid)
    with storage.database() as db:
        schema = db.execute("SELECT sql FROM sqlite_schema WHERE name='subtasks'").fetchone()[0]
        old_subtask = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (old_tid,)).fetchone())
        for field in ("no_progress_streak", "progress_snapshot", "halt_reason"):
            db.execute(f"ALTER TABLE continuation_plans DROP COLUMN {field}")
        db.execute("UPDATE subtasks SET status='failed',error='旧执行器未返回结构化结果' WHERE id=?", (child_tid,))

    for _ in range(2):
        storage.init()
        continuations.recover()
        with storage.database() as db:
            columns = {col["name"]: col for col in db.execute("PRAGMA table_info(continuation_plans)")}
            assert columns["no_progress_streak"]["type"] == "INTEGER"
            assert columns["no_progress_streak"]["notnull"] == 1
            assert columns["no_progress_streak"]["dflt_value"] == "0"
            assert columns["halt_reason"]["type"] == columns["progress_snapshot"]["type"] == "TEXT"
            assert db.execute("SELECT sql FROM sqlite_schema WHERE name='subtasks'").fetchone()[0] == schema
            assert dict(db.execute("SELECT * FROM subtasks WHERE id=?", (old_tid,)).fetchone()) == old_subtask
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert read_snapshot(old["id"]) is None
        assert get_plan(old["id"])["no_progress_streak"] == 0
        assert get_plan(child["id"])["status"] == "triggered"
        assert get_plan(child["id"])["no_progress_streak"] == 1
        assert read_snapshot(child["id"])["blocker_kinds"] == []


def test_snapshot_is_order_independent_and_uses_only_current_completed_edits(source):
    good, bad = task(source), task(source)
    subtasks.record_step(bad, 1, {"kind": "file_edit", "status": "done", "title": "edit", "files": ["old.py"]})
    with storage.database() as db:
        db.execute("UPDATE subtasks SET attempt=2 WHERE id=?", (bad,))
        db.execute("UPDATE subtasks SET report_path='reports/a.md' WHERE id=?", (good,))
    for kind, status, files in [
        ("file_edit", "done", ["b.py", "a.py", "b.py"]),
        ("file_edit", "failed", ["not-edited.py"]),
        ("file_read", "done", ["read-only.py"]),
    ]:
        subtasks.record_step(bad, 2, {"kind": kind, "status": status, "title": "step", "files": files})
    finish(good, result="<closeout>\nstatus: done\nartifacts: output.md\nverified: pytest passed\n</closeout>")
    subtasks.finish(bad, 2, "done", "<closeout>\nstatus: partial\nblocker_kind: env_sandbox\n"
                    "risk: bind port 8000 refused\nverified: pytest failed\n</closeout>",
                    auto_fallback=False, meta={"sandbox": "read-only"})
    with storage.database() as db:
        rows = db.execute("SELECT * FROM subtasks ORDER BY id").fetchall()
        snapshot = continuations.build_progress_snapshot(db, rows)
        assert snapshot == continuations.build_progress_snapshot(db, list(reversed(rows)))
    assert snapshot["wait_attempts"] == {str(good): 1, str(bad): 2}
    assert snapshot["outcomes"] == {"done": 1, "partial": 1, "blocked": 0, "failed": 0, "waiting_auth": 0}
    assert snapshot["edited_files_count"] == 2
    assert snapshot["edited_files_hash"] == continuations._hash_items(("a.py", "b.py"))
    assert snapshot["artifacts_hash"] == continuations._hash_items(("reports/a.md", "output.md"))
    assert (snapshot["verified_passed"], snapshot["verified_failed"]) == (1, 1)
    assert snapshot["blocker_kinds"] == ["env_sandbox"]
    assert snapshot["sandboxes"] == ["read-only"]
    assert "bind" not in json.dumps(snapshot)


def test_cause_fingerprint_normalizes_task_port_timestamp_and_path(source):
    fingerprints = []
    for index, (path, stamp, reason) in enumerate([
        ("/builds/run/a/check.py", "2026-12-01T01:02:05.123Z", "bind refused"),
        ("/other/run/b/check.py", "2026-12-23 14:45:51+08:00", "bind refused"),
        ("/other/run/c/check.py", "2026-12-23 14:45:52+08:00", "IPC unavailable"),
    ]):
        tid = task(source)
        subtasks.finish(tid, 1, "failed", "<closeout>\nstatus: blocked\nblocker_kind: env_sandbox\n</closeout>",
                        f"{stamp} task #{tid}: {reason} on port {8000 + index} at {path}:{51 + index}",
                        auto_fallback=False, meta={"sandbox": "read-only"})
        plan = schedule(new_source(), tid)
        fingerprints.extend(read_snapshot(plan["id"])["cause_fingerprints"])
    assert fingerprints[0] == fingerprints[1] != fingerprints[2]
    prefix, sandbox, digest = fingerprints[0].split(":")
    assert (prefix, sandbox, len(digest)) == ("env_sandbox", "read-only", 12)
    assert int(digest, 16) >= 0


def test_progress_resets_on_code_convergence_and_all_success(source):
    _, mid = start_chain(source)
    tid = task(source)
    plan = schedule(mid, tid)
    subtasks.record_step(tid, 1, {"kind": "file_edit", "status": "done", "title": "Edit", "files": ["new.py"]})
    blocker(tid, "code", risk="旧断言已解决，现在缺少测试编排配置")
    turn = next_turn(plan)
    assert turn["continuation_meta"]["no_progress_streak"] == 0
    assert "连续零进展" not in web.model_text(turn)
    deliver(turn)
    # Reusing the same successful design/review receipt is not a zero-progress loop.
    good = task(source, status="done")
    for _ in range(3):
        turn = next_turn(schedule(turn["id"], good))
        assert turn["continuation_meta"]["no_progress_streak"] == 0
        deliver(turn)


@pytest.mark.parametrize(("parent_blocked", "sibling_mode"), [
    pytest.param(False, "all_done", id="blocked-sibling"),
    pytest.param(False, "all_succeeded", id="sibling-failed-trigger-gate"),
    pytest.param(True, "all_done", id="successful-sibling"),
])
def test_child_streak_uses_its_parent_not_its_sibling(source, parent_blocked, sibling_mode):
    first, other = task(source), task(source)
    parent = schedule(source, first)
    sibling = schedule(source, other, trigger_mode=sibling_mode)
    if parent_blocked:
        blocker(first, "env_sandbox")
    else:
        finish(first)
    turn = next_turn(parent)
    deliver(turn)
    tid = task(turn["id"])
    child = schedule(turn["id"], tid)

    # Even a sibling that failed its trigger gate (no executed hop) has a snapshot.
    if parent_blocked:
        finish(other)
    else:
        blocker(other, "env_sandbox")
    stored_sibling = get_plan(sibling["id"])
    assert stored_sibling["no_progress_streak"] == (0 if parent_blocked else 1)
    assert stored_sibling["status"] == ("triggered" if sibling_mode == "all_done" else "failed")
    assert not stored_sibling["halt_reason"]

    blocker(tid, "env_sandbox")
    stored = get_plan(child["id"])
    expected = ("failed", 2, "repeated_env_sandbox") if parent_blocked else ("triggered", 1, None)
    assert (stored["status"], stored["no_progress_streak"], stored["halt_reason"]) == expected


@pytest.mark.parametrize("evidence", ["artifacts", "verification", "edits", "none"])
def test_mixed_delivery_needs_new_objective_evidence(source, evidence):
    _, mid = start_chain(source)
    done, bad = task(source), task(source)
    plan = schedule(mid, done, bad)
    fields = {"artifacts": "artifacts: evidence.md\n", "verification": "verified: pytest passed\n"}
    if evidence == "edits":
        subtasks.record_step(done, 1, {"kind": "file_edit", "status": "done", "title": "Edit", "files": ["good.py"]})
    finish(done, result=f"<closeout>\nstatus: done\n{fields.get(evidence, '')}</closeout>")
    blocker(bad, "env_sandbox", risk="系统工具缺失")
    stored = get_plan(plan["id"])
    assert stored["no_progress_streak"] == (2 if evidence == "none" else 0)
    assert stored["status"] == ("failed" if evidence == "none" else "triggered")


@pytest.mark.parametrize(("kind", "reason", "recommendation"), [
    ("env_sandbox", "repeated_env_sandbox", "切换执行模式"),
    ("human_gate", "repeated_human_gate", "我已完成授权"),
    ("code", "zero_progress_circuit_break", "改派更强模型"),
])
def test_second_hop_trips_and_blocks_same_root_even_for_duplicate_schedule(source, kind, reason, recommendation):
    first, mid = start_chain(source, kind)
    if kind == "human_gate":
        with pytest.raises(ValueError, match="present_options"):
            schedule(mid, first, task(source))
    tid = task(source)
    plan = schedule(mid, tid, trigger_mode="all_succeeded")
    # Exercise equal sandbox/human blockers even with nonmatching cause hashes.
    blocker(tid, kind, risk="检查步骤仍被拦截" if kind != "code" else "依赖条件不满足")
    stored = get_plan(plan["id"])
    assert (stored["status"], stored["halt_reason"], stored["no_progress_streak"]) == ("failed", reason, 2)
    assert stored["completed_at"] and not stored["triggered_at"]
    assert not callbacks(tid)
    assert not continuations.has_ready()
    with storage.database() as db:
        turn = storage.fetch_turn(db, stored["message_id"])
        assert turn["system_record"] == 0
    card = turn["decision"]
    assert card["circuit_break"] == {"plan_id": plan["id"], "root_message_id": source, "blocker_kind": kind, "streak": 2}
    assert card["status"] == "pending" and card["allow_custom"] and not card["allow_delegate"]
    with pytest.raises(ValueError, match="不支持自主决策"):
        decisions.validate_and_resolve(card, {"mode": "delegate"}, reply_message_id=None, resolved_at=subtasks.now())
    options = card["questions"][0]["options"]
    assert recommendation in options[0]["label"] and options[0]["recommended"]
    assert options[-1]["action"] == "dismiss"
    for old in (mid, stored["message_id"], source):
        with pytest.raises(ValueError, match="当前续跑链已触发零进展熔断"):
            schedule(old, first if old == source else tid, trigger_mode="all_done" if old == source else "all_succeeded")


def test_human_gate_allows_a_new_attempt_and_all_done_resets_it(source):
    tid, mid = start_chain(source, "human_gate")
    with storage.database() as db:
        db.execute("UPDATE subtasks SET attempt=2,status='running',error=NULL WHERE id=?", (tid,))
    plan = schedule(mid, tid)
    assert plan["status"] == "pending"
    subtasks.finish(tid, 2, "done", "授权后已完成。", auto_fallback=False)
    turn = next_turn(plan)
    assert turn["continuation_meta"]["no_progress_streak"] == 0
    assert "human_gate" not in web.model_text(turn)


@pytest.mark.parametrize(("terminal_path", "status", "receipt"), [
    pytest.param("finish", "failed", "本次验证受阻。", id="finish"),
    pytest.param("cancel", "cancelled", "已停止这项后台任务。", id="cancel"),
    pytest.param("claim", "failed", "因前置任务「准备材料」未成功，已暂停此步骤", id="claim"),
    pytest.param("recover", "failed", "服务重启，原待确认操作已取消", id="recover"),
])
def test_inline_breaker_keeps_terminal_reply_on_original_message(source, tmp_path, terminal_path, status, receipt):
    upstream, mid = start_chain(source, "human_gate" if terminal_path == "recover" else "code")
    original = new_source()
    tid = task(
        original, status="queued" if terminal_path == "claim" else "running",
        depends_on=[upstream] if terminal_path == "claim" else None,
    )
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='后台执行中…' WHERE id=?", (original,))
        db.execute("UPDATE subtasks SET delivery_mode='inline' WHERE id=?", (tid,))
        if terminal_path == "finish":
            db.execute("UPDATE subtasks SET started_at=? WHERE id=?", (subtasks.now(), tid))
        else:
            db.execute(
                """INSERT INTO reply_media(id,subtask_id,name,mime,size_bytes,width,height,sha256,rel_path,created_at)
                   VALUES('inline-img',?,'result.png','image/png',1,1,1,'test-hash','result.png',?)""",
                (tid, subtasks.now()),
            )
    plan = schedule(mid, tid)

    if terminal_path == "finish":
        # finish() discards stale pending images and stages the current closeout's image.
        image = tmp_path / "outputs" / "result.png"
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j2ioAAAAASUVORK5CYII="
        ))
        finish(tid, "failed", result=f"{receipt}\n<closeout>\nstatus: blocked\nimages: {image}\n</closeout>")
    elif terminal_path == "cancel":
        subtasks.cancel(tid)
    elif terminal_path == "claim":
        assert subtasks.claim() is None
    else:
        with storage.database() as db:
            db.execute("UPDATE subtasks SET status='waiting_approval' WHERE id=?", (tid,))
        subtasks.recover()

    stored = get_plan(plan["id"])
    expected_reason = "repeated_human_gate" if terminal_path == "recover" else "zero_progress_circuit_break"
    assert stored["halt_reason"] == expected_reason
    assert not callbacks(tid)
    with storage.database() as db:
        card = storage.fetch_turn(db, stored["message_id"])
        assert card["decision"]["circuit_break"]["plan_id"] == plan["id"]
        assert receipt in storage.fetch_turn(db, original)["reply"]
        image_targets = db.execute("SELECT message_id FROM reply_media WHERE subtask_id=?", (tid,))
        assert [row["message_id"] for row in image_targets] == [card["id"]]
        row = db.execute("SELECT status,runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert row["status"] == status
        assert not json.loads(row["runner_meta"] or "{}").get("deferred_delivery_completed")


def test_parallel_finish_cancels_siblings_closes_old_card_and_moves_deferred_image(source, monkeypatch):
    _, mid = start_chain(source, "env_sandbox")
    reviews, hooks, published, domain = [], [], [], []
    monkeypatch.setattr(subtask_review, "submit", lambda tid, *_a, **_k: reviews.append(tid))
    monkeypatch.setattr(subtasks, "notify_terminal_plugin_hooks", lambda _db, row, *_a, **flags: hooks.append((row["id"], flags)))
    monkeypatch.setattr(events, "publish", lambda kind, subject, *_: published.append((kind, subject)))
    monkeypatch.setattr(events, "emit_domain_event", lambda event, data: domain.append((event, data)))

    # A historical callback from another branch of this root remains pending.
    old, hold = task(source), task(source)
    finish(old, "failed", error="旧分支失败")
    old_cb, = callbacks(old)
    assert json.loads(old_cb["decision"])["status"] == "pending"
    branch = schedule(source, old, hold)

    good, bad, spare = task(source), task(source), task(source)
    plan = schedule(mid, good, bad, trigger_mode="all_succeeded")
    stale = schedule(mid, good, bad, instruction="不能重复触发的同依赖计划")
    sibling = schedule(mid, spare, hold)
    independent = schedule(new_source(), hold)
    finish(spare, result="另一待触发分支的可交付产出。")
    assert not callbacks(spare)
    with storage.database() as db:
        db.execute("""INSERT INTO reply_media(id,subtask_id,name,mime,size_bytes,width,height,sha256,rel_path,created_at)
                      VALUES('test-img',?,'result.png','image/png',1,1,1,'test-hash','result.png',?)""",
                   (spare, subtasks.now()))
    subtasks.record_step(bad, 1, {"kind": "command", "status": "failed", "title": "验证监听端口"})
    reviews.clear()
    barrier = threading.Barrier(2, timeout=5)

    def complete(tid):
        barrier.wait()
        if tid == good:
            finish(tid, result="已完成关键交付。")
        else:
            blocker(tid, "env_sandbox", state="done", risk="当前沙箱禁止端口监听")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(complete, (good, bad)))
    # Repeat completion and recovery; neither may restore cancelled claims or reissue delivery.
    finish(good)
    blocker(bad, "env_sandbox")
    continuations.recover()
    continuations.recover()
    breaker = get_plan(plan["id"])
    card_mid = breaker["message_id"]
    assert breaker["halt_reason"] == "repeated_env_sandbox"
    assert get_plan(independent["id"])["status"] == "pending"
    for pid in (branch["id"], stale["id"], sibling["id"]):
        stopped = get_plan(pid)
        assert stopped["status"] == "cancelled" and stopped["halt_reason"] == "chain_circuit_broken"
        assert stopped["completed_at"] and not stopped["message_id"]
    assert [event for event in published if event[0] == "chat_done"] == [("chat_done", card_mid)]
    assert [data["message_id"] for event, data in domain if event == "decision.required"] == [card_mid]
    taken_over, = [tid for tid, flags in hooks if flags["handled_by_continuation"] and flags["delivery_deferred"] and tid in (good, bad)]
    assert not callbacks(taken_over) and taken_over not in reviews
    assert not callbacks(spare)
    with storage.database() as db:
        card = storage.fetch_turn(db, card_mid)
        assert {item["id"] for item in card["continuation_meta"]["subtasks"]} == {good, bad, spare}
        for evidence in ("已完成关键交付。", "另一待触发分支的可交付产出。", "验证监听端口"):
            assert evidence in card["reply"]
        assert db.execute("SELECT message_id FROM reply_media WHERE id='test-img'").fetchone()[0] == card_mid
        for tid in (taken_over, spare):
            meta = json.loads(db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()[0])
            assert meta["deferred_delivery_completed"] and not subtasks.has_deferred_delivery(meta)
        assert [row[0] for row in db.execute("SELECT id FROM messages WHERE json_extract(decision,'$.status')='pending'")] == [card_mid]
    resolution = json.loads(callbacks(old)[0]["decision"])["resolution"]
    assert (resolution["mode"], resolution["summary"], resolution["reply_message_id"]) == ("dismiss", "已收束至熔断确认卡", card_mid)
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: pytest.fail("熔断后不能重新打开已收束的回调卡"))
    assert subtask_review.review_subtask(old, old_cb["id"]) is None


def test_breaker_rolls_back_task_plan_and_releases_if_card_write_fails(source):
    _, mid = start_chain(source)
    good, bad, waiting = task(source), task(source), task(source)
    plan = schedule(mid, good, bad)
    sibling = schedule(mid, good, waiting)
    finish(good)
    with storage.database() as db:
        db.execute("""CREATE TRIGGER reject_breaker BEFORE INSERT ON messages
                      WHEN json_extract(new.decision, '$.circuit_break') IS NOT NULL
                      BEGIN SELECT raise(ABORT, 'test rejects breaker'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test rejects breaker"):
        blocker(bad, "code")
    assert subtasks.detail(bad)["status"] == "running"
    assert get_plan(plan["id"])["status"] == get_plan(sibling["id"])["status"] == "pending"
    assert read_snapshot(plan["id"]) is None and not callbacks(good)
    with storage.database() as db:
        meta = json.loads(db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (good,)).fetchone()[0])
        assert subtasks.has_deferred_delivery(meta)
        db.execute("DROP TRIGGER reject_breaker")
    blocker(bad, "code")
    assert get_plan(plan["id"])["halt_reason"] == "zero_progress_circuit_break"
    assert get_plan(sibling["id"])["status"] == "cancelled"


@pytest.mark.parametrize("action", ["dismiss", "resume"])
def test_card_dismiss_or_new_user_turn_with_visible_resolution(source, monkeypatch, action):
    _, mid = start_chain(source)
    ids = [task(source) for _ in range(4)]
    plan = schedule(mid, *ids)
    for i, tid in enumerate(ids[:-1]):
        finish(tid, result=f"产出{i}：" + "详细结果。" * 150)
    blocker(ids[-1], "code")
    card_mid = get_plan(plan["id"])["message_id"]
    with storage.database() as db:
        card = storage.fetch_turn(db, card_mid)
    assert len(card["reply"]) > 1200
    assert card["system_record"] == 0 and not card["content"]
    if action == "dismiss":
        resolved = messages.dismiss_decision(card_mid, messages.DismissDecision())["decision"]
        assert resolved["resolution"]["mode"] == "dismiss"
        with storage.database() as db:
            assert db.execute("SELECT max(id) FROM messages").fetchone()[0] == card_mid
        assert not continuations.has_ready()
        with pytest.raises(ValueError, match="已触发零进展熔断"):
            schedule(mid, ids[-1])
        return

    answer = web.DecisionReply(message_id=card_mid, mode="option", answers=[{
        "question_id": "q1", "mode": "option", "option_id": "resume",
    }])
    monkeypatch.setattr(web, "evaluate_guardian", lambda *_: None)
    resolutions = []
    user, _ = web.save("按新方案继续", "ollama", [], card_mid, "assistant", decision_reply=answer, decision_result=resolutions)
    resolved = resolutions[0][0]["decision"]
    assert resolved["resolution"]["reply_message_id"] == user["id"]
    with storage.database() as db:
        history = storage.context_messages(db, "rules", user["content"], user["domain"], before=user["id"])
    breaker_context, = [msg["content"] for msg in history if msg["role"] == "assistant" and "自动续跑已熔断" in msg["content"]]
    assert "用户已确认：改派更强模型或切换排查思路重试" in breaker_context
    fresh = schedule(user["id"], task(user["id"]))
    assert fresh["root_message_id"] == user["id"]
    assert (fresh["status"], fresh["no_progress_streak"], fresh["hop_count"]) == ("pending", 0, 0)
