"""Dispatch an authenticated request to a live plugin without mounting stale routes."""

import asyncio
import codecs
import json
import re

import anyio
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.routing import Match

from backend.core import events
from backend.plugins.quotas import MAX_HTTP
from backend.plugins.secrets import redact_data
from backend.safety.secret_detector import redact_secret_fields, redact_secrets


async def dispatch(router, request, path, package=None, interactive=False):
    scope = dict(request.scope, path=path, root_path="", path_params={})
    partial = False
    for route in router.routes:
        match, child = route.matches(scope)
        if match == Match.PARTIAL:
            partial = True
        if match == Match.FULL and isinstance(route, APIRoute):
            scope.update(child)
            try:
                incoming = Request(scope, request.receive)
                handler = route.get_route_handler()
                if (package and request.method == "POST" and "runtime:owner" in package.manifest["permissions"]
                        and _is_json_media(_media_type(request.headers))):
                    from backend.runtime import session_input

                    try:
                        fields = await incoming.json()
                    except (ValueError, UnicodeError):
                        fields = None
                    if isinstance(fields, dict) and path.rstrip("/") == "/projects" and "goal" in fields:
                        with session_input.incoming(package, fields, (), source="create"):
                            return await handler(incoming)
                    if isinstance(fields, dict) and "request_id" in fields:
                        source = "user" if re.fullmatch(r"/projects/[^/]+/messages/?", path) else None
                        target = re.fullmatch(r"/projects/([^/]+)/tasks/([0-9]+)/cancel/?", path)
                        if target:
                            with session_input.incoming(package, fields, [target[1]], source="cancel",
                                                        reference=int(target[2])):
                                return await handler(incoming)
                        with session_input.incoming(package, fields, incoming.path_params.values(), source=source,
                                                    user_text=fields.get("text") if interactive else None):
                            return await handler(incoming)
                return await handler(incoming)
            except RequestValidationError:
                raise HTTPException(422, "插件请求参数无效") from None
    raise HTTPException(405 if partial else 404, "插件接口不存在或方法不匹配")


# Hold an unfinished credential across frames without buffering full SSE events.
_CREDENTIAL_TAIL = re.compile(
    r"(?i)(?<![a-z0-9_])(?:sk-|gh[posur]_|github_pat_|glpat-|AKIA|ASIA|xox[baprs]-|eyJ"
    r"|bearer[ \t]+|(?:password|api[_-]?key|secret|token)[ \t]*[:=][ \t]*)[a-z0-9._~+/=-]*\Z"
)


def _media_type(headers) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _is_json_media(media: str) -> bool:
    return media == "application/json" or media.endswith("+json")


def _is_text_media(media: str) -> bool:
    return (
        media.startswith("text/")
        or _is_json_media(media)
        or media
        in {
            "application/javascript",
            "application/xml",
            "application/xhtml+xml",
            "application/x-www-form-urlencoded",
            "image/svg+xml",
        }
        or media.endswith("+xml")
    )


async def _chunks(iterator, secrets):
    decoder = codecs.getincrementaldecoder("utf8")("replace")
    tail = ""
    total = 0
    try:
        async for chunk in iterator:
            total += len(chunk)
            if total > MAX_HTTP:
                raise ValueError("Plugin HTTP response too large")
            text = tail + (
                chunk if isinstance(chunk, str) else decoder.decode(bytes(chunk))
            )
            # A configured credential may be split at an arbitrary chunk boundary.
            text = redact_data(text, secrets)
            partial = _CREDENTIAL_TAIL.search(text)
            split = partial.start() if partial else len(text)
            for secret in secrets:
                for n in range(min(len(text), len(secret) - 1), 0, -1):
                    if text.endswith(secret[:n]):
                        split = min(split, len(text) - n)
                        break
            tail = text[split:]
            if split:
                yield redact_secrets(text[:split])
        tail += decoder.decode(b"", final=True)
        if tail:
            yield redact_secrets(redact_data(tail, secrets))
    finally:
        if close := getattr(iterator, "aclose", None):
            await close()


