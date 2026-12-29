"""Authenticated SSE notifications for background work."""

import asyncio
import json
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from backend.core import devices, events, storage

router = APIRouter()


def replay(cursor):
    """Replay durable invalidations, never partial output or credentials."""
    try:
        with storage.readonly_database() as db:
            db.execute("BEGIN")
            low, high = db.execute("SELECT min(revision),max(revision) FROM message_revisions").fetchone()
            if not high or cursor is None or not low - 1 <= cursor <= high:
                return high or 0, []
            # A large gap is handled by the normal history sync, not thousands of GETs.
            changed = db.execute("SELECT DISTINCT message_id FROM message_revisions WHERE revision>? LIMIT 65",
                                 (cursor,)).fetchall()
            return high, [row[0] for row in changed] if len(changed) <= 64 else []
    except (OSError, sqlite3.Error):
        return 0, []


@router.get("/api/events")
async def stream_events(request: Request = None):
    service = request.app.state.devices if request is not None else None
    device_id = getattr(request.state, "device_id", None) if request is not None else None
    key = devices.presence_key(
        device_id, request.headers.get("x-neko-client-id") if request is not None else None
    )
    name = request.headers.get("x-neko-client-name", "") if request is not None else ""

    def sync_event():
        sync = {"type": "sync"}
        if service is not None:
            sync.update(build_id=request.app.state.build_id, online_count=service.online_count())
        return sync

    def encode(event):
        return "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n\n"

    async def stream():
        subscriber = events.subscribe()
        queue = subscriber[1]
        online_key = key or f"ephemeral:{id(subscriber)}"
        revoked = False
        joined = False

        def disconnect():
            nonlocal revoked
            revoked = True
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait({"type": "device_revoked"})

        try:
            if queue.empty():
                if service is not None:
                    joined = service.join(online_key, device_id, name, subscriber, disconnect)
                    if not joined:
                        yield encode({"type": "device_revoked"})
                        return
                sync = sync_event()
                if request is not None:
                    raw = request.headers.get("last-event-id", "") or (
                        request.query_params.get("last_event_id", "") if request.scope.get("query_string") else ""
                    )
                    cursor = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 19 else None
                    revision, changed = await asyncio.to_thread(replay, cursor)
                    sync.update(last_event_id=revision, changed_ids=changed)
                yield encode(sync)
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                except TimeoutError:
                    if not events.is_shutting_down():
                        if device_id:
                            await asyncio.to_thread(service.touch, device_id)
                        yield ": heartbeat\n\n"
                    continue
                if revoked:
                    yield encode({"type": "device_revoked"})
                    break
                yield encode(sync_event() if event["type"] == "sync" else event)
                if event is events.RESTARTING:
                    break
        finally:
            if joined:
                service.leave(online_key, subscriber)
            events.unsubscribe(subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })
