"""P1 recovery, races, legacy records, starvation and fallback."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from backend import app as web
from backend.core import storage
from backend.runtime import continuations, runners, subtask_review, subtasks
from backend.safety.policy import SafetyContext, get_safety_context, safety_context

from .harness import RuntimeEvent, closeout_text, metadata

P1 = pytest.mark.orchestration_p1


@P1
def test_p1_03_overlapping_async_safety_scopes_restore_main_chat(harness):
    async def overlap():
        first_entered, second_entered = asyncio.Event(), asyncio.Event()
        first_leave, second_leave = asyncio.Event(), asyncio.Event()

        async def scoped(mid, entered, leave):
            with safety_context(SafetyContext(scope_type="subtask", message_id=mid)):
                entered.set()
                await leave.wait()
                assert get_safety_context().message_id == mid

        first = asyncio.create_task(scoped(101, first_entered, first_leave))
        await first_entered.wait()
        second = asyncio.create_task(scoped(202, second_entered, second_leave))
        await second_entered.wait()
        first_leave.set()
        await first
        second_leave.set()
        await second
        assert get_safety_context().scope_type == "main_chat"

    asyncio.run(overlap())
    assert get_safety_context().scope_type == "main_chat"


@P1
def test_p1_02_waiting_approval_recovery_defers_until_continuation(harness):
    tid = harness.dispatch()
    task = subtasks.claim()
    assert task["id"] == tid
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='waiting_approval' WHERE id=?", (tid,))
    pid = harness.plan(tid)
    subtasks.recover()
    continuations.recover()
    subtasks.recover()
    continuations.recover()
    assert harness.row(tid)["status"] == "failed"
    assert harness.plan_row(pid)["status"] == "triggered"
    assert harness.callbacks(tid) == []
    assert metadata(harness.row(tid))["delivery_deferred_by_plans"] == [pid]
    asyncio.run(harness.step_continuation())
    assert harness.plan_row(pid)["completed_at"]
    assert harness.callbacks(tid) == []
    assert not subtasks.has_deferred_delivery(metadata(harness.row(tid)))


@P1
def test_p1_02_running_recovery_is_idempotent_and_keeps_handoff(harness):
    tid = harness.dispatch()
    assert subtasks.claim()["id"] == tid
    with storage.database() as db:
        db.execute("UPDATE subtasks SET retry_context=? WHERE id=?",
                   (json.dumps({"handoff_prompt": "保留交接证据"}), tid))
        db.execute("UPDATE subtask_messages SET status='processing' WHERE subtask_id=?", (tid,))
    subtasks.recover()
    subtasks.recover()
    row = harness.row(tid)
    assert (row["status"], row["attempt"]) == ("queued", 2)
    assert json.loads(row["retry_context"])["handoff_prompt"] == "保留交接证据"
    with storage.database() as db:
        inbox = db.execute("SELECT status FROM subtask_messages WHERE subtask_id=? AND role='user'",
                           (tid,)).fetchone()
    assert inbox["status"] == "pending"
    asyncio.run(harness.step_subtask())
    assert harness.row(tid)["status"] == "done"


@P1
@pytest.mark.parametrize("snapshot", ["ready", "replied", "missing"])
def test_p1_02_triggered_plan_recovery_converges(harness, snapshot):
    tid = harness.dispatch()
    pid = harness.plan(tid)
    task = subtasks.claim()
    harness.finish(tid, task["attempt"], "done", closeout_text(), auto_fallback=False)
    assert harness.plan_row(pid)["status"] == "triggered"
    if snapshot != "ready":
        ready = continuations.next_turn()
        assert ready[0] == pid
        mid = ready[1]["id"]
        with storage.database() as db:
            if snapshot == "replied":
                db.execute("UPDATE messages SET reply='已完成续跑' WHERE id=?", (mid,))
            else:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("UPDATE continuation_plans SET message_id=NULL WHERE id=?", (pid,))
                db.execute("DELETE FROM messages WHERE id=?", (mid,))
                db.execute("UPDATE continuation_plans SET message_id=? WHERE id=?", (mid, pid))
    continuations.recover()
    continuations.recover()
    plan = harness.plan_row(pid)
    if snapshot == "ready":
        assert plan["status"] == "triggered" and plan["completed_at"] is None
    elif snapshot == "replied":
        assert plan["completed_at"] and plan["status"] == "triggered"
    else:
        assert plan["status"] == "failed" and plan["completed_at"]
    assert len(harness.callbacks(tid)) <= 1


@P1
def test_p1_03_two_claimers_get_distinct_tasks(harness):
    ids = [harness.dispatch() for _ in range(2)]
    first, second = asyncio.run(harness.dual_claim())
    assert {first["id"], second["id"]} == set(ids)
    assert first["status"] == second["status"] == "running"
    harness.finish(first["id"], first["attempt"], "done", closeout_text(), auto_fallback=False)
    harness.finish(second["id"], second["attempt"], "done", closeout_text(), auto_fallback=False)
    next_ids = [harness.dispatch() for _ in range(2)]
    asyncio.run(harness.dual_workers(next_ids))
    assert all(harness.row(tid)["status"] == "done" for tid in next_ids)


@P1
def test_p1_03_finish_cancel_cas_and_steer_races(harness):
    for _ in range(3):
        tid = harness.dispatch()
        task = subtasks.claim()
        with storage.database() as db:
            db.execute("UPDATE subtask_messages SET status='done' WHERE subtask_id=?", (tid,))

        def cancel(tid=tid):
            try:
                subtasks.cancel(tid)
            except HTTPException as exc:
                assert exc.status_code == 409

        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(subtasks.finish, tid, task["attempt"], "done", closeout_text(),
                            None, None, None, auto_fallback=False)
            b = pool.submit(cancel)
            a.result()
            b.result()
        assert harness.row(tid)["status"] in ("done", "cancelled")
        harness.check.delivery_unique(tid)

    tid = harness.dispatch()
    task = subtasks.claim()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(subtasks.send_message, tid, "立刻纠偏", mode="steer")
        second = pool.submit(harness.finish, tid, task["attempt"], "done", "初轮结束",
                             auto_fallback=False)
        first.result()
        second.result()
    row = harness.row(tid)
    assert row["status"] in ("queued", "done")
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM subtask_messages WHERE subtask_id=? AND content='立刻纠偏'",
                          (tid,)).fetchone()[0] == 1
    if row["status"] == "queued":
        asyncio.run(harness.step_subtask())

    async def cancel_live():
        live = harness.dispatch()
        entered, release = asyncio.Event(), asyncio.Event()
        harness.adapters["codex"].queue(entered=entered, release=release)
        claimed = subtasks.claim()
        running = asyncio.create_task(subtasks.execute(claimed))
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.to_thread(subtasks.cancel, live)
        release.set()
        await running
        assert harness.row(live)["status"] == "cancelled"

    asyncio.run(cancel_live())


@P1
def test_p1_03_review_loses_race_to_new_plan(harness, monkeypatch):
    tid = harness.dispatch()
    task = subtasks.claim()
    harness.finish(tid, task["attempt"], "done", closeout_text("partial", "待复核"),
                   auto_fallback=False)
    callback = harness.callbacks(tid)[0]
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["fake"])

    def complete(*_args, **_kwargs):
        entered.set()
        assert release.wait(2)
        return {"reply": "润色版结论"}

    monkeypatch.setattr(subtask_review.aux_llm, "complete", complete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reviewing = pool.submit(subtask_review.review_subtask, tid, callback["id"])
        assert entered.wait(2)
        pid = harness.plan(tid)
        release.set()
        assert reviewing.result() is None
    assert harness.plan_row(pid)["status"] == "triggered"
    assert harness.callbacks(tid)[0]["reply"] == callback["reply"]


@P1
def test_p1_03_continuation_worker_yields_to_queued_user(harness, monkeypatch):
    tid = harness.dispatch()
    pid = harness.plan(tid)
    task = subtasks.claim()
    harness.finish(tid, task["attempt"], "done", closeout_text(), auto_fallback=False)
    monkeypatch.setattr(web, "has_queued_user_messages", lambda: True)

    async def once():
        worker = asyncio.create_task(web.continuation_worker(web.app))
        await asyncio.sleep(0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(once())
    assert harness.plan_row(pid)["status"] == "triggered"
    assert harness.plan_row(pid)["message_id"] is None


@P1
def test_p1_04_legacy_dirty_json_and_missing_snapshot(harness):
    tid = harness.dispatch()
    pid = harness.plan(tid)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET depends_on_json='{bad',runner_meta='null' WHERE id=?", (tid,))
        db.execute("DELETE FROM subtask_context WHERE subtask_id=?", (tid,))
        db.execute("UPDATE continuation_plans SET wait_for_subtask_ids='\"oops\"' WHERE id=?", (pid,))
    continuations.recover()
    assert harness.plan_row(pid)["status"] == "failed"
    asyncio.run(harness.step_subtask())
    assert harness.row(tid)["status"] == "done"
    assert subtasks.execution(tid)["delivery_status"] == "done"
    callback = harness.callbacks(tid)[0]
    with storage.database() as db:
        db.execute("UPDATE messages SET decision='corrupt' WHERE id=?", (callback["id"],))
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert subtasks.task_messages(db, dict(row))
    continuations.recover()
    assert harness.callbacks(tid)[0]["decision"] == "corrupt"


@P1
def test_p1_05_blocked_front_32_does_not_starve_ready_tail(harness):
    parent = harness.dispatch()
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (parent,))
    blocked = [harness.dispatch(depends_on=[parent]) for _ in range(32)]
    ready = [harness.dispatch() for _ in range(8)]
    task = subtasks.claim()
    assert task["id"] == ready[0]
    assert all(harness.row(tid)["status"] == "queued" for tid in blocked)


@P1
@pytest.mark.parametrize("failure", ["retryable", "approval_denied", "waiting_auth"])
def test_p1_06_fallback_waits_for_final_attempt(harness, monkeypatch, failure):
    monkeypatch.setattr(runners, "available_routes", lambda: {
        "codex": ["test"], "claude": ["backup"],
    })
    monkeypatch.setattr(storage, "read_behavior", lambda: "test -> backup")
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent])
    pid = harness.plan(parent, child)
    # RuntimeFailure is the executor's retryable error path.
    from backend.runtime.adapters.base import RuntimeFailure

    if failure == "waiting_auth":
        harness.adapters["codex"].queue(
            RuntimeEvent("delta", "等待用户授权"),
            RuntimeEvent("done", meta={"finish_reason": "stop"}),
        )
    else:
        harness.adapters["codex"].queue(failure=RuntimeFailure(
            "审批被拒绝" if failure == "approval_denied" else "连接中断"
        ))
    asyncio.run(harness.step_subtask())
    row = harness.row(parent)
    if failure in ("approval_denied", "waiting_auth"):
        assert row["status"] == ("failed" if failure == "approval_denied" else "done")
        if failure == "waiting_auth":
            assert subtasks.delivery_status(row) == "waiting_auth"
        assert harness.plan_row(pid)["status"] == "pending"
        assert harness.row(child)["status"] == "queued"
        return
    assert row["status"] == "queued" and row["attempt"] == 2
    assert row["target_provider"] == "claude"
    assert "## 上一轮执行交接" in row["retry_context"]
    assert harness.plan_row(pid)["status"] == "pending"
    assert harness.row(child)["status"] == "queued"
    asyncio.run(harness.step_subtask())
    assert harness.row(parent)["status"] == "done"
    assert harness.adapters["claude"].turns[-1].user_text.count("## 上一轮执行交接") == 1
    asyncio.run(harness.step_subtask())
    assert harness.row(child)["status"] == "done"
    assert harness.plan_row(pid)["status"] == "triggered"
    asyncio.run(harness.step_continuation())
    assert harness.plan_row(pid)["completed_at"]
    with storage.database() as db:
        fallback_steps = db.execute(
            "SELECT count(*) FROM subtask_steps WHERE subtask_id=? AND kind='model_fallback'",
            (parent,),
        ).fetchone()[0]
    assert fallback_steps == 1
