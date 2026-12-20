"""Durable single-consumer scheduling for the main conversation."""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from fastapi import HTTPException

from backend.api.chat import MAX_ATTACHMENTS
from backend.core import config, events, storage
from backend.knowledge import organizer
from backend.runtime import continuations
from backend.runtime.adapters.process import StreamCancelToken, set_current_cancel_token
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, safety_context

logger = logging.getLogger(__name__)
MAX_BATCH_CHARS = 4000
DELTA_INTERVAL = 0.04
FAILED_REPLY = "主 Agent 执行异常，请检查服务日志。"
SAFE_INTERRUPT_PROVIDERS = {"codex", "deepseek", "ollama"}
RESTARTED_REPLY = "服务重启，原回复已中断。"


def restore_decision(db, meta):
    if not meta.get("decision_message_id"):
        return
    db.execute(
        "UPDATE messages SET decision=? WHERE id=? AND decision=?",
        (meta["original_decision"], meta["decision_message_id"], meta["resolved_decision"]),
    )
    db.notify("message", meta["decision_message_id"])


def withdraw(mid):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT queue_state, queue_meta FROM messages WHERE id=?", (mid,)).fetchone()
        if not row:
            raise HTTPException(404, "消息不存在")
        if row["queue_state"] != "queued":
            raise HTTPException(409, "消息已开始处理")
        restore_decision(db, json.loads(row["queue_meta"]))
        paths = [
            item[0] for item in db.execute("SELECT file_path FROM attachments WHERE message_id=?", (mid,))
        ]
        db.execute("UPDATE messages SET reply_to=NULL WHERE reply_to=?", (mid,))
        db.execute("DELETE FROM attachments WHERE message_id=?", (mid,))
        db.execute("DELETE FROM search WHERE rowid=?", (mid,))
        db.execute("DELETE FROM messages WHERE id=?", (mid,))
    for path in paths:
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove attachment for withdrawn message %s", mid)
    events.publish("chat_queue_removed", mid)


def recover():
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT id, reply FROM messages WHERE queue_state='running'"):
            mid = row["id"]
            reply = f"{row['reply']}\n\n（{RESTARTED_REPLY}）" if row["reply"] else RESTARTED_REPLY
            db.execute("UPDATE messages SET queue_state='done', queue_meta=NULL, reply=? WHERE id=?", (reply, mid))
            storage.sync_message_fts(db, mid)
            plan = db.execute("SELECT id FROM continuation_plans WHERE message_id=?", (mid,)).fetchone()
            if plan:
                continuations._settle(db, plan["id"], RESTARTED_REPLY)


def claim_batch(resolve_provider: Callable[[str], str]):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT id, content, queue_meta,
                      (SELECT count(*) FROM attachments WHERE message_id=messages.id) AS attachments
               FROM messages WHERE queue_state='queued' ORDER BY id"""
        )
        first = next(rows, None)
        if first is None:
            return None
        ids = [first["id"]]
        chars, attachment_count = len(first["content"]), first["attachments"]
        batch_meta = json.loads(first["queue_meta"])
        batch_provider = resolve_provider(batch_meta["provider"])
        for row in rows if not batch_meta.get("decision_message_id") else ():
            meta = json.loads(row["queue_meta"])
            provider = resolve_provider(meta["provider"])
            chars += len(row["content"])
            attachment_count += row["attachments"]
            if (
                meta.get("decision_message_id") or provider != batch_provider
                or chars > MAX_BATCH_CHARS or attachment_count > MAX_ATTACHMENTS
            ):
                break
            ids.append(row["id"])
        mid = ids[-1]
        db.execute("UPDATE messages SET queue_state='running' WHERE id=?", (mid,))
        db.executemany(
            "UPDATE messages SET queue_state='merged', merged_into_id=?, queue_meta=NULL WHERE id=?",
            [(mid, source) for source in ids[:-1]],
        )
        turns = [storage.fetch_turn(db, source) for source in ids]
        marks = ",".join("?" for _ in ids)
        images = [
            (row["mime"], row["data"]) for row in db.execute(
                f"""SELECT mime, data FROM attachments WHERE message_id IN ({marks})
                    AND mime LIKE 'image/%' ORDER BY message_id, id""", ids,
            )
        ]
        return turns, images, batch_provider, batch_meta


@dataclass
class ChatExecution:
    message_id: int
    cancel_token: StreamCancelToken
    supports_safe_interrupt: bool
    partial_reply: str = ""
    status: str = ""
    offset: int = 0

    @property
    def safe_point(self):
        return self.supports_safe_interrupt and not self.cancel_token.in_tool


class MainChatScheduler:
    def __init__(self, resolve_provider, generate, resume, continuation_provider):
        self.resolve_provider = resolve_provider
        self.generate = generate
        self.resume = resume
        self.continuation_provider = continuation_provider
        self.wake = asyncio.Event()
        self.compaction_lock = Lock()
        self.queue_lock = Lock()
        self.current = None
        self.task = None
        self.closing = False
        self.waiters = {}

    def notify(self, mid=None, *, wait=False, stream=False):
        if wait:
            result = asyncio.get_running_loop().create_future()
            queue = asyncio.Queue(maxsize=512) if stream else None
            self.waiters[mid] = (queue, result)
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(persistent=False))
        if wait:
            return queue, result
        return None

    def resolve_waiter(self, mid, resolved=None, final_turn=None):
        waiter = self.waiters.pop(mid, None)
        if waiter:
            queue, result = waiter
            if queue is not None and not queue.full():
                queue.put_nowait(None)
            result.set_result((resolved, final_turn))

    async def run(self, *, persistent=True):
        self.task = asyncio.current_task()
        while not self.closing:
            self.wake.clear()
            try:
                work = await asyncio.to_thread(self.claim, persistent)
                if work:
                    await self.execute(*work)
                    continue
            except Exception:
                logger.exception("Main chat scheduler failed")
            if not persistent and not self.wake.is_set():
                return
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=0.5)
            except TimeoutError:
                pass

    def claim(self, persistent):
        with self.compaction_lock, self.queue_lock:
            batch = claim_batch(self.resolve_provider)
            if batch:
                turns, images, provider, meta = batch
                return turns, lambda: self.generate(turns, provider, images, meta), meta, None, provider
            if persistent and continuations.has_ready() and (ready := continuations.next_turn(main_chat=True)):
                plan, turn = ready
                provider = self.resolve_provider(self.continuation_provider())
                return [turn], lambda: self.resume(turn, provider), {}, plan, provider
        return None

    async def stop(self):
        self.closing = True
        self.wake.set()
        if self.current:
            await asyncio.to_thread(self.interrupt, self.current, "stop")
        if self.task is not None:
            await self.task

    @staticmethod
    def interrupt(execution, reason):
        broker = get_approval_broker()
        token = execution.cancel_token
        # Latch before releasing approval waiters, so resumed code cannot start a tool.
        def cancel_approvals():
            broker.cancel_for_message(execution.message_id, "用户已打断当前回复")

        if execution.supports_safe_interrupt:
            return token.request_safe_interrupt(reason, before_interrupt=cancel_approvals)
        cancel_approvals()
        return False

    async def execute(self, turns, generate, meta, plan, provider):
        turn = turns[-1]
        mid = turn["id"]
        merged_ids = [item["id"] for item in turns[:-1]]
        token = StreamCancelToken()
        token.add_callback(lambda: get_approval_broker().cancel_for_message(mid, "用户停止了当前回复"))
        execution = self.current = ChatExecution(mid, token, provider in SAFE_INTERRUPT_PROVIDERS)
        if self.closing:
            self.interrupt(execution, "stop")
        loop = asyncio.get_running_loop()
        delta_lock = Lock()
        deltas = []

        def push_legacy(payload):
            for source in [*merged_ids, mid]:
                queue, _ = self.waiters.get(source, (None, None))
                if queue is not None:
                    if queue.full():
                        while not queue.empty():
                            queue.get_nowait()
                        queue.put_nowait(None)
                        break
                    queue.put_nowait(payload)

        def flush():
            with delta_lock:
                delta = "".join(deltas)
                deltas.clear()
            if delta:
                start = execution.offset
                execution.offset += len(delta.encode("utf-16-le", errors="surrogatepass")) // 2
                execution.partial_reply += delta
                events.publish("chat_delta", mid, {"delta": delta, "offset": start})

        def publish(payload):
            if "delta" in payload:
                push_legacy(payload)
                return
            flush()
            if "status" in payload:
                execution.status = payload["status"]
                events.publish("chat_status", mid, {
                    **payload, "safe_point": execution.safe_point,
                })
            elif "tool_call" in payload or "tool_result" in payload:
                action = "call" if "tool_call" in payload else "result"
                events.publish("chat_tool", mid, {**payload, "event": action, "safe_point": execution.safe_point})
            elif not ("approval_required" in payload or "approval_resolved" in payload):
                events.publish("chat_status", mid, payload)
            push_legacy(payload)

        has_legacy_stream = any(
            self.waiters.get(source, (None, None))[0] is not None for source in [*merged_ids, mid]
        )

        def emit(payload):
            if "delta" in payload:
                with delta_lock:
                    if not deltas:
                        loop.call_soon_threadsafe(loop.call_later, DELTA_INTERVAL, flush)
                    deltas.append(payload["delta"])
                if has_legacy_stream:
                    loop.call_soon_threadsafe(publish, payload)
            else:
                loop.call_soon_threadsafe(publish, payload)

        def produce():
            set_current_cancel_token(token)
            error = None
            try:
                with safety_context(SafetyContext(
                    scope_type="main_chat", message_id=mid, session_key="main", turn_key=f"msg:{mid}",
                    workdir=str(config.PROJECT_ROOT), adapter=provider, emit_event=emit, cancel_token=token,
                )):
                    for payload in generate():
                        emit(payload)
            except Exception:
                logger.exception("Chat generation failed for message %s", mid)
                error = FAILED_REPLY
            finally:
                set_current_cancel_token(None)

            stopped = not turn.get("_completed") and (token.is_cancelled or token.is_safe_interrupt_requested)
            if plan is not None:
                continuations.finish_delivery(plan, mid, error or turn.get("_continuation_error"), stopped=stopped)
            with storage.database() as db:
                if meta.get("decision_message_id") and not turn.get("_decision_applied"):
                    restore_decision(db, meta)
                reply = "已停止回复。" if stopped else error
                if reply:
                    db.execute("UPDATE messages SET reply=? WHERE id=? AND reply='' AND decision IS NULL", (reply, mid))
                    storage.sync_message_fts(db, mid)
                db.execute("UPDATE messages SET queue_state='done', queue_meta=NULL WHERE id=?", (mid,))
                final_turn = storage.fetch_turn(db, mid)
                resolved = (
                    storage.fetch_turn(db, meta["decision_message_id"])
                    if meta.get("decision_message_id") and turn.get("_decision_applied") else None
                )
            if final_turn and turn.get("_organize"):
                organizer.submit(final_turn)
            return resolved, final_turn, stopped

        events.publish("chat_started", mid, {
            "turn": {k: v for k, v in turn.items() if not k.startswith("_")},
            "merged_ids": merged_ids, "batch_size": len(turns),
            "supports_safe_interrupt": execution.supports_safe_interrupt,
        })
        resolved, final_turn = None, None
        try:
            resolved, final_turn, stopped = await asyncio.to_thread(produce)
            flush()
            events.publish("chat_done", mid, {"turn": final_turn, "stopped": stopped, "decision_resolved": resolved})
        finally:
            self.current = None
            for source in [*merged_ids, mid]:
                self.resolve_waiter(source, resolved, final_turn)
