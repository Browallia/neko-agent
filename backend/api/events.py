"""Authenticated SSE notifications for background work."""

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from backend.core import events

router = APIRouter()


@router.get("/api/events")
async def stream_events(request: Request = None):
    sync = {"type": "sync"}
    if request is not None:
        sync["build_id"] = request.app.state.build_id
    async def stream():
        subscriber = events.subscribe()
        queue = subscriber[1]
        try:
            if queue.empty():
                yield "data: " + json.dumps(sync, separators=(",", ":")) + "\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                except TimeoutError:
                    if not events.is_shutting_down():
                        yield ": heartbeat\n\n"
                    continue
                yield "data: " + json.dumps(sync if event["type"] == "sync" else event, ensure_ascii=False, separators=(",", ":")) + "\n\n"
                if event is events.RESTARTING:
                    break
        finally:
            events.unsubscribe(subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })
