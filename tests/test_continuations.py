import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, contextmanager

import httpx
import pytest
from fastapi import HTTPException

from backend import app as web
from backend.agent import harness, tool_schemas, tools
from backend.api import events as event_api
from backend.api import messages
from backend.core import config, events, storage
from backend.knowledge import organizer
from backend.runtime import (
    app_mcp,
    budget_guard,
    continuations,
    subtask_review,
    subtasks,
)
from backend.runtime.adapters.process import get_current_cancel_token


@pytest.fixture
def source(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "TOKEN", "continuation-test")
    monkeypatch.setattr(web, "FAST", "test-model")
    monkeypatch.setattr(web, "selection", lambda: ("ollama", "test-model"))
    monkeypatch.setattr(web.compaction, "maybe_auto_compact", lambda **_: None)
    monkeypatch.setattr(organizer, "submit", lambda _: None)
    monkeypatch.setattr(organizer, "submit_subtask_wiki", lambda _: None)
    monkeypatch.setattr(
        subtasks.semantic_router, "classify_subtask_completion", lambda _: None
    )
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    init_test_db()
    return new_source()


def new_source():
    with storage.database() as db:
        return db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work','前置工作','收到',?,0)""",
            (subtasks.now(),),
        ).lastrowid


def task(source, *, status="running", depends_on=None, on_failure="fail", dependency_mode="queue"):
    with storage.database() as db:
        return db.execute(
            """INSERT INTO subtasks(
                 message_id,title,prompt,target_provider,target_model,created_at,
                 status,delivery_mode,depends_on_json,on_dep_fail,dependency_mode
               ) VALUES(?,'准备材料','准备材料','codex','test',?,?,'callback',?,?,?)""",
            (source, subtasks.now(), status, json.dumps(depends_on), on_failure, dependency_mode),
        ).lastrowid


def schedule(source, *ids, instruction="继续核查并汇报。", **options):
    body = continuations.Schedule(
        wait_for_subtask_ids=list(ids),
        instruction=instruction,
        **options,
    )
    return continuations.schedule(source, body)


def get_plan(plan_id):
    return next(plan for plan in continuations.listing() if plan["id"] == plan_id)


def finish(tid, status="done", result="前置工作已完成。", error=None):
    subtasks.finish(tid, 1, status, result, error, auto_fallback=False)


def callbacks(tid):
    with storage.database() as db:
        return [dict(row) for row in db.execute(
            "SELECT id,reply,decision FROM messages WHERE callback_subtask_id=? ORDER BY id", (tid,),
        )]


async def read_event(stream, event_type):
    async with asyncio.timeout(4):
        while True:
            frame = await anext(stream)
            if frame.startswith("data: "):
                payload = json.loads(frame.removeprefix("data: "))
                if payload["type"] == event_type:
                    return payload


def test_terminal_automatically_runs_chat_and_pushes_persisted_turn(
    source, monkeypatch
):
    done, failed = task(source), task(source)
    plan = schedule(source, failed, done)
    finish(
        done,
        result="""材料核对通过。
<closeout>
status: done
answer: 核查记录有三项。
artifacts: reports/check.md
</closeout>""",
    )
    assert get_plan(plan["id"])["status"] == "pending"
    assert callbacks(done) == []

    prompts = []

    def run_turn(turn, prompt, provider, model, **kwargs):
        from backend.safety.policy import bound_safety_context

        assert bound_safety_context().user_message_id == source
        prompts.append(prompt)
        yield {"finish": {"reply": "续跑已交付。", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run_turn)

    async def run():
        response = await event_api.stream_events()
        async with aclosing(response.body_iterator) as stream:
            assert (await read_event(stream, "sync"))["type"] == "sync"
            worker = asyncio.create_task(web.continuation_worker(web.app))
            try:
                await asyncio.to_thread(
                    finish, failed, "failed", "未产出", "验证服务超时"
                )
                started = await read_event(stream, "chat_started")
                completed = await read_event(stream, "chat_done")
                assert completed["id"] == started["id"]
                assert completed["turn"]["reply"] == "续跑已交付。"
                assert completed["turn"]["domain"] == "work"
                meta = completed["turn"]["continuation_meta"]
                assert meta["plan_id"] == plan["id"] and meta["completed_at"]
                assert [item["id"] for item in meta["subtasks"]] == [done, failed]
                with storage.database() as db:
                    assert storage.fetch_turn(db, completed["id"]) == completed["turn"]
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())
    assert len(prompts) == 1
    for evidence in (
        "继续核查并汇报",
        "核查记录有三项",
        "reports/check.md",
        "验证服务超时",
    ):
        assert evidence in prompts[0]
    stored = get_plan(plan["id"])
    assert callbacks(done) == callbacks(failed) == []
    assert stored["status"] == "triggered"
    assert stored["hop_count"] == 1
    assert stored["completed_at"]


def test_duplicate_terminal_and_schedule_are_idempotent(source):
    tid = task(source)
    plan = schedule(source, tid, tid)
    assert schedule(source, tid)["id"] == plan["id"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(finish, (tid, tid)))
    continuations.recover()
    ready = continuations.next_turn()
    assert ready[0] == plan["id"]
    mid = ready[1]["id"]
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='已交付' WHERE id=?", (mid,))
    assert continuations.next_turn() is None
    continuations.recover()
    assert continuations.next_turn() is None
    assert get_plan(plan["id"])["hop_count"] == 1
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM messages WHERE content LIKE '【自动续跑 %'"
            ).fetchone()[0]
            == 1
        )


def test_parallel_dependencies_trigger_once(source):
    ids = [task(source), task(source)]
    plan = schedule(source, *ids, trigger_mode="all_succeeded")
    barrier = threading.Barrier(2, timeout=4)

    def complete(tid):
        barrier.wait()
        finish(tid, result=f"子任务 {tid} 材料已确认")

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(complete, ids))

    plan_id, turn = continuations.next_turn()
    assert plan_id == plan["id"]
    for tid in ids:
        assert f"子任务 {tid} 材料已确认" in turn["_continuation_context"]
    continuations.finish_delivery(plan_id, turn["id"])
    assert get_plan(plan_id)["hop_count"] == 1
    assert continuations.next_turn() is None


@pytest.mark.parametrize("requeue", ["fallback", "followup"])
def test_intermediate_attempt_does_not_trigger_continuation(source, monkeypatch, requeue):
    tid = task(source)
    plan = schedule(source, tid, trigger_mode="all_succeeded")
    if requeue == "fallback":
        monkeypatch.setattr(subtasks, "_fallback_route", lambda *_: ("codex", "backup"))
        subtasks.finish(tid, 1, "failed", error="首次模型超时")
    else:
        claims = continuations.active_claims_for_subtask
        checked = []

        def active_claims(db, task_id):
            checked.append(task_id)
            return claims(db, task_id)

        monkeypatch.setattr(continuations, "active_claims_for_subtask", active_claims)
        assert subtasks.send_message(tid, "补查附录。")["action"] == "queued_live"
        finish(tid, result="首次结果")
        assert checked == [tid]
    assert get_plan(plan["id"])["status"] == "pending"
    assert callbacks(tid) == []
    assert not continuations.has_ready()
    claimed = subtasks.claim()
    assert (claimed["id"], claimed["attempt"]) == (tid, 2)
    if requeue == "followup":
        # Simulate the runner finishing delivery of the queued user message.
        with storage.database() as db:
            db.execute(
                "UPDATE subtask_messages SET status='done' WHERE subtask_id=? AND status='pending'",
                (tid,),
            )
    subtasks.finish(tid, 2, "done", "补充结果已完成", auto_fallback=False)
    plan_id, turn = continuations.next_turn()
    assert plan_id == plan["id"]
    assert "补充结果已完成" in turn["_continuation_context"]


def test_per_source_limit_is_atomic_and_counts_cancelled_plans(source):
    tid = task(source)
    existing = [schedule(source, tid, instruction=f"计划 {i}") for i in range(2)]
    continuations.cancel(existing[0]["id"])
    barrier = threading.Barrier(2, timeout=4)

    def create(i):
        barrier.wait()
        try:
            return schedule(source, tid, instruction=f"并发计划 {i}")
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert "当前消息的自动续跑计划已达到 3 个上限" in results
    assert schedule(source, tid, instruction="计划 1") == existing[1]


def test_chain_limit_counts_all_branches_and_completed_plans(source):
    tid = task(source, status="done")
    for index in range(3):
        schedule(source, tid, instruction=f"首轮计划 {index}")
    branch_ids = []
    for _ in range(3):
        plan_id, turn = continuations.next_turn()
        branch_ids.append(turn["id"])
        continuations.finish_delivery(plan_id, turn["id"], "测试中结算首轮计划")

    waiting = task(source)
    for branch, count in zip(branch_ids, (3, 2, 0), strict=True):
        for index in range(count):
            plan = schedule(branch, waiting, instruction=f"分支计划 {index}")
            assert plan["root_message_id"] == source
    with pytest.raises(ValueError, match="这条自动续跑链的累计计划已达到 8 个上限"):
        schedule(branch_ids[-1], waiting)
    independent = new_source()
    assert schedule(independent, waiting)["root_message_id"] == independent


def test_global_pending_limit_releases_capacity_on_cancel(source):
    tid = task(source)
    plans = [schedule(new_source(), tid) for _ in range(20)]
    with pytest.raises(ValueError, match="全局待触发的自动续跑计划已达到 20 个上限"):
        schedule(source, tid)
    continuations.cancel(plans[0]["id"])
    assert schedule(source, tid)["status"] == "pending"


def test_orphaned_turn_does_not_block_the_next_ready_plan(source):
    tid = task(source, status="done")
    orphan = schedule(source, tid)
    healthy = schedule(source, tid, instruction="处理下一个健康计划。")
    _, turn = continuations.next_turn()
    with storage.database() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DELETE FROM messages WHERE id=?", (turn["id"],))

    plan_id, turn = continuations.next_turn()
    assert plan_id == healthy["id"]
    stored = get_plan(orphan["id"])
    assert stored["status"] == "failed"
    assert stored["error"] == "续跑关联消息已不存在。"
    assert stored["completed_at"]
    assert stored["message_id"] is None
    assert "处理下一个健康计划" in turn["content"]


@pytest.mark.parametrize("terminal", ["done", "cancelled"])
def test_invalid_legacy_json_does_not_roll_back_terminal_transaction(source, terminal):
    tid = task(source)
    damaged = schedule(source, tid)
    healthy = schedule(source, tid, instruction="继续健康计划。")
    with storage.database() as db:
        with pytest.raises(sqlite3.IntegrityError, match="json_valid"):
            db.execute(
                "UPDATE continuation_plans SET wait_for_subtask_ids='[' WHERE id=?",
                (damaged["id"],),
            )
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(
            "UPDATE continuation_plans SET wait_for_subtask_ids='[' WHERE id=?",
            (damaged["id"],),
        )

    if terminal == "done":
        finish(tid)
    else:
        subtasks.cancel(tid)
    assert subtasks.detail(tid)["status"] == terminal
    assert get_plan(healthy["id"])["status"] == "triggered"
    assert get_plan(damaged["id"])["status"] == "pending"

    continuations.recover()
    stored = get_plan(damaged["id"])
    assert stored["status"] == "failed"
    assert stored["error"] == "前置子任务编号列表损坏。"
    assert stored["completed_at"]


@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
def test_all_succeeded_waits_then_blocks_with_chat_notice(source, terminal):
    first, second = task(source), task(source)
    plan = schedule(source, first, second, trigger_mode="all_succeeded")
    if terminal == "failed":
        finish(first, "failed", None, "断言失败")
    else:
        subtasks.cancel(first)
    assert get_plan(plan["id"])["status"] == "pending"
    finish(second)
    stored = get_plan(plan["id"])
    assert stored["status"] == "failed"
    assert stored["triggered_at"] is None
    assert f"#{first}（{terminal}）" in stored["error"]
    assert not continuations.has_ready()
    with storage.database() as db:
        assert stored["error"] in storage.fetch_turn(db, stored["message_id"])["reply"]


@pytest.mark.parametrize(
    "on_failure, terminal", [("fail", "failed"), ("skip", "cancelled")]
)
def test_dependency_worker_terminal_wakes_plan(source, on_failure, terminal):
    first = task(source, status="failed")
    upstream = task(source)
    queued = task(source, status="queued", depends_on=[first, upstream], on_failure=on_failure,
                  dependency_mode="pipeline")
    plan = schedule(source, queued)
    finish(upstream, result="可交付的上游结果")
    assert subtasks.claim() is None
    plan_id, turn = continuations.next_turn()
    assert terminal in turn["_continuation_context"]
    assert get_plan(plan["id"])["status"] == "triggered"
    delivery = continuations.finish_delivery(plan_id, turn["id"], "续跑失败")
    assert "可交付的上游结果" in delivery["reply"]
    assert [item["id"] for item in delivery["continuation_meta"]["subtasks"]] == [upstream, queued]
    assert not callbacks(upstream)


def test_lifespan_recovers_pending_and_reuses_created_turn(source, monkeypatch):
    first, second = task(source), task(source)
    pending = schedule(source, first)
    triggered = schedule(source, second)
    finish(second)
    restored_id = continuations.next_turn()[1]["id"]
    with storage.database() as db:
        # Simulate the terminal state already in SQLite when the service starts.
        db.execute(
            "UPDATE subtasks SET status='done',result='补扫材料' WHERE id=?", (first,)
        )

    async def idle():
        await asyncio.Future()

    async def shutdown():
        pass

    async def idle_scheduler(*, chat_busy):
        assert callable(chat_busy)
        await idle()

    monkeypatch.setattr(web.routines, "scheduler", idle_scheduler)
    monkeypatch.setattr(subtasks, "worker", idle)
    monkeypatch.setattr(web.embeddings, "worker", idle)
    monkeypatch.setattr(web.providers, "shutdown", shutdown)
    calls = []

    def run_turn(turn, prompt, *_args, **_kwargs):
        calls.append((turn["id"], prompt))
        yield {"finish": {"reply": "重启后继续完成。", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run_turn)

    async def run():
        response = await event_api.stream_events()
        async with aclosing(response.body_iterator) as stream:
            await read_event(stream, "sync")
            async with web.lifespan(web.app):
                received = [await read_event(stream, "chat_done") for _ in range(2)]
                assert restored_id in {event["id"] for event in received}

    asyncio.run(run())
    assert len(calls) == 2
    assert calls[0][0] == restored_id
    assert "补扫材料" in calls[1][1]
    assert get_plan(pending["id"])["completed_at"]
    assert get_plan(triggered["id"])["message_id"] == restored_id


def test_mcp_list_schedule_cancel_and_validate(source):
    tid = task(source)
    ctx = {"turn": {"id": source}}
    names = {tool.name for tool in app_mcp.list_mcp_tools(ctx)}
    assert "schedule_continuation" in names
    secondary = {"cancel_continuation", "list_continuations"}
    assert secondary.isdisjoint(names)
    found = app_mcp.execute_mcp_call("search_tools", {"query": "自动续跑计划"}, ctx)
    assert secondary <= {tool["name"] for tool in found["tools"]}
    create_args = {"wait_for_subtask_ids": [tid], "instruction": "核对交付"}
    created = app_mcp.execute_mcp_call("schedule_continuation", create_args, ctx)
    assert created["ok"], created
    plan_id = created["plan"]["id"]
    result = app_mcp.execute_mcp_call(
        "invoke_app_tool", {"name": "cancel_continuation", "arguments": {"plan_id": plan_id}}, ctx,
    )
    assert result["ok"], result
    assert not app_mcp.execute_mcp_call(
        "schedule_continuation", {**create_args, "wait_for_subtask_ids": [999]}, ctx
    )["ok"]
    finish(tid)
    continuations.recover()
    listed = app_mcp.execute_mcp_call("invoke_app_tool", {"name": "list_continuations"}, ctx)
    assert listed["plans"] == [result["plan"]]
    assert listed["plans"][0]["status"] == "cancelled"
    assert not continuations.has_ready()


def test_mcp_schedule_returns_failure_for_already_failed_dependency(source):
    tid = task(source, status="failed")
    result = app_mcp.execute_mcp_call(
        "schedule_continuation",
        {
            "wait_for_subtask_ids": [tid],
            "instruction": "确认全部成功后交付。",
            "trigger_mode": "all_succeeded",
        },
        {"turn": {"id": source}},
    )
    assert result["ok"] is False
    assert f"#{tid}（failed）" in result["error"]
    assert result["error"] == result["plan"]["error"]
    assert result["plan"]["status"] == "failed"
    assert result["plan"] == get_plan(result["plan"]["id"])
    assert not continuations.has_ready()


def test_hop_limit_inherits_and_caps_new_chain_plans(source):
    tid = task(source, status="done")
    assert schedule(source, tid)["max_hops"] == 5
    first_body = continuations.Schedule(
        wait_for_subtask_ids=[tid], instruction="两跳链", max_hops=2
    )
    first = continuations.schedule(source, first_body)
    initial_id, initial_turn = continuations.next_turn()
    continuations.finish_delivery(initial_id, initial_turn["id"], "清理独立计划")

    first_id, first_turn = continuations.next_turn()
    assert first_id == first["id"]
    second = schedule(first_turn["id"], tid)
    assert second["max_hops"] == second["hop_count"] == 2
    continuations.finish_delivery(first_id, first_turn["id"])
    second_id, second_turn = continuations.next_turn()
    assert second_id == second["id"]
    with pytest.raises(ValueError, match="2 跳上限"):
        schedule(second_turn["id"], tid)
    with pytest.raises(HTTPException) as conflict:
        continuations.cancel(second_id)
    assert conflict.value.status_code == 409


def test_continuation_waits_for_chat_lock_and_can_be_stopped(source, monkeypatch):
    old = task(source)
    finish(old, "failed", error="旧任务需要确认")
    old_mid = callbacks(old)[0]["id"]
    tid = task(source)
    plan = schedule(source, old, tid)
    finish(tid, result="停止后仍可见的交付")
    release_manual = threading.Event()
    found_ready = threading.Event()
    cancelled = threading.Event()
    has_ready = continuations.has_ready

    def check_ready():
        ready = has_ready()
        if ready:
            found_ready.set()
        return ready

    def run_turn(turn, *_args, **_kwargs):
        if turn["content"] == "手动发起主聊":
            assert release_manual.wait(5)
            yield {"finish": {"reply": "主聊已交付。", "tool_calls": []}}
            return
        get_current_cancel_token().add_callback(cancelled.set)
        assert cancelled.wait(4)
        yield {"delta": "取消后不应落库", "live": True}

    monkeypatch.setattr(continuations, "has_ready", check_ready)
    monkeypatch.setattr(web.agent, "run_turn", run_turn)

    async def run():
        subscriber = events.subscribe()
        lock = web.chat_lock(web.app)

        async def event():
            return await asyncio.wait_for(subscriber[1].get(), timeout=3)

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app),
                base_url="http://localhost",
                headers={"Authorization": "Bearer continuation-test"},
            ) as client:
                manual = asyncio.create_task(client.post(
                    "/api/chat/send",
                    json={"text": "手动发起主聊"},
                    headers={"Accept": "text/event-stream"},
                ))
                worker = None
                try:
                    assert (await event())["type"] == "chat_user_message"
                    manual_started = await event()
                    assert manual_started["type"] == "chat_started"
                    assert lock.locked()
                    worker = asyncio.create_task(web.continuation_worker(web.app))
                    assert await asyncio.to_thread(found_ready.wait, 3)
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(subscriber[1].get(), timeout=0.1)
                    assert get_plan(plan["id"])["message_id"] is None

                    release_manual.set()
                    manual_done = await event()
                    while manual_done["type"] == "chat_delta":
                        manual_done = await event()
                    assert (manual_done["type"], manual_done["id"]) == (
                        "chat_done", manual_started["id"],
                    )
                    started = await event()
                    assert started["type"] == "chat_started"
                    manual_response = await asyncio.wait_for(manual, timeout=3)
                    assert manual_response.status_code == 200, manual_response.text
                    with storage.database() as db:
                        assert storage.fetch_turn(db, manual_started["id"])["reply"] == "主聊已交付。"

                    response = await client.post(f"/api/chat/{started['id']}/cancel")
                    assert response.status_code == 200, response.text
                    completed = await event()
                    while completed["type"] == "message":  # Source/receipt status invalidations.
                        completed = await event()
                    assert completed["type"] == "chat_done"
                    assert completed["turn"]["reply"].startswith("已停止回复。")
                    assert "停止后仍可见的交付" in completed["turn"]["reply"]
                    assert [item["id"] for item in completed["turn"]["continuation_meta"]["subtasks"]] == [old, tid]
                    assert not lock.locked()
                finally:
                    release_manual.set()
                    cancelled.set()
                    if worker is not None:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)
                    await asyncio.gather(manual, return_exceptions=True)
        finally:
            events.unsubscribe(subscriber)

    asyncio.run(run())
    stored = get_plan(plan["id"])
    assert stored["completed_at"]
    assert stored["status"] == "cancelled"
    assert stored["error"] == "用户已停止当前回复。"
    continuations.recover()
    assert json.loads(callbacks(old)[0]["decision"])["status"] == "pending"
    assert messages.dismiss_decision(old_mid, messages.DismissDecision())["decision"]["resolution"]["mode"] == "dismiss"


@pytest.mark.parametrize(
    "failure, message",
    [
        ("offline", "当前没有可执行续跑的主聊模型。"),
        ("provider", "主 Agent 调用失败（OSError）。"),
        ("unexpected", "主 Agent 执行异常，请检查服务日志。"),
    ],
)
def test_model_failure_is_persisted_and_visible(source, monkeypatch, failure, message):
    if failure == "offline":
        monkeypatch.setattr(web, "selection", lambda: ("local", ""))
    else:
        def run_turn(*_args, **_kwargs):
            if failure == "provider":
                raise OSError("测试模型断线")
            raise RuntimeError("测试模型异常")

        monkeypatch.setattr(web.agent, "run_turn", run_turn)
    old = task(source)
    finish(old, "failed", error="旧任务需要确认")
    old_mid = callbacks(old)[0]["id"]
    tid = task(source)
    plan = schedule(source, old, tid)
    finish(tid, result="模型故障时仍可见的前置结果")

    async def run():
        response = await event_api.stream_events()
        async with aclosing(response.body_iterator) as stream:
            await read_event(stream, "sync")
            worker = asyncio.create_task(web.continuation_worker(web.app))
            try:
                completed = await read_event(stream, "chat_done")
                assert "模型故障时仍可见的前置结果" in completed["turn"]["reply"]
                with storage.database() as db:
                    assert storage.fetch_turn(db, completed["id"]) == completed["turn"]
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())
    stored = get_plan(plan["id"])
    assert stored["status"] == "failed"
    assert stored["error"] == message
    assert stored["triggered_at"]
    assert stored["completed_at"]
    continuations.recover()
    assert json.loads(callbacks(old)[0]["decision"])["status"] == "pending"
    assert messages.dismiss_decision(old_mid, messages.DismissDecision())["decision"]["resolution"]["mode"] == "dismiss"


def test_single_dependency_has_one_owner_and_no_review(source, monkeypatch):
    reviews = []
    monkeypatch.setattr(subtask_review, "submit", lambda tid, *_args, **_kwargs: reviews.append(tid))
    tid = task(source)
    plan = schedule(source, tid)
    monkeypatch.setattr(subtasks, "_long_report", lambda _: True)
    monkeypatch.setattr(subtasks, "_save_report", lambda *_: "attempt-1.md")
    finish(tid, result="唯一交付摘要")
    assert not callbacks(tid) and not reviews
    plan_id, turn = continuations.next_turn()
    assert plan_id == plan["id"]
    assert turn["content"] == f"【自动续跑 #{plan_id}】\n继续核查并汇报。"
    assert turn["continuation_meta"]["subtasks"][0]["report_path"] == "attempt-1.md"
    assert "唯一交付摘要" in web.model_text(turn)
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='唯一交付摘要' WHERE id=?", (turn["id"],))
    continuations.finish_delivery(plan_id, turn["id"])
    continuations.recover()
    assert not callbacks(tid)
    standalone = task(source)
    finish(standalone)
    assert len(callbacks(standalone)) == 1 and reviews == [standalone]


def _record_released_reviews(monkeypatch):
    reviews = []

    def submit(tid, mid, *, delivery):
        # Independent connection: the callback and its task link must already be committed.
        with storage.database() as db:
            turn = storage.fetch_turn(db, mid)
        assert turn["callback_subtask_id"] == tid
        detail = subtasks.detail(tid)
        assert detail["result_message_id"] == mid
        assert delivery["attempt"] == detail["attempt"]
        assert delivery["callback_revision"] == turn["callback_revision"] == 0
        assert delivery["delivery_status"] == turn["callback_status"]
        reviews.append((tid, mid))
        subtask_review.review_subtask(tid, mid, delivery=delivery, use_llm=False)

    monkeypatch.setattr(subtask_review, "submit", submit)
    return reviews


def test_cancel_continuation_releases_deferred_callback_and_submits_review(source, monkeypatch):
    reviews = _record_released_reviews(monkeypatch)
    first, second = task(source), task(source)
    plans = [schedule(source, first, second, instruction=label) for label in ("汇报", "核查")]
    old_report = subtasks._save_report(first, 1, "历史报告。")
    with storage.database() as db:
        db.execute("UPDATE subtasks SET task_mode='design', report_path=?, report_chars=5 WHERE id=?", (old_report, first))
    body = "独立前置交付。\n\n完整正文不得因延迟交付而被摘要替换。"
    finish(first, result=body + "\n\n<closeout>\nstatus: done\nanswer: 前置完成。\n</closeout>")
    continuations.cancel(plans[0]["id"])
    assert not callbacks(first) and not reviews
    continuations.cancel(plans[1]["id"])
    [callback] = callbacks(first)
    assert callback["reply"] == body
    with storage.database() as db:
        assert storage.fetch_turn(db, callback["id"])["subtask_report_path"] is None
    assert subtasks.detail(first)["report_path"] == old_report
    assert reviews == [(first, callback["id"])]
    assert "按推荐方案派发实现" in callback["decision"]
    continuations.recover()
    assert callbacks(first) == [callback] and reviews == [(first, callback["id"])]


def test_waiting_auth_is_visible_even_when_the_plan_triggers(source, monkeypatch):
    monkeypatch.setattr(subtasks, "waiting_for_auth", lambda _: True)
    tid = task(source)
    plan = schedule(source, tid)
    finish(tid, "failed", "请先登录 CLI。")
    mid = callbacks(tid)[0]["id"]
    with storage.database() as db:
        assert storage.fetch_turn(db, mid)["callback_status"] == "waiting_auth"
    assert callbacks(tid)[0]["decision"] is None
    assert get_plan(plan["id"])["status"] == "triggered"


@pytest.mark.parametrize("block", ["all_succeeded", "max_hops"])
def test_failed_plan_folds_earlier_deliveries_into_notice(source, block):
    first, second = task(source), task(source)
    plan = schedule(source, first, second, trigger_mode="all_succeeded")
    finish(first, result="较早完成的材料")
    assert callbacks(first) == []
    if block == "max_hops":
        with storage.database() as db:
            db.execute("UPDATE continuation_plans SET hop_count=max_hops WHERE id=?", (plan["id"],))
        finish(second)
    else:
        finish(second, "failed", "校验失败")
    plan = get_plan(plan["id"])
    assert plan["status"] == "failed"
    with storage.database() as db:
        notice = storage.fetch_turn(db, plan["message_id"])
    assert "较早完成的材料" in notice["reply"]
    assert notice["continuation_meta"]["subtasks"][0]["id"] == first
    continuations.recover()
    assert not callbacks(first)
    assert len(callbacks(second)) == 1


@pytest.mark.parametrize("outcome", ["error", "stop", "next_turn", "finish_delivery"])
def test_triggered_delivery_fallback_survives_retries(source, monkeypatch, outcome):
    reviews = _record_released_reviews(monkeypatch)
    tid = task(source)
    plan = schedule(source, tid)
    finish(tid, result=(
        "<closeout>\nstatus: partial\nanswer: 必须看到的子任务结果\nnext: 开发常驻适配器\n</closeout>"
    ))
    _, turn = continuations.next_turn()
    mid = turn["id"]
    if outcome in ("next_turn", "finish_delivery"):
        with storage.database() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM messages WHERE id=?", (mid,))
        if outcome == "next_turn":
            assert continuations.next_turn() is None
        else:
            assert continuations.finish_delivery(plan["id"], mid) is None
        [callback] = callbacks(tid)
        assert "必须看到的子任务结果" in callback["reply"]
        assert "开发常驻适配器" in callback["decision"]
        assert reviews == [(tid, callback["id"])]
    else:
        reply = continuations.finish_delivery(
            plan["id"], mid, "模型断线" if outcome == "error" else None, stopped=outcome == "stop",
        )["reply"]
        assert "必须看到的子任务结果" in reply
        assert ("模型断线" if outcome == "error" else "已停止回复") in reply
        assert continuations.finish_delivery(plan["id"], mid)["reply"] == reply
        assert not callbacks(tid) and not reviews
    before_recovery = reviews[:]
    continuations.recover()
    assert not continuations.has_ready()
    assert reviews == before_recovery


@pytest.mark.parametrize(("stopped", "expected"), [
    (True, "Reply stopped."), (False, "Couldn't continue automatically. The model returned no reply."),
])
def test_english_continuation_fallback_preserves_results(source, stopped, expected):
    storage.set_settings({"ui_locale": "en"})
    tid = task(source)
    plan = schedule(source, tid)
    finish(tid, result="原始结果")
    _, turn = continuations.next_turn()
    reply = continuations.finish_delivery(plan["id"], turn["id"], stopped=stopped)["reply"]
    assert reply.startswith(expected)
    assert "原始结果" in reply


def test_successful_plan_clears_deferred_debt_before_another_plan_cancels(source):
    first, second = task(source), task(source)
    schedule(source, first)
    pending = schedule(source, first, second)
    finish(first)
    plan_id, turn = continuations.next_turn()
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='已向用户交付' WHERE id=?", (turn["id"],))
    continuations.finish_delivery(plan_id, turn["id"])
    continuations.cancel(pending["id"])
    assert not callbacks(first)


@pytest.mark.parametrize("outcome", ["success", "cancel", "failed_dep", "skipped_dep", "restart"])
def test_depends_on_chain_releases_or_delivers_upstream(source, monkeypatch, outcome):
    reviews = _record_released_reviews(monkeypatch)
    first = task(source)
    middle = task(source, depends_on=[first], status="queued", dependency_mode="pipeline")
    other_deps = []
    if outcome in ("failed_dep", "skipped_dep"):
        other_deps.append(task(source, status="failed"))
    last = task(
        source, depends_on=[middle, *other_deps], status="queued",
        on_failure="skip" if outcome == "skipped_dep" else "fail", dependency_mode="pipeline",
    )
    finish(first, result="第一阶段结论")
    assert subtasks.claim()["id"] == middle
    finish(middle, result="第二阶段结论")
    assert not callbacks(first) and not callbacks(middle) and not reviews
    if outcome == "success":
        claimed = subtasks.claim()
        assert claimed["id"] == last
        with storage.database() as db:
            prompt = subtasks.task_messages(db, claimed)
        assert "第一阶段结论" in prompt[0]["content"]
        assert "第二阶段结论" in prompt[0]["content"]
        finish(last, result="链条统一交付")
        assert len(callbacks(last)) == 1
    elif outcome == "cancel":
        subtasks.cancel(last)
    elif outcome == "restart":
        with storage.database() as db:
            db.execute("UPDATE subtasks SET status='waiting_approval' WHERE id=?", (last,))
        subtasks.recover()
        assert "服务重启" in callbacks(last)[0]["reply"]
    else:
        assert subtasks.claim() is None
    if outcome == "success":
        assert not callbacks(first) and not callbacks(middle)
        assert reviews == [(last, callbacks(last)[0]["id"])]
    else:
        [first_callback], [middle_callback] = callbacks(first), callbacks(middle)
        assert first_callback["reply"] == "第一阶段结论"
        assert middle_callback["reply"] == "第二阶段结论"
        assert reviews == [(middle, middle_callback["id"]), (first, first_callback["id"])]
    before_recovery = reviews[:]
    continuations.recover()
    assert reviews == before_recovery


@pytest.mark.parametrize("orphan", ["persisted_claim", "missing_turn"])
def test_restart_releases_an_orphaned_persisted_claim(source, monkeypatch, orphan):
    reviews = _record_released_reviews(monkeypatch)
    first = task(source)
    deps = (first, task(source)) if orphan == "persisted_claim" else (first,)
    plan = schedule(source, *deps)
    finish(first, result=(
        "<closeout>\nstatus: done\nanswer: 冒烟验证通过。\nnext: 开发常驻适配器\n</closeout>"
    ))
    assert not callbacks(first) and not reviews
    if orphan == "persisted_claim":
        with storage.database() as db:
            db.execute("UPDATE continuation_plans SET status='failed' WHERE id=?", (plan["id"],))
    else:
        _, turn = continuations.next_turn()
        with storage.database() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM messages WHERE id=?", (turn["id"],))
    for _ in range(2):
        continuations.recover()
    [callback] = callbacks(first)
    assert reviews == [(first, callback["id"])]
    assert "开发常驻适配器" in callback["decision"]


def test_followup_flushes_deferred_callback_without_review(source, monkeypatch):
    reviews = _record_released_reviews(monkeypatch)
    first, second = task(source), task(source)
    plan = schedule(source, first, second)
    finish(first)
    assert not callbacks(first)
    subtasks.send_message(first, "追加核查")
    continuations.cancel(plan["id"])
    [callback] = callbacks(first)
    assert callback["decision"] is None
    assert not reviews


@pytest.mark.parametrize("use_snapshot", [False, True])
@pytest.mark.parametrize("followup_at", ["queued", "running", "done_in_drawer", "during_polish"])
def test_cancel_then_followup_drops_stale_review(source, monkeypatch, use_snapshot, followup_at):
    pending = []
    monkeypatch.setattr(subtask_review, "submit", lambda tid, mid, *, delivery: pending.append((tid, mid, delivery)))
    first, second = task(source), task(source)
    plan = schedule(source, first, second)
    finish(first, result=(
        "<closeout>\nstatus: done\nanswer: 冒烟验证通过。\nnext: 开发常驻适配器\n</closeout>"
    ))
    continuations.cancel(plan["id"])
    [(tid, mid, delivery)] = pending
    assert tid == first
    with storage.database() as db:
        initial = storage.fetch_turn(db, mid)
    assert initial["callback_status"] == "done" and initial["decision"] is None

    def follow_up():
        receipt = subtasks.send_message(first, "追加核查", source="drawer")
        assert receipt["subtask"]["status"] == "queued"
        if followup_at in ("running", "done_in_drawer"):
            assert subtasks.claim()["id"] == first
        if followup_at == "done_in_drawer":
            with storage.database() as db:
                db.execute(
                    "UPDATE subtask_messages SET status='processing',attempt=2 WHERE subtask_id=? AND status='pending'",
                    (first,),
                )
            subtasks.finish(first, 2, "done", "抽屉追问已完成")
        assert subtasks.detail(first)["result_message_id"] == mid

    if followup_at == "during_polish":
        monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["test"])

        def polish(*_, **__):
            follow_up()
            return {"reply": "冒烟验证全部通过，接下来可以开发常驻适配器。"}

        monkeypatch.setattr(subtask_review.aux_llm, "complete", polish)
    else:
        follow_up()
        monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: pytest.fail("过期回执不应请求润色"))

    assert subtask_review.review_subtask(tid, mid, delivery=delivery if use_snapshot else None) is None
    detail = subtasks.detail(first)
    assert detail["attempt"] == 2
    assert detail["status"] == {"done_in_drawer": "done", "during_polish": "queued"}.get(followup_at, followup_at)
    with storage.database() as db:
        persisted = storage.fetch_turn(db, mid)
    assert persisted == initial


@pytest.mark.parametrize("changed_during_polish", [False, True])
def test_released_review_does_not_overwrite_new_callback_revision(source, monkeypatch, changed_during_polish):
    pending = []
    monkeypatch.setattr(subtask_review, "submit", lambda tid, mid, *, delivery: pending.append((tid, mid, delivery)))
    first, second = task(source), task(source)
    plan = schedule(source, first, second)
    finish(first, result=(
        "<closeout>\nstatus: done\nanswer: 冒烟验证通过。\nnext: 开发常驻适配器\n</closeout>"
    ))
    continuations.cancel(plan["id"])
    [(tid, mid, delivery)] = pending
    assert delivery["callback_revision"] == 0
    newer_reply = "新版回执：全部冒烟用例通过。"

    def update_callback():
        with storage.database() as db:
            db.execute("UPDATE messages SET reply=? WHERE id=?", (newer_reply, mid))

    if changed_during_polish:
        monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["test"])

        def polish(*_, **__):
            update_callback()
            return {"reply": "冒烟验证全部通过，接下来可以开发常驻适配器。"}

        monkeypatch.setattr(subtask_review.aux_llm, "complete", polish)
    else:
        update_callback()
        monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: pytest.fail("过期回执不应请求润色"))

    assert subtask_review.review_subtask(tid, mid, delivery=delivery) is None
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    assert turn["reply"] == newer_reply
    assert turn["callback_revision"] == 1 and turn["decision"] is None


def test_budget_stop_reviews_released_callbacks_only_after_commit(source, monkeypatch):
    reviews = _record_released_reviews(monkeypatch)
    tid = task(source)
    plan = schedule(source, tid)
    finish(tid, result=(
        "<closeout>\nstatus: done\nanswer: 冒烟验证通过。\nnext: 开发常驻适配器\n</closeout>"
    ))
    with storage.database() as db:
        row = db.execute("SELECT * FROM continuation_plans WHERE id=?", (plan["id"],)).fetchone()
        budget_guard.pause_plan(db, row, budget_guard.LimitHit("pipeline", f"chain:{source}", "tokens", 100, 100))
        mid = db.execute("SELECT message_id FROM budget_pauses").fetchone()[0]
    assert not callbacks(tid) and not reviews

    def stop(db):
        db.execute("BEGIN IMMEDIATE")
        card = storage.fetch_turn(db, mid)["decision"]
        card["resolution"] = {}
        budget_guard.resolve_budget_pause(db, mid, card, "stop")
        assert not reviews

    with pytest.raises(RuntimeError, match="rollback"), storage.database() as db:
        stop(db)
        raise RuntimeError("rollback")
    assert not callbacks(tid) and not reviews
    with storage.database() as db:
        stop(db)
    [callback] = callbacks(tid)
    assert reviews == [(tid, callback["id"])]
    assert "开发常驻适配器" in callback["decision"]
    continuations.recover()
    assert reviews == [(tid, callback["id"])]


@pytest.mark.parametrize("outcome", ["success", "cancel", "orphan"])
def test_followup_keeps_the_historical_callback_while_delivery_is_deferred(source, outcome):
    tid, blocker = task(source), task(source)
    finish(tid, result="首轮独立回执")
    old = callbacks(tid)[0]
    subtasks.send_message(tid, "追加核查")
    assert subtasks.claim(exclude_ids=(blocker,))["id"] == tid
    with storage.database() as db:
        db.execute(
            "UPDATE subtask_messages SET status='processing',attempt=2 WHERE subtask_id=? AND status='pending'",
            (tid,),
        )
    ids = (tid, blocker) if outcome != "success" else (tid,)
    plan = schedule(source, *ids)
    subtasks.finish(tid, 2, "done", "第二轮结果")
    assert subtasks.detail(tid)["result_message_id"] == old["id"]
    assert callbacks(tid) == [old]
    if outcome == "cancel":
        continuations.cancel(plan["id"])
    elif outcome == "orphan":
        with storage.database() as db:
            db.execute("UPDATE continuation_plans SET status='failed' WHERE id=?", (plan["id"],))
    else:
        plan_id, turn = continuations.next_turn()
        assert not turn["continuation_meta"]["subtasks"][0]["has_callback"]
        with storage.database() as db:
            db.execute("UPDATE messages SET reply='第二轮结果已交付' WHERE id=?", (turn["id"],))
        delivery = continuations.finish_delivery(plan_id, turn["id"])
        assert not delivery["continuation_meta"]["subtasks"][0]["has_callback"]
        assert subtasks.detail(tid)["result_message_id"] == old["id"]
    for _ in range(2):
        continuations.recover()
    expected = [old["reply"]] if outcome == "success" else [old["reply"], "第二轮结果"]
    assert [row["reply"] for row in callbacks(tid)] == expected


@pytest.mark.parametrize("outcome", ["success", "error", "stop", "blocked", "cancel", "missing"])
def test_continuation_delivers_the_entire_deferred_dependency_chain(source, outcome):
    first = task(source)
    second = task(source, status="queued", depends_on=[first], dependency_mode="pipeline")
    blocker = task(source) if outcome in ("blocked", "cancel") else None
    plan = schedule(
        source, *([second, blocker] if blocker else [second]),
        trigger_mode="all_succeeded" if outcome == "blocked" else "all_done",
    )
    finish(first, result="""第一阶段结果。
<closeout>
status: done
answer: 第一阶段完成
artifacts: reports/first.md
verified: pytest passed
</closeout>""")
    with storage.database() as db:
        db.execute(
            "UPDATE subtasks SET report_path='first-report.md',report_chars=9456 WHERE id=?",
            (first,),
        )
    assert subtasks.claim()["id"] == second
    finish(second, result="第二阶段结果")
    assert not callbacks(first) and not callbacks(second)
    if outcome == "blocked":
        finish(blocker, "failed", error="条件未满足")
        with storage.database() as db:
            delivery = storage.fetch_turn(db, get_plan(plan["id"])["message_id"])
        assert len(callbacks(blocker)) == 1
    elif outcome == "cancel":
        continuations.cancel(plan["id"])
    else:
        plan_id, turn = continuations.next_turn()
        assert turn["_continuation_delivery_attempts"] == {first: 1, second: 1}
        assert "第一阶段完成" in turn["_continuation_context"]
        assert "第二阶段结果" in turn["_continuation_context"]
        with storage.database() as db:
            if outcome == "missing":
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("DELETE FROM messages WHERE id=?", (turn["id"],))
            elif outcome == "success":
                db.execute("UPDATE messages SET reply='两阶段已交付' WHERE id=?", (turn["id"],))
        delivery = continuations.finish_delivery(
            plan_id, turn["id"], "生成出错" if outcome == "error" else None, stopped=outcome == "stop",
        )
    continuations.recover()
    continuations.recover()
    if outcome in ("cancel", "missing"):
        assert len(callbacks(first)) == len(callbacks(second)) == 1
        return

    if outcome != "success":
        assert delivery["reply"].count(f"### 子任务 #{first}「") == 1
        assert delivery["reply"].count(f"### 子任务 #{second}「") == 1
    assert not callbacks(first) and not callbacks(second)
    ids = [first, second, blocker] if blocker else [first, second]
    items = delivery["continuation_meta"]["subtasks"]
    assert [item["id"] for item in items] == ids
    assert all(not item["has_callback"] for item in items[:2])
    assert items[0]["report_path"] == "first-report.md"
    assert items[0]["report_chars"] == 9456
    assert items[0]["callback_meta"]["artifacts"] == ["reports/first.md"]
    assert items[0]["callback_meta"]["verified"] == ["pytest passed"]
    subtasks.send_message(first, "继续调查", source="drawer")
    with storage.database() as db:
        assert storage.fetch_turn(db, delivery["id"])["continuation_meta"]["subtasks"] == items


def test_fallback_for_failed_task_keeps_retry_decision(source):
    tid = task(source)
    plan = schedule(source, tid)
    finish(tid, "failed", error="测试失败")
    assert callbacks(tid) == []
    _, turn = continuations.next_turn()
    with storage.database() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DELETE FROM messages WHERE id=?", (turn["id"],))
    assert continuations.finish_delivery(plan["id"], turn["id"]) is None
    continuations.recover()
    receipt, = callbacks(tid)
    assert subtasks.FAILURE_QUESTION in receipt["reply"]
    decision = json.loads(receipt["decision"])
    assert decision["status"] == "pending"
    assert decision["questions"][0]["options"][0]["label"] == f"用当前模型重试任务 #{tid}"


def test_drawer_followup_does_not_settle_upstream_again(source, monkeypatch):
    first = task(source)
    second = task(source, status="queued", depends_on=[first], dependency_mode="pipeline")
    finish(first)
    assert subtasks.claim()["id"] == second
    finish(second)
    subtasks.send_message(second, "抽屉内追问", source="drawer")
    assert subtasks.claim()["id"] == second
    with storage.database() as db:
        db.execute(
            "UPDATE subtask_messages SET status='processing',attempt=2 WHERE subtask_id=? AND status='pending'",
            (second,),
        )
    monkeypatch.setattr(
        subtasks, "_settle_upstream_delivery", lambda *_, **__: pytest.fail("抽屉追问不应重复结算上游"),
    )
    subtasks.finish(second, 2, "done", "抽屉内回复")
    assert len(callbacks(second)) == 1
    assert not callbacks(first)


@pytest.mark.parametrize("target", ["task", "plan"])
def test_cancel_and_finish_serialize_terminal_delivery(source, monkeypatch, target):
    first, second = task(source), task(source)
    plan = schedule(source, first, second)
    finish(first)
    barrier = threading.Barrier(2)
    cancel_sql = []
    database = storage.database
    cancel_thread = None

    @contextmanager
    def traced_database():
        with database() as db:
            if threading.get_ident() == cancel_thread:
                db.set_trace_callback(cancel_sql.append)
            yield db

    monkeypatch.setattr(storage, "database", traced_database)
    monkeypatch.setattr(subtasks, "database", traced_database)

    def cancel():
        nonlocal cancel_thread
        cancel_thread = threading.get_ident()
        barrier.wait(timeout=5)
        try:
            if target == "task":
                subtasks.cancel(second)
            else:
                continuations.cancel(plan["id"])
        except HTTPException as exc:
            assert exc.status_code == 409
            return False
        return True

    def complete():
        barrier.wait(timeout=5)
        finish(second)

    with ThreadPoolExecutor(max_workers=2) as pool:
        canceled = pool.submit(cancel)
        completed = pool.submit(complete)
        won_cancel = canceled.result(timeout=5)
        completed.result(timeout=5)

    assert cancel_sql[0] == "BEGIN IMMEDIATE"
    if target == "plan" and won_cancel:
        assert get_plan(plan["id"])["status"] == "cancelled"
        assert len(callbacks(first)) == len(callbacks(second)) == 1
    else:
        assert get_plan(plan["id"])["status"] == "triggered"
        assert subtasks.detail(second)["status"] == ("cancelled" if won_cancel else "done")
        plan_id, turn = continuations.next_turn()
        delivery = continuations.finish_delivery(plan_id, turn["id"], "测试交付失败")
        assert all(delivery["reply"].count(f"### 子任务 #{tid}「") == 1 for tid in (first, second))
        assert not callbacks(first) and not callbacks(second)


@pytest.mark.parametrize("delivery", ["reply", "decision"])
def test_late_plan_closes_an_old_callback_without_new_review(source, monkeypatch, delivery):
    tid = task(source)
    finish(tid)
    mid = callbacks(tid)[0]["id"]
    with storage.database() as db:
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps({"status": "pending"}), mid))
    plan = schedule(source, tid)
    assert json.loads(callbacks(tid)[0]["decision"])["status"] == "pending"
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: pytest.fail("续跑接管后不应调用润色"))
    assert subtask_review.review_subtask(tid, mid) is None
    plan_id, turn = continuations.next_turn()
    assert plan_id == plan["id"]
    continuations.recover()
    assert json.loads(callbacks(tid)[0]["decision"])["status"] == "pending"
    with storage.database() as db:
        reply = "已交付" if delivery == "reply" else ""
        decision = json.dumps({"status": "pending"}) if delivery == "decision" else None
        db.execute("UPDATE messages SET reply=?,decision=? WHERE id=?", (reply, decision, turn["id"]))
    continuations.finish_delivery(plan_id, turn["id"])
    resolution = json.loads(callbacks(tid)[0]["decision"])["resolution"]
    assert resolution["reply_message_id"] == turn["id"]


def test_recover_closes_legacy_pending_decision_for_completed_plan(source):
    tid = task(source)
    finish(tid)
    mid = callbacks(tid)[0]["id"]
    plan = schedule(source, tid)
    _, turn = continuations.next_turn()
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='已交付' WHERE id=?", (turn["id"],))
    continuations.finish_delivery(plan["id"], turn["id"])
    with storage.database() as db:
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps({"status": "pending"}), mid))
    continuations.recover()
    assert json.loads(callbacks(tid)[0]["decision"])["status"] == "resolved"


def test_plan_created_during_review_blocks_the_final_write(source, monkeypatch):
    tid = task(source)
    finish(tid, result="保留原始结论")
    mid = callbacks(tid)[0]["id"]
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["test"])

    def polish(*_args, **_kwargs):
        schedule(source, tid)
        return {"reply": "这是在接管后返回的润色内容。"}

    monkeypatch.setattr(subtask_review.aux_llm, "complete", polish)
    assert subtask_review.review_subtask(tid, mid) is None
    assert callbacks(tid)[0]["reply"] == "保留原始结论"
    assert callbacks(tid)[0]["decision"] is None


@pytest.mark.real_storage_init
def test_migration_adds_plans_to_existing_database(source):
    tid = task(source, status="done")
    with storage.database() as db:
        db.execute("DROP TABLE continuation_plans")
    storage.init()
    plan = schedule(source, tid)
    storage.init()
    assert get_plan(plan["id"]) == plan
    with storage.database() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.real_storage_init
def test_migration_backfills_existing_branch_lineage_idempotently(source):
    tid = task(source, status="done")
    parent = schedule(source, tid)
    parent_id, turn = continuations.next_turn()
    child = schedule(turn["id"], tid)
    continuations.finish_delivery(parent_id, turn["id"])
    child_id, turn = continuations.next_turn()
    grandchild = schedule(turn["id"], tid)
    continuations.finish_delivery(child_id, turn["id"])
    independent_source = new_source()
    independent = schedule(independent_source, tid)
    expected = [get_plan(plan["id"]) for plan in (parent, child, grandchild, independent)]
    assert [plan["root_message_id"] for plan in expected] == [
        source, source, source, independent_source,
    ]
    with storage.database() as db:
        db.execute("DROP INDEX continuation_plans_root")
        db.execute("ALTER TABLE continuation_plans DROP COLUMN root_message_id")

    for _ in range(2):
        storage.init()
        assert [get_plan(plan["id"]) for plan in expected] == expected


@pytest.mark.parametrize(("state", "risk"), [
    ("scheduled", "新进程健康校验尚未完成"),
    (None, "平滑重启命令返回 scheduled，待宿主执行"),
    (None, "当前处于 draining（排空），新 PID 尚未可见"),
    (None, "待宿主完成重启，再核对健康状态"),
])
def test_async_restart_passes_both_gates_without_spending_breaker_hop(source, tmp_path, state, risk):
    tid = task(source)
    downstream = task(source, status="queued", depends_on=[tid], dependency_mode="pipeline")
    plan = schedule(source, tid, trigger_mode="all_succeeded")
    state_path = tmp_path / "runtime" / "restart_status.json"
    if state:
        state_path.parent.mkdir(exist_ok=True)
        state_path.write_text(json.dumps({"status": state, "id": "detached-restart", "triggered_by_subtask_id": tid}))
    finish(tid, result=f"<closeout>\nstatus: partial\nblocker_kind: none\nrisk: {risk}\n</closeout>")
    # Another restart can replace the live status file before the downstream is claimed.
    if state:
        state_path.write_text(json.dumps({"status": "failed", "id": "other", "triggered_by_subtask_id": tid}))
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = json.loads(row["runner_meta"])
        if state:
            assert meta["async_wrapup"] == {"kind": "restart", "id": "detached-restart"}
        assert subtasks.callback_metadata(row, meta, "partial")["pending_wrapup"]
        assert subtasks._active_delivery_downstream_ids(db, row, "partial") == (downstream,)
        stored = db.execute("SELECT * FROM continuation_plans WHERE id=?", (plan["id"],)).fetchone()
        snapshot = json.loads(stored["progress_snapshot"])
        assert (stored["status"], stored["no_progress_streak"]) == ("triggered", 0)
        assert snapshot["outcomes"]["done"] == 1
        assert snapshot["cause_fingerprints"] == []
        assert snapshot["verified_failed"] == 0
        assert "异步收尾/重启排空" in stored["dependency_context"]
    claimed = subtasks.claim()
    assert claimed["id"] == downstream
    with storage.database() as db:
        subtasks.task_messages(db, claimed)
    assert "异步收尾/重启排空" in claimed["_dependency_digest"]
    assert callbacks(tid) == []


@pytest.mark.parametrize("extra", [
    "pitfalls: 核心功能尚未实现\n",
    "blocker_kind: human_gate\n",
    "verified: ruff 通过；pytest 4 failed\n",
    "risk: 平滑重启状态 draining，但沙箱无法运行必要检查\n",
])
def test_restart_signal_cannot_override_material_gap_blocker_or_failed_check(source, tmp_path, extra):
    tid = task(source)
    downstream = task(source, status="queued", depends_on=[tid], dependency_mode="pipeline")
    plan = schedule(source, tid, trigger_mode="all_succeeded")
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "restart_status.json").write_text(json.dumps({
        "status": "draining", "id": "accepted", "triggered_by_subtask_id": tid,
    }))
    risk = "" if extra.startswith("risk:") else "risk: 平滑重启状态 draining\n"
    finish(tid, result=f"<closeout>\nstatus: partial\n{risk}{extra}</closeout>")
    assert subtasks.claim() is None
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = json.loads(row["runner_meta"])
        assert meta["async_wrapup"]["id"] == "accepted"
        assert not subtasks.callback_metadata(row, meta, "partial")["pending_wrapup"]
        assert db.execute("SELECT status FROM subtasks WHERE id=?", (downstream,)).fetchone()[0] == "failed"
        stored = db.execute("SELECT * FROM continuation_plans WHERE id=?", (plan["id"],)).fetchone()
        assert (stored["status"], stored["no_progress_streak"]) == ("triggered", 1)
        assert json.loads(stored["progress_snapshot"])["cause_fingerprints"]


@pytest.mark.parametrize("invalid", ["unrelated", "failed", "malformed"])
def test_finish_ignores_unrelated_or_invalid_restart_state(source, tmp_path, invalid):
    tid = task(source)
    plan = schedule(source, tid, trigger_mode="all_succeeded")
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    state = {
        "status": "failed" if invalid == "failed" else "scheduled", "id": "restart",
        "triggered_by_subtask_id": tid + (invalid == "unrelated"),
    }
    (runtime / "restart_status.json").write_text("{" if invalid == "malformed" else json.dumps(state))
    finish(tid, result="<closeout>\nstatus: partial\nrisk: 新进程健康校验尚未完成\n</closeout>")
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert "async_wrapup" not in json.loads(row["runner_meta"])
    assert get_plan(plan["id"])["status"] == "triggered"


def test_dependency_abort_collapses_to_root_without_repeating_reason(source, monkeypatch):
    from backend.core import delivery_gate
    from backend.plugins.sdk import NotificationMessage

    root = task(source, status="failed")
    child = task(source, status="queued", depends_on=[root])
    grandchild = task(source, status="queued", depends_on=[child])
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(subtasks, "_classify_terminal", lambda _: None)
    captured = []
    monkeypatch.setattr(storage.Connection, "notify_domain", lambda _db, event, data: captured.append((event, data)))
    with storage.database() as db:
        db.execute("UPDATE subtasks SET title='Backend rollout',error='Type check failed' WHERE id=?", (root,))
    assert subtasks.claim() is None
    with storage.database() as db:
        rows = db.execute("SELECT id,error,runner_meta FROM subtasks WHERE id IN (?,?) ORDER BY id", (child, grandchild)).fetchall()
        assert [r["error"] for r in rows] == [
            f"前置子任务 #{root} 未成功（failed）：Type check failed，已中止下游任务",
            "因前置任务「Backend rollout」未成功，已暂停此步骤。",
        ]
        for row, direct in zip(rows, (root, child), strict=True):
            abort = json.loads(row["runner_meta"])["dependency_abort"]
            assert abort["root_subtask_id"] == root and abort["direct_dep_id"] == direct
            assert abort["root_reason"] == "Type check failed"
        assert [payload["subtask_id"] for _, payload in captured] == [child, grandchild]
        assert all(payload["is_cascade_abort"] for _, payload in captured)
        now = delivery_gate.local_now().replace(hour=2)
        root_candidate = delivery_gate.from_channel(NotificationMessage("[任务失败] Backend rollout (gpt-5)", "raw"),
                                                    event="subtask.failed", data={"subtask_id": root, "attempt": 1,
                                                    "title": "Backend rollout", "error": "Type check failed"})
        for event, data in [*captured, captured[0]]:
            candidate = delivery_gate.from_channel(NotificationMessage("[任务失败] Child (gpt-5)", "raw"),
                                                   event=event, data=data)
            assert delivery_gate.evaluate(db, candidate, now=now).reason == "dependency_chain"
        delivery_gate.evaluate(db, root_candidate, now=now)
        digest, live, stale = delivery_gate.watch_digest(db, now.date().isoformat(), now=now)
        assert len(live) == 1 and not stale
        item, = digest["actionable"]
        assert (item["title"], item["summary"], item["affected_count"]) == ("Backend rollout", "Type check failed", 2)
        row = db.execute("SELECT collapse_key,meta_json FROM delivery_deferred_items").fetchone()
        assert row["collapse_key"] == f"subtask_chain:{root}"
        assert json.loads(row["meta_json"])["affected_subtask_ids"] == [child, grandchild]


def test_dependency_abort_receipt_is_deferred_to_live_continuation(source):
    root = task(source, status="failed")
    child = task(source, status="queued", depends_on=[root])
    plan = schedule(source, child)
    assert subtasks.claim() is None
    assert get_plan(plan["id"])["status"] == "triggered"
    assert not callbacks(child)

    plan_id, turn = continuations.next_turn()
    assert plan_id == plan["id"]
    delivery = continuations.finish_delivery(plan_id, turn["id"], "Review interrupted")
    assert "Review interrupted" in delivery["reply"] and "准备材料" in delivery["reply"]
    continuations.recover()
    assert not callbacks(child)


def test_dependency_root_legacy_cycle_is_bounded(source):
    first = task(source, status="failed")
    second = task(source, status="failed", depends_on=[first])
    with storage.database() as db:
        start = db.execute("UPDATE subtasks SET depends_on_json=? WHERE id=? RETURNING *",
                           (json.dumps([second]), first)).fetchone()
        root = subtasks._resolve_dependency_root(db, start, first, "failed")
    assert root["root_subtask_id"] == second


def test_pipeline_role_relay_with_shared_checkout(source, tmp_path, monkeypatch):
    import subprocess

    from backend.runtime import subtask_workspaces

    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "base", "--allow-empty"], cwd=repo, check=True)
    monkeypatch.setattr(subtasks, "resolve_route", lambda provider, model, *_, task_mode=None: (provider, model, None))
    monkeypatch.setattr(subtasks.codex_catalog, "resolve_effort", lambda *_a, **_kw: "")
    ids = []
    for mode, model in [("execute", "a"), ("review", "b")] * 2:
        node = subtasks.enqueue_for_message(
            source, "work", "handoff", target_provider="codex", target_model=model,
            task_kind="code", task_mode=mode, workdir=(str(repo) + "/." if mode == "review" else None if ids else str(repo)),
            dependency_mode="pipeline", depends_on=ids[-1:],
        )
        ids.append(node["id"])
    paths = set()
    for index, tid in enumerate(ids):
        node = subtasks.claim()
        assert node["id"] == tid
        binding = subtask_workspaces.activate(node, subtasks.event)
        paths.add(node["workdir"])
        assert binding["task_id"] == ids[0]
        sid = f"session-{index % 2}"
        assert node["native_session_id"] == (sid if index >= 2 else None)
        assert node["resume_from_subtask_id"] == (ids[index-2] if index >= 2 else None)
        if index:
            with storage.database() as db:
                subtasks.task_messages(db, node)
            assert f"report-{index-1}" in node["_dependency_digest"]
        subtasks.save_native_session(tid, 1, sid)
        assert subtasks.detail(tid)["resumed_from_subtask_id"] == (ids[index-2] if index >= 2 else None)
        with storage.database() as db:
            db.execute("UPDATE subtask_messages SET status='done' WHERE subtask_id=?", (tid,))
        finish(tid, result=f"report-{index}")
    assert len(paths) == 1 and str(repo) not in paths
    with storage.database() as db:
        turn = {"callback_subtask_id": ids[-1]}
        subtasks.relay.hydrate(db, [turn])
    assert list(turn["pipeline_nodes"]) == ids
    last = turn["pipeline_nodes"][ids[-1]]
    assert last["resume_from_subtask_id"] is None
    assert last["resumed_from_subtask_id"] == ids[1]
    assert last["pipeline_key"] == turn["pipeline_nodes"][ids[0]]["pipeline_key"]
    for item in (subtasks.detail(ids[-1]), subtasks.execution(ids[-1])):
        assert item["resumed_from_subtask_id"] == ids[1]
        assert item["resumed_from_summary"]["summary"] == "report-1"
        assert item["resumed_from_summary"]["status"] == "done"
    assert subtasks.listing(before=None, limit=50)["items"][0]["resumed_from_subtask_id"] == ids[1]
    assert "session-1" not in json.dumps(turn)


