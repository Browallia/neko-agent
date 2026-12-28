"""Loopback-only HTTP/SSE endpoints for the Copilot Desktop native session bridge."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.core import events, storage
from backend.runtime import copilot_desktop_bridge

router = APIRouter(prefix="/api/internal/copilot-bridge", tags=["copilot-bridge"])

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in _LOOPBACK_HOSTS:
        raise HTTPException(403, "Copilot Desktop 桥接仅允许本机回环访问")


class BridgeConfigBody(BaseModel):
    enabled: bool | None = None
    main_session_id: str | None = Field(default=None, max_length=128)
    auto_wake_desktop: bool | None = None
    strict_single_session: bool | None = None


class BridgeHelloBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=200)


class BridgeBindChildBody(BaseModel):
    command_id: str = Field(default="", max_length=64)
    subtask_id: int | str | None = None
    child_session_id: str = Field(default="", max_length=128)
    error: str = Field(default="", max_length=500)


class BridgeBindMainBody(BaseModel):
    command_id: str = Field(default="", max_length=64)
    main_session_id: str = Field(default="", max_length=128)
    error: str = Field(default="", max_length=500)


class BridgeEventBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    event: dict[str, Any] = Field(default_factory=dict)


class BridgeToolCallBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)


class BridgePermissionBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    permission_request: dict[str, Any] = Field(default_factory=dict)


class BridgeSyncTurnBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    user_text: str = Field(min_length=1, max_length=20000)
    assistant_reply: str = Field(default="", max_length=200000)


@router.get("/status")
def bridge_status(request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().status()


@router.post("/config")
def bridge_configure(body: BridgeConfigBody, request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().configure(
        enabled=body.enabled,
        main_session_id=body.main_session_id,
        auto_wake_desktop=body.auto_wake_desktop,
        strict_single_session=body.strict_single_session,
    )


@router.post("/hello")
def bridge_hello(body: BridgeHelloBody, request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().hello(body.session_id, title=body.title)


@router.post("/bind-child")
def bridge_bind_child(body: BridgeBindChildBody, request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().bind_child(
        command_id=body.command_id,
        subtask_id=body.subtask_id,
        child_session_id=body.child_session_id,
        error=body.error,
    )


@router.post("/bind-main")
def bridge_bind_main(body: BridgeBindMainBody, request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().bind_main(
        command_id=body.command_id,
        main_session_id=body.main_session_id,
        error=body.error,
    )


@router.post("/events")
def bridge_post_event(body: BridgeEventBody, request: Request):
    _require_loopback(request)
    return copilot_desktop_bridge.bridge().post_event(body.session_id, body.event)


@router.post("/tool-call")
async def bridge_tool_call(body: BridgeToolCallBody, request: Request):
    """Execute a Neko PA / plugin tool call from a bound Copilot Desktop session."""
    _require_loopback(request)
    return await asyncio.to_thread(
        copilot_desktop_bridge.bridge().execute_tool_call,
        body.session_id,
        body.tool_name,
        body.arguments,
    )


@router.post("/permission")
async def bridge_permission(body: BridgePermissionBody, request: Request):
    """Evaluate a Desktop permission request via Neko L0-L3 policy & phone ApprovalBroker."""
    _require_loopback(request)
    return await copilot_desktop_bridge.bridge().evaluate_permission(
        body.session_id,
        body.request_id,
        body.permission_request,
    )


@router.post("/sync-turn")
def bridge_sync_turn(body: BridgeSyncTurnBody, request: Request):
    """Mirror a turn typed directly inside Desktop's main Neko Chat back into Neko history."""
    _require_loopback(request)
    br = copilot_desktop_bridge.bridge()
    st = br.status()
    if body.session_id.strip() != st.get("main_session_id"):
        return {"synced": False, "reason": "not_main_session"}
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,capture_source)
               VALUES (NULL, ?, ?, ?, 0, 'copilot_desktop')""",
            (body.user_text, body.assistant_reply, _now_iso()),
        ).lastrowid
        storage.sync_message_fts(db, mid, body.user_text, body.assistant_reply)
        turn = storage.fetch_turn(db, mid)
    if turn:
        events.publish("chat_done", mid, {"turn": turn})
    return {"synced": True, "message_id": mid}


@router.get("/stream")
async def bridge_command_stream(
    request: Request,
    session_id: str = Query(min_length=1, max_length=128),
    role: str = Query(default="session", pattern="^(session|spawner)$"),
):
    _require_loopback(request)
    br = copilot_desktop_bridge.bridge()
    queue = br.register_stream(session_id, role=role)

    async def _gen():
        try:
            yield f"event: ready\ndata: {json.dumps({'session_id': session_id, 'role': role})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    cmd = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"event: command\ndata: {json.dumps(cmd, ensure_ascii=False)}\n\n"
                    if cmd.get("type") == "retire_spawner":
                        break
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            br.unregister_stream(session_id, queue, role=role)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )