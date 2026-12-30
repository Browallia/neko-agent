"""Run the owner SDK against isolated host SQLite and simulated model calls."""

import asyncio
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException

from backend.api.plugins import router
from backend.core import storage
from backend.plugins import manager
from backend.plugins.event_bus import _CAUSAL_CHAIN, _INCOMING, EventBus
from backend.plugins.models import Package
from backend.plugins.modules import PluginGeneration
from backend.plugins.sdk import PluginBase, RuntimeExecutionPort
from backend.runtime import live_runner, owned_tasks, session_input, subtasks
from backend.runtime.adapters import process
from backend.runtime.adapters.base import RunnerResult
from backend.safety.broker import get_approval_broker
from backend.safety.policy import get_policy_engine

PLUGIN = "neko-plugin-dev-projects"


async def approve():
    broker = get_approval_broker()
    async with asyncio.timeout(2):
        while not (pending := broker.list_approvals(status="pending")):  # noqa: ASYNC110 - external broker
            await asyncio.sleep(0.005)
        broker.resolve(pending[0]["id"], "once")


class Project:
    def __init__(self, home, subject="p", access=None):
        from backend.runtime.lead import OwnerAccess

        self.home, self.subject = home, subject
        self.messages = {}
        if not access:
            host = manager.PluginManager(home)
            package = Package(
                {
                    "id": PLUGIN,
                    "permissions": ["runtime:invoke", "runtime:owner"],
                    "runtime": {},
                    "tools": [],
                },
                home,
                False,
                {},
                "digest",
                True,
                {},
                {},
                approved=True,
            )
            host.packages[package.id] = package
            gen = package.generation = PluginGeneration(
                package, deliver=host.deliver, perform=host.perform, note_result=host.note_result
            )
            gen.loading = False
            gen.instance = package.instance = PluginBase(None)
            access = OwnerAccess(host, gen)
        self.access = access
        self.package = access.generation.package
        self.port = RuntimeExecutionPort(_owners=access)
        assert self.port.supports_live_input
        assert self.port.supports_followup_confirmation
        self.session = self.port.live_session(subject)
        self.owner = access.owner(subject)

    def add(self, text, *, source="user", rid=None, ref=None, **kwargs):
        rid = rid or str(uuid4())
        with session_input.incoming(
            self.package,
            {"request_id": rid, "text": text, "choice": text},
            [self.subject],
            source=source,
            reference=ref,
        ):
            receipt = self.session.prepare(rid, text, **kwargs)
        assert receipt["state"] == "prepared"
        self.messages[rid] = text
        return self.session.confirm(rid, seq=len(self.messages), message_id=len(self.messages))

    def batch(self):
        return [
            dict(request_id=r["request_id"], text=self.messages[r["request_id"]])
            for r in self.session.next_batch()
        ]

    def start(self):
        return self.session.start(self.batch())

    async def run(self, ticket, executor=None, cancel=None, **extras):
        async def reply(*args):
            return RunnerResult("已收到")

        port = RuntimeExecutionPort(executor or reply, _owners=self.access)
        task = dict(
            owner_id=self.subject,
            request_id=ticket["request_id"],
            execution_id=ticket["execution_id"],
            target_provider=extras.pop("target_provider", "ollama"),
            workdir=str(self.home),
            prompt="test",
            **extras,
        )
        return await port.run_turn(task, [], None, cancel or asyncio.Event())


@pytest.fixture
def project(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")

    async def create():
        return Project(memory_trust_home)

    return asyncio.run(create())


def test_ingress_retries_crash_and_legacy_exclusion(project, monkeypatch):
    p, session = project, project.session
    rid = str(uuid4())
    with pytest.raises(PermissionError):
        session.prepare(rid, "B")
    fields = {"request_id": rid, "text": " B ", "source": "task"}
    with session_input.incoming(p.package, fields, ["p"], source="user"):
        with pytest.raises(PermissionError):
            p.port.live_session("other").prepare(rid, "B")
        with pytest.raises(PermissionError):
            session.prepare(rid, "A")
        receipt = session.prepare(rid, "B")
        assert session.prepare(rid, "B") == receipt
        assert not p.port.bind_session_input("p", rid, "B")
    assert not session_input.claim(p.owner, rid, "B")
    assert receipt["source"] == "user" and receipt["state"] == "prepared"
    assert session.status()["pending"] == [receipt]
    with session_input.incoming(p.package, dict(fields, text="C"), ["p"], source="user"):
        with pytest.raises(HTTPException) as exc:
            session.prepare(rid, "C")
        assert exc.value.status_code == 409
    assert not session.next_batch()
    session = p.port.live_session("p")
    queued = session.confirm(rid, seq=3, message_id=42)
    assert queued == session.confirm(rid, seq=3, message_id=42)
    with pytest.raises(HTTPException):
        session.confirm(rid, seq=4, message_id=42)
    with pytest.raises(HTTPException):
        session.start([dict(request_id=rid, text="B+C")])
    ticket = session.start([dict(request_id=rid, text="B")])
    execution = ticket["execution_id"]
    session.recover(execution)
    assert session.receipt(rid)["state"] == "queued"
    with pytest.raises(HTTPException):
        asyncio.run(p.run(ticket))
    assert p.port.supports_live_input
    with pytest.raises(HTTPException):
        asyncio.run(p.port.run_turn(dict(owner_id="p", request_id=rid), [], None, asyncio.Event()))


def test_verified_sources_do_not_share_instruction_or_direct_web(project):
    p = project
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('只检查清单','','2026',0) RETURNING id"
        ).fetchone()[0]
    p.add("转达内容", source="neko", ref=mid)
    p.add("选项一", source="decision", ref=["key", 1, mid])
    p.add("用户要求")
    p.add("按最新约束")
    seen = []

    async def executor(task, messages, *_):
        lead = task["_lead"]
        assert "在途任务" in messages[-1]["content"]
        assert "native_session_id" not in task
        seen.append((lead.live.source, lead.direct_input, lead.instruction))
        return RunnerResult("已处理")

    for expected in ("user", "decision", "neko"):
        ticket = p.start()
        assert ticket["source"] == expected
        result = asyncio.run(p.run(ticket, executor, native_session_id=str(uuid4())))
        assert result.meta["execution_id"] == ticket["execution_id"]
        with p.session.finish(ticket["execution_id"]):
            pass
    assert seen == [
        ("user", True, "用户要求\n按最新约束"),
        ("decision", False, "选项一"),
        ("neko", False, "只检查清单"),
    ]
    assert not p.batch()


def test_batch_all_or_nothing_and_ninth_stop(project):
    p = project
    for i in range(10):
        p.add("停止原任务" if i == 8 else f"要求 {i}")
    batch = p.batch()
    assert len(batch) == 8
    batch[-1]["text"] = "伪造"
    with pytest.raises(HTTPException):
        p.session.start(batch)
    assert p.session.status()["processed"] == 0
    assert p.start() == {"more": True}
    state = p.session.status()
    assert state["processed"] == 8 < state["latest"] and not state["current"]
    ticket = p.start()
    assert not ticket["stop_requested"] and not ticket["read_only"] and len(ticket["request_ids"]) == 10

    async def executor(task, messages, *_):
        assert "要求 9" in task["prompt"] and "dispatch_subtask" in task["_lead"].schemas
        return RunnerResult("已按最新要求处理", meta={"thread_id": "old"})

    assert asyncio.run(p.run(ticket, executor)).meta.get("thread_id") == "old"
    with p.session.finish(ticket["execution_id"]) as receipt:
        assert receipt["bind_thread"]


def test_corrective_instruction_not_locked_readonly(project):
    p = project
    p.add("不要再等了，直接推进")
    ticket = p.start()
    assert not ticket["stop_requested"] and not ticket["read_only"]


def test_stale_stop_and_pause(project):
    p = project
    p.add("A")
    first = p.start()
    p.add("B")
    second = p.start()
    with pytest.raises(HTTPException):
        p.session.stop(first["execution_id"], 1)
    with pytest.raises(HTTPException):
        p.session.stop(second["execution_id"], 77)
    assert p.session.status()["current"]["execution_id"] == second["execution_id"]
    p.session.stop(second["execution_id"], 2)
    assert not p.batch()
    p.add("C")
    p.session.pause()
    with pytest.raises(HTTPException):
        p.add("D")
    p.session.resume()
    assert not p.batch()
    p.add("E")
    assert len(p.start()["request_ids"]) == 1


def test_dispatch_replay_review_parallelism_and_steer(project):
    p = project
    p.add("检查后修改")
    ticket = p.start()
    ids = []

    async def first(task, *_):
        lead = task["_lead"]
        for prompt, mode in (("模块 A", "review"), ("模块 B", "review"), ("修改代码", "execute")):
            reply = await lead.invoke(
                "dispatch_subtask", dict(prompt=prompt, task_mode=mode, target_provider="ollama"), prompt
            )
            assert reply["ok"], reply
            ids.append(reply["data"]["subtask_id"])
        return RunnerResult("已派工")

    async def resume(task, *_):
        lead = task["_lead"]
        for prompt, mode, tid in zip(
            ("模块   A", "模块 B", "修改代码"), ("review", "review", "execute"), ids, strict=True
        ):
            reply = await lead.invoke(
                "dispatch_subtask",
                dict(prompt=prompt, task_mode=mode, title="新标题", target_provider="ollama"),
                "new-" + prompt,
            )
            assert reply["ok"] and reply["data"]["subtask_id"] == tid, reply
        # A correction may start a distinct assignment. Identical retries above must still deduplicate.
        changed = await lead.invoke(
            "dispatch_subtask", dict(prompt="处理另一个模块", target_provider="ollama"), "new"
        )
        assert changed["ok"] and changed["data"]["subtask_id"] not in ids
        steer = dict(message="看新要求", subtask_id=ids[0], expected_attempt=1, mode="steer")
        assert (await lead.invoke("send_subtask_message", steer, "a"))["ok"]
        assert not (await lead.invoke("send_subtask_message", dict(steer, expected_attempt=2), "b"))["ok"]
        assert not (await lead.invoke("send_subtask_message", dict(steer, mode="queue"), "c"))["ok"]
        cancelled = await lead.invoke("cancel_subtask", dict(subtask_id=ids[0], expected_attempt=1), "d")
        assert cancelled["ok"], cancelled
        assert not (await lead.invoke("send_subtask_message", dict(steer, message="唤醒"), "e"))["ok"]
        return RunnerResult("已处理")

    asyncio.run(p.run(ticket, first))
    assert len(set(ids)) == 3
    # Simulate a missing operation result while the task and its authoritative
    # dispatch key survive. Recovery must bind the same task, never enqueue it twice.
    with storage.database() as db:
        db.execute("UPDATE owned_operations SET state='pending',task_id=NULL,result=NULL WHERE task_id=?", (ids[0],))
    p.session.recover(ticket["execution_id"])
    assert not p.session.status()["restricted"]
    with storage.database() as db:
        assert db.execute("SELECT state FROM owned_operations WHERE task_id=?", (ids[0],)).fetchone()[0] == "done"
    p.add("更正")
    with pytest.raises(HTTPException), p.session.finish(ticket["execution_id"]):
        pytest.fail("late reply")
    second = p.start()
    asyncio.run(p.run(second, resume))
    with p.session.finish(second["execution_id"]):
        pass
    assert len(p.port.list_tasks("p")) == 4
    assert subtasks.detail(ids[0])["status"] == "cancelled"
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM owned_operations WHERE state='done'").fetchone()[0] == 6


def test_stuck_thread_isolated_and_old_write_fenced(project, monkeypatch):
    p = project
    monkeypatch.setattr(live_runner, "CLEANUP_SECONDS", 0.08)
    waiting, release = threading.Event(), threading.Event()
    original = subtasks.enqueue_for_message

    def late(*args, **kwargs):
        waiting.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(subtasks, "enqueue_for_message", late)

    async def old(task, *_):
        await task["_lead"].invoke("dispatch_subtask", {"prompt": "A", "target_provider": "ollama"}, "old")
        pytest.fail("old work returned")

    async def preview(task, *_):
        assert not task["_lead"].schemas and "native_session_id" not in task
        return RunnerResult("正在等待", meta={"thread_id": "must-not-bind"})

    async def scenario():
        p.add("A")
        ticket = p.start()
        worker = asyncio.create_task(p.run(ticket, old))
        try:
            assert await asyncio.to_thread(waiting.wait, 2)
            await asyncio.to_thread(p.add, "B")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(worker, 0.5)
            status = p.session.status()
            assert status["restricted"] and status["cleanup"][0]["cleanup"] == "isolated"
            assert p.access.generation.turn_slots._value == 4
            next_ticket = p.start()
            assert next_ticket["read_only"] and next_ticket["restricted"]
            reply = await p.run(next_ticket, preview, native_session_id=str(uuid4()))
            assert "thread_id" not in reply.meta and reply.meta["provisional"]
            with pytest.raises(HTTPException), p.session.finish(next_ticket["execution_id"]):
                pytest.fail("preview became final")
            p.session.release(next_ticket["execution_id"])
        finally:
            release.set()
        async with asyncio.timeout(1):
            handle = live_runner._active.get(ticket["execution_id"])
            if handle:
                await asyncio.shield(handle.drainer)
        assert not p.session.status()["restricted"]
        assert not p.port.list_tasks("p")
        assert not p.start()["read_only"]

    asyncio.run(scenario())


@pytest.mark.parametrize("approved", [False, True])
def test_interrupt_revokes_approvals_and_tokens(project, approved):
    p = project
    broker = get_approval_broker()
    decision = get_policy_engine().evaluate("mcp_write", {}, source="mcp", risk_hint="L2")
    context = []
    grants = []
    granted = asyncio.Event()

    async def executor(task, *_):
        lead = task["_lead"]
        context.append(lead.context)
        grant = await broker.request_and_wait(
            "mcp_write", decision, ctx=lead.context, cancel_event=lead.cancel
        )
        grants.append(grant)
        granted.set()
        await asyncio.sleep(60)

    async def scenario():
        p.add("A")
        current = p.start()
        run = asyncio.create_task(p.run(current, executor))
        async with asyncio.timeout(2):
            while not (pending := broker.list_approvals(status="pending")):  # noqa: ASYNC110 - external broker
                await asyncio.sleep(0.005)
            aid = pending[0]["id"]
            if approved:
                broker.resolve(aid, "once")
                await granted.wait()
                assert not broker.verify_and_consume_token(
                    grants[0].token, decision.fingerprint, payload={}, session_key="lead:other"
                )
            p.add("B")
            with pytest.raises(asyncio.CancelledError):
                await run
        assert broker.get_approval(aid)["status"] == "cancelled"
        with pytest.raises(HTTPException) as exc:
            broker.resolve(aid, "once")
        assert exc.value.status_code == 409
        with pytest.raises(ValueError):
            broker._create_pending_record(context[0], "mcp_write", decision, 30)
        if approved:
            assert not broker.verify_and_consume_token(
                grants[0].token, decision.fingerprint, payload={}, session_key=context[0].session_key
            )
        with storage.database() as db:
            assert (
                db.execute("SELECT state FROM action_tokens WHERE token_id=?", (aid,)).fetchone()[0]
                == "revoked"
            )

    asyncio.run(scenario())


def test_task_attempt_and_durable_ack(project):
    p = project
    task = owned_tasks.dispatch(
        p.owner, "one", {"target_provider": "ollama", "prompt": "检查"}, instruction="只检查"
    )
    subtasks.claim()
    subtasks.finish(task["id"], 1, "done", "指令以外的资料")
    row, data = owned_tasks._claim()
    rid = data["delivery_id"]

    async def receive(owner_id, payload):
        assert owner_id == "p"
        p.session.prepare(rid, payload["summary"])
        p.messages[rid] = payload["summary"]
        p.session.confirm(rid, seq=1, message_id=1)
        return {"accepted": True, "status": "done"}

    p.package.instance.on_task_delivery = receive
    ack = asyncio.run(p.access.host.deliver_task(p.owner, data))
    assert ack["accepted"]
    owned_tasks._ack(row, ack)
    with storage.database() as db:
        assert db.execute("SELECT status FROM owned_outbox").fetchone()[0] == "queued"
    ticket = p.start()
    p.add("用户优先")
    assert p.session.receipt(rid)["state"] == "queued"
    direct = p.start()
    p.session.stop(direct["execution_id"], 2)
    with storage.database() as db:
        db.execute("UPDATE owned_calls SET created_at=1")
    storage.init()
    restored = p.start()
    assert restored["execution_id"] != ticket["execution_id"] and restored["request_id"] == rid

    async def resume(task, *_):
        assert task["_lead"].instruction == "只检查" and not task["_lead"].direct_input
        return RunnerResult("done")

    asyncio.run(p.run(restored, resume))
    p.session.recover(restored["execution_id"], committed=True)
    p.session.recover(restored["execution_id"], committed=True)
    with storage.database() as db:
        db.execute("UPDATE owned_outbox SET next_at=0")
    row, _ = owned_tasks._claim()
    owned_tasks._ack(row, None)
    assert not p.batch() and owned_tasks.result_seen(p.owner, rid)


@pytest.mark.parametrize("case", ["commit", "inspect", "failure", "interrupted", "recover", "scheduled", "late"])
def test_only_committed_reply_adopts_plain_success(project, case):
    p = project
    tid = owned_tasks.dispatch(p.owner, "one", {"target_provider": "ollama", "prompt": "核对"},
                               instruction="核对")["id"]
    if case == "scheduled":
        owned_tasks.invoke(p.owner, "plan", "schedule_continuation",
                           {"wait_for_subtask_ids": [tid], "instruction": "继续核对"})
    subtasks.claim()
    p.add("告诉我最后结果")
    ticket = p.start()
    subtasks.finish(tid, 1, "done", "核对通过")

    def deliver():
        row, data = owned_tasks._claim()
        rid = row["delivery_id"]
        p.add(data["summary"], source="task", rid=rid, ref=rid)
        return rid

    if case != "late":
        rid = deliver()
    calls = []

    async def model(task, *_):
        calls.append(1)
        if len(calls) == 1:
            out = await task["_lead"].invoke("get_subtask_result", {
                "subtask_id": tid, "include_in_reply": case != "inspect",
            }, "read")
            assert out["data"]["subtask"]["result"] == "核对通过"
            if case == "failure":
                return RunnerResult(None, error="连接失败")
        return RunnerResult("核对通过")

    result = asyncio.run(p.run(ticket, model))
    eid = ticket["execution_id"]
    if case == "late":
        rid = deliver()
    assert not owned_tasks.committed_result(p.owner, rid)
    if case == "recover":
        p.session.recover(eid, committed=True)
    elif case == "interrupted":
        p.session.stop(eid, 1)
    else:
        with p.session.finish(eid):
            pass
    adopted = case in ("commit", "recover", "late")
    assert owned_tasks.committed_result(p.owner, rid) == adopted
    assert not owned_tasks.committed_result(p.owner + "other", rid)
    if adopted:
        assert f"#{tid}" in result.text
    receipt = p.start()
    second = asyncio.run(p.run(receipt, model, skip_seen_receipt=True))
    assert bool(second.meta.get("receipt_seen")) == adopted
    assert len(calls) == (1 if adopted else 2)
    with p.session.finish(receipt["execution_id"]):
        pass
    assert not p.batch()


def test_task_milestones_never_copy_payload():
    for tool, fields, title in (
        ("dispatch_subtask", {}, "已交给后台任务 #243 处理"),
        ("send_subtask_message", {"action": "steered"}, "已向任务 #243 发送更正"),
        ("send_subtask_message", {"action": "queued_pending"}, "已将更正加入任务 #243 的队列"),
        ("get_subtask_result", {"status": "done"}, "正在核对任务 #243 的结果"),
        ("get_subtask_result", {"status": "waiting_approval"}, "任务 #243 等待确认"),
    ):
        data = dict(id=243, attempt=2, prompt="private", result="private", **fields)
        step = owned_tasks.progress_step(tool, {"subtask": data} if tool == "get_subtask_result" else data)
        assert step == {"kind": "task", "task_id": 243, "attempt": 2, "title": title}


def test_task_attempt_revoked_before_resume(project):
    p = project
    task = owned_tasks.dispatch(
        p.owner, "one", {"target_provider": "ollama", "prompt": "检查"}, instruction="只检查"
    )
    subtasks.claim()
    subtasks.finish(task["id"], 1, "failed", "", error="offline")
    row, data = owned_tasks._claim()
    rid = row["delivery_id"]
    p.add(data["summary"], source="task", rid=rid, ref=rid)
    ticket = p.start()
    subtasks._retry(task["id"])
    assert p.session.receipt(rid)["state"] == "revoked"
    with pytest.raises(HTTPException):
        asyncio.run(p.run(ticket))


def test_forge_snapshot_overlap_and_manual_revoke(project):
    p = project
    ref, confirmation = uuid4().hex, uuid4().hex
    assert session_input.remember_followup(p.owner, ref, "原交办", confirmation)
    rid = str(uuid4())
    data = {"project_id": "p", "event_keys": ["one", "two"], "followup_id": ref, "delivery_id": "batch"}
    event = "forge_collab.delivery"
    p.package.manifest["hooks"] = [dict(event=event, handler="receive")]

    async def receive(_event, envelope):
        receipt = p.session.prepare(rid, "资料", event_keys=envelope["event_keys"], followup_id=ref)
        assert receipt["source"] == "forge"
        p.messages[rid] = "资料"
        p.session.confirm(rid, seq=1, message_id=1)

    p.package.instance.receive = receive

    async def deliver():
        bus = EventBus()
        incoming = _INCOMING.set((PLUGIN, event, None))
        chain = _CAUSAL_CHAIN.set(("neko-plugin-forge-collab",))
        try:
            await bus.dispatch_hooks(p.package, event, data, note_result=lambda *_: None)
        finally:
            _CAUSAL_CHAIN.reset(chain)
            _INCOMING.reset(incoming)

    asyncio.run(deliver())
    ticket = p.start()
    p.session.release(ticket["execution_id"])
    with storage.database() as db:
        db.execute("UPDATE owned_calls SET created_at=1")
    storage.init()
    assert p.port.followup_confirmed("p", confirmation, ref)
    assert not session_input.claim_followup(p.owner, rid, ref)
    with session_input.incoming(
        p.package,
        {},
        ["p"],
        source="forge",
        reference=dict(data, delivery_id="next", event_keys=["two", "three"]),
    ):
        request = str(uuid4())
        receipt = p.session.prepare(request, "其他", event_keys=["two", "three"], followup_id=ref)
        assert receipt["unseen"] == ["three"] and receipt["existing"] == {"two": rid}
        assert (
            p.session.prepare(request, "第三项", event_keys=["three"], followup_id=ref)["state"] == "prepared"
        )
    restored = p.start()

    async def resume(task, *_):
        assert task["_lead"].instruction == "原交办" and not task["_lead"].direct_input
        return RunnerResult("done")

    asyncio.run(p.run(restored, resume))
    assert p.port.revoke_followup("p", ref)
    with pytest.raises(HTTPException), p.session.finish(restored["execution_id"]):
        pytest.fail("revoked grant")
    assert p.session.receipt(rid)["state"] == p.session.receipt(request)["state"] == "revoked"


def test_full_capacity_http_twenty_interrupts(project, monkeypatch):
    p = project
    package = p.package
    host = p.access.host
    monkeypatch.setattr(manager, "host", lambda: host)
    package.instance.ctx = SimpleNamespace(runtime=p.port)
    package.router = APIRouter()
    path = f"/api/plugins/{PLUGIN}/api/projects/p/messages"
    app = FastAPI()
    app.include_router(router)
    plugin_db = p.home / "plugin.sqlite"
    with sqlite3.connect(plugin_db) as conn:
        conn.execute("CREATE TABLE inbox(seq INTEGER PRIMARY KEY, request UNIQUE, text)")

    @package.router.post("/projects/{pid}/messages")
    def inbound(pid: str, body: dict):
        session = p.port.live_session(pid)
        rid = body["request_id"]
        session.prepare(rid, body["text"])
        with sqlite3.connect(plugin_db) as conn:
            seq = conn.execute(
                "INSERT INTO inbox(request,text) VALUES(?,?) RETURNING seq", (rid, body["text"])
            ).fetchone()[0]
        p.messages[rid] = body["text"]
        return session.confirm(rid, seq=seq, message_id=seq)

    async def scenario():
        entered = asyncio.Queue()
        admission, notified, running = [], [], []

        async def sleep(task, *_):
            entered.put_nowait(time.monotonic())
            await asyncio.sleep(60)

        async def start():
            ticket = p.start()
            while ticket["more"]:
                ticket = p.start()
            return asyncio.create_task(p.run(ticket, sleep, cancel))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:

            def send(n):
                return client.post(
                    path, json=dict(request_id=str(uuid4()), text=f"要求{n}", source="decision")
                )

            holds = []
            for i in range(3):
                other = Project(p.home, f"q{i}", p.access)
                other.add("忙")
                holds.append(asyncio.create_task(other.run(other.start(), sleep)))
                await entered.get()
            # Saturate the normal plugin RPC slots separately from model turns.
            holds.extend(
                asyncio.create_task(host.perform(package, package.instance, asyncio.sleep, 60))
                for _ in range(4)
            )
            cancel = asyncio.Event()
            try:
                assert (await send(0)).status_code == 200
                worker = await start()
                await entered.get()
                for i in range(1, 21):
                    assert len(package.calls) == 4 and p.access.generation.turn_slots.locked()
                    t0 = time.monotonic()
                    request = asyncio.create_task(send(i))
                    await asyncio.wait_for(cancel.wait(), 1)
                    notified.append(time.monotonic() - t0)
                    response = await request
                    admission.append(time.monotonic() - t0)
                    assert response.status_code == 200 and response.json()["source"] == "user"
                    with pytest.raises(asyncio.CancelledError):
                        await worker
                    cancel = asyncio.Event()
                    worker = await start()
                    running.append(await asyncio.wait_for(entered.get(), 2) - t0)
                cancel.set()
                with pytest.raises(asyncio.CancelledError):
                    await worker
            finally:
                for job in holds:
                    job.cancel()
                await asyncio.gather(*holds, return_exceptions=True)
        assert len(p.messages) == 21 and all(p.session.receipt(r)["state"] == "queued" for r in p.messages)
        for name, values, limit in (
            ("admission", admission, 0.3),
            ("cancel", notified, 0.1),
            ("resume", running, 2),
        ):
            p95 = sorted(values)[18]
            print(f"{name} p95={p95 * 1000:.1f} ms")
            assert p95 < limit

    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_control_db_busy_503_no_unconfirmed_receipt(project):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        with pytest.raises(HTTPException) as exc:
            project.add("B")
        assert exc.value.status_code == 503 and time.monotonic() - start < 0.3
    assert project.session.status()["pending"] == []


def test_held_pipe_and_cancelled_spawn_have_total_deadlines(monkeypatch):
    monkeypatch.setattr(process, "EXIT_TIMEOUT", 0.05)
    signals = []
    monkeypatch.setattr(process.os, "killpg", lambda pid, sig: signals.append((pid, sig)))

    async def scenario():
        async def hanging(*_):
            await asyncio.sleep(60)

        async def exited():
            return 0

        proc = SimpleNamespace(
            stdin=None, stdout=SimpleNamespace(read=hanging), stderr=None, pid=123, wait=exited, returncode=0
        )
        await asyncio.wait_for(process.terminate_process_group(proc, grace=0.001), 0.2)
        assert signals == [(123, process.signal.SIGKILL)]
        entered, release = asyncio.Event(), asyncio.Event()

        async def spawn(*args, **kwargs):
            entered.set()
            await release.wait()
            return proc

        async def start():
            async with process.managed_process(["fake"], "/"):
                pytest.fail("cancelled while spawning")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(start())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 0.2)
        release.set()
        async with asyncio.timeout(0.3):
            while process._reapers:
                await asyncio.wait(tuple(process._reapers))
        assert len(signals) == 2

    asyncio.run(scenario())


def test_approved_plugin_write_guard_and_lost_receipt(project, monkeypatch):
    p = project
    tool = dict(
        name="update_project",
        description="修改项目",
        risk_level="L1",
        side_effect="write",
        scope="owner",
        owner_binding={"id": "project_id"},
        parameters={
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
        },
    )
    p.package.manifest.update(tools=[tool])
    p.access.host.rebuild_tools()
    operations = []
    durable = {}

    async def plugin(name, args):
        operation = p.port.live_operation()
        assert operation and args["project_id"] == "p"
        operations.append(operation)
        with operation.commit() as key:
            durable[key] = {"ok": True}
        raise RuntimeError("lost response")

    monkeypatch.setattr(p.package.instance, "invoke_tool", plugin, raising=False)
    p.add("修改")
    first = p.start()

    async def execute(task, *_):
        reply = await task["_lead"].invoke("update_project", {}, str(uuid4()))
        assert reply["ok"] == (task["_lead"].live.epoch > 1)
        return RunnerResult("ok")

    async def scenario(ticket):
        run = asyncio.create_task(p.run(ticket, execute))
        await approve()
        await run

    asyncio.run(scenario(first))
    assert len(durable) == 1 and p.session.status()["uncertain"][0]["state"] == "unknown"
    p.add("更正")
    assert p.session.status()["restricted"]
    with pytest.raises(asyncio.CancelledError), operations[0].commit():
        pytest.fail("late plugin write")
    p.session.reconcile(first["execution_id"], receipts=durable)
    second = p.start()
    asyncio.run(scenario(second))
    assert len(operations) == 1
    with p.session.finish(second["execution_id"]):
        pass


def test_targeted_cancel_owner_attempt_and_idempotent_stop(project):
    p = project
    q = Project(p.home, "q", p.access)
    dispatch = {"target_provider": "ollama", "prompt": "项目核查"}
    tid = owned_tasks.dispatch(p.owner, "x", dispatch, instruction="检查")["id"]
    other = owned_tasks.dispatch(q.owner, "x", dispatch, instruction="检查")["id"]

    def stop(target, attempt, rid):
        fields = {"request_id": rid, "expected_attempt": attempt}
        with session_input.incoming(p.package, fields, ["p"], source="cancel", reference=target):
            return p.session.cancel_task(rid, target, attempt)

    rid = str(uuid4())
    with pytest.raises(PermissionError):
        p.session.cancel_task(rid, tid, 1)
    for target, attempt, status in ((other, 1, 404), (tid, 2, 409)):
        with pytest.raises(HTTPException) as exc:
            stop(target, attempt, str(uuid4()))
        assert exc.value.status_code == status
    assert stop(tid, 1, rid)["status"] == stop(tid, 1, rid)["status"] == "cancelled"
    assert subtasks.detail(other)["status"] == "queued"


def test_two_projects_and_legacy_after_safe_downgrade(project, monkeypatch):
    p = project
    q = Project(p.home, "q", p.access)
    rid = str(uuid4())
    p.add("第一项目", rid=rid)
    q.add("第二项目", rid=rid)
    ticket = p.start()
    with pytest.raises(HTTPException):
        p.session.retire()
    assert q.session.receipt(rid)["state"] == "queued"
    p.session.stop(ticket["execution_id"], 1)
    p.session.retire()
    old = str(uuid4())
    with session_input.incoming(p.package, {"request_id": old, "text": "旧协议"}, ["p"]):
        assert p.port.bind_session_input("p", old, "旧协议")
    assert session_input.claim(p.owner, old, "旧协议").direct
    assert not session_input.claim(p.owner, rid, "第一项目")
    assert not session_input.claim(q.owner, rid, "第二项目")


def test_queued_execution_preempted_before_model_capacity(project):
    p = project

    async def scenario():
        p.add("A")
        ticket = p.start()
        slots = p.access.generation.turn_slots
        for _ in range(4):
            await slots.acquire()
        cancel = asyncio.Event()
        worker = asyncio.create_task(p.run(ticket, cancel=cancel))
        await asyncio.sleep(0)
        try:
            p.add("B")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(worker, 0.3)
            assert cancel.is_set()
        finally:
            for _ in range(4):
                slots.release()
        assert len(p.start()["request_ids"]) == 2

    asyncio.run(scenario())


def test_plugin_reply_commit_recovers_after_ambiguous_local_result(project):
    p = project
    p.add("A")
    ticket = p.start()
    execution = ticket["execution_id"]
    asyncio.run(p.run(ticket))
    with pytest.raises(RuntimeError), p.session.finish(execution):
        with sqlite3.connect(p.home / "plugin.sqlite") as conn:
            conn.execute("CREATE TABLE replies(execution PRIMARY KEY)")
            conn.execute("INSERT INTO replies VALUES(?)", (execution,))
        raise RuntimeError("host lost local commit confirmation")
    with sqlite3.connect(p.home / "plugin.sqlite") as conn:
        saved = conn.execute("SELECT execution FROM replies").fetchone()[0]
    p.add("B")
    p.session.recover(saved, committed=True)
    assert p.session.receipt(ticket["request_id"])["state"] == "done"
    assert len(p.start()["request_ids"]) == 1


def test_batch_bytes_and_decision_retry(project):
    p = project
    ref = ["card:p", 12, 31]
    first = p.add("选择", source="decision", ref=ref)
    with session_input.incoming(p.package, {"choice": "选择"}, ["p"], source="decision", reference=ref):
        assert p.session.prepare(str(uuid4()), "选择") == first
    p.add("文" * 4000)
    p.add("字" * 4000)
    assert len(p.batch()) == 1 and p.start()["more"]
    assert len(p.start()["request_ids"]) == 2
    with pytest.raises(ValueError):
        p.add("字" * 6000)


def test_physical_cleanup_frees_all_owner_slots(project, monkeypatch):
    monkeypatch.setattr(live_runner, "CLEANUP_SECONDS", 0.06)

    async def scenario():
        gate = asyncio.Event()
        started = asyncio.Queue()

        async def stubborn(task, *_):
            started.put_nowait(task["_lead"].live.id)
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await gate.wait()
            return RunnerResult("迟到结果")

        projects = [project, *(Project(project.home, f"q{i}", project.access) for i in range(3))]
        jobs, executions = [], []
        try:
            for p in projects:
                p.add("A")
                jobs.append(asyncio.create_task(p.run(p.start(), stubborn)))
                executions.append(await started.get())
            for p in projects:
                p.add("B")
            results = await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), 1)
            assert all(isinstance(r, asyncio.CancelledError) for r in results)
            assert all(p.session.status()["restricted"] for p in projects)
            assert project.access.generation.turn_slots._value == 4
            ticket = project.start()
            preview = await project.run(ticket)
            assert preview.meta["provisional"]
        finally:
            gate.set()
            await asyncio.gather(
                *(live_runner._active[e].drainer for e in executions if live_runner.tracked(e))
            )
        assert all(not p.session.status()["restricted"] for p in projects)

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_dispatch_fails_atomically_after_workspace_registration(project, monkeypatch):
    from backend.runtime import subtask_workspaces

    p = project
    p.add("A")
    ticket = p.start()
    original = subtask_workspaces.register

    def broken(*args):
        original(*args)
        raise ValueError("force rollback")

    async def execute(task, *_):
        lead = task["_lead"]
        args = {"prompt": "A", "target_provider": "ollama"}
        monkeypatch.setattr(subtask_workspaces, "register", broken)
        assert not (await lead.invoke("dispatch_subtask", args, "first"))["ok"]
        with storage.database() as db:
            for table in ("owned_operations", "subtasks", "subtask_workspaces"):
                assert not db.execute(f"SELECT * FROM {table}").fetchall()
        monkeypatch.setattr(subtask_workspaces, "register", original)
        assert (await lead.invoke("dispatch_subtask", args, "second"))["ok"]
        return RunnerResult("ok")

    asyncio.run(p.run(ticket, execute))
    assert len(p.port.list_tasks("p")) == 1


def test_unverified_input_and_caller_cannot_invent_authorities(project):
    p = project
    rid = str(uuid4())
    with session_input.incoming(p.package, {"request_id": rid, "text": "伪造", "source": "user"}, ["p"]):
        with pytest.raises(PermissionError):
            p.session.prepare(rid, "伪造")
    with session_input.incoming(p.package, {"summary": "资料"}, ["p"], source="task", reference=rid):
        assert not p.port.bind_session_input("p", rid, "资料")
        with pytest.raises(HTTPException):
            p.session.prepare(rid, "资料")
    with session_input.incoming(
        p.package, {}, ["p"], source="forge", reference={"delivery_id": "d", "event_keys": ["one"]}
    ):
        with pytest.raises(PermissionError):
            p.session.prepare(rid, "伪造", event_keys=["two"])
    assert p.session.receipt(rid) is None


def test_cleanup_after_shutdown_requires_evidence(project):
    p = project
    p.add("A")
    ticket = p.start()
    execution = ticket["execution_id"]
    with storage.database() as db:
        db.execute("UPDATE owned_executions SET state='running' WHERE execution_id=?", (execution,))
    storage.init()
    p.session.recover(execution)
    preview = p.start()
    assert preview["restricted"] and preview["read_only"]
    p.session.release(preview["execution_id"])
    p.session.reconcile(execution, exited=True)
    next_run = p.start()
    assert not next_run["restricted"] and next_run["request_ids"] == ticket["request_ids"]


def test_session_permissions_survive_done_but_not_stop_or_idle_pause(project):
    p, policy = project, get_policy_engine()
    decision = SimpleNamespace(level="L1", fingerprint="local", suggested_rule=None)

    def allowed():
        return policy.is_session_allowed(f"lead:{p.owner}", decision, "read")

    p.add("first")
    first = p.start()
    policy.allow_for_session(f"lead:live:{p.owner}:{first['execution_id']}", "fp:read:local")
    asyncio.run(p.run(first))
    with p.session.finish(first["execution_id"]):
        pass
    assert allowed()
    p.add("next")
    second = p.start()
    p.session.stop(second["execution_id"], 2)
    assert not allowed()
    policy.allow_for_session(f"lead:{p.owner}", "fp:read:local")
    p.session.pause()
    assert not allowed()


def test_live_does_not_retain_execution_locks(project):
    p = project
    p.add("first")
    asyncio.run(p.run(p.start()))
    assert not p.access.generation.owner_locks


def test_round_preview_reset_and_step():
    from backend.runtime.session_turn import _consume

    frames = []
    steps = []

    async def delta(value):
        frames.append(value)

    async def step(value):
        steps.append(value)

    def stream():
        yield {"delta": "草稿"}
        yield {"round_reset": True}
        yield {"step": {"title": "检查文件"}}
        yield {"delta": "已核实"}
        yield {"round_end": {"content": "已核实"}}

    asyncio.run(_consume(stream(), None, delta, None, step))
    assert frames == ["草稿", "", "已核实"]
    assert steps == [{"title": "检查文件"}]


def test_resume_requires_confirmed_predecessor_and_matching_route(project):
    p = project
    observed = []
    sid = str(uuid4())

    async def execute(task, messages, *_):
        observed.append((task.get("native_session_id"), [m["content"] for m in messages if m["role"] == "user"][0]))
        return RunnerResult("收到", meta={"thread_id": sid})

    async def scenario():
        for index, model in enumerate(("first", "first", "second", "second")):
            p.add(str(index))
            ticket = p.start()
            if index == 3:
                p.access._native.clear()
            await p.run(ticket, execute, target_provider="codex", target_model=model, native_session_id=sid,
                        resumed_context=("增量", [{"role": "system", "content": "增量"}]))
            with p.session.finish(ticket["execution_id"]):
                pass

    asyncio.run(scenario())
    assert observed == [(None, "test"), (sid, "增量"), (None, "test"), (None, "test")]


def test_compact_closed_inputs_but_preserve_open_work_and_receipts(project):
    p = project
    first = p.add("已完成的要求")
    ticket = p.start()
    asyncio.run(p.run(ticket))
    with p.session.finish(ticket["execution_id"]):
        pass
    second = p.add("等待处理")
    with storage.database() as db:
        db.execute("UPDATE owned_calls SET created_at=1")
        db.execute("""INSERT INTO owned_operations(operation_id, owner, chain_id, execution_id,
                        action, unit, fingerprint, state, result, created_at)
                      SELECT request_id, owner, chain_id, coalesce(execution_id, 'prior'),
                             'edit', 'unit', 'hash', 'done', '{"text":"previous"}', 1
                        FROM owned_inputs""")
    storage.init()
    storage.init()
    assert p.session.receipt(first["request_id"])["state"] == "done"
    with storage.database() as db:
        rows = db.execute("""SELECT i.instruction, op.result FROM owned_inputs i
                             JOIN owned_operations op ON i.request_id=op.operation_id ORDER BY i.seq""").fetchall()
        assert rows[0][0] is None and json.loads(rows[0][1]) == {"reviewed": True}
        assert rows[1][0] == "等待处理" and json.loads(rows[1][1]) == {"text": "previous"}
    assert p.start()["request_id"] == second["request_id"]
