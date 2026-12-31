"""Phase 2 release gates across the worker, continuation, and main-chat boundaries."""

import asyncio
import json
import threading
from dataclasses import replace

import httpx
import pytest

from backend import app as web
from backend.agent import tools
from backend.core import events, storage
from backend.runtime import continuations, runners, subtask_review, subtasks
from backend.runtime.subtask_review import submit as submit_review
from backend.safety import broker
from backend.safety.policy import PolicyDecision, get_safety_context

from .harness import RuntimeEvent, RuntimeFailure, metadata

P0 = pytest.mark.orchestration_p0
P1 = pytest.mark.orchestration_p1


def _closeout(status, *fields, body="交付结果。"):
    return RuntimeEvent("delta", "\n".join((
        body, "<closeout>", f"status: {status}", "answer: 已核查",
        *fields, "</closeout>",
    )))


def _script(harness, *events, status="done", provider="codex", **fields):
    harness.adapters[provider].queue(
        *events, _closeout(status, *(f"{key}: {value}" for key, value in fields.items())),
        RuntimeEvent("done", meta={"finish_reason": "stop"}),
    )


def _run_task(harness, tid):
    assert asyncio.run(harness.step_subtask())["id"] == tid


def _run_continuation(harness, pid):
    actual, turn = asyncio.run(harness.step_continuation())
    assert actual == pid
    assert harness.plan_row(pid)["completed_at"]
    return turn["id"]


def _turn(mid):
    with storage.database() as db:
        return storage.fetch_turn(db, mid)


def _tool(mid, name, **args):
    ok, payload, _, _ = tools.execute_tool(name, args, _turn(mid))
    assert ok, payload
    return payload


def _assert_read_views(harness, tid, outcome, blocker):
    listed = _tool(harness.source, "list_subtasks")["subtasks"]
    result = _tool(harness.source, "get_subtask_result", subtask_id=tid)["subtask"]
    for view in (next(item for item in listed if item["id"] == tid), result, subtasks.execution(tid)):
        assert (view["delivery_status"], view["blocker_kind"]) == (outcome, blocker)


@pytest.fixture
def review_payloads(harness, monkeypatch):
    """Run real submit/review/writeback inline; only script the auxiliary model."""
    payloads = []

    def complete(messages, **_kwargs):
        payloads.append(json.loads(messages[1]["content"]))
        return {}

    monkeypatch.setattr(subtask_review, "submit", lambda *a, **kw: submit_review(*a, **kw, force=True))
    monkeypatch.setattr(subtask_review._pool, "submit", lambda work, *args: work(*args))
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: [("test", "router")])
    monkeypatch.setattr(subtask_review.aux_llm, "complete", complete)
    return payloads


@P0
@pytest.mark.parametrize(("declaration", "kind", "outcome", "recommended"), [
    pytest.param("blocker_kind: none", "none", "done", None, id="none"),
    pytest.param("blocker_type: bug", "code", "blocked", "重试该子任务", id="code"),
    pytest.param("block_kind: approval", "human_gate", "blocked", "补充授权后继续", id="human_gate"),
    pytest.param("阻塞分类: 环境受限", "env_sandbox", "blocked", "查看受限的验证步骤", id="env_sandbox"),
    pytest.param(None, None, "failed", None, id="legacy-crash"),
])
def test_cb01_cb02_worker_blocker_reaches_all_delivery_views(
    harness, monkeypatch, review_payloads, declaration, kind, outcome, recommended,
):
    tid = harness.dispatch(task_mode="review")
    if declaration:
        harness.adapters["codex"].queue(
            _closeout("blocked", "blocker_kind: env_sandbox" if kind == "code" else "blocker_kind: code"),
            RuntimeEvent("turn_boundary", meta={"mode": "queue"}),
            _closeout(outcome, declaration),
            RuntimeEvent("done", meta={"finish_reason": "stop"}),
        )
    else:
        harness.adapters["codex"].queue(failure=RuntimeFailure("进程异常退出"))
    _run_task(harness, tid)
    _assert_read_views(harness, tid, outcome, kind)
    assert subtasks.execution(tid).get("closeout", {}).get("blocker_kind") == kind
    raw_callback, = harness.check.delivery_unique(tid)
    callback = _turn(raw_callback["id"])
    assert callback["callback_meta"]["blocker_kind"] == kind
    if kind == "env_sandbox":
        assert not review_payloads  # The read-only diagnosis is not rewritten by a model.
    else:
        payload, = review_payloads
        assert (payload["delivery_status"], payload["blocker_kind"]) == (outcome, kind)
    if recommended:
        assert callback["callback_revision"] == 1
        options = callback["decision"]["questions"][0]["options"]
        assert [option["label"] for option in options if option.get("recommended")] == [recommended]
        if kind in ("human_gate", "env_sandbox"):
            assert callback["decision"]["allow_delegate"] is False
            assert not {"重试该子任务", "换执行器重跑", "放开沙箱后重跑"}.intersection(option["label"] for option in options)
    elif kind == "none":
        assert callback["decision"] is None

    # Check the routing seam with an available candidate (after observing the crash
    # without a fallback). An unconfigured backup would make the negative cases vacuous.
    if kind != "none":
        with monkeypatch.context() as patch:
            patch.setattr(storage, "read_behavior", lambda: "test -> backup")
            patch.setattr(runners, "available_routes", lambda: {"codex": ["test"], "claude": ["backup"]})
            with storage.database() as db:
                row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
                expected = None if kind in ("human_gate", "env_sandbox") else ("claude", "backup")
                assert subtasks._fallback_route(db, row, row["error"], row["result"]) == expected

    child = harness.dispatch(depends_on=[tid], on_dep_fail="continue")
    plan = harness.plan(tid)
    _run_task(harness, child)
    digest = harness.adapters["codex"].turns[-1].user_text
    if kind in ("code", "human_gate", "env_sandbox"):
        assert f"blocker_kind）：{kind}" in digest
    else:
        assert "blocker_kind）：" not in digest
    mid = _run_continuation(harness, plan)
    receipt, = _turn(mid)["continuation_meta"]["subtasks"]
    assert (receipt["id"], receipt["delivery_status"], receipt["blocker_kind"]) == (tid, outcome, kind)
    assert receipt["callback_meta"]["blocker_kind"] == kind


@P0
def test_cb01_legacy_closeout_uses_verification_evidence_without_inventing_a_declaration(harness):
    tid = harness.dispatch()
    _script(harness, status="blocked", verified="pytest failed")
    _run_task(harness, tid)
    _assert_read_views(harness, tid, "blocked", "code")
    assert "blocker_kind" not in subtasks.execution(tid)["closeout"]
    callback, = harness.check.delivery_unique(tid)
    assert _turn(callback["id"])["callback_meta"]["blocker_kind"] == "code"


@P0
@pytest.mark.parametrize("outcome", ["blocked", "done"])
def test_cb01_real_denial_only_overrides_unsuccessful_delivery(harness, monkeypatch, review_payloads, outcome):
    approval_broker = broker.ApprovalBroker()
    monkeypatch.setattr(broker, "_BROKER", approval_broker)
    tid = harness.dispatch()
    adapter = harness.adapters["codex"]
    stream = adapter.stream
    grants = []

    async def request_approval(turn, cancel_event):
        # Script a native tool's approval request, not the approval state or terminal write.
        pending = asyncio.Queue(maxsize=1)
        ctx = replace(get_safety_context(), emit_event=pending.put_nowait)
        policy = PolicyDecision("L2", "test", "test-approval", "需确认测试操作", "测试操作")
        async with asyncio.TaskGroup() as group:
            waiting = group.create_task(approval_broker.request_and_wait(
                "test_operation", policy, ctx=ctx, cancel_event=cancel_event, ttl_override=10,
            ))
            notice = await asyncio.wait_for(pending.get(), timeout=5)
            aid = notice["approval_required"]["id"]
            assert subtasks.delivery_status(harness.row(tid)) == "waiting_approval"
            approval_broker.resolve(aid, "deny", "拒绝测试操作")
        grants.append(waiting.result())
        async for event in stream(turn, cancel_event):
            yield event

    monkeypatch.setattr(adapter, "stream", request_approval)
    _script(harness, status=outcome, blocker_kind="code")
    _run_task(harness, tid)
    grant, = grants
    assert grant.status == "denied"
    approval = approval_broker.get_approval(grant.approval_id)
    assert (approval["subtask_id"], approval["subtask_attempt"], approval["status"]) == (tid, 1, "denied")
    execution = subtasks.execution(tid)
    assert execution["closeout"]["blocker_kind"] == "code"
    assert [(step["kind"], step["step_status"]) for step in execution["steps"] if step["kind"] == "approval"] == [
        ("approval", "failed"),
    ]
    expected = "none" if outcome == "done" else "human_gate"
    _assert_read_views(harness, tid, outcome, expected)
    row = harness.row(tid)
    assert metadata(row).get("blocker_override") == (None if outcome == "done" else expected)
    turn = _turn(row["result_message_id"])
    assert turn["callback_meta"]["blocker_kind"] == expected
    payload, = review_payloads
    assert payload["blocker_kind"] == expected
    if outcome == "done":
        assert turn["decision"] is None
        pid = harness.plan(tid, mode="all_succeeded")
        _run_continuation(harness, pid)
        assert harness.plan_row(pid)["no_progress_streak"] == 0


def _first_hop(harness, kind="code", *, risk="测试断言仍失败", waiting_auth=False):
    tid = harness.dispatch(task_mode="review")
    pid = harness.plan(tid)
    if waiting_auth:
        harness.adapters["codex"].queue(
            _closeout("blocked", "blocker_kind: code", body="等待用户授权"),
            RuntimeEvent("done", meta={"finish_reason": "stop"}),
        )
    else:
        _script(harness, status="blocked", blocker_kind=kind, risk=risk)
    _run_task(harness, tid)
    plan = harness.plan_row(pid)
    assert (plan["status"], plan["no_progress_streak"], plan["halt_reason"]) == ("triggered", 1, None)
    assert json.loads(plan["progress_snapshot"])["blocker_kinds"] == [kind]
    return tid, pid, _run_continuation(harness, pid)


@P0
def test_cb03_changed_code_cause_with_file_edit_resets_streak(harness):
    _, first, mid = _first_hop(harness)
    repaired = harness.dispatch(source=mid)
    pid = harness.plan(repaired, source=mid)
    _script(harness, RuntimeEvent("step", {
        "kind": "file_edit", "status": "done", "files": ["src/check.py"], "title": "修复断言",
    }), status="partial", blocker_kind="code", risk="缺少测试数据配置")
    _run_task(harness, repaired)
    fixed = json.loads(harness.plan_row(pid)["progress_snapshot"])
    old = json.loads(harness.plan_row(first)["progress_snapshot"])
    assert fixed["edited_files_count"] == 1 and old["edited_files_count"] == 0
    assert fixed["cause_fingerprints"] and set(fixed["cause_fingerprints"]).isdisjoint(old["cause_fingerprints"])
    assert harness.plan_row(pid)["no_progress_streak"] == 0
    _run_continuation(harness, pid)


@P0
def test_cb03_three_read_only_success_hops_reset_and_keep_streak_zero(harness, monkeypatch):
    _, _, mid = _first_hop(harness)
    # Unlike design/review, research uses the configured executor sandbox.
    monkeypatch.setattr(runners.config, "CODEX_SANDBOX", "read-only")
    for hop, mode in enumerate(("design", "research", "review"), start=2):
        tid = harness.dispatch(source=mid, task_mode=mode)
        pid = harness.plan(tid, source=mid, mode="all_succeeded")
        _script(harness, blocker_kind="none")
        _run_task(harness, tid)
        plan = harness.plan_row(pid)
        assert plan["root_message_id"] == harness.source
        assert (plan["status"], plan["hop_count"], plan["no_progress_streak"], plan["halt_reason"]) == (
            "triggered", hop, 0, None,
        )
        snapshot = json.loads(plan["progress_snapshot"])
        assert snapshot["sandboxes"] == ["read-only"]
        assert snapshot["outcomes"]["done"] == 1 and snapshot["edited_files_count"] == 0
        mid = _run_continuation(harness, pid)
    assert not continuations.has_ready()


def _assert_rejected(mid, tid, *, marker):
    ok, payload, _, _ = tools.execute_tool("schedule_continuation", {
        "wait_for_subtask_ids": [tid], "instruction": "再次排队",
    }, _turn(mid))
    assert not ok and marker in payload["error"]


def _breaker(harness, pid, kind, reason):
    plan = harness.plan_row(pid)
    assert (plan["status"], plan["halt_reason"], plan["no_progress_streak"]) == ("failed", reason, 2)
    assert plan["completed_at"] and not plan["triggered_at"]
    turn = _turn(plan["message_id"])
    assert turn["system_record"] == 0 and turn["reply"]
    meta = turn["continuation_meta"]
    assert (meta["plan_id"], meta["halt_reason"], meta["no_progress_streak"]) == (pid, reason, 2)
    card = turn["decision"]
    assert card["status"] == "pending" and not card["allow_delegate"] and card["allow_custom"]
    assert card["circuit_break"] == {
        "plan_id": pid, "root_message_id": harness.source, "blocker_kind": kind, "streak": 2,
    }
    options = {opt["id"]: opt for opt in card["questions"][0]["options"]}
    assert options["resume"]["recommended"] and options["stop"]["action"] == "dismiss"
    assert not continuations.has_ready()
    return turn


@P0
@pytest.mark.parametrize(("kind", "reason"), [
    ("env_sandbox", "repeated_env_sandbox"), ("code", "zero_progress_circuit_break"),
])
@pytest.mark.parametrize("mode", ["all_done", "all_succeeded"])
def test_cb04_same_cause_breaks_second_hop_and_seals_root(harness, kind, reason, mode):
    first_task, first, mid = _first_hop(harness, kind, risk="校验失败：check.py:10")
    tid = harness.dispatch(source=mid, task_mode="review")
    pid = harness.plan(tid, source=mid, mode=mode)
    hold = harness.dispatch(source=mid)
    sibling = harness.plan(tid, hold, source=mid)
    _script(harness, status="blocked", blocker_kind=kind, risk="校验失败：check.py:20")
    _run_task(harness, tid)
    old = json.loads(harness.plan_row(first)["progress_snapshot"])
    current = json.loads(harness.plan_row(pid)["progress_snapshot"])
    assert old["wait_task_ids"] == [first_task] and current["wait_task_ids"] == [tid]
    assert old["cause_fingerprints"] == current["cause_fingerprints"] != []
    card = _breaker(harness, pid, kind, reason)
    stopped = harness.plan_row(sibling)
    assert (stopped["status"], stopped["halt_reason"], stopped["message_id"]) == (
        "cancelled", "chain_circuit_broken", None,
    )
    assert not harness.check.delivery_unique(tid)
    for anchor in (harness.source, mid, card["id"]):
        _assert_rejected(anchor, hold, marker=continuations.CHAIN_BROKEN_ERROR)


@P0
@pytest.mark.parametrize("first_planned", ["healthy", "stalled"])
def test_cb04_interleaved_branches_use_their_own_parent(harness, first_planned):
    healthy, stalled = (harness.dispatch(task_mode="review") for _ in range(2))
    order = (healthy, stalled) if first_planned == "healthy" else (stalled, healthy)
    parents = {tid: harness.plan(tid) for tid in order}

    _script(harness)
    _run_task(harness, healthy)
    healthy_mid = _run_continuation(harness, parents[healthy])
    healthy_child = harness.dispatch(source=healthy_mid, task_mode="review")
    healthy_pid = harness.plan(healthy_child, source=healthy_mid)

    _script(harness, status="blocked", blocker_kind="env_sandbox", risk="沙箱禁止验证")
    _run_task(harness, stalled)
    stalled_mid = _run_continuation(harness, parents[stalled])
    stalled_child = harness.dispatch(source=stalled_mid, task_mode="review")
    stalled_pid = harness.plan(stalled_child, source=stalled_mid)

    assert harness.plan_row(parents[healthy])["no_progress_streak"] == 0
    assert harness.plan_row(parents[stalled])["no_progress_streak"] == 1
    all_plans = (*parents.values(), healthy_pid, stalled_pid)
    assert {harness.plan_row(pid)["root_message_id"] for pid in all_plans} == {harness.source}

    _script(harness, status="blocked", blocker_kind="env_sandbox", risk="沙箱禁止验证")
    _run_task(harness, healthy_child)
    first_block = harness.plan_row(healthy_pid)
    assert (first_block["status"], first_block["no_progress_streak"], first_block["halt_reason"]) == ("triggered", 1, None)
    assert harness.plan_row(stalled_pid)["status"] == "pending"
    _run_continuation(harness, healthy_pid)

    _script(harness, status="blocked", blocker_kind="env_sandbox", risk="沙箱禁止验证")
    _run_task(harness, stalled_child)
    _breaker(harness, stalled_pid, "env_sandbox", "repeated_env_sandbox")


@P0
def test_cb05_waiting_auth_warns_then_rejects_same_attempt_or_breaks_new_task(harness):
    first, _, mid = _first_hop(harness, "human_gate", waiting_auth=True)
    _assert_read_views(harness, first, "waiting_auth", "human_gate")
    assert _turn(harness.row(first)["result_message_id"])["callback_meta"]["blocker_kind"] == "human_gate"
    prompt, = harness.main.prompts
    assert "blocker_kind）：human_gate" in prompt and "不要按原条件盲目重派" in prompt
    _assert_rejected(mid, first, marker="present_options")
    assert len(_tool(mid, "list_continuations")["plans"]) == 1

    tid = harness.dispatch(source=mid)
    pid = harness.plan(tid, source=mid)
    _script(harness, status="blocked", blocker_kind="human_gate", risk="业务选项尚未确认")
    _run_task(harness, tid)
    _breaker(harness, pid, "human_gate", "repeated_human_gate")
    assert len(harness.main.turns) == 1


@P0
@pytest.mark.parametrize("action", ["resume", "dismiss"])
def test_cb06_cb07_breaker_is_visible_in_context_and_user_controls_new_chain(harness, monkeypatch, action):
    _, _, mid = _first_hop(harness)
    tid = harness.dispatch(source=mid)
    pid = harness.plan(tid, source=mid)
    _script(harness, status="blocked", blocker_kind="code", risk="测试断言仍失败")
    _run_task(harness, tid)
    turn = _breaker(harness, pid, "code", "zero_progress_circuit_break")
    card_mid = turn["id"]
    monkeypatch.setattr(web, "TOKEN", "orchestration-test")
    monkeypatch.setattr(web, "FAST", "test")
    monkeypatch.setattr(web, "evaluate_guardian", lambda *_: None)
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda *_: None)
    for attribute in ("chat_scheduler", "chat_execution", "chat_lock"):
        monkeypatch.setattr(web.app.state, attribute, None, raising=False)

    async def respond():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://localhost",
            headers={"Authorization": "Bearer orchestration-test"},
        ) as client:
            if action == "dismiss":
                response = await client.post(f"/api/messages/{card_mid}/decision/dismiss", json={})
                assert response.status_code == 200, response.text
                decision = response.json()["decision"]
                assert decision["status"] == "resolved"
                assert decision["resolution"]["mode"] == "dismiss"
                assert decision["resolution"]["reply_message_id"] is None
                return None

            response = await client.post("/api/chat/send", headers={"Accept": "text/event-stream"}, json={
                "text": "按新方向继续", "reply_to": card_mid, "quoted_role": "assistant",
                "decision_reply": {"message_id": card_mid, "mode": "option", "answers": [
                    {"question_id": "q1", "mode": "option", "option_id": "resume"},
                ]},
            })
            assert response.status_code == 200, response.text
            return _turn(card_mid)["decision"]["resolution"]["reply_message_id"]

    user_mid = asyncio.run(respond())
    _assert_rejected(mid, tid, marker=continuations.CHAIN_BROKEN_ERROR)
    assert harness.plan_row(pid)["status"] == "failed"
    if action == "dismiss":
        with storage.database() as db:
            assert db.execute("SELECT max(id) FROM messages").fetchone()[0] == card_mid
        assert len(harness.main.turns) == 1 and not continuations.has_ready()
        return

    assert user_mid > card_mid and harness.main.turns[-1]["id"] == user_mid
    resolved = _turn(card_mid)["decision"]
    assert resolved["status"] == "resolved" and resolved["resolution"]["mode"] == "option"
    assert resolved["resolution"]["answers"][0]["option_id"] == "resume"
    with storage.database() as db:
        user = storage.fetch_turn(db, user_mid)
        history = storage.context_messages(db, "rules", user["content"], user["domain"], before=user_mid)
    summary = turn["reply"].splitlines()[0]
    context, = (msg["content"] for msg in history if msg["role"] == "assistant" and summary in msg["content"])
    label = resolved["questions"][0]["options"][0]["label"]
    assert "用户已确认" in context and label in context

    fresh = harness.dispatch(source=user_mid)
    new_pid = harness.plan(fresh, source=user_mid, mode="all_succeeded")
    plan = harness.plan_row(new_pid)
    assert (plan["root_message_id"], plan["status"], plan["no_progress_streak"], plan["hop_count"]) == (
        user_mid, "pending", 0, 0,
    )
    _script(harness, blocker_kind="none")
    _run_task(harness, fresh)
    _run_continuation(harness, new_pid)
    assert harness.plan_row(new_pid)["no_progress_streak"] == 0


