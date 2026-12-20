"""Main chat execution, response streaming, and multipart attachment handling."""

import asyncio
import json
import logging
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing
from dataclasses import dataclass
from threading import Event

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from backend.core import config, events, storage
from backend.core.storage import database, fetch_turn
from backend.knowledge import organizer
from backend.runtime.adapters.process import StreamCancelToken, set_current_cancel_token
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, safety_context

logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SEC = 12.0
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024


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


@dataclass
class ChatExecution:
    message_id: int
    cancel_token: StreamCancelToken
    worker: asyncio.Future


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


async def ordered_chat(request: Request):
    lock = chat_lock(request.app)
    await lock.acquire()
    request.state.chat_lock = lock
    try:
        if await request.is_disconnected():
            raise HTTPException(499, "客户端已断开连接")
        yield
    finally:
        if not getattr(request.state, "chat_lock_transferred", False):
            lock.release()


def start_chat(app, lock, turn, reply_events, resolution, emit, *, complete=None):
    loop = asyncio.get_running_loop()
    cancel_token = StreamCancelToken()
    mid = turn["id"]
    cancel_token.add_callback(
        lambda: get_approval_broker().cancel_for_message(mid, "用户停止了当前回复")
    )

    def produce():
        set_current_cancel_token(cancel_token)
        sctx = SafetyContext(
            scope_type="main_chat",
            message_id=mid,
            session_key="main",
            turn_key=f"msg:{mid}",
            workdir=str(config.PROJECT_ROOT),
            adapter="main_chat",
            emit_event=emit,
            cancel_token=cancel_token,
        )
        try:
            error = None
            try:
                with safety_context(sctx), closing(reply_events(streaming=True)) as replies:
                    for ev in replies:
                        if cancel_token.is_cancelled:
                            break
                        emit(ev)
            except Exception:
                if not complete:
                    raise
                logger.exception("Continuation chat failed for message %s", mid)
                error = "主 Agent 执行异常，请检查服务日志。"
            stopped = cancel_token.is_cancelled
            if complete:
                final_turn = complete(error or turn.get("_continuation_error"), stopped=stopped)
            else:
                with database() as db:
                    if stopped:
                        changed = db.execute(
                            "UPDATE messages SET reply=? WHERE id=? AND reply='' AND decision IS NULL",
                            ("已停止回复。", mid),
                        )
                        if changed.rowcount:
                            storage.sync_message_fts(db, mid)
                    final_turn = fetch_turn(db, mid)
            if final_turn is not None and turn.get("_organize"):
                organizer.submit(final_turn)
            return resolution(), final_turn
        finally:
            set_current_cancel_token(None)
            emit(None)

    worker = loop.run_in_executor(None, produce)
    app.state.chat_execution = ChatExecution(mid, cancel_token, worker)
    events.publish("chat_started", mid)

    def finished(future):
        app.state.chat_execution = None
        lock.release()
        payload = None
        if not future.cancelled():
            if (exc := future.exception()) is not None:
                logger.error("Chat generation failed for message %s", mid, exc_info=exc)
            elif complete:
                payload = {"turn": future.result()[1]}
        if payload:
            events.publish("chat_done", mid, payload)
        else:
            events.publish("chat_done", mid)

    worker.add_done_callback(finished)
    return worker


def stream_reply(request, turn, reply_events, resolution):
    loop = asyncio.get_running_loop()
    ev_queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=256)
    detached = Event()

    def emit(payload):
        if detached.is_set():
            return
        future = asyncio.run_coroutine_threadsafe(ev_queue.put(payload), loop)
        try:
            future.result(timeout=0.5)
        except FutureTimeout:
            # A stalled socket can keep the connection open even after the phone sleeps.
            detached.set()
            future.cancel()

    worker = start_chat(request.app, request.state.chat_lock, turn, reply_events, resolution, emit)
    request.state.chat_lock_transferred = True

    def frame(payload):
        return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"

    async def body():
        try:
            while not detached.is_set():
                try:
                    payload = await asyncio.wait_for(ev_queue.get(), timeout=HEARTBEAT_INTERVAL_SEC)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if payload is None:
                    break
                yield frame(payload)
            if detached.is_set():
                return
            resolved, final_turn = await asyncio.shield(worker)
            if resolved is not None:
                yield frame({"decision_resolved": resolved})
            yield frame({"done": True, "turn": final_turn})
        finally:
            detached.set()

    return ChatResponse(body(), detached)
