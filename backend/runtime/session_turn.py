"""Async consumer of the host round protocol for SDK sessions."""

import asyncio
import json
from contextlib import closing

import httpx

from backend.agent.compaction import context_window
from backend.core import config, storage
from backend.runtime import adapters, app_mcp, mcp_tools
from backend.runtime.adapters.base import RunnerResult, RuntimeFailure
from backend.runtime.adapters.process import (
    StreamCancelToken,
    cli_env,
    set_current_cancel_token,
)
from backend.runtime.local_tools import ToolRegistry, create_local_tool_registry
from backend.runtime.request_errors import failure_kind, failure_notice
from backend.runtime.session_runtime import SessionScope, is_native, stream_session
from backend.runtime.tool_output import encode
from backend.runtime.web_tools import WebTools


async def _consume(stream, progress, delta, activity, step=None):
    """Drain the synchronous main-chat protocol without blocking the host event loop."""
    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    token = StreamCancelToken()

    def pump():
        set_current_cancel_token(token)
        try:
            with closing(stream):
                for item in stream:
                    if token.is_cancelled:
                        break
                    loop.call_soon_threadsafe(queue.put_nowait, item)
        finally:
            set_current_cancel_token(None)
            loop.call_soon_threadsafe(queue.put_nowait, None)

    worker = asyncio.create_task(asyncio.to_thread(pump))
    end = None
    try:
        while (item := await queue.get()) is not None:
            if activity:
                await activity()
            if delta and item.get("round_reset"):
                await delta("")  # Empty chunks are reserved for replacing the preview.
            if step and item.get("step"):
                await step(item["step"])
            elif progress and item.get("status"):
                await progress(item["status"])
            if delta and item.get("delta"):
                await delta(item["delta"])
            if "round_end" in item:
                end = item["round_end"]
    finally:
        token.cancel()
        await asyncio.shield(worker)
    if end is None:
        raise RuntimeFailure("模型没有返回完整答复")
    return end


async def _call(tools, registry, call, key, progress):
    tools.check()
    fn = call["function"]
    name = fn["name"]
    if name not in tools.schemas:
        if not registry.get(name):
            return "本会话不能使用此工具"
        return await registry.execute(call, on_progress=progress, cancel_event=tools.cancel)
    args = fn.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return "工具参数无效"
    return encode(await tools.invoke(name, args, key))


async def run_session(tools, task, messages, progress, cancel, on_session=None, on_activity=None,
                      on_step=None, on_delta=None, control=None):
    from backend.agent.agent import MAX_TOOL_ROUNDS

    provider, model = task["target_provider"], task["target_model"]
    enabled = bool(tools.instruction)
    settings = storage.web_search_settings() if enabled else None
    window = context_window(provider, model)
    result = RunnerResult(None)

    def usage(tokens, meta):
        result.tokens = tokens
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            if type(value := meta.get(key)) is int:
                result.meta[key] = result.meta.get(key, 0) + value

    state = {}
    if enabled and task.get("native_session_id"):
        state["session_id"] = task["native_session_id"]
    cwd = tools.workdir or str(config.router_workspace())
    registry = ToolRegistry(workdir=cwd, context_window=window)
    native = is_native(provider)
    if enabled and not native:
        registry = create_local_tool_registry(cwd, cli_env())
        registry.context_window = window
        await mcp_tools.mount(registry)
    if settings and settings.mode in ("auto", "builtin"):
        WebTools(settings).mount(registry)
    schemas = list(tools.schemas.values()) + [
        s for s in registry.schemas() if s["function"]["name"] not in tools.schemas
    ]
    ctx = {"turn": {"_non_user_turn": not tools.direct_input}, "context_window": window,
           "session_tools": tools.schemas}
    try:
        with app_mcp.scoped_grant(ctx["turn"], tools) as grant:
            scope = SessionScope(
                tools.owner, messages, schemas or None, tool_provider=ctx, workdir=cwd,
                grant=grant, require_session=bool(state), budget_scope="lead", on_usage=usage,
            )
            for index in range(MAX_TOOL_ROUNDS):
                tools.check()
                stream = stream_session(
                    scope, provider, model, task.get("target_effort", ""), adapter_for=adapters.get_adapter,
                    session_state=state, web_settings=settings, allow_tools=enabled, isolated=not enabled,
                    budget_pipeline=tools.execution, budget_execution=tools.execution,
                )
                end = await _consume(stream, progress, on_delta, on_activity, on_step)
                tools.check()
                calls = end.get("tool_calls") or []
                errors = end.get("tool_errors") or []
                if not calls and not errors:
                    result.text = end.get("content", "")
                    if sid := state.get("session_id"):
                        result.meta["thread_id"] = sid
                        if on_session:
                            await on_session(sid)
                    return result
                if calls:
                    messages.append({"role": "assistant", "content": end.get("content", ""), "tool_calls": calls})
                for pos, call in enumerate(calls):
                    cid = call.get("id") or f"{index}:{pos}"
                    key = f"{index}:{pos}:{cid}" if provider == "ollama" else cid
                    output = await _call(tools, registry, call, key, progress)
                    messages.append({"role": "tool", "tool_call_id": cid, "content": output})
                if errors:
                    messages.append({"role": "user", "content": "\n".join(e["error"] for e in errors)})
            result.error = "已达到本轮工具调用上限，请核实当前进度。"
    except (ValueError, httpx.HTTPError) as exc:
        if kind := failure_kind(exc):
            result.meta["failure_kind"] = kind
            result.error = failure_notice(kind)
        else:
            result.error = "模型请求失败，请检查连接。" if isinstance(exc, httpx.HTTPError) else str(exc)
        if on_session and (sid := state.get("session_id")) and "session_key" in state:
            result.meta["thread_id"] = sid
            await on_session(sid)
    return result
