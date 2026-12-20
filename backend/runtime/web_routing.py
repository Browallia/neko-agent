"""Choose a web tool channel and retry rejected native search within a turn."""

import asyncio
import re
import threading
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import replace

from backend.core.web_search_config import WebSearchConfig
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeTurn,
)
from backend.runtime.web_tools import GUIDANCE, OFF_GUIDANCE


class NativeSearchFailure(RuntimeFailure):
    """The runtime explicitly reported an unsuccessful native search."""


def search_rejected(error: RuntimeFailure) -> bool:
    if isinstance(error, NativeSearchFailure):
        return True
    message = str(error).lower()
    tool = re.search(
        r"web[ _-]?(?:search|fetch)|google_search|web_search_options|search_web|read_url",
        message,
    )
    rejection = re.search(
        r"unsupported|not (?:supported|available|allowed|enabled|found)|"
        r"does not support|unknown|unrecognized|invalid|denied|blocked|failed|"
        r"error|timed? out|forbidden|rate.limit",
        message,
    )
    rejected_tool_list = re.search(
        r"\b400\b.*(?:does not support|unsupported) (?:any )?tools", message
    )
    return bool((tool and rejection) or rejected_tool_list)


# A temporary rejection should not permanently disable a provider after recovery.
_CACHE_TTL = 600
_rejected: dict[tuple, float] = {}
_cache_lock = threading.Lock()


def _cached(key: tuple) -> bool:
    with _cache_lock:
        now = time.monotonic()
        for stale in [
            candidate for candidate, expires in _rejected.items() if expires <= now
        ]:
            del _rejected[stale]
        return key in _rejected


def _remember(key: tuple) -> None:
    with _cache_lock:
        if len(_rejected) >= 256:
            _rejected.pop(next(iter(_rejected)))
        _rejected[key] = time.monotonic() + _CACHE_TTL


def backend_for(mode: str, native_supported: bool, *, rejected: bool = False) -> str:
    if mode == "off":
        return "off"
    if mode == "native":
        return "native" if native_supported else "off"
    if mode == "auto" and native_supported and not rejected:
        return "native"
    return "builtin"


def prepare_turn(turn: RuntimeTurn, backend: str) -> RuntimeTurn:
    guidance = OFF_GUIDANCE if backend == "off" else GUIDANCE
    if backend == "builtin":
        guidance += " 本轮只使用应用提供的内置 web_search / web_fetch 完成联网查询。"
    if turn.system_static or turn.system_dynamic:
        static_part = "\n\n".join(filter(None, [turn.system_static, guidance]))
        dynamic_part = turn.system_dynamic
    else:
        static_part = "\n\n".join(filter(None, [turn.system_prompt, guidance]))
        dynamic_part = ""
    return replace(
        turn,
        web_backend=backend,
        web_mcp=backend == "builtin",
        system_static=static_part,
        system_dynamic=dynamic_part,
    )


async def stream_with_web(
    adapter,
    turn: RuntimeTurn,
    settings: WebSearchConfig,
    cancel_event=None,
    *,
    prepare: Callable[[RuntimeTurn, str], RuntimeTurn] = prepare_turn,
    run=None,
):
    # Endpoint identity is included where an adapter can use more than one upstream.
    identity = getattr(adapter, "web_capability_key", None)
    key = (
        getattr(adapter, "name", type(adapter).__name__),
        turn.model,
        identity() if identity else "",
    )
    supported = bool(getattr(adapter, "native_web_search", False))
    backend = backend_for(settings.mode, supported, rejected=_cached(key))
    retry = settings.mode == "auto" and backend == "native"
    stream = run or adapter.stream
    control = turn.control
    current_id = control.initial_message_id if control else None

    async def pop_next():
        nonlocal current_id
        item = await control.pop_next()
        if item is not None:
            current_id = item.id
        return item

    if retry and control is not None:
        turn = replace(turn, control=replace(control, pop_next=pop_next))
    activity = False
    pending_session = None
    active_session = ""
    active_searches = set()
    try:
        request = prepare(turn, backend)
        async with aclosing(stream(request, cancel_event)) as events:
            async for event in events:
                if retry and event.kind == "session":
                    pending_session = event
                    active_session = event.value if isinstance(event.value, str) else ""
                    continue
                if event.kind == "step" and event.value.get("kind") == "web":
                    item_id = event.value.get("item_id")
                    if event.value.get("status") == "running":
                        active_searches.add(item_id)
                    else:
                        active_searches.discard(item_id)
                if event.kind in (
                    "delta",
                    "live_delta",
                    "tool_calls",
                    "turn_boundary",
                    "steered",
                ) or (
                    event.kind == "step"
                    and event.value.get("kind") not in ("thinking", "plan", "web")
                ):
                    activity = True
                if pending_session is not None and (activity or event.kind == "done"):
                    yield pending_session
                    pending_session = None
                yield event
        if pending_session is not None:
            yield pending_session
        return
    except (RuntimeFailure, TimeoutError) as exc:
        stalled_search = bool(active_searches) and isinstance(
            exc, (TimeoutError, RuntimeIdleTimeout)
        )
        if not retry or not (
            stalled_search or isinstance(exc, RuntimeFailure) and search_rejected(exc)
        ):
            raise
        _remember(key)
        if activity and not active_session:
            raise

    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("runtime cancelled")
    yield RuntimeEvent("progress", "原生搜索不可用，正在切换到内置联网工具…")
    request = prepare(turn, "builtin")
    if activity:
        # Resume the interrupted turn with its existing tool history and avoid repeating writes.
        continuation = (
            "原生搜索未完成。请继续当前用户任务，使用现在提供的内置联网工具。"
            "沿用此会话的已有信息和操作记录，勿重跑已经执行的命令或文件修改。"
        )
        request = replace(
            request,
            session_id=active_session,
            require_session=True,
            fallback_prompt="",
            messages=[{"role": "user", "content": continuation}],
            images=(),
            control=replace(control, initial_message_id=current_id)
            if control
            else None,
        )
        yield RuntimeEvent("web_retry")
    async with aclosing(stream(request, cancel_event)) as events:
        async for event in events:
            yield event
