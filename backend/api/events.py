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
            if not events.is_shutting_down():
                yield 'data: {"type":"sync"}\n\n'
            while not events.is_shutting_down():
                try:
                    event = await asyncio.wait_for(subscriber[1].get(), timeout=20)
                except TimeoutError:
                    if not events.is_shutting_down():
                        yield ": heartbeat\n\n"
                else:
                    if event is events.RESTARTING or events.is_shutting_down():
                        break
                    yield "data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n\n"
            yield 'data: {"type":"server_restarting"}\n\n'
        finally:
            events.unsubscribe(subscriber)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })
