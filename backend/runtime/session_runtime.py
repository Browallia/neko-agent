"""One round protocol for all host sessions, including isolated analysis."""

import asyncio
import re
from collections.abc import Callable
from contextlib import aclosing, closing
from dataclasses import dataclass, field, replace

import httpx

from backend.agent import cli_chat, reply_sanitizer
from backend.core import storage, telemetry
from backend.core.storage import count_tokens
from backend.runtime import budget_guard, codex_deepseek
from backend.runtime.adapters import RuntimeFailure, RuntimeTurn, get_adapter
from backend.runtime.adapters.process import run_async_stream
from backend.runtime.provider_registry import registry as runtime_registry
from backend.runtime.web_routing import prepare_turn, stream_with_web
from backend.runtime.web_tools import WEB_TOOLS

_PROTOCOL = re.compile(r"<think|<closeout|```\s*(?:decision|options)", re.IGNORECASE)
_MARKERS = ("<think", "<closeout", "```decision", "```options")


def _split_marker_tail(text):
    # Only hold the short suffix that can still become an internal protocol marker.
    for size in range(min(16, len(text)), 0, -1):
        if text[-size] not in "<`":
            continue
        tail = re.sub(r"^```\s*", "```", text[-size:].lower())
        if any(marker.startswith(tail) for marker in _MARKERS):
            return text[:-size], text[-size:]
    return text, ""


@dataclass(frozen=True)
class SessionScope:
    owner_key: str
    messages: list[dict]
    tools: list[dict] | None
    tool_provider: dict | None = None
    workdir: str | None = None
    grant: str = field(default="", repr=False)
    require_session: bool = False
    budget_scope: str = "continuation"
    on_usage: Callable | None = None


def is_native(provider):
    return provider in ("agy", "codex", "claude", "copilot", "dsh") or runtime_registry.is_profile(provider)


def stream_session(
    scope: SessionScope, provider, model, effort="", *, adapter_for=get_adapter,
    prefix_hash="", session_state=None, images=(), web_settings=None, steer_hook=None,
    allow_tools=True, native_prompt=None, budget_pipeline=None, budget_execution=None,
    memory_retry=False, trust_turn_id=None, ref_context=None, isolated=False,
):
    messages, tools = scope.messages, scope.tools
    telemetry.prompt(messages, tools)

    async def reserve(prepared_messages, checkpoint):
        if budget_pipeline:
            return await asyncio.to_thread(
                budget_guard.reserve_api_call, scope.budget_scope, provider, model, prepared_messages,
                pipeline=budget_pipeline, execution=budget_execution, checkpoint=checkpoint,
            )
        return None

    if is_native(provider):
        async def reserve_bridge(prepared_messages):
            return await reserve(prepared_messages, [])

        metered = bool(budget_pipeline and provider == "codex" and model in codex_deepseek.MODELS)
        if isolated:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="event-") as cwd:
                yield from cli_chat.stream(
                    provider, model, messages, None, effort,
                    allow_tools=False, isolated_cwd=cwd,
                    **({"metered_request": reserve_bridge} if metered else {}),
                )
            return
        yield from cli_chat.stream(
            provider, model, messages, tools, effort,
            prefix_hash=prefix_hash, session_state=session_state, images=images, web_settings=web_settings,
            mcp_turn_ctx=scope.tool_provider, scope=scope,
            steer_hook=steer_hook, native_prompt=native_prompt,
            allow_tools=allow_tools, memory_retry=memory_retry, trust_turn_id=trust_turn_id,
            ref_context=ref_context,
            **({"metered_request": reserve_bridge} if metered else {}),
        )
        return

    adapter = adapter_for(provider)
    if adapter is None:
        raise RuntimeFailure(f"不支持的执行器：{provider}")
    if not allow_tools:
        tools = None
    if not allow_tools or memory_retry:
        web_settings = None
    descriptor = runtime_registry.get_descriptor(provider)
    if descriptor and not descriptor.capabilities.supports_tools:
        tools = None
    turn = RuntimeTurn(provider_protocol=descriptor.protocol if descriptor else "", messages=messages, model=model, tools=tools, effort=effort, provider_id=provider, timeout=60, images=images)
    schemas = tools

    def prepare(request, backend):
        nonlocal schemas
        if backend in ("native", "hybrid") and trust_turn_id:
            storage.mark_turn_tainted(trust_turn_id, "native:web_available")
        request = prepare_turn(request, backend)
        schemas = tools if backend == "builtin" else [
            tool for tool in tools or [] if tool["function"]["name"] not in WEB_TOOLS
        ]
        guidance = request.system_prompt
        prepared = [msg for msg in messages if msg.get("role") != "system"]
        prepared.insert(0, {"role": "system", "content": guidance})
        return replace(request, messages=prepared, tools=schemas or None, web_mcp=False)

    async def stream_metered(prepared, cancel):
        reservation = await reserve(prepared.messages, messages)
        round_tokens = None
        round_usage = {}
        output = []
        try:
            async with aclosing(adapter.stream(prepared, cancel)) as events:
                async for event in events:
                    if event.kind == "usage":
                        round_tokens = (round_tokens or 0) + event.value
                        for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                            if type(value := event.meta.get(key)) is int:
                                round_usage[key] = round_usage.get(key, 0) + value
                    elif event.kind == "delta":
                        output.append(event.value)
                    yield event
        finally:
            if reservation is not None:
                await asyncio.to_thread(
                    budget_guard.settle_call, reservation, round_tokens, "".join(output), usage=round_usage,
                )

    def stream(cancel):
        run = stream_metered if budget_pipeline else adapter.stream
        if web_settings is None:
            return run(turn, cancel)
        return stream_with_web(adapter, turn, web_settings, cancel, prepare=prepare, run=run)

    async def connect(cancel):
        # Only a failed connection establishment before the first event is
        # replayable. Never repeat a partial stream or a native tool turn.
        received = False
        for attempt in range(2):
            try:
                async with aclosing(stream(cancel)) as source:
                    async for event in source:
                        received = True
                        yield event
                return
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if attempt or received or cancel.is_set():
                    raise
                await asyncio.sleep(0.25)

    chunks = []
    buffered = []
    prefix_size = 0
    tail = ""
    streamed = False
    held = False
    calls = []
    reported = None
    reason = None
    try:
        with closing(run_async_stream(connect)) as events:
            for event in events:
                if event.kind == "delta":
                    if event.meta.get("phase") in ("analysis", "commentary", "reasoning"):
                        continue
                    chunk = event.value
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    if held or calls:
                        continue
                    # Do not commit to live output based on whitespace or a partial marker.
                    if not streamed:
                        buffered.append(chunk)
                        prefix_size += len(chunk.strip())
                        if prefix_size < 40:
                            continue
                        chunk = "".join(buffered)
                        buffered.clear()
                        if reply_sanitizer.sanitize_reply(chunk) != chunk.strip():
                            held = True
                            continue
                    chunk = tail + chunk
                    if _PROTOCOL.search(chunk):
                        held = True
                        continue
                    chunk, tail = _split_marker_tail(chunk)
                    if chunk:
                        streamed = True
                        yield {"delta": chunk, "live": True}
                elif event.kind == "replace_text":
                    chunks[:] = [event.value]
                    held = True
                elif event.kind == "step" and isinstance(event.value, dict):
                    title = event.value.get("title")
                    hidden = event.value.get("kind") in ("thinking", "reasoning", "plan")
                    if not hidden and isinstance(title, str) and title:
                        step = {"title": title}
                        if scope.budget_scope == "lead":
                            step["kind"] = event.value.get("kind")
                        yield {"step": step}
                elif event.kind == "tool_calls":
                    calls = event.value
                elif event.kind == "usage":
                    reported = event.value
                    telemetry.usage(event.meta)
                    if scope.on_usage:
                        scope.on_usage(reported, event.meta)
                elif event.kind == "done":
                    reason = event.meta.get("finish_reason")
    finally:
        inputs = [msg["content"] for msg in messages if isinstance(msg.get("content"), str)]
        tool_texts = [
            str(msg["tool_calls"]) for msg in messages if msg.get("tool_calls")
        ] + [str(call["function"]) for call in calls]
        count_tokens(provider, reported, *inputs, *tool_texts, "".join(chunks))
    tool_errors = []
    if not allow_tools:
        calls = []
    if provider != "ollama" and web_settings is not None:
        allowed = {tool["function"]["name"] for tool in schemas or []}
        calls = [
            call for call in calls
            if (name := (call.get("function") or {}).get("name")) not in WEB_TOOLS or name in allowed
        ]
    if descriptor:
        allowed = {tool['function']['name'] for tool in schemas or []}
        calls = [call for call in calls if (call.get('function') or {}).get('name') in allowed]
    if provider == "ollama":
        allowed = {tool["function"]["name"] for tool in schemas or []}
        cards = [call for call in calls if call["function"]["name"] == "present_options"]
        if cards and "present_options" in allowed:
            calls = cards[:1]
        valid_calls = []
        for idx, call in enumerate(calls):
            name = (call.get("function") or {}).get("name") or ""
            if name in allowed:
                valid_calls.append(call)
            else:
                tool_errors.append(
                    {
                        "id": call.get("id") or f"ollama_err_{idx}",
                        "name": name,
                        "error": f"Unavailable tool: {name}. Use only listed tools.",
                    }
                )
        calls = valid_calls
    content = "".join(chunks)
    if streamed and tail and not held and not calls:
        yield {"delta": tail, "live": True}
    if streamed and held:
        yield {"round_reset": True}
        streamed = False
    if not calls and not tool_errors:
        from backend.runtime.closeout import extract_closeout

        content = re.sub(r"(?is)<think(?:\s[^>]*)?>.*?(?:</think>|$)", "", content)
        closeout, visible = extract_closeout(content)
        content = visible or (closeout or {}).get("answer", "")
        content = reply_sanitizer.sanitize_reply(content)
        if content and not streamed and not re.search(r"```\s*(?:decision|options)", content, re.IGNORECASE):
            yield {"delta": content}
    yield {
        "round_end": {
            "content": content,
            "streamed": streamed,
            "tool_calls": calls,
            "tool_errors": tool_errors,
            "finish_reason": reason,
        }
    }
