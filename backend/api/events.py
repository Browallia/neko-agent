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
        try:
            yield 'data: {"type":"sync"}\n\n'
            while True:
                try:
                    event = await asyncio.wait_for(subscriber[1].get(), timeout=20)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                else:
                    yield "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n\n"
        finally:
            events.unsubscribe(subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })
