"""Opt-in in-memory STT proxy; never accepts a destination from a recording request."""

import asyncio
import json
import socket
from contextlib import AsyncExitStack
from itertools import islice, zip_longest

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect

from backend.core import config, storage
from backend.core.public_network import is_public_address
from backend.plugins.secrets import redact as redact_plugin_secrets
from backend.safety.secret_detector import redact_secrets

router = APIRouter()
PATH = "/api/voice/transcribe"
AUDIO_BYTES = 8 * 1024 * 1024
BODY_BYTES = 9 * 1024 * 1024
RESPONSE_BYTES = 64 * 1024
UPSTREAM_TIMEOUT = 20
CONNECT_TIMEOUT = 4
MAX_CONNECT_ATTEMPTS = 3
MIME = {
    b"audio/webm": "webm",
    b"audio/mp4": "mp4",
    b"audio/mpeg": "mp3",
    b"audio/ogg": "ogg",
    b"audio/wav": "wav",
}
FAILURE = "语音转文字暂时没连上，请稍后再试，或直接打字。"
INVALID = "请上传一段支持格式的非空录音。"
BAD_DESTINATION = "语音服务需使用有效的公网 HTTPS 或本机地址"


async def _audio(request):
    mime, options = parse_options_header(request.headers.get("content-type"))
    boundary = options.get(b"boundary", b"")
    if (
        mime != b"multipart/form-data"
        or not 0 < len(boundary) <= 70
        or not boundary.isascii()
    ):
        raise HTTPException(400, INVALID)

    data = bytearray()
    name, value = bytearray(), bytearray()
    headers = {}
    parts = header_size = body_size = 0
    file_type = b""
    complete = False

    def part_begin():
        nonlocal parts
        parts += 1
        if parts != 1:
            raise HTTPException(400, INVALID)

    def append_header(buffer, chunk, start, end):
        nonlocal header_size
        header_size += end - start
        if header_size > 4096:
            raise HTTPException(400, INVALID)
        buffer.extend(chunk[start:end])

    def header_end():
        key = bytes(name).lower()
        if key in headers:
            raise HTTPException(400, INVALID)
        headers[key] = bytes(value)
        name.clear()
        value.clear()

    def headers_finished():
        nonlocal file_type
        kind, attrs = parse_options_header(headers.get(b"content-disposition"))
        file_type, _ = parse_options_header(headers.get(b"content-type"))
        if (
            kind != b"form-data"
            or attrs.get(b"name") != b"audio"
            or not attrs.get(b"filename")
            or file_type not in MIME
            or b"content-transfer-encoding" in headers
        ):
            raise HTTPException(400, INVALID)

    def part_data(chunk, start, end):
        if len(data) + end - start > AUDIO_BYTES:
            raise HTTPException(413, "录音不能超过 8 MiB。")
        data.extend(chunk[start:end])

    def done():
        nonlocal complete
        complete = True

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": part_begin,
            "on_header_field": lambda *args: append_header(name, *args),
            "on_header_value": lambda *args: append_header(value, *args),
            "on_header_end": header_end,
            "on_headers_finished": headers_finished,
            "on_part_data": part_data,
            "on_end": done,
        },
    )
    try:
        async with asyncio.timeout(15):
            length = int(request.headers["content-length"])
            async for chunk in request.stream():
                body_size += len(chunk)
                if body_size > BODY_BYTES:
                    raise HTTPException(413, "上传请求过大")
                if body_size > length:
                    raise HTTPException(400, INVALID)
                parser.write(chunk)
    except (MultipartParseError, ClientDisconnect, ValueError):
        raise HTTPException(400, INVALID) from None
    except TimeoutError:
        raise HTTPException(408, "录音上传超时，请重试。") from None
    if not complete or body_size != length or not data:
        raise HTTPException(400, INVALID)
    return bytes(data), file_type


