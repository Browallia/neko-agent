"""Per-execution Responses endpoint for native Codex using PA's DeepSeek account."""

import asyncio
import json
import secrets
import tempfile
from contextlib import asynccontextmanager

import httpx

from backend.core import config
from backend.runtime import budget_guard
from backend.runtime.adapters.openai_compat import _usage_event

MODELS = ("deepseek-chat", "deepseek-reasoner")


def content(value):
    if isinstance(value, str):
        return value
    if any(x["type"] not in ("input_text", "output_text", "text") for x in value):
        raise ValueError()
    return "".join(x["text"] for x in value)


def translate(body, model):
    messages = []
    if body.get("instructions"):
        messages.append(dict(role="system", content=body["instructions"]))
    for item in body["input"]:
        kind = item.get("type", "message")
        if kind == "message":
            role = item["role"]
            messages.append(
                dict(
                    role="system" if role == "developer" else role,
                    content=content(item["content"]),
                )
            )
        elif kind == "function_call":
            call = dict(
                id=item["call_id"],
                type="function",
                function=dict(name=item["name"], arguments=item["arguments"]),
            )
            if messages and "tool_calls" in messages[-1]:
                messages[-1]["tool_calls"].append(call)
            else:
                messages.append(dict(role="assistant", content=None, tool_calls=[call]))
        elif kind == "function_call_output":
            messages.append(
                dict(
                    role="tool",
                    tool_call_id=item["call_id"],
                    content=content(item["output"]),
                )
            )
        elif kind != "reasoning":
            raise ValueError()
    funcs = [
        dict(
            type="function",
            function={k: t[k] for k in ("name", "description", "parameters") if k in t},
        )
        for t in body.get("tools", [])
        if t["type"] == "function"
    ]
    data = dict(model=model, messages=messages, stream=False)
    if funcs:
        data["tools"] = funcs
    return data


def events(result):
    choice = result["choices"][0]
    if choice["finish_reason"] not in ("stop", "tool_calls"):
        raise ValueError()
    msg = choice["message"]
    out = []
    if msg.get("content"):
        out.append(
            dict(
                type="message",
                id="msg_" + secrets.token_hex(10),
                role="assistant",
                status="completed",
                content=[dict(type="output_text", text=msg["content"], annotations=[])],
            )
        )
    for call in msg.get("tool_calls") or []:
        out.append(
            dict(
                type="function_call",
                id="fc_" + secrets.token_hex(10),
                call_id=call["id"],
                name=call["function"]["name"],
                arguments=call["function"]["arguments"],
                status="completed",
            )
        )
    if not out:
        raise ValueError()
    rid = "resp_" + secrets.token_hex(10)
    yield dict(
        type="response.created", response=dict(id=rid, status="in_progress", output=[])
    )
    for i, item in enumerate(out):
        yield dict(
            type="response.output_item.added",
            output_index=i,
            item=dict(
                item,
                status="in_progress",
                **({"content": []} if item["type"] == "message" else {"arguments": ""}),
            ),
        )
        if item["type"] == "message":
            yield dict(
                type="response.output_text.delta",
                item_id=item["id"],
                output_index=i,
                content_index=0,
                delta=msg["content"],
            )
        yield dict(type="response.output_item.done", output_index=i, item=item)
    response = dict(id=rid, status="completed", output=out)
    usage = result.get("usage")
    if usage:
        response["usage"] = dict(
            input_tokens=usage["prompt_tokens"],
            output_tokens=usage["completion_tokens"],
            total_tokens=usage["total_tokens"],
        )
    yield dict(type="response.completed", response=response)


async def upstream(data, key):
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=180
    ) as client:
        response = await client.post(
            config.DEEPSEEK_BASE_URL + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json=data,
        )
        response.raise_for_status()
        return response.json()


async def respond(reader, model, token, key, allow_tools, *, metered_request=None):
    # Single request per connection. Only Codex's length-delimited JSON is accepted.
    async with asyncio.timeout(10):
        head = await reader.readuntil(b"\r\n\r\n")
        request, *lines = head.decode("latin1").strip().split("\r\n")
        headers = httpx.Headers([line.split(":", 1) for line in lines])
        if request != "POST /v1/responses HTTP/1.1" or not secrets.compare_digest(
            headers.get("authorization", "").strip(), "Bearer " + token
        ):
            raise ValueError()
        size = int(headers["content-length"])
        if "transfer-encoding" in headers or not 0 < size <= 32000000:
            raise ValueError()
        body = json.loads(await reader.readexactly(size))
        if body["model"] != model:
            raise ValueError()
    if any(
        isinstance(tool, dict) and str(tool.get("type", "")).startswith("web_search")
        for tool in body.get("tools", [])
    ):
        return (
            b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
            b'{"error":{"message":"Unsupported tool type: web_search"}}'
        )
    data = translate(body, model)
    # Only forward function schemas when the host mounted a tool channel for this turn.
    if not allow_tools:
        data.pop("tools", None)
    if key in json.dumps(data, ensure_ascii=False):
        raise ValueError()
    reservation = await metered_request(data["messages"]) if metered_request else None
    result = {}
    try:
        result = await upstream(data, key)
    finally:
        if reservation:
            usage = result.get("usage") or {}
            choices = result.get("choices") or []
            output = choices[0].get("message") if choices else None
            event = _usage_event(usage)
            await asyncio.to_thread(budget_guard.settle_call, reservation, event.value if event else None,
                                    json.dumps(output, ensure_ascii=False) if output else "",
                                    usage=event.meta if event else None)
    if not allow_tools and result["choices"][0]["message"].get("tool_calls"):
        raise ValueError()
    if key in json.dumps(result, ensure_ascii=False):
        raise ValueError()
    frames = []
    for i, event in enumerate(events(result)):
        event["sequence_number"] = i
        frames.append(
            "event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n"
        )
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
        + "".join(frames).encode()
    )


@asynccontextmanager
async def bridge(model, cmd, env, *, allow_tools, metered_request=None):
    key = config.DEEPSEEK_API_KEY
    if model not in MODELS or not key:
        raise ValueError("DeepSeek 模型或密钥不可用")
    config.validate_deepseek_endpoint()
    token = secrets.token_hex(32)
    pending = set()
    budget_error = None

    async def handle(reader, writer):
        nonlocal budget_error
        task = asyncio.current_task()
        pending.add(task)
        try:
            try:
                reply = await respond(reader, model, token, key, allow_tools, metered_request=metered_request)
            except budget_guard.BudgetExceeded as exc:
                budget_error = exc
                reply = b"HTTP/1.1 429 Too Many Requests\r\nConnection: close\r\n\r\n"
            except Exception:
                # Never forward upstream response bodies, headers or exception details.
                reply = b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\nDeepSeek request failed"
            writer.write(reply)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            pending.discard(task)

    with tempfile.TemporaryDirectory(prefix="pa-codex-") as home:
        async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            clean = {
                k: env[k]
                for k in ("HOME", "PATH", "LANG", "USER", "SHELL", "TZ", "NO_COLOR")
                if k in env
            }
            clean.update(CODEX_HOME=home, PA_LOOPBACK_TOKEN=token)
            settings = {
                "model_provider": "deepseek",
                "analytics.enabled": False,
                "feedback.enabled": False,
                "check_for_update_on_startup": False,
                "shell_environment_policy.exclude": ["PA_LOOPBACK_TOKEN"],
                "model_providers.deepseek.name": "DeepSeek",
                "model_providers.deepseek.base_url": f"http://127.0.0.1:{port}/v1",
                "model_providers.deepseek.env_key": "PA_LOOPBACK_TOKEN",
                "model_providers.deepseek.wire_api": "responses",
                "model_providers.deepseek.requires_openai_auth": False,
                "model_providers.deepseek.request_max_retries": 0,
                "model_providers.deepseek.stream_max_retries": 0,
            }
            for name, value in settings.items():
                cmd.extend(["-c", name + "=" + json.dumps(value)])
            try:
                yield clean
            except (OSError, ValueError):
                if budget_error is not None:
                    raise budget_error from None
                raise
            else:
                if budget_error is not None:
                    raise budget_error
            finally:
                server.close()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
