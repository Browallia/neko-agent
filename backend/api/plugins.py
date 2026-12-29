"""Plugin management, webhook ingress and authenticated native MCP bridge."""

import asyncio
import hmac
import http.client
import os
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from backend.core.auth_token import has_proxy_headers
from backend.plugins import http as plugin_http
from backend.plugins import installer, manager, theme_uploads, theme_validator
from backend.plugins.manifest import (
    PLUGIN_ID,
    WEBHOOK_DEFAULT_BODY_BYTES,
    WEBHOOK_DEFAULT_RATE,
)
from backend.plugins.sdk import WebhookRequest
from backend.plugins.secrets import redact_data
from backend.plugins.theme_customization import MAX_HAND_BYTES, HandStyleError
from backend.runtime import aux_llm
from backend.runtime.app_mcp import PLUGIN_BRIDGE_PATH
from backend.runtime.provider_registry import registry as runtime_registry

router = APIRouter()
INTERNAL_PLUGIN_PATH = PLUGIN_BRIDGE_PATH
WEBHOOK_PATH = "/api/plugins/{plugin_id}/webhooks/{endpoint}"
WEBHOOK_HEADERS = ("accept", "content-type", "content-encoding", "user-agent")
WEBHOOK_BODY_TIMEOUT = 30


class ConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    config: dict[str, Any] = Field(default_factory=dict)
    clear_secrets: list[str] = Field(default_factory=list)


class ThemeStyleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    palette_id: str = Field(max_length=32)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    css: str = Field(default="", max_length=MAX_HAND_BYTES)
    disable_package_styles: bool = False
    textures: dict = Field(default_factory=dict, max_length=5)


class HostPreferencesPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    briefing: dict[str, Any] | None = None
    digest: dict[str, Any] | None = None
    views: dict[str, Any] | None = None
    network: dict[str, Any] | None = None


class ViewRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    params: dict[str, Any] = Field(default_factory=dict)
    theme: Literal["light", "dark"] = "light"
    viewport: Literal["mobile", "desktop"] = "desktop"
    surface: Literal[
        "chat_card", "briefing_card", "briefing_drawer", "plugin_preview"
    ] = "chat_card"
    locale: str = Field(default="zh-CN", max_length=32)
    pin_to_chat: bool = False
    allow_disabled: bool = False


class ExternalSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["github", "registry", "local", "archive"]
    location: str = Field(min_length=1, max_length=2048)
    plugin_id: str | None = Field(default=None, min_length=3, max_length=48)


class RegistrySource(BaseModel):
    location: str = Field(min_length=1, max_length=2048)


class OfficialSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["official"]
    plugin_id: str = Field(pattern=f"^{PLUGIN_ID.pattern}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class TrustConfirmation(BaseModel):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


def get_host():
    if service := manager.host():
        return service
    raise HTTPException(503, "插件宿主尚未启动")


async def run(operation, *args, **kwargs):
    try:
        return await operation(*args, **kwargs)
    except manager.PluginError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except installer.SourceError as exc:
        raise HTTPException(400, str(exc)) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise HTTPException(400, "插件文件或配置无效") from None


_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


@router.api_route("/api/plugins/{plugin_id}/api", methods=_METHODS)
async def plugin_root(plugin_id: str, request: Request):
    return await plugin_api(plugin_id, "", request)


@router.api_route("/api/plugins/{plugin_id}/api/{subpath:path}", methods=_METHODS)
async def plugin_api(plugin_id: str, subpath: str, request: Request):
    service = get_host()
    return await run(plugin_http.invoke, service, service.packages.get(plugin_id), request, subpath)


@router.get("/api/plugins")
async def list_plugins(response: Response):
    response.headers["Cache-Control"] = "no-store"
    service = get_host()
    return {
        "items": [service.public(item) for item in service.packages.values()],
        "available": service.available(),
        "default_registry_url": (
            os.getenv("PERSONAL_AGENT_PLUGIN_REGISTRY", "").strip()
            or installer.DEFAULT_PLUGIN_REGISTRY_URL
        ),
    }


@router.get("/api/plugins/themes")
async def list_themes(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"items": get_host().themes()}


@router.get("/api/plugins/{plugin_id}/theme/assets/{asset_path:path}")
async def plugin_theme_asset(plugin_id: str, asset_path: str, fingerprint: str | None = None):
    data, media_type = await run(get_host().read_theme_asset, plugin_id, asset_path, fingerprint)
    return Response(data, media_type=media_type, headers={
        **DOC_HEADERS,
        "Vary": "Authorization",
        "Cache-Control": "no-store",
    })


THEME_UPLOAD_PATH = "/api/plugins/{plugin_id}/theme/uploads"


def upload_headers():
    return {**DOC_HEADERS, "Vary": "Authorization"}


@router.post(THEME_UPLOAD_PATH)
async def plugin_theme_upload_create(plugin_id: str, request: Request):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, "请选择要上传的图片")
    body = await read_webhook_body(request, theme_uploads.BODY_BYTES, label="图片上传")

    async def stream():
        yield body
        yield b""

    try:
        form = await MultiPartParser(request.headers, stream(), max_files=1, max_fields=1, max_part_size=64).parse()
    except (MultiPartException, ValueError):
        raise HTTPException(400, "请选择一张有效图片") from None
    try:
        file = form.get("file")
        purpose = form.get("purpose", "slot")
        if not isinstance(file, UploadFile) or purpose not in ("slot", "wallpaper"):
            raise HTTPException(400, "请选择图片及其用途")
        limit = theme_uploads.SLOT_BYTES if purpose == "slot" else theme_uploads.WALLPAPER_BYTES
        result = await run(get_host().upload_theme_asset, plugin_id, await file.read(limit + 1), purpose, file.filename)
        return JSONResponse(result, status_code=200 if result["deduplicated"] else 201, headers=upload_headers())
    finally:
        await form.close()


@router.get(THEME_UPLOAD_PATH)
async def plugin_theme_upload_list(plugin_id: str):
    return JSONResponse(await run(get_host().list_theme_uploads, plugin_id), headers=upload_headers())


@router.get(THEME_UPLOAD_PATH + "/{asset_id}")
async def plugin_theme_upload_read(plugin_id: str, asset_id: str):
    data, media_type = await run(get_host().read_theme_upload, plugin_id, asset_id)
    return Response(data, media_type=media_type, headers=upload_headers())


@router.delete(THEME_UPLOAD_PATH + "/{asset_id}")
async def plugin_theme_upload_delete(plugin_id: str, asset_id: str, force: bool = False):
    result = await run(get_host().delete_theme_upload, plugin_id, asset_id, force)
    return JSONResponse(result, status_code=409 if "references" in result else 200, headers=upload_headers())


