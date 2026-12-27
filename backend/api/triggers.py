"""Authenticated loopback-only ingress for already-executed local jobs."""

import asyncio
import hashlib
import math
import time
from collections import defaultdict, deque
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.core import delivery_gate, events, storage
from backend.runtime import aux_llm, subtasks

router = APIRouter()
PATH = "/api/local/trigger"
MAX_REQUEST = 32 * 1024
MAX_BODY_CHARS = 16_000
MAX_STDIN = 16 * 1024
SOURCE = r"^[a-zA-Z0-9._:/-]{1,64}$"


class Trigger(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120)
    body: str = Field("", max_length=MAX_BODY_CHARS)
    source: str = Field("local", pattern=SOURCE)
    severity: delivery_gate.Severity = "normal"
    action: Literal["notify", "analyze"] = "notify"
    delivery: Literal["auto", "push_now", "feed_only", "morning_only"] = "auto"
    space: str | None = Field(None, min_length=1, max_length=80)
    topic: int | None = Field(None, gt=0, le=2**63 - 1, strict=True)
    dedup_key: str = Field("", max_length=160)


class Limiter:
    def __init__(self):
        self.total = deque()
        self.sources = defaultdict(deque)

    def reserve(self, source):
        # All calls run on the app's event loop; nothing awaits here.
        now = time.monotonic()
        for key, bucket in list(self.sources.items()):
            while bucket and bucket[0] <= now - 60:
                bucket.popleft()
            if not bucket:
                del self.sources[key]
        while self.total and self.total[0] <= now - 60:
            self.total.popleft()
        source_bucket = self.sources.get(source)
        waits = [
            bucket[0] + 60 - now
            for bucket, limit in ((self.total, 30), (source_bucket, 10))
            if bucket and len(bucket) >= limit
        ]
        if waits:
            raise HTTPException(
                429,
                "本机触发过于频繁",
                headers={"Retry-After": str(max(1, math.ceil(max(waits))))},
            )
        self.total.append(now)
        self.sources[source].append(now)


def _authorize(request):
    from backend.app import _valid_token, current_auth_token, local_request

    if (
        not local_request(request)
        or request.client.host not in ("127.0.0.1", "::1")
        or len(request.headers.getlist("host")) != 1
        or any(
            h
            in ("origin", "referer", "x-original-url", "x-original-host", "x-forwarded")
            or h.startswith(("sec-fetch-", "proxy-"))
            for h in request.headers
        )
    ):
        raise HTTPException(403, "仅接受无代理、非浏览器的回环请求")
    cfg = current_auth_token(request.app)
    if (
        cfg.source not in ("explicit", "auto")
        or len(request.headers.getlist("authorization")) != 1
        or not _valid_token(request, cfg.value)
    ):
        raise HTTPException(
            401, "本机触发需要主机 Bearer 令牌", headers={"WWW-Authenticate": "Bearer"}
        )


async def _read(request):
    blob = bytearray()
    try:
        if int(request.headers.get("content-length", "0")) > MAX_REQUEST:
            raise HTTPException(422, "本机触发请求超过 32 KiB")
        async for chunk in request.stream():
            if len(blob) + len(chunk) > MAX_REQUEST:
                raise HTTPException(422, "本机触发请求超过 32 KiB")
            blob.extend(chunk)
        return Trigger.model_validate_json(blob)
    except ValueError:
        # Invalid validation inputs may contain secrets. Never echo them.
        raise HTTPException(422, "本机触发 JSON 或字段不合法") from None


def _admit(body, master, online, route):
    def clean(value, limit):
        return delivery_gate.safe_text(value, limit, extra=(master,))

    source, title, summary = (
        clean(body.source, 64),
        clean(body.title, 120),
        clean(body.body, MAX_BODY_CHARS),
    )
    if not title.strip():
        raise HTTPException(422, "本机触发标题不能为空")
    key = (
        "trigger:"
        + hashlib.sha256(f"{body.source}\0{body.dedup_key}".encode()).hexdigest()
        if body.dedup_key
        else ""
    )
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            space = delivery_gate.validate_target(db, body.space, body.topic)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        candidate = delivery_gate.Candidate(
            "local_trigger",
            source,
            "trigger",
            title,
            summary,
            body.severity,
            key,
            body.delivery,
            target_space=space,
            target_topic_id=body.topic,
            event_type="trigger.fired",
        )
        decision = delivery_gate.evaluate(db, candidate, web_online=online)
        tid = None
        if route and decision.disposition != "drop":
            tid = subtasks.enqueue_local_analysis(db, route, title, summary)
        return candidate, decision, tid


@router.post(PATH)
async def local_trigger(request: Request):
    from backend.app import current_auth_token

    _authorize(request)
    with events.activity("local_trigger", start_work=True) as admitted:
        if not admitted or events.is_shutting_down():
            raise HTTPException(503, "服务正在排空或切换版本")
        body = await _read(request)
        state = request.app.state
        if not hasattr(state, "local_trigger_limiter"):
            state.local_trigger_limiter = Limiter()
        state.local_trigger_limiter.reserve(body.source)
        route = None
        if body.action == "analyze":
            route = await asyncio.to_thread(aux_llm.untrusted_route)
            if route is None:
                raise HTTPException(503, "没有可用的无工具辅助模型")
        candidate, decision, tid = await asyncio.to_thread(
            _admit,
            body,
            current_auth_token(request.app).value,
            state.devices.web_online(),
            route,
        )
        decision = await delivery_gate.deliver_candidate(candidate, decision)
        return {
            "status": "accepted",
            "gate_decision_id": decision.id,
            "disposition": decision.disposition,
            "reason": decision.reason,
            "message_id": decision.message_id,
            "subtask_id": tid,
        }
