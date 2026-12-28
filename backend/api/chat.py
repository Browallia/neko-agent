"""Main chat execution, response streaming, and multipart attachment handling."""

import asyncio
import json
import logging
import os
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing
from dataclasses import dataclass, field
from threading import Event, Lock, RLock, Timer
from time import time

from fastapi.responses import StreamingResponse

from backend.core import attention, config, events, i18n, media, storage
from backend.core.storage import database, fetch_turn
from backend.knowledge import mentions, organizer
from backend.runtime import session_input
from backend.runtime.adapters.base import MidLoopSteerHook, SteerMessage
from backend.runtime.adapters.process import StreamCancelToken, set_current_cancel_token
from backend.runtime.provider_registry import registry as runtime_registry
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, safety_context

logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SEC = 12.0
CHAT_WAIT_TTL = 8.0
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = media.MAX_ATTACHMENT_BYTES


def attachment_mime(data: bytes) -> str:
    for signature, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
    ):
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


class ChatResponse(StreamingResponse):
    def __init__(self, body, detached: Event):
        super().__init__(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self.detached = detached

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # ASGI can stop during send(), with the body suspended at a yield.
            self.detached.set()


def chat_lock(app):
    lock = getattr(app.state, "chat_lock", None)
    loop = asyncio.get_running_loop()
    if lock is None or app.state.chat_loop is not loop:
        lock = app.state.chat_lock = asyncio.Lock()
        app.state.chat_loop = loop
    return lock


class ChatLiveBuffer:
    def __init__(self, mid):
        self.lock = Lock()
        self.timer = None
        self.reset(mid)

    def reset(self, mid):
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self.mid = mid
            self.pending = []
            self.text = ""
            self.seq = 0
            self.status = ""

    def replace(self, text):
        with self.lock:
            self.pending.clear()
            self.seq += 1
            self.text = text
            events.publish("chat_delta", self.mid, {"seq": self.seq, "delta": text, "replace": True})

    def append(self, delta):
        with self.lock:
            self.pending.append(delta)
            if self.seq == 0:
                self._flush()
            elif self.timer is None:
                timer = Timer(0.04, lambda: self._flush_timer(timer))
                timer.daemon = True
                self.timer = timer
                timer.start()

    def _flush(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.pending:
            delta = "".join(self.pending)
            self.pending.clear()
            self.seq += 1
            self.text = (self.text + delta)[:200_000]
            events.publish("chat_delta", self.mid, {"seq": self.seq, "delta": delta})

    def _flush_timer(self, timer):
        with self.lock:
            if self.timer is timer:
                self._flush()

    def flush(self):
        with self.lock:
            self._flush()

    def set_status(self, status):
        with self.lock:
            if self.status != status:
                self.status = status
                events.publish("chat_status", self.mid, {"status": status})

    def snapshot(self):
        with self.lock:
            # Snapshot the same text prefix as the published sequence.
            return {
                "generating_message_id": self.mid,
                "generating_reply": self.text,
                "generating_delta_seq": self.seq,
                "generating_status": self.status,
            }


@dataclass
class QueuedMeta:
    provider: str
    model: str
    cloud: bool
    decision: tuple[dict, str] | None = None
    legacy: object = None
    legacy_request: bool = False
    accept_language: str = ""

    @property
    def key(self):
        return self.provider, self.model, self.cloud


@dataclass
class ChatExecution:
    root_message_id: int
    reply_message_id: int
    meta: QueuedMeta | None
    cancel_token: StreamCancelToken = field(default_factory=StreamCancelToken)
    worker: asyncio.Future | None = None
    safety: SafetyContext | None = None
    emit: Callable[[dict], None] | None = None
    steer_hook: MidLoopSteerHook | None = None
    idle_boundary_id: int | None = None
    steered_texts: list[str] = field(default_factory=list)
    steered_requests: list[str] = field(default_factory=list)
    association_lock: RLock = field(default_factory=RLock)
    mention_budget: mentions.Budget = field(default_factory=mentions.Budget)
    initial_references: str = ""
    pending_steer: tuple[list[int], list[str], mentions.Budget] | None = None

    def __post_init__(self):
        self.live_buffer = ChatLiveBuffer(self.reply_message_id)

    @property
    def message_id(self):
        return self.reply_message_id


def recover_chat_state():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        attention.settle_pending_followups(db)
        rows = db.execute(
            """UPDATE messages SET steer_status='done', turn_outcome=coalesce(turn_outcome,'blocked'),
               context_kind=CASE WHEN reply='' AND decision IS NULL THEN 'interrupted' ELSE context_kind END,
               reply=CASE WHEN reply='' AND decision IS NULL THEN ? ELSE reply END
               WHERE steer_status='running' RETURNING id""",
            (i18n.ui_text(db, "chat.interrupted"),),
        ).fetchall()
        for row in rows:
            storage.sync_message_fts(db, row["id"])


def has_queued_user_messages():
    with database() as db:
        return db.execute("SELECT 1 FROM messages WHERE steer_status='queued' LIMIT 1").fetchone() is not None


def _claim(db, ids, previous=None):
    target = ids[-1]
    for mid in ids:
        status = "running" if mid == target else "merged"
        changed = db.execute(
            """UPDATE messages SET steer_status=?, merged_into_id=?
               WHERE id=? AND steer_status='queued'""",
            (status, target if status == "merged" else None, mid),
        )
        if changed.rowcount != 1:
            raise RuntimeError("Chat queue changed during claim")
    if previous is None:
        return
    delivered = db.execute("SELECT reply, decision FROM messages WHERE id=?", (previous,)).fetchone()
    if delivered and delivered["decision"]:
        # A tool may have committed a card while the adapter was accepting steering.
        db.execute("UPDATE messages SET decision=?, reply=? WHERE id=?", (delivered["decision"], delivered["reply"], target))
        db.notify_decision(target)
        storage.sync_message_fts(db, target)
    changed = db.execute(
        """UPDATE messages SET steer_status='merged', merged_into_id=?, reply='', decision=NULL, ui_cards=NULL
           WHERE id=? AND steer_status='running' RETURNING id""",
        (target, previous),
    ).fetchone()
    if changed is None:
        raise RuntimeError("Chat anchor changed during claim")
    db.execute("UPDATE messages SET merged_into_id=? WHERE merged_into_id=?", (target, previous))
    db.execute("UPDATE approvals SET message_id=? WHERE message_id=?", (target, previous))
    db.execute(
        """UPDATE subtasks SET anchor_message_id=?
           WHERE anchor_message_id=? OR (message_id=? AND anchor_message_id IS NULL)""",
        (target, previous, previous),
    )
    storage.sync_message_fts(db, previous)


def _coalesce_window(db):
    row = db.execute("SELECT value FROM settings WHERE key='chat_coalesce_window_ms'").fetchone()
    return int(row[0]) if row and row[0] in ("2500", "4000") else 0


def _should_coalesce(row, meta):
    text = row["content"]
    return not (
        meta.decision or meta.legacy is not None or meta.legacy_request or meta.provider == "local"
        or row["reply_to"] is not None or len(text) >= 120 or "\n\n" in text or "```" in text
        or (meta.provider == "ollama" and row["image_count"])
    )


class ChatScheduler:
    def __init__(self, app, reply_events, default_meta, model_text: Callable[[dict], str] | None,
                 *, render_mentions=False):
        self.app = app
        self.reply_events = reply_events
        self.default_meta = default_meta
        self.model_text = model_text if model_text is not None else (lambda turn: turn["content"])
        self.render_mentions = render_mentions
        self.admission = RLock()
        self.queued_meta = {}
        self.task = None
        self.stopping = False

        self.timer = None
        self.wait_expiry = None
        self.waiting_ids = []
        self.flush_at_ms = None
        self.first_queued_at = self.last_queued_at = 0.0

    def _clear_wait(self):
        if self.wait_expiry is not None:
            self.wait_expiry.cancel()
            self.wait_expiry = None
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.waiting_ids:
            self.waiting_ids = []
            self.flush_at_ms = None
            events.publish("chat_coalescing", payload={"ids": [], "flush_at_ms": None})

    def clear_wait(self):
        with self.admission:
            self._clear_wait()

    def stop(self):
        with self.admission:
            self.stopping = True
            self._clear_wait()

    def _start(self, *, idle=False):
        self._clear_wait()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._schedule(idle=idle))

    def _arm(self, ids, window_ms):
        loop = asyncio.get_running_loop()
        window = window_ms / 1000
        deadline = min(self.last_queued_at + window, self.first_queued_at + min(2.5 * window, CHAT_WAIT_TTL))
        # Independent hard stop: rearming or losing the sliding timer cannot strand a batch.
        if self.wait_expiry is None:
            self.wait_expiry = loop.call_at(self.first_queued_at + CHAT_WAIT_TTL, self.flush)
        if self.timer is not None:
            self.timer.cancel()

        def release():
            with self.admission:
                if self.timer is handle:
                    self.flush()

        handle = self.timer = loop.call_at(deadline, release)
        self.waiting_ids = ids
        self.flush_at_ms = round((time() + max(0, deadline - loop.time())) * 1000)
        events.publish("chat_coalescing", ids[-1], self.coalescing_snapshot())

    def coalescing_snapshot(self):
        if self.timer is not None:
            return {"ids": self.waiting_ids, "flush_at_ms": self.flush_at_ms}
        return None

    def kick(self, message_id=None, *, flush=False):
        """Idle arrivals wait; recovery, queue continuation and mid-loop steering don't."""
        with self.admission, events.activity("chat_admission", start_work=True) as admitted:
            if not admitted or self.stopping or events.is_shutting_down():
                self._clear_wait()
                return
            execution = getattr(self.app.state, "chat_execution", None)
            if execution is not None:
                if execution.steer_hook is not None:
                    execution.steer_hook.notify()
                return
            if self.task is not None and not self.task.done():
                return
            if flush:
                self._start()
                return
            with database() as db:
                window = _coalesce_window(db)
                if window and message_id is not None:
                    rows = self._queue(db).fetchall()
                    if not rows:
                        return
                    prefix = self._prefix(db, idle=True, rows=rows)
                    if len(prefix) == len(rows) and _should_coalesce(rows[0], prefix[0][1]):
                        # Worker callbacks can arrive out of order. Observe the
                        # durable queue, and don't extend the same batch twice.
                        ids = [mid for mid, _ in prefix]
                        if ids != self.waiting_ids:
                            now = asyncio.get_running_loop().time()
                            if not self.waiting_ids:
                                self.first_queued_at = now
                            self.last_queued_at = now
                            self._arm(ids, window)
                        return
            self._start(idle=bool(window))

    def reconfigure(self):
        with self.admission:
            if not self.waiting_ids:
                return
            with database() as db:
                window = _coalesce_window(db)
            if window:
                self._arm(self.waiting_ids, window)
            else:
                self.flush()

    def flush(self):
        with self.admission, events.activity("chat_admission", start_work=True) as admitted:
            if not self.waiting_ids:
                return False
            if not admitted or self.stopping or events.is_shutting_down():
                self._clear_wait()
                return False
            with database() as db:
                window = _coalesce_window(db)
            self._start(idle=bool(window))
            return True

    def cancel_queued(self, mid):
        with self.admission:
            if mid not in self.waiting_ids:
                return False
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute(
                    """UPDATE messages SET steer_status='done', reply=?, context_kind='cancelled'
                       WHERE id=? AND steer_status='queued'""",
                    (i18n.ui_text(db, "chat.cancelled"), mid),
                ).rowcount
                if not changed:
                    return False
                storage.sync_message_fts(db, mid)
                turn = fetch_turn(db, mid)
                window = _coalesce_window(db)
            self.queued_meta.pop(mid, None)
            remaining = [item for item in self.waiting_ids if item != mid]
            if remaining and window and not events.is_draining():
                self._arm(remaining, window)
            elif remaining:
                self.flush()
            else:
                self._clear_wait()
            events.publish("chat_done", mid, {"turn": turn})
            return True

    @staticmethod
    def _queue(db):
        return db.execute(
            """SELECT m.id, m.content, m.reply_to, (SELECT count(*) FROM attachments a
                       WHERE a.message_id=m.id AND a.mime LIKE 'image/%') AS image_count
               FROM messages m WHERE m.steer_status='queued' ORDER BY m.id"""
        )

    def _prefix(self, db, execution=None, *, idle=False, rows=None):
        if rows is None:
            rows = self._queue(db)
        selected = []
        image_count = 0
        expected = execution.meta if execution else None
        for row in rows:
            mid = row["id"]
            meta = self.queued_meta.get(mid)
            if meta is None:
                meta = self.default_meta(db, mid)
            if execution and execution.idle_boundary_id is not None and mid >= execution.idle_boundary_id:
                break
            bypass = idle and not _should_coalesce(row, meta)
            if selected and bypass:
                break
            count = row["image_count"]
            if expected is not None and (
                meta.key != expected.key or meta.decision or expected.decision
                or (selected and meta.legacy is not None)
                or image_count + count > MAX_ATTACHMENTS
                or (count and execution is not None and meta.provider not in ("codex", "dsh")
                    and not (runtime_registry.is_profile(meta.provider)
                             and (desc := runtime_registry.get_descriptor(meta.provider))
                             and desc.capabilities.supports_vision))
            ):
                break
            if selected and count and meta.provider == "ollama":
                break
            if image_count and meta.provider == "ollama":
                break
            selected.append((mid, meta))
            image_count += count
            expected = meta
            if bypass or meta.decision or meta.legacy is not None:
                break
        return selected

    def _references(self, db, turns, budget):
        if not self.render_mentions:
            return ""
        return budget.render(db, (ref for turn in turns for ref in turn.get("mentions", ())))

    def _inputs(self, db, ids, *, budget=None, execution=None):
        inputs = []
        turns = [fetch_turn(db, mid) for mid in ids]
        refs = self._references(db, turns, budget or mentions.Budget())
        if execution is not None:
            execution.initial_references = refs
        for index, (mid, turn) in enumerate(zip(ids, turns, strict=True)):
            text = self.model_text(turn)
            images = []
            for item in db.execute(
                "SELECT name,mime,file_path,data FROM attachments WHERE message_id=? ORDER BY id", (mid,)
            ):
                if item["mime"].startswith("image/") and item["data"]:
                    images.append((item["mime"], bytes(item["data"])))
                elif item["file_path"]:
                    text += f"\n［附件：{item['name']}，路径：{item['file_path']}］"
            if index == len(ids) - 1:
                text += refs
            inputs.append(SteerMessage(mid, text.strip(), images, turn["content"]))
        return inputs

    def _peek(self, execution):
        if events.is_draining() or execution.cancel_token.is_cancelled or get_approval_broker().is_waiting_for_message(
            execution.reply_message_id
        ):
            return []
        with self.admission, database() as db:
            if db.execute(
                """SELECT 1 FROM approvals WHERE message_id=? AND status='pending'
                   UNION ALL SELECT 1 FROM messages WHERE id=? AND decision IS NOT NULL LIMIT 1""",
                (execution.reply_message_id, execution.reply_message_id),
            ).fetchone():
                return []
            ids = [mid for mid, _ in self._prefix(db, execution)]
            budget = execution.mention_budget.copy()
            inputs = self._inputs(db, ids, budget=budget)
            execution.pending_steer = (ids, [message.text for message in inputs], budget)
            return inputs

    def _commit(self, execution, ids):
        previous = execution.reply_message_id
        target = ids[-1]
        with self.admission, execution.association_lock:
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                cards = fetch_turn(db, previous)["ui_cards"] + fetch_turn(db, target)["ui_cards"]
                steered = [fetch_turn(db, mid) for mid in ids]
                _claim(db, ids, previous)
                # A formatter error must not leave the durable anchor ahead of the execution.
                prepared = execution.pending_steer
                if prepared is not None and prepared[0] == ids:
                    _, steered_texts, budget = prepared
                else:
                    budget = execution.mention_budget.copy()
                    steered_texts = [self.model_text(message) for message in steered]
                    steered_texts[-1] += self._references(db, steered, budget)
                rows = db.execute(
                    "SELECT * FROM reply_media WHERE message_id=? ORDER BY ord", (previous,),
                ).fetchall()
                omitted_media = media.move(db, rows, target)
                if cards:
                    db.execute(
                        "UPDATE messages SET ui_cards=? WHERE id=?",
                        (json.dumps(cards[:2], ensure_ascii=False), target),
                    )
                turn = fetch_turn(db, target)
                merged_ids = [row["id"] for row in db.execute(
                    "SELECT id FROM messages WHERE merged_into_id=? ORDER BY id", (target,)
                )]
            for mid in ids:
                self.queued_meta.pop(mid, None)
            execution.mention_budget = budget
            execution.pending_steer = None
            execution.steered_requests.extend(message["content"] for message in steered)
            execution.steered_texts.extend(steered_texts)
            execution.safety.message_id = target
            execution.safety.user_message_id = session_input.main_input(turn)
            execution.reply_message_id = target
            execution.live_buffer.reset(target)
            events.publish("chat_steered", target, {
                "from_id": previous, "to_id": target, "claimed_ids": ids,
                "merged_ids": merged_ids, "turn": turn,
                **({"reply_media_omitted": omitted_media} if omitted_media else {}),
            })

    async def _schedule(self, *, idle=False):
        lock = chat_lock(self.app)
        await lock.acquire()
        started = False
        try:
            if self.stopping:
                return
            if events.is_draining() or events.is_quiesced():
                # A legacy stream may already have received its HTTP response.
                # End it with the normal queued frame so it cannot hold shutdown open.
                with self.admission:
                    for mid, meta in self.queued_meta.items():
                        if meta.legacy is not None:
                            with database() as db:
                                turn = fetch_turn(db, mid)
                            meta.legacy.queue.put_nowait({"queued": True, "turn": turn})
                            meta.legacy = None
                return
            with self.admission:
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    prefix = self._prefix(db, idle=idle)
                    if not prefix:
                        return
                    ids = [mid for mid, _ in prefix]
                    meta = prefix[0][1]
                    meta.accept_language = prefix[-1][1].accept_language
                    _claim(db, ids)
                    turn = fetch_turn(db, ids[-1])
                    boundary = db.execute(
                        "SELECT min(id) FROM messages WHERE steer_status='queued'"
                    ).fetchone()[0] if idle else None
                for mid in ids:
                    self.queued_meta.pop(mid, None)
                execution = ChatExecution(ids[0], ids[-1], meta, idle_boundary_id=boundary)
                if not meta.decision and (
                    runtime_registry.get(meta.provider) or meta.provider in ("deepseek", "ollama", "dsh")
                    or (meta.provider == "codex" and not meta.model.lower().startswith("deepseek"))
                ):
                    execution.steer_hook = MidLoopSteerHook(
                        lambda: self._peek(execution),
                        lambda claimed: self._commit(execution, claimed),
                        lambda: execution.reply_message_id,
                    )
                if meta.legacy is not None:
                    meta.legacy.start(turn)

                def replies():
                    with database() as db:
                        inputs = self._inputs(db, ids, budget=execution.mention_budget, execution=execution)
                    yield from self.reply_events(turn, execution, inputs)

                start_chat(
                    self.app, lock, turn, replies, execution=execution, merged_ids=ids[:-1],
                    legacy=meta.legacy,
                )
                started = True
        finally:
            if not started:
                lock.release()


def start_chat(app, lock, turn, reply_events, *, execution=None, merged_ids=(), legacy=None, complete=None):
    loop = asyncio.get_running_loop()
    execution = execution or ChatExecution(turn["id"], turn["id"], None)
    cancel_token = execution.cancel_token
    header = execution.meta.accept_language if execution.meta else ""

    def emit(payload):
        with execution.association_lock:
            mid = execution.reply_message_id
            if payload.get("replace"):
                execution.live_buffer.replace(payload["delta"])
            elif "delta" in payload and payload["delta"]:
                execution.live_buffer.append(payload["delta"])
            status = payload.get("status")
            if payload.get("approval_required") or payload.get("approval_resolved"):
                # Approval callbacks can also arrive from outside the producer thread.
                with i18n.request_language(header), database() as db:
                    if approval := payload.get("approval_required"):
                        status = i18n.ui_text(db, "chat.approval", action=approval["action_summary"])
                    else:
                        approved = payload["approval_resolved"]["status"] == "approved"
                        status = i18n.ui_text(db, "chat.approved" if approved else "chat.resolved")
            if status:
                execution.live_buffer.set_status(status)
            subtask = (payload.get("tool_result") or {}).get("subtask")
            meta = {key: payload[key] for key in (
                "decision", "decision_resolved", "ui_card", "reply_media", "compacted", "approval_required", "approval_resolved",
                "tool_call", "tool_result",
            ) if key in payload}
            if image := meta.get("reply_media"):
                with database() as db:
                    anchored = db.execute(
                        "SELECT 1 FROM reply_media WHERE id=? AND message_id=?", (image["id"], mid),
                    ).fetchone()
                if not anchored:
                    meta.pop("reply_media")
                    payload = {key: value for key, value in payload.items() if key != "reply_media"}
            if subtask:
                meta["subtask"] = subtask
            if meta:
                events.publish("chat_meta", mid, meta)
        if legacy is not None and payload:
            legacy.emit(payload)

    # run_in_executor does not inherit ContextVars. Keep the request language
    # through generator close, exception handling and the final database write.
    @i18n.request_language(header)
    def produce():
        set_current_cancel_token(cancel_token)
        sctx = execution.safety = SafetyContext(
            scope_type="main_chat",
            user_message_id=session_input.main_input(turn),
            message_id=execution.reply_message_id,
            session_key="main",
            turn_key=f"msg:{execution.root_message_id}",
            workdir=str(config.PROJECT_ROOT),
            adapter="main_chat",
            emit_event=emit,
            cancel_token=cancel_token,
        )
        error = None
        try:
            with safety_context(sctx), closing(reply_events()) as replies:
                for ev in replies:
                    if cancel_token.is_cancelled:
                        break
                    emit(ev)
        except Exception:
            logger.exception("Chat generation failed for message %s", execution.reply_message_id)
            with database() as db:
                error = i18n.ui_text(db, "chat.error")
        finally:
            set_current_cancel_token(None)
            execution.live_buffer.flush()
        stopped = cancel_token.is_cancelled
        mid = execution.reply_message_id
        if complete:
            final_turn = complete(error or turn.get("_continuation_error"), stopped=stopped)
        else:
            with database() as db:
                fallback = i18n.ui_text(db, "chat.stopped") if stopped else error
                if fallback:
                    changed = db.execute(
                        """UPDATE messages SET reply=?,context_kind='interrupted'
                           WHERE id=? AND reply='' AND decision IS NULL""",
                        (fallback, mid),
                    )
                    if changed.rowcount:
                        storage.sync_message_fts(db, mid)
                db.execute("UPDATE messages SET steer_status='done' WHERE id=? AND steer_status='running'", (mid,))
                final_turn = fetch_turn(db, mid)
        if not stopped and final_turn is not None and (rotation := turn.get("_context_precompute")):
            from backend.agent import compaction

            try:
                compaction.maybe_schedule_precompute(*rotation, mid)
            except Exception:
                logger.exception("无法安排后台会话摘要预写")
        if final_turn is not None and turn.get("_organize"):
            organizer.submit(final_turn)
        return final_turn

    cancel_token.add_callback(
        lambda: get_approval_broker().cancel_for_message(execution.reply_message_id, "用户停止了当前回复")
    )
    execution.emit = emit
    app.state.chat_execution = execution
    events.publish("chat_started", execution.reply_message_id, {"turn": turn.copy(), "merged_ids": list(merged_ids)})
    worker = execution.worker = loop.run_in_executor(None, produce)

    def finished(future):
        app.state.chat_execution = None
        try:
            final = future.result() if not future.cancelled() else None
        except Exception:
            logger.exception("Unable to finalize chat")
            final = None
        if legacy is not None:
            legacy.finish(final)
        events.publish("chat_done", execution.reply_message_id, {"turn": final})
        lock.release()
        scheduler = getattr(app.state, "chat_scheduler", None)
        if scheduler is not None:
            scheduler.kick()

    worker.add_done_callback(finished)
    return worker


class LegacyChatStream:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=256)
        self.detached = Event()

    def start(self, turn):
        self.queue.put_nowait({**turn, "reply": ""})

    def emit(self, payload):
        if self.detached.is_set():
            return
        try:
            same_loop = asyncio.get_running_loop() is self.loop
        except RuntimeError:
            same_loop = False
        if same_loop:
            if not self.queue.full():
                self.queue.put_nowait(payload)
            return
        future = asyncio.run_coroutine_threadsafe(self.queue.put(payload), self.loop)
        try:
            future.result(timeout=0.5)
        except FutureTimeout:
            self.detached.set()
            future.cancel()

    def finish(self, turn):
        if not self.detached.is_set():
            asyncio.create_task(self.queue.put({"done": True, "turn": turn}))

    def response(self):
        async def body():
            while not self.detached.is_set():
                try:
                    payload = await asyncio.wait_for(self.queue.get(), timeout=HEARTBEAT_INTERVAL_SEC)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"
                if payload.get("done") or payload.get("queued"):
                    return

        return ChatResponse(body(), self.detached)


def defer_restart(app):
    """Called from the synchronous send handler, before admission."""
    from backend.ops import server_ctl

    path = config.ROOT / "runtime"
    try:
        state = server_ctl.restart_status(path)
        if state.get("status") not in server_ctl.CANCELLABLE:
            return False
        server_ctl.cancel_restart(path, {"pid": os.getpid(), "started_at": app.state.started_at},
                                  state["id"], "new_chat")
    except (server_ctl.RestartError, OSError, ValueError, KeyError):
        return False
    events.publish("restart_deferred")
    return True
