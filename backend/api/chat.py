"""Main chat execution, response streaming, and multipart attachment handling."""

import asyncio
import json

from fastapi.responses import StreamingResponse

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


def stream_reply(queue, turn, result):
    """Compatibility stream for clients that explicitly request SSE."""
    def frame(payload):
        return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"

    async def body():
        yield frame(turn)
        while queue is not None:
            if queue.empty() and result.done():
                break
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_INTERVAL_SEC)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if payload is None:
                break
            yield frame(payload)
        resolved, final_turn = await asyncio.shield(result)
        if resolved is not None:
            yield frame({"decision_resolved": resolved})
        yield frame({"done": True, "turn": final_turn})

    return StreamingResponse(
        body(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