@pytest.mark.parametrize("change", ["model", "provider", "mode", "workdir", "fresh", "invalid", "expired", "unrelated"])
def test_relay_boundaries_and_cold_fallback(source, change):
    parent = task(source)
    subtasks.save_native_session(parent, 1, "invalid session" if change == "invalid" else "old")
    finish(parent)
    tid = task(source, status="queued", depends_on=[] if change == "unrelated" else [parent])
    with storage.database() as db:
        db.execute("""UPDATE subtasks SET target_model=?,target_provider=?,task_mode=?,workdir=?,fresh_session=?
                      WHERE id=?""", ("other" if change == "model" else "test",
                                       "other" if change == "provider" else "codex",
                                       "review" if change == "mode" else "execute",
                                       str(config.ROOT) if change == "workdir" else None, change == "fresh", tid))
    node = subtasks.claim()
    if change == "expired":
        assert node["resume_from_subtask_id"] == parent
        # Adapter rejected the expired session before input and started cold.
        subtasks.save_native_session(tid, 1, "replacement")
        with storage.database() as db:
            node = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert node["native_session_id"] == "replacement"
        assert subtasks.detail(tid)["resumed_from_subtask_id"] is None
    else:
        assert node["native_session_id"] is None
    assert node["resume_from_subtask_id"] is None


def test_dispatch_prompt_explains_same_role_continuation():
    schema = next(item["function"] for item in tool_schemas.TOOLS if item["function"]["name"] == "dispatch_subtask")
    fields = schema["parameters"]["properties"]
    assert "full_access" in harness.CORE_RULES and "temporary files" in harness.CORE_RULES
    assert "depends_on" in harness.CORE_RULES and "Omit `fresh_session`" in harness.CORE_RULES
    assert "review is always read-only" in fields["task_mode"]["description"]
    assert "retry incomplete event reviews, never use execute" in harness.CORE_RULES
    assert "omit if it was omitted" in fields["workdir"]["description"]
    assert "Omit for same-role continuations" in fields["fresh_session"]["description"]


@pytest.mark.parametrize("change", [None, "mode", "fresh", "explicit-default"])
def test_dispatch_research_continuation_preserves_native_session(source, tmp_path, monkeypatch, change):
    monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(tmp_path))
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **k: ("codex", "test", None))
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: False)
    parent = task(source)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET task_mode='research' WHERE id=?", (parent,))
    subtasks.save_native_session(parent, 1, "research-session")
    finish(parent)
    args = {"prompt": "Continue the interface research.", "target_provider": "codex",
            "target_model": "test", "task_mode": "research", "depends_on": [parent]}
    if change == "mode":
        args["task_mode"] = "execute"
    elif change == "fresh":
        args["fresh_session"] = True
    elif change == "explicit-default":
        args["workdir"] = str(tmp_path)
    ok, payload, _, _ = tools.execute_tool("dispatch_subtask", args, {"id": new_source()})
    assert ok, payload
    node = subtasks.claim()
    assert node["id"] == payload["subtask_id"]
    assert node["task_mode"] == args["task_mode"]
    assert node["workdir"] == args.get("workdir")
    assert node["resume_from_subtask_id"] == (parent if change is None else None)
    assert node["native_session_id"] == ("research-session" if change is None else None)


def test_relay_through_continuation_wake(source, monkeypatch):
    parent = task(source)
    subtasks.save_native_session(parent, 1, "session-a")
    schedule(source, parent)
    finish(parent, result="first delivery")
    pid, turn = continuations.next_turn()
    assert turn["continuation_meta"]["root_plan_id"] == pid
    monkeypatch.setattr(subtasks, "resolve_route", lambda *_, task_mode=None: ("codex", "test", None))
    monkeypatch.setattr(subtasks.codex_catalog, "resolve_effort", lambda *_a, **_kw: "")
    subtasks.enqueue_for_message(turn["id"], "work", "continue")
    node = subtasks.claim()
    assert node["resume_from_subtask_id"] == parent
    with storage.database() as db:
        subtasks.task_messages(db, node)
    assert "first delivery" in node["_dependency_digest"]
    with storage.database() as db:
        db.execute("UPDATE subtask_messages SET status='done' WHERE subtask_id=?", (node["id"],))
    finish(node["id"], result="second delivery")
    subtasks.enqueue_for_message(turn["id"], "work", "continue again")
    assert subtasks.claim()["resume_from_subtask_id"] == node["id"]


def test_relay_fanout_never_borrows_active_session(source):
    parent = task(source)
    subtasks.save_native_session(parent, 1, "original")
    finish(parent)
    for _ in range(2):
        task(source, status="queued", depends_on=[parent])
    assert subtasks.claim()["native_session_id"] == "original"
    assert subtasks.claim()["native_session_id"] is None


@pytest.mark.parametrize("resumed", [True, False])
def test_relay_adapter_confirms_or_replaces_session(source, monkeypatch, resumed):
    from backend.runtime.adapters import RuntimeEvent

    monkeypatch.setattr(subtasks, "resolve_route", lambda *_a, **_kw: ("codex", "test", None))
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    sessions = []

    class Adapter:
        async def stream(self, turn, cancel_event):
            sessions.append(turn.session_id)
            assert not turn.require_session
            assert "prior review" in turn.user_text
            yield RuntimeEvent("session", turn.session_id if resumed else "replacement", {"resumed": resumed})
            yield RuntimeEvent("delta", "done")
            yield RuntimeEvent("done")

    monkeypatch.setattr("backend.runtime.adapters.get_adapter", lambda name: Adapter())
    parent = task(source)
    subtasks.save_native_session(parent, 1, "expired")
    finish(parent, result="prior review")
    tid = task(source, status="queued", depends_on=[parent])
    asyncio.run(subtasks.execute(subtasks.claim()))
    assert sessions == ["expired"], subtasks.detail(tid)["error"]
    result = subtasks.detail(tid)
    assert result["status"] == "done"
    assert result["native_session_id"] == ("expired" if resumed else "replacement")
    assert result["resumed_from_subtask_id"] == (parent if resumed else None)
    assert result["resume_from_subtask_id"] is None


@pytest.mark.parametrize("previous", ["a", "b", None])
def test_relay_matches_concrete_not_default_alias(source, monkeypatch, previous):
    monkeypatch.setattr(subtasks.codex_catalog, "resolve_default", lambda _: "a")
    parent = task(source, status="done")
    child = task(source, status="queued", depends_on=[parent])
    with storage.database() as db:
        db.execute("UPDATE subtasks SET target_model='default' WHERE id IN (?,?)", (parent, child))
        db.execute("UPDATE subtasks SET native_session_id='sid',runner_meta=? WHERE id=?",
                   (json.dumps({"resolved_model": previous}), parent))
    assert subtasks.claim()["native_session_id"] == ("sid" if previous == "a" else None)


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
def test_dispatch_plan_header_hydrates_and_invalidates_on_transition(source, outcome, monkeypatch):
    notifications = []
    monkeypatch.setattr(events, "publish", lambda *args: notifications.append(args))
    tid = task(source)
    plan = schedule(source, tid, trigger_mode="all_succeeded")
    pid = plan["id"]

    def header():
        with storage.database() as db:
            return storage.fetch_turn(db, source)["scheduled_continuations"][0]

    assert header() == {"plan_id": pid, "status": "pending", "completed_at": None}
    cursor, _ = event_api.replay(None)
    notifications.clear()
    if outcome == "cancelled":
        continuations.cancel(pid)
    elif outcome == "failed":
        finish(tid, "failed", "", "Background work failed")
    else:
        finish(tid)
        assert header() == {"plan_id": pid, "status": "triggered", "completed_at": None}
        assert source in event_api.replay(cursor)[1]
        assert ("message", source) in notifications
        _, turn = continuations.next_turn()
        with storage.database() as db:
            db.execute("UPDATE messages SET reply='Summary' WHERE id=?", (turn["id"],))
        cursor, _ = event_api.replay(None)
        notifications.clear()
        continuations.finish_delivery(pid, turn["id"])
    assert source in event_api.replay(cursor)[1]
    assert ("message", source) in notifications
    state = header()
    assert state["status"] == ("triggered" if outcome == "completed" else outcome)
    assert bool(state["completed_at"]) is (outcome != "cancelled")
