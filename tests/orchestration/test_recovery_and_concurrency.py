"""P1 recovery, races, legacy records, starvation and fallback."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from fastapi import HTTPException

from backend import app as web
from backend.core import media, storage
from backend.runtime import continuations, runners, subtask_review, subtasks
from backend.safety import policy as safety_policy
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
def test_p1_03_async_safety_context_propagates_only_with_contextvars(harness):
    async def check():
        previous = getattr(safety_policy._SAFETY_CTX_LOCAL, "ctx", None)
        safety_policy._SAFETY_CTX_LOCAL.ctx = SafetyContext(scope_type="subtask", message_id=999)
        try:
            assert get_safety_context().scope_type == "main_chat"
            with safety_context(SafetyContext(scope_type="subtask", message_id=101)):
                assert (await asyncio.to_thread(get_safety_context)).message_id == 101
                with ThreadPoolExecutor(max_workers=1) as pool:
                    assert (await asyncio.wrap_future(pool.submit(get_safety_context))).scope_type == "main_chat"
            assert get_safety_context().scope_type == "main_chat"
        finally:
            safety_policy._SAFETY_CTX_LOCAL.ctx = previous

    asyncio.run(check())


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
@pytest.mark.parametrize("with_plan", [False, True])
def test_p1_02_followup_approval_recovery_delivers_current_attempt(harness, with_plan):
    tid = harness.dispatch()
    first = subtasks.claim()
    harness.finish(tid, first["attempt"], "done", closeout_text(), auto_fallback=False)
    old_mid = harness.callbacks(tid)[0]["id"]
    subtasks.send_message(tid, "追问本轮结果")
    second = subtasks.claim()
    assert second["attempt"] == 2
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='waiting_approval' WHERE id=?", (tid,))
    pid = harness.plan(tid) if with_plan else None

    subtasks.recover()
    row = harness.row(tid)
    assert row["status"] == "failed" and row["attempt"] == 2
    assert harness.callbacks(tid)[0]["id"] == old_mid
    if with_plan:
        assert harness.plan_row(pid)["status"] == "triggered"
        assert [cb["id"] for cb in harness.callbacks(tid)] == [old_mid]
        assert metadata(row)["delivery_deferred_by_plans"] == [pid]
        asyncio.run(harness.step_continuation())
        assert not subtasks.has_deferred_delivery(metadata(harness.row(tid)))
    else:
        callbacks = harness.callbacks(tid)
        assert len(callbacks) == 2
        assert row["result_message_id"] == callbacks[-1]["id"] != old_mid
        assert metadata(row)["callback_deliveries"][str(callbacks[-1]["id"])]["status"] == "failed"
        assert callbacks[-1]["decision"] is not None


@P1
@pytest.mark.parametrize("mode", ["callback", "other"])
@pytest.mark.parametrize("plan_state", ["triggered", "pending"])
def test_p1_02_approval_recovery_settles_upstream_by_delivery_owner(
    harness, monkeypatch, mode, plan_state,
):
    upstream = harness.dispatch()
    downstream = harness.dispatch(depends_on=[upstream], dependency_mode="pipeline")
    upstream_task = subtasks.claim()
    harness.finish(upstream, upstream_task["attempt"], "done", closeout_text(), auto_fallback=False)
    assert subtasks.has_deferred_delivery(metadata(harness.row(upstream)))
    blocker = harness.dispatch() if plan_state == "pending" else None
    pid = harness.plan(downstream, blocker) if blocker else harness.plan(downstream)
    task = subtasks.claim()
    assert task["id"] == downstream
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='waiting_approval',delivery_mode=? WHERE id=?",
                   (mode, downstream))

    calls = []
    original_terminal = continuations.on_terminal
    original_hook = subtasks.notify_terminal_plugin_hooks

    def terminal(db, tid):
        calls.append(("continuation", tid))
        return original_terminal(db, tid)

    def hook(db, row, *args, **kwargs):
        calls.append(("hook", row["id"], kwargs))
        return original_hook(db, row, *args, **kwargs)

    monkeypatch.setattr(continuations, "on_terminal", terminal)
    monkeypatch.setattr(subtasks, "notify_terminal_plugin_hooks", hook)
    subtasks.recover()
    assert [call[0] for call in calls if call[1] == downstream] == ["continuation", "hook"]
    flags = next(call[2] for call in calls if call[0] == "hook" and call[1] == downstream)
    deferred = mode == "callback" and plan_state == "triggered"
    assert flags["handled_by_continuation"] == deferred
    assert flags["delivery_deferred"] == (deferred or plan_state == "pending")
    assert bool(subtasks.has_deferred_delivery(metadata(harness.row(downstream)))) == deferred
    assert bool(subtasks.has_deferred_delivery(metadata(harness.row(upstream)))) == deferred
    assert harness.plan_row(pid)["status"] == plan_state
    if deferred:
        assert not harness.callbacks(downstream)
    elif mode == "callback":
        assert len(harness.callbacks(downstream)) == 1


@P1
@pytest.mark.parametrize(("task_mode", "dependency_mode", "keep_decision"), [
    ("execute", "queue", True), ("execute", "pipeline", False),
    ("review", "pipeline", True), ("design", "pipeline", True),
])
def test_p1_02_approval_recovery_preserves_independent_retry_card(
    harness, task_mode, dependency_mode, keep_decision,
):
    parent = harness.dispatch(task_mode=task_mode)
    child = harness.dispatch(depends_on=[parent], dependency_mode=dependency_mode, on_dep_fail="continue")
    assert subtasks.claim()["id"] == parent
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='waiting_approval' WHERE id=?", (parent,))
    subtasks.recover()
    continuations.recover()
    callback, = harness.check.delivery_unique(parent)
    assert bool(callback["decision"]) == keep_decision
    assert subtasks.claim()["id"] == child
    harness.finish(child, 1, "done", "下游完成", auto_fallback=False)
    assert harness.check.delivery_unique(parent)[0]["id"] == callback["id"]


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
    assert not subtasks._running_tasks
    assert not subtasks._active_handles
    assert not subtasks._cancel_events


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
def test_p1_03_queue_downstream_does_not_abort_subtask_review(harness, monkeypatch):
    tid = harness.dispatch()
    assert subtasks.claim()["id"] == tid
    harness.finish(tid, 1, "done", closeout_text(), auto_fallback=False)
    callback, = harness.check.delivery_unique(tid)
    entered = threading.Event()
    release = threading.Event()
    polished = "润色版结论：迁移脚本已通过验证，可以开始下一轮发布核查。"
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["fake"])

    def complete(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        return {
            "reply": polished, "options_prompt": "下一步如何安排？",
            "options": [{"label": "核查发布候选版本"}, {"label": "执行补充回归验证"}],
        }

    monkeypatch.setattr(subtask_review.aux_llm, "complete", complete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reviewing = pool.submit(subtask_review.review_subtask, tid, callback["id"])
        try:
            assert entered.wait(5)
            child = harness.dispatch(depends_on=[tid])
        finally:
            release.set()
        review = reviewing.result(timeout=5)
        assert review and review["decision"] and not review["summary"]
    callback = harness.check.queue_upstream_independent(tid, child)
    assert callback["reply"] == "交付内容。"  # Do not replace a complete inline delivery.
    assert json.loads(callback["decision"])["status"] == "pending"


@P1
def test_p1_03_continuation_worker_yields_to_queued_user(harness, monkeypatch):
    tid = harness.dispatch()
    pid = harness.plan(tid)
    task = subtasks.claim()
    harness.finish(tid, task["attempt"], "done", closeout_text(), auto_fallback=False)
    entered = threading.Event()
    queue = {"waiting": True}

    def has_queued_user():
        entered.set()
        return queue["waiting"]

    monkeypatch.setattr(web, "has_queued_user_messages", has_queued_user)
    started = asyncio.Event()

    def start_chat(_app, _lock, _plan_id, _turn):
        try:
            started.set()
            return asyncio.create_task(asyncio.sleep(0))
        finally:
            _lock.release()

    monkeypatch.setattr(web, "start_continuation_chat", start_chat)

    async def once():
        worker = asyncio.create_task(web.continuation_worker(web.app))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert harness.plan_row(pid)["message_id"] is None
            queue["waiting"] = False
            await asyncio.wait_for(started.wait(), 2)
            assert harness.plan_row(pid)["message_id"] is not None
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(once())
    assert harness.plan_row(pid)["status"] == "triggered"
    assert harness.plan_row(pid)["message_id"] is not None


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
    row = harness.row(tid)
    assert row["status"] == "done"
    assert "task:upstream_context" in metadata(row)["taint_sources"]
    assert subtasks.execution(tid)["delivery_status"] == "done"
    callback = harness.callbacks(tid)[0]
    with storage.database() as db:
        db.execute("UPDATE messages SET decision='corrupt' WHERE id=?", (callback["id"],))
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert subtasks.task_messages(db, dict(row))
    continuations.recover()
    assert harness.callbacks(tid)[0]["decision"] == "corrupt"


@pytest.mark.real_storage_init
@P1
@pytest.mark.parametrize("terminal_child", [False, True])
def test_p1_04_upgrade_migration_recovers_legacy_deferred_upstream(harness, terminal_child):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent], dependency_mode="pipeline")
    assert subtasks.claim()["id"] == parent
    harness.finish(parent, 1, "done", "旧版延迟交付", auto_fallback=False)
    assert metadata(harness.row(parent))["delivery_deferred_by_downstream"] == [child]
    image_id = harness.add_pending_image(parent)
    plan = harness.plan(child) if terminal_child else None
    with storage.database() as db:
        if terminal_child:
            # Crash before recovering a terminal child and its continuation plan.
            db.execute("UPDATE subtasks SET status='done' WHERE id=?", (child,))
        db.execute("ALTER TABLE subtasks DROP COLUMN dependency_mode")
    storage.init()
    storage.init()
    assert harness.row(child)["dependency_mode"] == "queue"
    with storage.database() as db:
        assert not subtasks.has_live_deferred_delivery(db, harness.row(parent))
        assert [row["id"] for row in subtasks.dependency_delivery_rows(db, [child])] == [child]

    for _ in range(2):
        subtasks.recover()
        continuations.recover()
    callback = harness.check.queue_upstream_independent(parent, child)
    assert "旧版延迟交付" in callback["reply"]
    media._cleanup_pending(4_000_000_000)
    with storage.database() as db:
        assert db.execute("SELECT message_id FROM reply_media WHERE id=?", (image_id,)).fetchone()[0] == callback["id"]

    if terminal_child:
        assert f"子任务 #{parent}「" not in harness.plan_row(plan)["dependency_context"]
        assert asyncio.run(harness.step_continuation())[0] == plan
    else:
        assert subtasks.claim()["id"] == child
        harness.finish(child, 1, "done", "迁移后下游完成", auto_fallback=False)
        assert len(harness.check.delivery_unique(child)) == 1
    assert harness.check.queue_upstream_independent(parent, child)["id"] == callback["id"]


@P1
@pytest.mark.parametrize("dispatch_first", [False, True])
def test_p1_04_dispatch_pipeline_finish_race_unique_delivery(harness, monkeypatch, dispatch_first):
    parent = harness.dispatch()
    assert subtasks.claim()["id"] == parent
    with storage.database() as db:
        db.execute("UPDATE subtask_messages SET status='done' WHERE subtask_id=?", (parent,))
    locked, contending = threading.Event(), threading.Event()
    thread = threading.local()
    database = subtasks.database

    def trace(statement):
        if statement == "BEGIN IMMEDIATE":
            contending.set()

    @contextmanager
    def traced_database():
        with database() as db:
            if getattr(thread, "contender", False):
                db.set_trace_callback(trace)
            yield db

    def hold_write_lock(original):
        def wrapper(db, tid):
            locked.set()
            assert contending.wait(5)
            return original(db, tid)
        return wrapper

    monkeypatch.setattr(subtasks, "database", traced_database)
    if dispatch_first:
        monkeypatch.setattr(storage, "reply_anchor", hold_write_lock(storage.reply_anchor))
    else:
        monkeypatch.setattr(continuations, "on_terminal", hold_write_lock(continuations.on_terminal))

    def dispatch():
        return harness.dispatch(depends_on=[parent], dependency_mode="pipeline")

    def finish():
        subtasks.finish(parent, 1, "done", "前置成果", auto_fallback=False)

    def contend(action):
        thread.contender = True
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (dispatch, finish) if dispatch_first else (finish, dispatch)
        winner = pool.submit(first)
        assert locked.wait(5)
        loser = pool.submit(contend, second)
        winner.result(timeout=5)
        loser.result(timeout=5)
        child = (winner if dispatch_first else loser).result()
    assert len(harness.callbacks(parent)) == (0 if dispatch_first else 1)
    assert metadata(harness.row(parent)).get("delivery_deferred_by_downstream", []) == (
        [child] if dispatch_first else []
    )
    assert subtasks.claim()["id"] == child
    harness.finish(child, 1, "done", "下游成果", auto_fallback=False)
    assert len(harness.check.delivery_unique(child)) == 1
    assert len(harness.check.delivery_unique(parent)) == (0 if dispatch_first else 1)
    assert bool(metadata(harness.row(parent)).get("deferred_delivery_completed")) == dispatch_first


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
@pytest.mark.parametrize("dirty", ["object", "scalar"])
def test_p1_05_nonarray_dependency_json_is_unblocked(harness, dirty):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent], dependency_mode="pipeline")
    raw = json.dumps({"id": parent}) if dirty == "object" else str(parent)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET depends_on_json=? WHERE id=?", (raw, child))
    parent_task = subtasks.claim()
    assert parent_task["id"] == parent
    harness.finish(parent, parent_task["attempt"], "done", closeout_text(), auto_fallback=False)
    assert len(harness.callbacks(parent)) == 1
    assert not subtasks.has_deferred_delivery(metadata(harness.row(parent)))
    assert subtasks.claim()["id"] == child


@P1
def test_p1_05_string_numeric_dependencies_do_not_fill_first_batch(harness):
    parent = harness.dispatch()
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (parent,))
    blocked = [harness.dispatch(depends_on=[parent]) for _ in range(32)]
    with storage.database() as db:
        db.executemany("UPDATE subtasks SET depends_on_json=? WHERE id=?",
                       [(json.dumps([str(parent)]), tid) for tid in blocked])
    ready = harness.dispatch()
    assert subtasks.claim()["id"] == ready
    assert all(harness.row(tid)["status"] == "queued" for tid in blocked)


@P1
def test_p1_05_zero_padded_numeric_dependency_agrees_with_delivery_owner(harness):
    parent = harness.dispatch()
    child = harness.dispatch(depends_on=[parent], dependency_mode="pipeline")
    with storage.database() as db:
        db.execute("UPDATE subtasks SET depends_on_json=? WHERE id=?",
                   (json.dumps([f"{parent:03d}"]), child))
    parent_task = subtasks.claim()
    assert parent_task["id"] == parent
    assert subtasks.claim() is None
    harness.finish(parent, parent_task["attempt"], "done", closeout_text(), auto_fallback=False)
    assert not harness.callbacks(parent)
    assert subtasks.has_deferred_delivery(metadata(harness.row(parent)))
    child_task = subtasks.claim()
    assert child_task["id"] == child
    harness.finish(child, child_task["attempt"], "done", closeout_text(), auto_fallback=False)
    assert not subtasks.has_deferred_delivery(metadata(harness.row(parent)))


@P1
def test_p1_05_failed_dependency_prefix_advances_to_next_batch(harness):
    parent = harness.dispatch()
    blocked = [harness.dispatch(depends_on=[parent], on_dep_fail=(
        "skip" if index % 2 else "fail"
    )) for index in range(32)]
    ready = harness.dispatch()
    # The children were admitted while the prerequisite was still viable.
    parent_task = subtasks.claim()
    assert parent_task["id"] == parent
    harness.finish(parent, parent_task["attempt"], "failed", None, "上游失败", auto_fallback=False)
    assert subtasks.claim()["id"] == ready
    assert [harness.row(tid)["status"] for tid in blocked] == [
        "cancelled" if index % 2 else "failed" for index in range(32)
    ]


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