class ManagedStream(StreamingResponse):
    def __init__(self, service, package, instance, response):
        self.package = package
        self.instance = instance
        self.service = service
        self.text_stream = _is_text_media(_media_type(response.headers))
        body_iterator = (
            _chunks(response.body_iterator, tuple(package.secrets.values()))
            if self.text_stream
            else response.body_iterator
        )
        super().__init__(
            body_iterator,
            status_code=response.status_code,
            background=response.background,
        )
        self.raw_headers = [
            (k, v) for k, v in response.raw_headers if k.lower() != b"content-length"
        ]

    async def stream_response(self, send):
        if self.package.instance is not self.instance or events.is_shutting_down():
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        # Register before sending headers, but don't pull any body until ASGI
        # accepts the start frame. Unload can cancel the pump even at that await.
        headers_sent = asyncio.Event()

        async def pump():
            await headers_sent.wait()
            if self.package.instance is not self.instance or events.is_shutting_down():
                return
            try:
                total = 0
                async for chunk in self.body_iterator:
                    body = (
                        chunk.encode(self.charset)
                        if isinstance(chunk, str)
                        else bytes(chunk)
                    )
                    total += len(body)
                    if total > MAX_HTTP:
                        raise ValueError("Plugin HTTP response too large")
                    await send(
                        {
                            "type": "http.response.body",
                            "body": body,
                            "more_body": True,
                        }
                    )
            finally:
                if close := getattr(self.body_iterator, "aclose", None):
                    await close()

        task = asyncio.create_task(pump())
        self.package.active_streams.add(task)
        events.track_stream(task)
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            headers_sent.set()
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except ClientDisconnect:
                pass
            except OSError:
                return
            except Exception:
                self.service.note_result(self.package, False)
                raise
        finally:
            self.package.active_streams.discard(task)
            self.package.call_released.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await send({"type": "http.response.body", "body": b"", "more_body": False})


async def invoke(service, package, request, subpath, *, interactive=False):
    if (
        not package
        or not package.enabled
        or not package.instance
        or not package.router
        or package.missing()
    ):
        raise HTTPException(404, "插件未启用或不存在")
    instance = package.instance

    def sanitize(value):
        return redact_data(redact_secret_fields(value), package.secrets.values())

    runtime = getattr(getattr(instance, "ctx", None), "runtime", None)
    control = (request.method == "POST" and getattr(runtime, "supports_live_input", False)
               and re.fullmatch(r"projects/[^/]+/(messages|stop|pause|resume|messages/[^/]+/stop|tasks/\d+/cancel)/?", subpath))
    try:
        response = await service.perform(
            package, instance, dispatch, package.router, request, "/" + subpath, package, interactive,
            read_request=request.method in {"GET", "HEAD"},
            **({"control": True} if control else {}),
        )
    except StarletteHTTPException as exc:
        raise HTTPException(exc.status_code, sanitize(exc.detail)) from None
    response.raw_headers[:] = [
        (key, sanitize(value.decode("latin-1")).encode("latin-1", "replace"))
        for key, value in response.raw_headers
    ]
    media = _media_type(response.headers)
    if isinstance(response, FileResponse):
        if (await anyio.Path(response.path).stat()).st_size > MAX_HTTP:
            raise HTTPException(502, "插件响应过大")
        if not _is_text_media(media):
            # Keep Starlette's byte-range support for unmodified downloads.
            return response

        async def file_chunks():
            if request.method == "HEAD":
                return
            async with await anyio.open_file(response.path, "rb") as file:
                while chunk := await file.read(response.chunk_size):
                    yield chunk

        # Redaction can change byte offsets, length and validators.
        stream = StreamingResponse(
            file_chunks(),
            status_code=response.status_code,
            background=response.background,
        )
        stream.raw_headers = [
            (key, value)
            for key, value in response.raw_headers
            if key.lower()
            not in {b"accept-ranges", b"content-range", b"etag", b"last-modified"}
        ]
        return ManagedStream(service, package, instance, stream)
    if isinstance(response, StreamingResponse):
        return ManagedStream(service, package, instance, response)
    if response.body and len(response.body) > MAX_HTTP:
        raise HTTPException(502, "插件响应过大")
    if response.body:
        if _is_json_media(media):
            try:
                parsed = json.loads(response.body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                response.body = sanitize(
                    response.body.decode("utf-8", errors="replace")
                ).encode("utf-8")
            else:
                response.body = JSONResponse(sanitize(parsed)).body
            response.headers["content-length"] = str(len(response.body))
        elif _is_text_media(media):
            response.body = sanitize(
                response.body.decode("utf-8", errors="replace")
            ).encode("utf-8")
            response.headers["content-length"] = str(len(response.body))
    return response
