"""P0 delivery, dependency and continuation gates."""

import asyncio
import json

import pytest

from backend.agent import tools
from backend.core import media, storage
from backend.runtime import continuations, subtask_review, subtasks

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
    parent = harness.dispatch(task_mode="execute")
    child = harness.dispatch(depends_on=[parent], dependency_mode="pipeline")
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
        downstream = subtasks._active_delivery_downstream_ids(db, row, outcome)
    assert downstream == ((child,) if outcome == "done" else ())
    assert harness.plan_row(plan)["status"] == ("triggered" if outcome in ("done", "partial") else "failed")
    claimed = subtasks.claim()
    if outcome == "done":
        assert claimed["id"] == child
        harness.finish(child, claimed["attempt"], "done", closeout_text(), auto_fallback=False)
        asyncio.run(harness.step_continuation())
    else:
        assert claimed is None
        assert harness.row(child)["status"] == "failed"
        if outcome == "partial":
            _, turn = asyncio.run(harness.step_continuation())
            assert "交付状态（delivery_status）：partial" in harness.main.prompts[-1]
            assert "结果摘要" in harness.main.prompts[-1]
            assert not turn.get("_continuation_error")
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
        expected = "triggered" if mode == "all_done" or outcome in ("done", "partial") else "failed"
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
        b = harness.dispatch(depends_on=[a], dependency_mode="pipeline")
        c = harness.dispatch(depends_on=[b], dependency_mode="pipeline")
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
    b = harness.dispatch(depends_on=[a], on_dep_fail="continue", dependency_mode="pipeline")
    c = harness.dispatch(depends_on=[b], dependency_mode="pipeline")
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
    b = harness.dispatch(depends_on=[a], dependency_mode="pipeline")
    c = harness.dispatch(depends_on=[b], on_dep_fail="skip", dependency_mode="pipeline")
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
    b = harness.dispatch(depends_on=[a], dependency_mode="pipeline")
    c = harness.dispatch(depends_on=[b], dependency_mode="pipeline")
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


@P0
def test_p0_07_real_incident_execute_pipeline_review_queue_execute(harness, monkeypatch):
    execute = harness.dispatch(task_mode="execute")
    review = harness.dispatch(task_mode="review", depends_on=[execute], dependency_mode="pipeline")
    queued = harness.dispatch(task_mode="execute", depends_on=[review])
    reviewed = []

    def submit(tid, mid, *, delivery):
        reviewed.append(tid)
        subtask_review.review_subtask(tid, mid, delivery=delivery, use_llm=False)

    monkeypatch.setattr(subtask_review, "submit", submit)
    assert subtasks.claim()["id"] == execute
    assert subtasks.claim() is None
    harness.finish(execute, 1, "done", "代码改动说明", auto_fallback=False)
    assert metadata(harness.row(execute))["delivery_deferred_by_downstream"] == [review]
    assert not harness.callbacks(execute)
    image_id = harness.add_pending_image(execute)
    media._cleanup_pending(4_000_000_000)
    assert subtasks.claim()["id"] == review
    assert subtasks.claim() is None
    harness.finish(review, 1, "done", (
        "<closeout>\nstatus: done\nanswer: 复审通过\ndid: 核对迁移脚本\n"
        "next: 合并功能分支。</closeout>"
    ), auto_fallback=False)

    review_callback = harness.check.queue_upstream_independent(review, queued)
    assert reviewed == [review]
    assert json.loads(review_callback["decision"])["status"] == "pending"
    assert metadata(harness.row(execute))["deferred_delivery_completed"]
    harness.check.gate_not_deferred_by_downstream(review)
    task = subtasks.claim()
    assert task["id"] == queued
    with storage.database() as db:
        assert db.execute("SELECT message_id FROM reply_media WHERE id=?", (image_id,)).fetchone()[0] == (
            review_callback["id"]
        )
        subtasks.task_messages(db, task)
    assert f"子任务 #{review}「" in task["_dependency_digest"]
    assert "核对迁移脚本" in task["_dependency_digest"]
    assert f"子任务 #{execute}「" not in task["_dependency_digest"]
    harness.finish(queued, 1, "done", "后续开发完成", auto_fallback=False)
    assert not harness.check.delivery_unique(execute)
    assert harness.check.queue_upstream_independent(review, queued)["id"] == review_callback["id"]
    assert len(harness.check.delivery_unique(queued)) == 1


@P0
@pytest.mark.parametrize("upstream_mode", ["review", "design"])
@pytest.mark.parametrize("outcome", ["done", "failed", "blocked", "waiting_auth"])
@pytest.mark.parametrize("with_plan", [False, True])
def test_p0_07_only_completed_gates_defer_to_pipeline(harness, upstream_mode, outcome, with_plan):
    parent = harness.dispatch(task_mode=upstream_mode)
    child = harness.dispatch(depends_on=[parent], dependency_mode="pipeline", on_dep_fail="continue")
    plan = harness.plan(parent) if with_plan else None
    assert subtasks.claim()["id"] == parent
    if outcome == "failed":
        harness.finish(parent, 1, "failed", error="前置任务失败", auto_fallback=False)
    else:
        text = "等待用户授权" if outcome == "waiting_auth" else closeout_text(outcome)
        harness.finish(parent, 1, "done", text, auto_fallback=False)
    assert subtasks.delivery_status(harness.row(parent)) == outcome
    if outcome == "done":
        assert metadata(harness.row(parent))["delivery_deferred_by_downstream"] == [child]
        assert not harness.callbacks(parent)
    else:
        harness.check.gate_not_deferred_by_downstream(parent)
    taken_over = with_plan and outcome in ("done", "failed")
    if taken_over:
        assert metadata(harness.row(parent))["delivery_deferred_by_plans"] == [plan]
        assert not harness.callbacks(parent)
    elif outcome != "done":
        callback, = harness.check.delivery_unique(parent)
        if outcome == "failed":
            assert json.loads(callback["decision"])["status"] == "pending"
    assert subtasks.claim()["id"] == child
    harness.finish(child, 1, "done", closeout_text(), auto_fallback=False)
    if with_plan:
        if taken_over:
            assert not harness.callbacks(parent)
            assert bool(metadata(harness.row(parent)).get("deferred_delivery_completed")) == (outcome == "done")
        ready = asyncio.run(harness.step_continuation())
        assert ready[0] == plan
        assert harness.plan_row(plan)["completed_at"]
    assert len(harness.check.delivery_unique(parent)) == (0 if taken_over or outcome == "done" else 1)
    delivered_ids = [item["id"] for item in continuations.delivery_items(harness.plan_row(plan))] if with_plan else []
    assert delivered_ids == ([parent] if taken_over and outcome != "done" else [])
    assert len(harness.check.delivery_unique(child)) == 1


@P0
@pytest.mark.parametrize(("outcome", "policy"), [
    ("done", "fail"), ("failed", "fail"), ("failed", "skip"), ("failed", "continue"),
])
def test_p0_07_queue_mode_preserves_order_digest_and_on_dep_fail(harness, outcome, policy):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent], on_dep_fail=policy)
    assert subtasks.claim()["id"] == parent
    assert subtasks.claim() is None
    result = "基线已更新" if outcome == "done" else None
    error = "基线更新失败" if outcome == "failed" else None
    harness.finish(parent, 1, outcome, result, error, auto_fallback=False)
    callback = harness.check.queue_upstream_independent(parent, child)
    if outcome == "failed":
        assert json.loads(callback["decision"])["status"] == "pending"

    task = subtasks.claim()
    if outcome == "done" or policy == "continue":
        assert task["id"] == child
        with storage.database() as db:
            subtasks.task_messages(db, task)
        assert f"子任务 #{parent}「" in task["_dependency_digest"]
        assert f"delivery_status）：{outcome}" in task["_dependency_digest"]
        if result:
            assert result in task["_dependency_digest"]
        harness.finish(child, 1, "done", "独立任务已完成", auto_fallback=False)
        assert len(harness.check.delivery_unique(child)) == 1
    else:
        assert task is None
        assert harness.row(child)["status"] == ("failed" if policy == "fail" else "cancelled")
    assert harness.check.queue_upstream_independent(parent, child)["id"] == callback["id"]
    execution = subtasks.execution(child)
    assert (execution["depends_on"], execution["dependency_mode"], execution["on_dep_fail"]) == (
        [parent], "queue", policy,
    )


@P0
@pytest.mark.parametrize(("requested", "with_dependency", "expected"), [
    ("", True, "queue"), ("pipeline", False, "queue"),
    ("pipeline", True, "pipeline"), ("auto", True, None),
])
def test_p0_07_dispatch_dependency_mode_response(harness, requested, with_dependency, expected):
    parent = harness.dispatch()
    with storage.database() as db:
        turn = storage.fetch_turn(db, harness.source)
    ok, payload, _, _ = tools.execute_tool("dispatch_subtask", {
        "prompt": "验证工具参数",
        "target_provider": "codex",
        "target_model": "test",
        "depends_on": [parent] if with_dependency else [],
        "dependency_mode": requested,
    }, turn)
    if expected is None:
        assert not ok and "dependency_mode" in payload["error"]
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM subtasks").fetchone()[0] == 1
    else:
        assert ok, payload
        assert payload["dependency_mode"] == harness.row(payload["subtask_id"])["dependency_mode"] == expected


@P0
def test_p0_07_queue_holds_downstream_during_pending_followup(harness):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent])
    assert subtasks.claim()["id"] == parent
    with storage.database() as db:
        db.execute("UPDATE subtask_messages SET status='done' WHERE subtask_id=?", (parent,))
    assert subtasks.send_message(parent, "核对补充范围", mode="queue")["action"] == "queued_live"
    subtasks.finish(parent, 1, "done", "初步结果", auto_fallback=False)
    assert not harness.callbacks(parent)
    task = subtasks.claim()
    assert (task["id"], task["attempt"]) == (parent, 2)
    assert subtasks.claim() is None
    harness.finish(parent, 2, "done", "补充核对完成", auto_fallback=False)
    assert "补充核对完成" in harness.check.queue_upstream_independent(parent, child)["reply"]
    assert subtasks.claim()["id"] == child


@P0
@pytest.mark.parametrize("queue_terminal", ["done", "cancelled"])
def test_p0_07_mixed_fanout_and_fanin_ownership(harness, queue_terminal):
    upstream = harness.dispatch()
    gate = harness.dispatch(task_mode="review")
    queued = harness.dispatch(depends_on=[upstream])
    pipeline = harness.dispatch(depends_on=[upstream, gate], dependency_mode="pipeline")
    for tid in (upstream, gate):
        assert subtasks.claim()["id"] == tid
        harness.finish(tid, 1, "done", closeout_text(), auto_fallback=False)
    assert not harness.callbacks(gate)
    assert metadata(harness.row(gate))["delivery_deferred_by_downstream"] == [pipeline]
    assert metadata(harness.row(upstream))["delivery_deferred_by_downstream"] == [pipeline]

    if queue_terminal == "done":
        assert subtasks.claim()["id"] == queued
        harness.finish(queued, 1, "done", closeout_text(), auto_fallback=False)
        assert len(harness.check.delivery_unique(queued)) == 1
    else:
        subtasks.cancel(queued)
    assert not harness.callbacks(upstream)
    assert metadata(harness.row(upstream))["delivery_deferred_by_downstream"] == [pipeline]
    subtasks.cancel(pipeline)
    assert len(harness.check.delivery_unique(upstream)) == 1
    assert not metadata(harness.row(upstream)).get("deferred_delivery_completed")
    assert len(harness.check.delivery_unique(gate)) == 1


@P0
def test_repaired_baseline_allows_pipeline_review_and_continuation(harness):
    execute = harness.dispatch(task_mode="execute")
    review = harness.dispatch(
        task_mode="review", depends_on=[execute], dependency_mode="pipeline", on_dep_fail="fail",
    )
    plan = harness.plan(review, mode="all_succeeded")
    assert subtasks.claim()["id"] == execute
    harness.finish(execute, 1, "done", (
        "<closeout>\nstatus: done\nblocker_kind: none\nanswer: 4 项失败已修复。\n"
        "verified: 基线双文件复现 4 failed；全量 pytest -q 2408 passed、3 skipped、0 failed\n</closeout>"
    ))
    row = harness.row(execute)
    assert metadata(row)["delivery_deferred_by_downstream"] == [review]
    assert subtasks.delivery_status(row) == "done"
    assert subtasks.blocker_kind(row) == "none"
    assert subtasks.callback_metadata(row, metadata(row), "done")["verification_summary"] == "验证通过"
    assert harness.plan_row(plan)["status"] == "pending"
    assert subtasks.claim()["id"] == review
    harness.finish(review, 1, "done", closeout_text())
    assert harness.plan_row(plan)["status"] == "triggered"
    assert harness.plan_row(plan)["no_progress_streak"] == 0


@P0
@pytest.mark.parametrize("declaration", ["", "status: done\nblocker_kind: code\n"])
def test_dependency_gate_explains_actual_verification_downgrade(harness, declaration):
    upstream = harness.dispatch()
    child = harness.dispatch(depends_on=[upstream], on_dep_fail="fail")
    assert subtasks.claim()["id"] == upstream
    harness.finish(upstream, 1, "done", (
        f"<closeout>\n{declaration}answer: 缓存键已经更新。\nverified: ruff 通过；pytest 4 failed\n</closeout>"
    ))
    assert subtasks.claim() is None
    row = harness.row(child)
    assert row["status"] == "failed"
    assert "partial / code" in row["error"]
    assert "pytest 4 failed" in row["error"]
    assert "缓存键已经更新" not in row["error"]


@P0
def test_execute_stage_gate_with_continuation_has_no_callback_review(harness, monkeypatch):
    reviews = []
    monkeypatch.setattr(subtask_review, "submit", lambda *args, **kwargs: reviews.append(args))
    tid = harness.dispatch(task_mode="execute")
    plan = harness.plan(tid, mode="all_succeeded")
    harness.finish(tid, subtasks.claim()["attempt"], "done", (
        "<closeout>\nstatus: done\nanswer: 冒烟验证通过。\nverified: pytest 12 passed\n"
        "next: 开发常驻适配器\n</closeout>"
    ))
    assert harness.plan_row(plan)["status"] == "triggered"
    assert not harness.callbacks(tid) and not reviews
    assert asyncio.run(harness.step_continuation())[0] == plan
    assert harness.plan_row(plan)["completed_at"]
    assert not harness.callbacks(tid) and not reviews


@P0
@pytest.mark.parametrize("outcome", ["done", "failed", "cancelled"])
def test_pipeline_only_reviews_final_delivery_or_releases_all_on_failure(harness, monkeypatch, outcome):
    reviews = []
    monkeypatch.setattr(subtask_review, "submit", lambda tid, *a, **kw: reviews.append(tid))
    ids = [harness.dispatch(task_mode="design")]
    for mode in ("execute", "review", "execute"):
        ids.append(harness.dispatch(task_mode=mode, depends_on=ids[-1:], dependency_mode="pipeline"))
    for index, tid in enumerate(ids[:-1]):
        assert subtasks.claim()["id"] == tid
        harness.finish(tid, 1, "done", closeout_text(), auto_fallback=False)
        with storage.database() as db:
            subtasks.recover_deferred_callbacks(db)
            assert [row["id"] for row in subtasks.dependency_delivery_rows(db, [tid])] == ids[:index + 1]
        assert not reviews and not any(harness.callbacks(mid) for mid in ids)
    if outcome == "cancelled":
        subtasks.cancel(ids[-1])
    else:
        assert subtasks.claim()["id"] == ids[-1]
        harness.finish(ids[-1], 1, outcome, "汇总" if outcome == "done" else None,
                       error="失败" if outcome == "failed" else None, auto_fallback=False)
    with storage.database() as db:
        subtasks.recover_deferred_callbacks(db)
    for tid in ids[:-1]:
        assert len(harness.check.delivery_unique(tid)) == (0 if outcome == "done" else 1)
        assert reviews.count(tid) == (0 if outcome == "done" else 1)
    if outcome == "done":
        assert len(harness.check.delivery_unique(ids[-1])) == 1
        assert reviews == ids[-1:]