@pytest.mark.parametrize("parallel", [
    pytest.param(False, marks=P0, id="CB-06-serial-takeover"),
    pytest.param(True, marks=P1, id="CB-08-concurrent-finish-and-recovery"),
])
def test_cb06_cb08_breaker_settles_callbacks_and_siblings_once(
    harness, monkeypatch, review_payloads, parallel,
):
    _, _, mid = _first_hop(harness)
    old = harness.dispatch()
    _script(harness, status="blocked", blocker_kind="code")
    _run_task(harness, old)
    old_mid = harness.row(old)["result_message_id"]
    assert _turn(old_mid)["decision"]["status"] == "pending"

    spare = harness.dispatch(source=mid)
    first = harness.dispatch(source=mid)
    second = harness.dispatch(source=mid, target_provider="claude")
    hold = harness.dispatch(source=mid)
    branch = harness.plan(old, spare, hold, source=mid)
    independent = harness.plan(hold, source=harness.new_source())
    _script(harness, artifacts="checks.txt")
    _run_task(harness, spare)
    assert subtasks.has_deferred_delivery(metadata(harness.row(spare)))
    image_id = harness.add_pending_image(spare)

    pid = harness.plan(first, second, source=mid)
    extra = harness.plan(first, second, source=mid, mode="all_succeeded")
    for provider in ("codex", "claude"):
        _script(harness, provider=provider, status="partial", blocker_kind="code", risk="测试断言仍失败")

    published, required, reviews = [], [], []
    monkeypatch.setattr(events, "publish", lambda kind, subject, *_a, **_kw: published.append((kind, subject)))
    monkeypatch.setattr(events, "emit_domain_event", lambda kind, data: required.append((kind, data)))
    monkeypatch.setattr(subtask_review, "submit", lambda tid, *_a, **_kw: reviews.append(tid))
    finish = subtasks.finish

    if parallel:
        barrier = threading.Barrier(2, timeout=5)

        def finish_together(tid, *args, **kwargs):
            # Both actual adapter runs reach terminal processing before either can commit.
            barrier.wait()
            return finish(tid, *args, **kwargs)

        async def finish_both():
            async with asyncio.TaskGroup() as group:
                for tid in (first, second):
                    claimed = subtasks.claim()
                    assert claimed["id"] == tid
                    group.create_task(subtasks.execute(claimed))

        with monkeypatch.context() as patch:
            patch.setattr(subtasks, "finish", finish_together)
            asyncio.run(finish_both())
    else:
        _run_task(harness, first)
        assert harness.plan_row(pid)["status"] == "pending"
        _run_task(harness, second)

    turn = _breaker(harness, pid, "code", "zero_progress_circuit_break")
    card_mid = turn["id"]
    for cancelled in (branch, extra):
        plan = harness.plan_row(cancelled)
        assert (plan["status"], plan["halt_reason"], plan["message_id"]) == (
            "cancelled", "chain_circuit_broken", None,
        )
        assert plan["completed_at"]
    assert harness.plan_row(independent)["status"] == "pending"
    assert {row["id"] for row in turn["continuation_meta"]["subtasks"]} == {first, second, spare}

    for repeat in range(3 if parallel else 1):
        if repeat:
            for tid in (first, second):
                finish(tid, 1, "done", result="重复终态通知")
            continuations.recover()
        assert _turn(card_mid)["decision"] == turn["decision"]
        old_card = _turn(old_mid)["decision"]
        assert old_card["status"] == "resolved"
        assert (old_card["resolution"]["mode"], old_card["resolution"]["reply_message_id"]) == ("dismiss", card_mid)
        for tid in (first, second, spare):
            assert not harness.check.delivery_unique(tid)
            meta = metadata(harness.row(tid))
            assert meta["deferred_delivery_completed"] and not subtasks.has_deferred_delivery(meta)
        with storage.database() as db:
            assert [row[0] for row in db.execute(
                "SELECT id FROM messages WHERE json_extract(decision,'$.status')='pending'",
            )] == [card_mid]
            assert [row[0] for row in db.execute(
                "SELECT id FROM messages WHERE json_extract(decision,'$.circuit_break') IS NOT NULL",
            )] == [card_mid]
            assert db.execute("SELECT message_id FROM reply_media WHERE id=?", (image_id,)).fetchone()[0] == card_mid
    assert not reviews
    assert [(kind, mid) for kind, mid in published if kind == "chat_done"] == [("chat_done", card_mid)]
    assert [data["message_id"] for kind, data in required if kind == "decision.required"] == [card_mid]


@pytest.mark.real_storage_init
@P1
def test_cb09_legacy_plans_and_closeout_upgrade_and_recover_idempotently(harness):
    done = harness.dispatch()
    previous = harness.plan(done)
    _script(harness)
    _run_task(harness, done)
    mid = _run_continuation(harness, previous)
    tid = harness.dispatch(source=mid)
    pending = harness.plan(tid, source=mid)
    with storage.database() as db:
        for column in ("no_progress_streak", "progress_snapshot", "halt_reason"):
            db.execute(f"ALTER TABLE continuation_plans DROP COLUMN {column}")
        # Emulate a terminal legacy worker whose plan still needs restart recovery.
        db.execute("UPDATE subtasks SET status='failed', error='旧执行器退出', runner_meta=NULL WHERE id=?", (tid,))
    old_row = harness.row(tid)

    for _ in range(2):
        storage.init()
        continuations.recover()
        legacy = harness.plan_row(previous)
        assert (legacy["no_progress_streak"], legacy["progress_snapshot"], legacy["halt_reason"]) == (0, None, None)
        recovered = harness.plan_row(pending)
        assert (recovered["status"], recovered["no_progress_streak"], recovered["halt_reason"]) == ("triggered", 1, None)
        snapshot = json.loads(recovered["progress_snapshot"])
        assert snapshot["wait_task_ids"] == [tid] and snapshot["blocker_kinds"] == []
        assert snapshot["outcomes"]["failed"] == 1
        assert harness.row(tid) == old_row
        with storage.database() as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    _assert_read_views(harness, tid, "failed", None)
    mid = _run_continuation(harness, pending)
    assert _turn(mid)["continuation_meta"]["subtasks"][0]["blocker_kind"] is None


_READONLY_PYTEST_NOTE = "ruff 通过；只读沙箱 /tmp 不可写，无法启动 pytest"


@P0
@pytest.mark.parametrize(("risk", "verified"), [
    pytest.param("存在 4 项 P1 待修和 1 处 ruff I001，修复并补测后再合入", _READONLY_PYTEST_NOTE, id="597-risk-only"),
    pytest.param("存在 3 项 P1 待修；只读沙箱 /tmp 不可写，无法启动 pytest", _READONLY_PYTEST_NOTE, id="598-risk-and-skip"),
])
def test_readonly_review_unblocks_default_dependency_and_keeps_findings(harness, risk, verified):
    tid = harness.dispatch(task_mode="review")
    child = harness.dispatch(depends_on=[tid])
    _script(harness, blocker_kind="none", risk=risk, verified=verified, next="修复评审发现的 P1 问题")
    _run_task(harness, tid)
    row = harness.row(tid)
    assert metadata(row)["sandbox"] == "read-only"
    _assert_read_views(harness, tid, "done", "none")

    callback, = harness.check.delivery_unique(tid)
    snapshot = metadata(row)["callback_deliveries"][str(callback["id"])]
    assert (snapshot["status"], snapshot["meta"]["delivery_status"], snapshot["meta"]["blocker_kind"]) == (
        "done", "done", "none",
    )
    assert snapshot["meta"]["verification_summary"] == "验证通过"
    assert callback["quoted_text"].startswith("后台已完成 · ")
    subtask_review.review_subtask(tid, callback["id"], use_llm=False)
    decision = _turn(callback["id"])["decision"]
    assert decision["questions"][0]["options"][0]["label"] == "修复评审发现的 P1 问题"

    _run_task(harness, child)
    assert f"结项风险（closeout.risk）：{risk}" in harness.adapters["codex"].turns[-1].user_text


@P0
def test_readonly_review_triggers_all_succeeded_without_no_progress(harness):
    mid = harness.source
    for _ in range(2):
        tid = harness.dispatch(source=mid, task_mode="review")
        plan_id = harness.plan(tid, source=mid, mode="all_succeeded")
        _script(harness, blocker_kind="none", risk="存在 4 项 P1 待修", verified=_READONLY_PYTEST_NOTE)
        _run_task(harness, tid)
        plan = harness.plan_row(plan_id)
        assert (plan["status"], plan["no_progress_streak"], plan["halt_reason"]) == ("triggered", 0, None)
        snapshot = json.loads(plan["progress_snapshot"])
        assert snapshot["outcomes"]["done"] == 1
        assert snapshot["blocker_kinds"] == snapshot["cause_fingerprints"] == []
        mid = _run_continuation(harness, plan_id)


@P0
@pytest.mark.parametrize("outcome", ["partial", "blocked"])
def test_real_readonly_review_gap_blocks_default_dependencies_and_breaks_second_hop(harness, outcome):
    mid = harness.source
    for hop in range(2):
        tid = harness.dispatch(source=mid, task_mode="review")
        child = harness.dispatch(source=mid, depends_on=[tid])
        pid = harness.plan(tid, source=mid)
        _script(harness, status=outcome, blocker_kind="env_sandbox", risk="只读沙箱无法读取必要审阅材料")
        _run_task(harness, tid)
        _assert_read_views(harness, tid, outcome, "env_sandbox")
        assert subtasks.claim() is None
        failed = harness.row(child)
        assert failed["status"] == "failed" and f"{outcome} / env_sandbox" in failed["error"]
        if outcome == "partial":
            assert "请补齐前置交付" in failed["error"]
        if hop == 0:
            mid = _run_continuation(harness, pid)
        else:
            _breaker(harness, pid, "env_sandbox", "repeated_env_sandbox")


@P0
@pytest.mark.parametrize(("mode", "fields", "kind"), [
    ("review", {"blocker_kind": "env_sandbox"}, "env_sandbox"),
    ("execute", {"blocker_kind": "code", "verified": "pytest 9 failed"}, "code"),
    ("execute", {"risk": "验证未通过"}, "code"),
])
def test_done_does_not_override_explicit_analysis_blocker_or_execute_failure(harness, mode, fields, kind):
    tid = harness.dispatch(task_mode=mode)
    child = harness.dispatch(depends_on=[tid])
    _script(harness, **fields)
    _run_task(harness, tid)
    _assert_read_views(harness, tid, "partial", kind)
    assert subtasks.claim() is None
    assert harness.row(child)["status"] == "failed"


@P0
def test_finish_uses_effective_readonly_sandbox_for_legacy_analysis_pipeline(harness):
    # Legacy closeout has no explicit status: only sandbox-aware risk filtering can clear it.
    tid = harness.dispatch(task_mode="research")
    child = harness.dispatch(depends_on=[tid], dependency_mode="pipeline")
    assert subtasks.claim()["id"] == tid
    harness.finish(tid, 1, "done", result=(
        "<closeout>\nanswer: 已交付研究报告\nverified: 只读沙箱 /tmp 不可写，无法启动 pytest\n</closeout>"
    ), meta={"sandbox": "read-only"})
    _assert_read_views(harness, tid, "done", "none")
    assert metadata(harness.row(tid))["delivery_deferred_by_downstream"] == [child]
    assert not harness.callbacks(tid)
    _run_task(harness, child)
    assert metadata(harness.row(tid))["deferred_delivery_completed"]
    assert not harness.check.delivery_unique(tid)