async def _destination(endpoint):
    url = httpx.URL(endpoint + "/audio/transcriptions")
    host = url.raw_host.decode("ascii")
    if host in config.STT_LOOPBACK:
        # Deliberately don't resolve localhost through the host's DNS policy.
        addresses = ["127.0.0.1" if host == "localhost" else host]
    else:
        answers = await asyncio.get_running_loop().getaddrinfo(
            host,
            url.port or 443,
            type=socket.SOCK_STREAM,
        )
        unique = dict.fromkeys(row[4][0] for row in answers)
        if not unique or not all(is_public_address(address) for address in unique):
            raise HTTPException(400, BAD_DESTINATION)
        # Prefer IPv4, but give both families a chance within the retry budget.
        v4 = (address for address in unique if ":" not in address)
        v6 = (address for address in unique if ":" in address)
        addresses = islice(
            (address for pair in zip_longest(v4, v6) for address in pair if address),
            MAX_CONNECT_ATTEMPTS,
        )
    return (
        [url.copy_with(host=address) for address in addresses],
        url.netloc.decode("ascii"),
        host,
    )


def _settings():
    with storage.readonly_database() as db:
        saved = dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key IN ('stt_base_url','stt_model')"
            )
        )
    return config.STT_DEFAULTS | saved


def _upstream_client():
    return httpx.AsyncClient(
        timeout=httpx.Timeout(UPSTREAM_TIMEOUT, connect=CONNECT_TIMEOUT),
        trust_env=False,
        follow_redirects=False,
    )


async def _transcribe(endpoint, model, key, data, mime):
    try:
        async with asyncio.timeout(UPSTREAM_TIMEOUT):
            urls, authority, sni = await _destination(endpoint)
            headers = {
                "Host": authority,
                "Accept-Encoding": "identity",
                "Accept": "application/json",
            }
            if key:
                headers["Authorization"] = f"Bearer {key}"
            files = {"file": (f"recording.{MIME[mime]}", data, mime.decode("ascii"))}
            async with _upstream_client() as client, AsyncExitStack() as stack:
                for index, url in enumerate(urls, 1):
                    try:
                        upstream = await stack.enter_async_context(
                            client.stream(
                                "POST",
                                url,
                                headers=headers,
                                extensions={"sni_hostname": sni},
                                data={"model": model},
                                files=files,
                            )
                        )
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        # Retry only connection failures, never a submitted recording.
                        if index == len(urls):
                            raise
                    else:
                        break
                upstream.raise_for_status()
                if (
                    upstream.headers.get("content-encoding", "identity").lower()
                    != "identity"
                ):
                    raise ValueError
                raw = bytearray()
                async for chunk in upstream.aiter_raw():
                    if len(raw) + len(chunk) > RESPONSE_BYTES:
                        raise ValueError
                    raw.extend(chunk)
        payload = json.loads(raw)
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            raise ValueError
    except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL, RecursionError):
        raise HTTPException(502, FAILURE) from None
    return redact_secrets(
        redact_plugin_secrets(text, extra=(key,) if key else ())
    ).strip()[:1800]


@router.post(PATH)
async def transcribe(request: Request, response: Response):
    if not request.app.state.authorize_update(request) and not getattr(
        request.state, "device_id", None
    ):
        raise HTTPException(403, "语音转写需要主机或已配对设备访问")
    response.headers["Cache-Control"] = "no-store"
    settings = await asyncio.to_thread(_settings)
    if not settings["stt_base_url"].strip():
        return {
            "enabled": False,
            "text": "",
            "message": "尚未启用语音转写，可使用手机键盘听写。",
        }
    try:
        endpoint = config.validate_stt_endpoint(settings["stt_base_url"])
    except ValueError as exc:
        raise HTTPException(400, BAD_DESTINATION) from exc
    # No queue of uploaded audio in RAM. Limit both receipt and upstream work.
    if getattr(request.app.state, "voice_active", 0) >= 2:
        raise HTTPException(429, "语音转写正忙，请稍后重试。")
    request.app.state.voice_active = getattr(request.app.state, "voice_active", 0) + 1
    try:
        try:
            key = await asyncio.to_thread(config.stt_api_key)
        except (OSError, ValueError):
            raise HTTPException(502, FAILURE) from None
        data, mime = await _audio(request)
        text = await _transcribe(
            endpoint, settings["stt_model"] or "whisper-1", key, data, mime
        )
        return {"enabled": True, "text": text}
    finally:
        request.app.state.voice_active -= 1
