"""Authenticated SSE notifications for background work."""

import asyncio
import json

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from backend.core import events

router = APIRouter()


@router.get("/api/events")
async def stream_events():
    async def stream():
        subscriber = events.subscribe()
        queue = subscriber[1]
        try:
            if queue.empty():
                yield 'data: {"type":"sync"}\n\n'
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                except TimeoutError:
                    if not events.is_shutting_down():
                        yield ": heartbeat\n\n"
                    continue
                yield "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n\n"
                if event is events.RESTARTING:
                    break
        finally:
            events.unsubscribe(subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })
