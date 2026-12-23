"""P0 delivery, dependency and continuation gates."""

import asyncio

import pytest

from backend.agent import tools
from backend.core import storage
from backend.runtime import continuations, subtasks

from .harness import RuntimeEvent, RuntimeFailure, closeout_text, metadata

P0 = pytest.mark.orchestration_p0


@P0
@pytest.mark.parametrize("execution", ["done", "failed", "cancelled"])
def test_p0_01_execution_closeout_matrix(harness, execution):
    for closeout, expected_done in [
        (None, "done"), ("done", "done"), ("partial", "partial"),
        ("blocked", "blocked"), ("failed", "failed"),
    ]:
        tid = harness.dispatch()
        task = subtasks.claim()
        assert task["id"] == tid
        text = closeout_text(closeout) if closeout else "旧版任务已完成。"
        harness.finish(tid, task["attempt"], execution, text,
                       auto_fallback=False, meta={"sandbox": "read-only"})
        row = harness.row(tid)
        expected = expected_done if execution == "done" else "failed"
        assert subtasks.delivery_status(row) == expected, (execution, closeout)
        assert subtasks.callback_metadata(row, metadata(row), expected)["delivery_status"] == expected
        callbacks = harness.check.delivery_unique(tid)
        assert len(callbacks) == 1
        assert metadata(row)["callback_deliveries"][str(callbacks[0]["id"])]["status"] == expected


@P0
def test_p0_01_risk_auth_and_attempt_report_isolation(harness, monkeypatch):
    risk = harness.dispatch()
    task = subtasks.claim()
    harness.finish(risk, task["attempt"], "done", closeout_text("done", "验证未通过"),
                    auto_fallback=False)
    assert subtasks.delivery_status(harness.row(risk)) == "partial"

    tid = harness.dispatch()
    monkeypatch.setattr(subtasks, "_long_report", lambda _text: True)
    monkeypatch.setattr(subtasks, "_save_report", lambda *_args: "old-report.md")
    first = subtasks.claim()
    harness.finish(tid, first["attempt"], "done", "很长的旧报告", auto_fallback=False)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running',attempt=2 WHERE id=?", (tid,))
    monkeypatch.setattr(subtasks, "_long_report", lambda _text: False)
    harness.finish(tid, 2, "done", "等待用户授权", auto_fallback=False)
    row = harness.row(tid)
    assert row["report_path"] == "old-report.md"
    assert metadata(row)["delivery_report_path"] is None
    assert subtasks.delivery_status(row) == "waiting_auth"
    with storage.database() as db:
        turn = storage.fetch_turn(db, harness.source)
    for name, args in (
        ("list_subtasks", {"limit": 4}),
        ("get_subtask_result", {"subtask_id": tid}),
    ):
        ok, payload, _, _ = tools.execute_tool(name, args, turn)
        assert ok, payload
        item = (next(item for item in payload["subtasks"] if item["id"] == tid)
                if name == "list_subtasks" else payload["subtask"])
        assert item["delivery_status"] == "waiting_auth" and item["waiting_auth"]


@P0
@pytest.mark.parametrize("outcome", ["done", "partial", "blocked", "failed"])
def test_p0_01_real_runner_classification_reaches_dependencies_and_plan(harness, outcome):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent])
    plan = harness.plan(parent, mode="all_succeeded")
    if outcome == "failed":
        harness.adapters["codex"].queue(failure=RuntimeFailure("执行失败"))
    else:
        harness.adapters["codex"].queue(
            RuntimeEvent("delta", closeout_text(outcome)),
            RuntimeEvent("done", meta={"finish_reason": "stop"}),
        )
    asyncio.run(harness.step_subtask())
    row = harness.row(parent)
    assert row["status"] == ("failed" if outcome == "failed" else "done")
    assert subtasks.delivery_status(row) == outcome
    assert subtasks.callback_metadata(row, metadata(row), outcome)["delivery_status"] == outcome
    with storage.database() as db:
        downstream = subtasks._active_downstream_ids(db, parent, outcome)
    assert downstream == ((child,) if outcome == "done" else ())
    assert harness.plan_row(plan)["status"] == ("triggered" if outcome == "done" else "failed")
    claimed = subtasks.claim()
    if outcome == "done":
        assert claimed["id"] == child
        harness.finish(child, claimed["attempt"], "done", closeout_text(), auto_fallback=False)
        asyncio.run(harness.step_continuation())
    else:
        assert claimed is None
        assert harness.row(child)["status"] == "failed"
    assert not subtasks.has_deferred_delivery(metadata(harness.row(parent)))


@P0
@pytest.mark.parametrize("policy", ["fail", "skip", "continue", "invalid"])
def test_p0_02_dependency_policy_matrix(harness, policy):
    for outcome in ("done", "partial", "blocked", "failed", "waiting_auth", "missing"):
        parent = harness.dispatch()
        child = harness.dispatch(depends_on=[parent], on_dep_fail="fail" if policy == "invalid" else policy)
        if policy == "invalid":
            with storage.database() as db:
                db.execute("UPDATE subtasks SET on_dep_fail='invalid' WHERE id=?", (child,))
        if outcome == "missing":
            parent_task = subtasks.claim()
            harness.finish(parent, parent_task["attempt"], "done", closeout_text(), auto_fallback=False)
            with storage.database() as db:
                db.execute("UPDATE subtasks SET depends_on_json='[99999999]' WHERE id=?", (child,))
        else:
            parent_task = subtasks.claim()
            assert parent_task["id"] == parent
            if outcome == "failed":
                harness.finish(parent, 1, "failed", error="明确失败原因", auto_fallback=False)
            elif outcome == "waiting_auth":
                harness.finish(parent, 1, "done", "等待用户授权", auto_fallback=False)
            else:
                harness.finish(parent, 1, "done", closeout_text(
                    outcome, "" if outcome == "done" else "实际风险原因"
                ), auto_fallback=False)
        claimed = subtasks.claim()
        should_run = outcome == "done" or policy == "continue"
        assert (claimed is not None and claimed["id"] == child) == should_run, (policy, outcome)
        row = harness.row(child)
        if should_run:
            assert row["status"] == "running"
        else:
            assert row["status"] == ("cancelled" if policy == "skip" else "failed")
            assert "None" not in row["error"]
            assert outcome in row["error"]
            if outcome in ("blocked", "partial"):
                assert "实际风险原因" in row["error"]


@P0
@pytest.mark.parametrize("mode", ["all_done", "all_succeeded"])
def test_p0_03_combined_continuation_gate(harness, mode):
    for outcome in ("done", "partial", "blocked", "failed", "waiting_auth"):
        source = harness.new_source()
        first = harness.dispatch(source=source)
        second = harness.dispatch(source=source)
        plan = harness.plan(first, second, source=source, mode=mode)
        harness.finish(first, subtasks.claim()["attempt"], "done", "旧版无 closeout 的成果", auto_fallback=False)
        assert harness.plan_row(plan)["status"] == "pending"
        task = subtasks.claim()
        if outcome == "failed":
            harness.finish(second, task["attempt"], "failed", error="执行失败", auto_fallback=False)
        elif outcome == "waiting_auth":
            harness.finish(second, task["attempt"], "done", "等待用户授权", auto_fallback=False)
        else:
            harness.finish(second, task["attempt"], "done", closeout_text(outcome), auto_fallback=False)
        expected = "triggered" if mode == "all_done" or outcome == "done" else "failed"
        assert harness.plan_row(plan)["status"] == expected, (mode, outcome)
        if expected == "failed":
            assert outcome in harness.plan_row(plan)["error"]
            assert len(harness.callbacks(first)) + int(
                metadata(harness.row(first)).get("deferred_delivery_completed", False)
            ) == 1
        else:
            if outcome == "waiting_auth":
                assert len(harness.callbacks(second)) == 1
            asyncio.run(harness.step_continuation())
            assert harness.plan_row(plan)["completed_at"]


@P0
def test_p0_06_deferred_chain_has_one_delivery_owner(harness):
    for last in ("done", "failed", "cancelled"):
        a = harness.dispatch()
        b = harness.dispatch(depends_on=[a])
        c = harness.dispatch(depends_on=[b])
        plan = harness.plan(c)
        harness.finish(a, subtasks.claim()["attempt"], "done", closeout_text(), auto_fallback=False)
        assert not harness.callbacks(a)
        harness.finish(b, subtasks.claim()["attempt"], "done", closeout_text(), auto_fallback=False)
        assert not harness.callbacks(b)
        c_task = subtasks.claim()
        harness.finish(c, c_task["attempt"], last, closeout_text() if last == "done" else None,
                       "末端失败" if last == "failed" else None, auto_fallback=False)
        assert harness.plan_row(plan)["status"] == "triggered"
        asyncio.run(harness.step_continuation())
        for tid in (a, b, c):
            assert len(harness.check.delivery_unique(tid)) <= 1
            assert not subtasks.has_deferred_delivery(metadata(harness.row(tid)))


@P0
@pytest.mark.parametrize("outcome", ["partial", "blocked"])
def test_p0_06_non_success_upstream_continues_without_duplicate_delivery(harness, outcome):
    a = harness.dispatch()
    b = harness.dispatch(depends_on=[a], on_dep_fail="continue")
    c = harness.dispatch(depends_on=[b])
    plan = harness.plan(c)
    harness.finish(a, subtasks.claim()["attempt"], "done", closeout_text(outcome),
                   auto_fallback=False)
    assert len(harness.callbacks(a)) == (1 if outcome == "blocked" else 0)
    assert subtasks.claim()["id"] == b
    harness.finish(b, 1, "done", closeout_text(), auto_fallback=False)
    assert subtasks.claim()["id"] == c
    harness.finish(c, 1, "done", closeout_text(), auto_fallback=False)
    assert harness.plan_row(plan)["status"] == "triggered"
    asyncio.run(harness.step_continuation())
    for tid in (a, b, c):
        assert len(harness.check.delivery_unique(tid)) <= 1


@P0
def test_p0_06_failed_middle_skips_tail_and_fails_plan(harness):
    a = harness.dispatch()
    b = harness.dispatch(depends_on=[a])
    c = harness.dispatch(depends_on=[b], on_dep_fail="skip")
    plan = harness.plan(c, mode="all_succeeded")
    harness.finish(a, subtasks.claim()["attempt"], "done", closeout_text(), auto_fallback=False)
    assert subtasks.claim()["id"] == b
    harness.finish(b, 1, "failed", error="执行失败", auto_fallback=False)
    assert subtasks.claim() is None
    assert harness.row(c)["status"] == "cancelled"
    assert harness.plan_row(plan)["status"] == "failed"
    assert harness.plan_row(plan)["message_id"] is not None
    for tid in (a, b, c):
        assert len(harness.check.delivery_unique(tid)) <= 1


@P0
def test_p0_06_user_stops_triggered_plan_and_settles_chain_once(harness):
    a = harness.dispatch()
    b = harness.dispatch(depends_on=[a])
    c = harness.dispatch(depends_on=[b])
    plan = harness.plan(c)
    for tid in (a, b, c):
        task = subtasks.claim()
        assert task["id"] == tid
        harness.finish(tid, task["attempt"], "done", closeout_text(), auto_fallback=False)
    ready = continuations.next_turn()
    assert ready[0] == plan
    continuations.finish_delivery(plan, ready[1]["id"], stopped=True)
    assert harness.plan_row(plan)["status"] == "cancelled"
    assert harness.plan_row(plan)["error"] == continuations.STOPPED_ERROR
    with storage.database() as db:
        message = db.execute("SELECT reply FROM messages WHERE id=?", (ready[1]["id"],)).fetchone()
    assert message["reply"]
    for tid in (a, b, c):
        assert len(harness.check.delivery_unique(tid)) <= 1