@router.post("/api/plugins/{plugin_id}/theme/validate-css")
def validate_theme_styles(plugin_id: str, body: ThemeStyleDraft, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        package = get_host().get(plugin_id)
    except manager.PluginError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if not package.is_static_theme or body.palette_id not in package.theme_palettes:
        raise HTTPException(404, "找不到这套配色")
    if package.fingerprint != body.fingerprint:
        raise HTTPException(409, "主题已更新，请重新打开设置")
    try:
        result = theme_validator.compile_effects(package.theme_palettes, {body.palette_id: {
            "custom_css": body.css, "disable_package_styles": body.disable_package_styles, "textures": body.textures,
        }})[body.palette_id]
    except HandStyleError as exc:
        return {"ok": False, "diagnostic": {"line": exc.line, "message": str(exc)}}
    except ValueError:
        return {"ok": False, "diagnostic": {"message": "有无法应用的质感设置，请重新选择。"}}
    return {"ok": True, **{key: result[key] for key in ("package_preview", "hand_preview", "assets")}}


@router.get("/api/plugins/registry")
async def official_registry(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run(get_host().registry, installer.DEFAULT_PLUGIN_REGISTRY_URL)


@router.post("/api/plugins/registry")
async def registry(body: RegistrySource, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run(get_host().registry, body.location.strip())


@router.post("/api/plugins/install", status_code=201)
async def install_external(body: ExternalSource | OfficialSource):
    if isinstance(body, OfficialSource):
        return await run(
            get_host().external,
            "registry",
            installer.DEFAULT_PLUGIN_REGISTRY_URL,
            body.plugin_id,
            expected_sha256=body.sha256,
        )
    return await run(
        get_host().external, body.kind, body.location.strip(), body.plugin_id
    )


@router.post("/api/plugins/{plugin_id}/update")
async def update_external(plugin_id: str):
    return await run(get_host().external, None, None, plugin_id, update=True)


@router.get("/api/plugins/dreaming-route")
def dreaming_route(response: Response):
    # Settings UI only needs locality. Never expose endpoint URLs or credentials.
    response.headers["Cache-Control"] = "no-store"
    _, kind = aux_llm.primary_route()
    return {"kind": kind}


@router.get("/api/plugins/{plugin_id}")
async def detail(plugin_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    service = get_host()
    try:
        return service.public(service.get(plugin_id), detail=True)
    except manager.PluginError as exc:
        raise HTTPException(exc.status, str(exc)) from None


DOC_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


@router.get("/api/plugins/{plugin_id}/docs")
async def plugin_docs(
    plugin_id: str, topic: str | None = None, path: str | None = None
):
    data = await run(get_host().read_doc, plugin_id, topic, path)
    return JSONResponse(data, headers=DOC_HEADERS)


@router.get("/api/plugins/{plugin_id}/docs/assets/{asset_path:path}")
async def plugin_doc_asset(plugin_id: str, asset_path: str):
    # ASGI has already URL-decoded the path used to look up the package file.
    data, media_type = await run(get_host().read_doc_asset, plugin_id, asset_path)
    return Response(
        data,
        media_type=media_type,
        headers={**DOC_HEADERS, "Content-Disposition": "inline"},
    )


WORKBENCH_ASSET_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


@router.get("/api/plugins/{plugin_id}/ui/{asset_path:path}")
async def plugin_workbench_asset(
    plugin_id: str, asset_path: str, fingerprint: str | None = None
):
    data, media_type = await run(
        get_host().read_workbench_asset, plugin_id, asset_path, fingerprint
    )
    return Response(data, media_type=media_type, headers=WORKBENCH_ASSET_HEADERS)


@router.patch("/api/plugins/{plugin_id}/config")
async def configure(plugin_id: str, body: ConfigPatch):
    return await run(get_host().configure, plugin_id, body.config, body.clear_secrets)


@router.patch("/api/plugins/{plugin_id}/preferences")
async def update_preferences(plugin_id: str, body: HostPreferencesPatch):
    patch = body.model_dump(exclude_none=True)
    return await run(get_host().update_host_preferences, plugin_id, patch)


@router.post("/api/plugins/{plugin_id}/enable")
async def enable(plugin_id: str, body: TrustConfirmation | None = None):
    return await run(
        get_host().enable,
        plugin_id,
        True,
        body.fingerprint if body else None,
        confirm=True,
    )


@router.post("/api/plugins/{plugin_id}/disable")
async def disable(plugin_id: str):
    return await run(get_host().enable, plugin_id, False)


@router.post("/api/plugins/{plugin_id}/install", status_code=201)
async def install(plugin_id: str):
    return await run(get_host().install_builtin, plugin_id)


@router.post("/api/plugins/{plugin_id}/reload")
async def reload_plugin(plugin_id: str):
    return await run(get_host().reload, plugin_id)


@router.delete("/api/plugins/{plugin_id}", status_code=204)
async def uninstall(plugin_id: str, purge_uploads: bool = True):
    await run(get_host().uninstall, plugin_id, purge_uploads=purge_uploads)


@router.post("/api/plugins/{plugin_id}/actions/{action}")
async def action(plugin_id: str, action: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run(get_host().action, plugin_id, action)


@router.post("/api/plugins/{plugin_id}/views/{view_id}/render")
async def render_plugin_view(
    plugin_id: str,
    view_id: str,
    body: ViewRenderRequest | None = None,
    response: Response = None,
):
    import json
    from datetime import datetime

    from backend.core import events as core_events
    from backend.core import storage

    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    req = body or ViewRenderRequest()
    payload = await run(
        get_host().render_view,
        plugin_id,
        view_id,
        req.params,
        theme=req.theme,
        viewport=req.viewport,
        surface=req.surface,
        locale=req.locale,
        allow_disabled=req.allow_disabled,
    )
    if req.pin_to_chat:
        now = datetime.now().isoformat(timespec="seconds")
        summary = (
            payload.get("fallback_markdown")
            or f"已打开插件看板「{payload.get('title') or view_id}」"
        )
        with storage.database() as db:
            cur = db.execute(
                """INSERT INTO messages(content, reply, created_at, archived, system_record, ui_cards)
                   VALUES ('', ?, ?, 0, 1, ?)""",
                (
                    summary[:400],
                    now,
                    json.dumps([payload], ensure_ascii=False),
                ),
            )
            mid = int(cur.lastrowid)
            turn = storage.fetch_turn(db, mid)
        core_events.publish("sync")
        return {"view": payload, "turn": turn}
    return {"view": payload}


def webhook_token(request: Request) -> bytes:
    authorization = request.headers.getlist("authorization")
    if authorization:
        if len(authorization) == 1:
            scheme, _, token = authorization[0].partition(" ")
            if scheme.lower() == "bearer":
                return token.encode("latin-1")
        return b""
    tokens = request.headers.getlist("x-plugin-token")
    return tokens[0].encode("latin-1") if len(tokens) == 1 else b""


def require_webhook_auth(authenticated: bool) -> None:
    if not authenticated:
        raise HTTPException(
            401, "Webhook 凭证无效", headers={"WWW-Authenticate": "Bearer"}
        )


async def read_webhook_body(request: Request, limit: int, *, label="Webhook") -> bytes:
    length = request.headers.get("content-length", "").lstrip("0")
    if (
        length.isascii()
        and length.isdecimal()
        and (len(length) > len(str(limit)) or int(length) > limit)
    ):
        raise HTTPException(413, f"{label}请求体过大")
    body = bytearray()
    try:
        async with asyncio.timeout(WEBHOOK_BODY_TIMEOUT):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, f"{label}请求体过大")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, f"{label}请求体读取超时") from None
    except ClientDisconnect:
        raise HTTPException(400, f"{label}请求未完整接收") from None
    return bytes(body)


async def receive_webhook(service, plugin_id, endpoint, request):
    package, spec = service.get_webhook(plugin_id, endpoint)
    instance = package.instance
    secret_values = package.secrets
    expected = service.webhook_secret(package, spec)
    provided = webhook_token(request)
    authenticated = hmac.compare_digest(provided, expected.encode())
    limit = (
        spec.get("rate_limit_per_min", WEBHOOK_DEFAULT_RATE)
        if authenticated
        else WEBHOOK_DEFAULT_RATE
    )
    retry_after = service.reserve_webhook(
        plugin_id, endpoint, limit, authenticated=authenticated
    )
    if retry_after:
        raise HTTPException(
            429, "Webhook 请求过于频繁", headers={"Retry-After": str(retry_after)}
        )
    require_webhook_auth(authenticated)

    reader = asyncio.create_task(
        read_webhook_body(
            request, spec.get("max_body_bytes", WEBHOOK_DEFAULT_BODY_BYTES)
        )
    )
    with service.track_call(package, reader):
        body = await reader
    # Reading the body yields control to plugin management operations.
    current, _ = service.get_webhook(plugin_id, endpoint)
    if current is not package or current.instance is not instance:
        raise manager.PluginError("插件已停用或重载", 409)
    if package.secrets is not secret_values:
        expected = service.webhook_secret(package, spec)
        require_webhook_auth(hmac.compare_digest(provided, expected.encode()))

    data = WebhookRequest(
        endpoint=endpoint,
        method=request.method,
        query_params=dict(request.query_params),
        headers_subset={
            key: request.headers[key]
            for key in WEBHOOK_HEADERS
            if key in request.headers
        },
        body_bytes=body,
        client_ip=request.client.host if request.client else None,
    )

    async def dispatch():
        result = await getattr(instance, spec["handler"])(data)
        return JSONResponse(
            redact_data(result, extra=(expected,)),
            headers={"Cache-Control": "no-store"},
        )

    response = await service.perform(package, instance, dispatch)
    if package.failures < manager.FAILURE_LIMIT:
        service.note_result(package, True)
    return response


@router.post(WEBHOOK_PATH)
async def webhook(plugin_id: str, endpoint: str, request: Request):
    return await run(receive_webhook, get_host(), plugin_id, endpoint, request)


@router.post(INTERNAL_PLUGIN_PATH)
async def internal_mcp(request: Request):
    from backend.agent import delivery, reply_sanitizer
    from backend.agent.tools import GLOBAL_TASK_TOOLS, execute_tool
    from backend.core import event_analysis, storage
    from backend.knowledge import skills
    from backend.runtime.adapters.process import wait_or_cancel
    from backend.runtime.app_mcp import _write_delivery_event, lookup_grant, worker_tool
    from backend.safety.broker import get_approval_broker
    from backend.safety.policy import SafetyContext, safety_context

    if (
        not request.client
        or request.client.host not in {"127.0.0.1", "::1"}
        or has_proxy_headers(request)
    ):
        raise HTTPException(403, "仅允许本机回环调用")
    provided = request.headers.get("x-pa-safety-secret", "")
    expected = get_approval_broker().hook_secret
    grant = lookup_grant(provided)
    if grant is None and not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(403, "内部秘钥校验失败")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "无效的 MCP 请求") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "无效的 MCP 请求")
    operation = body.get("operation")
    request_id = body.get("request_id")
    event_grant = grant is not None and provided.startswith("event:")
    if event_grant:
        ctx, _ = grant
        name = body.get("name")
        if (operation != "main_task" or body.get("message_id") != ctx["turn"]["id"]
                or not isinstance(name, str) or name not in ctx["event_tools"]):
            raise HTTPException(403, "事件工具未授权")
        if name == "present_options" and not isinstance(request_id, str):
            raise HTTPException(400, "无效的 MCP 调用 ID")
    elif grant is not None:
        turn, lead = grant
        if grant is not lookup_grant(provided):
            raise HTTPException(403, "工具授权已失效")
        if lead is not None:
            if (
                operation != "owner_tool" or not isinstance(body.get("name"), str)
                or not isinstance(body.get("arguments"), dict)
                or not isinstance(body.get("call_id"), str)
                or not lead.access.active() or lead.cancel.is_set() or lead.closed.is_set()
            ):
                raise HTTPException(403, "项目工具未授权")
            try:
                return await wait_or_cancel(
                    lead.invoke(body["name"], body["arguments"], body["call_id"]), lead.closed
                )
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise HTTPException(409, "项目运行已停止") from None
        if operation == "discover":
            return {"schemas": [s for s in get_host().schemas() if worker_tool(s["function"]["name"])]}
        if operation != "invoke" or not isinstance(body.get("name"), str) or not worker_tool(body["name"]):
            raise HTTPException(403, "执行任务不能使用此工具")
        body = {
            "name": body["name"], "arguments": body.get("arguments"),
            "message_id": turn.get("id"), "subtask_id": turn.get("subtask_id"),
            "attempt": turn.get("attempt"),
        }
    if operation == "main_task":
        execution = getattr(request.app.state, "chat_execution", None)
        name, args = body.get("name"), body.get("arguments")
        mid, known = body.get("message_id"), body.get("known_tasks")
        if (
            not execution or not execution.safety or execution.cancel_token.is_cancelled
            or type(mid) is not int or mid not in (execution.root_message_id, execution.reply_message_id)
            or not isinstance(name, str)
            or not isinstance(args, dict) or not isinstance(known, list)
            or not all(type(tid) is int for tid in known)
        ):
            raise HTTPException(403, "当前主会话没有此任务操作权限")

        def is_plugin_event():
            with storage.database() as db:
                return any(event_analysis.is_event_turn(db, turn_id)
                           for turn_id in {execution.root_message_id, execution.reply_message_id})

        plugin_event = await asyncio.to_thread(is_plugin_event)
        if (execution.cancel_token.is_cancelled or execution is not getattr(request.app.state, "chat_execution", None)
                or (event_grant and (not plugin_event or grant is not lookup_grant(provided)))
                or name not in (event_analysis.EVENT_TOOLS if plugin_event else GLOBAL_TASK_TOOLS)):
            raise HTTPException(403, "当前主会话没有此任务操作权限")
        turn = {
            "id": execution.reply_message_id, "_trust_turn_id": execution.root_message_id,
            "_tool_call_id": body.get("call_id"),
            "_known_tasks": set(known),
            **({"_plugin_event": True} if plugin_event else {}),
        }

        if event_grant and name == "present_options":
            args = redact_data(args)

        def run_tool():
            started = time.monotonic()
            with safety_context(execution.safety):
                ok, result, summary, subtask = execute_tool(name, args, turn)
            if event_grant and name == "present_options" and ok and (card := result.get("decision")):
                body = reply_sanitizer.sanitize_reply(result.get("body") or result.get("lead") or "")
                record = {
                    "id": request_id, "kind": "tool", "name": name, "arguments": args,
                    "ok": True, "summary": summary, "decision": card, "body": body,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }

                def write_event(mid):
                    if (execution.cancel_token.is_cancelled or grant is not lookup_grant(provided)
                            or execution is not getattr(request.app.state, "chat_execution", None)):
                        raise ValueError("事件工具授权已失效")
                    _write_delivery_event(ctx.get("events_file", ""), record, mid)

                result = delivery.deliver(turn["id"], card, body, write_event=write_event)
                if not result["ok"]:
                    summary = result["error"]
            return {"result": result, "summary": summary, "subtask": subtask}

        return await asyncio.to_thread(run_tool)
    if operation == "routing_snapshot":
        return runtime_registry.routing_snapshot()
    if operation == "read_skill":
        try:
            item = await asyncio.to_thread(skills.read_skill, body.get("slug"))
        except HTTPException as exc:
            return {"ok": False, "error": str(exc.detail), "status": exc.status_code}
        return {"ok": True, "skill": item}

    service = get_host()
    if operation == "discover":
        return {"schemas": service.schemas()}
    name, args = body.get("name"), body.get("arguments")
    if (
        operation != "invoke"
        or not isinstance(name, str)
        or not isinstance(args, dict)
    ):
        raise HTTPException(400, "无效的 MCP 调用")
    if not service.binding(name):
        return {"ok": False, "error": "插件工具已停用或不存在"}
    args = redact_data(args)
    subtask_id = body.get("subtask_id")
    attempt = body.get("attempt")
    message_id = body.get("message_id")
    if type(subtask_id) is int and type(attempt) is int:
        ctx = SafetyContext(
            scope_type="subtask",
            subtask_id=subtask_id,
            subtask_attempt=attempt,
            message_id=message_id,
            session_key=f"subtask:{subtask_id}",
            turn_key=f"subtask:{subtask_id}:{attempt}",
        )
    else:
        ctx = SafetyContext(
            scope_type="main_chat",
            message_id=message_id,
            session_key="main",
            turn_key=f"msg:{message_id}",
        )
    execution = getattr(request.app.state, "chat_execution", None)
    if execution and ctx.scope_type == "main_chat" and message_id in (
        execution.root_message_id, execution.reply_message_id,
    ):
        message_id = ctx.message_id = execution.reply_message_id
        ctx.turn_key = f"msg:{execution.root_message_id}"
        ctx.cancel_token = execution.cancel_token
        ctx.emit_event = execution.emit
        if execution.safety and not execution.cancel_token.is_cancelled:
            ctx.user_message_id = execution.safety.user_message_id
    if "continue_with" in args and not (
        execution and ctx.scope_type == "main_chat" and ctx.emit_event and not execution.cancel_token.is_cancelled
    ) and "continuation:signal" in service.binding(name)[0].manifest["permissions"]:
        raise HTTPException(403, "请在当前主会话中安排后续动作")
    bridge_turn = {"id": message_id} if type(message_id) is int else {}
    if type(body.get("trust_turn_id")) is int:
        bridge_turn["_trust_turn_id"] = body["trust_turn_id"]
    if execution and ctx.scope_type == "main_chat" and ctx.emit_event:
        bridge_turn["_trust_turn_id"] = execution.root_message_id
    try:
        with safety_context(ctx):
            _, result, _, _ = await asyncio.to_thread(
                execute_tool, name, args, bridge_turn, plugin_only=True, model_facing=True
            )
    finally:
        if execution and ctx.scope_type == "main_chat" and ctx.emit_event and execution.steer_hook:
            execution.steer_hook.notify()
    return result
