"""Codex app-server JSON-RPC runtime adapter (main chat, aux LLM, and subtasks)."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import ExitStack, nullcontext, suppress
from functools import partial
from pathlib import Path
from typing import Any

from backend.core import config
from backend.runtime import codex_catalog, codex_deepseek
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeTurn,
)
from backend.runtime.adapters.process import JsonRpcChannel, cli_env, managed_process
from backend.runtime.app_mcp import codex_app_mcp_args
from backend.runtime.step_summary import summarize_step
from backend.runtime.web_cli import MCP_NAME, codex_mcp_args
from backend.runtime.web_routing import NativeSearchFailure

logger = logging.getLogger(__name__)

SAFE_INTERRUPT_TIMEOUT = 2.0

_KNOWN_COMMANDS = {
    "git",
    "python",
    "python3",
    "pytest",
    "npm",
    "node",
    "rg",
    "ls",
    "cat",
    "head",
    "tail",
    "find",
    "wc",
    "sed",
    "awk",
    "grep",
    "curl",
    "ruff",
    "uv",
    "make",
    "go",
    "cargo",
    "sqlite3",
}

_CODEX_ITEM_KINDS = {
    "reasoning": "thinking",
    "commandExecution": "command",
    "command_execution": "command",
    "fileChange": "file_edit",
    "file_change": "file_edit",
    "fileRead": "file_read",
    "file_read": "file_read",
    "mcpToolCall": "mcp",
    "mcp_tool_call": "mcp",
    "webSearch": "web",
    "web_search": "web",
    "todoList": "plan",
    "todo_list": "plan",
    "plan": "plan",
}


def command_label(command: Any) -> str:
    """Keep only known program names for safe progress telemetry."""
    if not isinstance(command, str):
        return ""
    try:
        parts = shlex.split(command[:4096])
        if (
            len(parts) >= 3
            and Path(parts[0]).name in {"sh", "bash", "zsh"}
            and parts[1] in {"-c", "-lc"}
        ):
            parts = shlex.split(parts[2])
    except ValueError:
        return ""
    name = Path(parts[0]).name if parts else ""
    return f" ({name})" if name in _KNOWN_COMMANDS else ""


def _codex_step_kind(item_type: str) -> str | None:
    if not item_type or item_type in (
        "userMessage",
        "user_message",
        "agentMessage",
        "agent_message",
    ):
        return None
    return _CODEX_ITEM_KINDS.get(item_type, "message")


def _message_phase(payload: dict[str, Any]) -> str | None:
    phase = payload.get("phase") or payload.get("channel")
    if not isinstance(phase, str):
        return None
    return {"final": "final_answer", "finalAnswer": "final_answer"}.get(phase, phase)


async def _next_notification_or_steer(
    rpc: JsonRpcChannel,
    cancel_event: asyncio.Event | None,
    steer_event: asyncio.Event | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Wait for the next JSON-RPC notification, waking early if steer_event fires."""
    if steer_event is None:
        return await rpc.next_notification(cancel_event), False
    notif_task = asyncio.create_task(rpc.next_notification(cancel_event))
    steer_task = asyncio.create_task(steer_event.wait())
    try:
        done, pending = await asyncio.wait(
            {notif_task, steer_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if notif_task in done:
            return notif_task.result(), False
        return None, True
    except BaseException:
        for task in (notif_task, steer_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(notif_task, steer_task, return_exceptions=True)
        raise


class _MainTurnNotifications:
    def __init__(self, rpc, cancel_event, wake):
        self.rpc = rpc
        self.cancel_event = cancel_event
        self.wake = wake
        self.reader = None

    async def next(self, *, allow_interrupt):
        if self.reader is None:
            self.reader = asyncio.create_task(self.rpc.next_notification(self.cancel_event))
        if allow_interrupt:
            wake = asyncio.create_task(self.wake.wait())
            try:
                await asyncio.wait((self.reader, wake), return_when=asyncio.FIRST_COMPLETED)
                if not self.reader.done():
                    return None, True
            finally:
                wake.cancel()
                await asyncio.gather(wake, return_exceptions=True)
        packet = await self.reader
        self.reader = None
        return packet, False

    async def close(self):
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)


_NON_FINAL_PHASES = frozenset({"commentary", "analysis", "thinking", "reasoning", "intermediate"})


def _extract_turn_reply(
    segments: list[dict[str, Any]],
    action_boundary: int,
    fallback_chunks: list[str],
) -> str:
    """Return the user-facing final answer for a Codex turn, excluding commentary phases."""
    candidates = [
        (seg["phase"], text)
        for seg in segments[action_boundary:]
        if seg["phase"] not in _NON_FINAL_PHASES and (text := "".join(seg["chunks"])).strip()
    ]
    finals = [text for phase, text in candidates if phase == "final_answer"]
    if finals:
        return finals[-1].strip()
    if candidates:
        return candidates[-1][1].strip()
    # Fallback: check all segments before falling back to raw chunks
    all_non_commentary = [
        text
        for seg in segments
        if seg["phase"] not in _NON_FINAL_PHASES and (text := "".join(seg["chunks"])).strip()
    ]
    if all_non_commentary:
        return all_non_commentary[-1].strip()
    return "".join(fallback_chunks).strip()


class CodexAppServerAdapter:
    """Native Codex app-server adapter over local stdio JSON-RPC."""

    name = "codex"
    native_web_search = True
    supports_mcp = True

    def web_capability_key(self):
        return config.resolve_codex_home()

    def is_configured(self) -> bool:
        return bool(config.CODEX_BIN)

    def _command(
        self,
        *,
        allow_native_tools: bool = False,
        auxiliary: bool = False,
        web_search: bool = True,
    ) -> list[str]:
        if not config.CODEX_BIN:
            raise RuntimeFailure("未检测到本地 codex CLI")
        argv = [
            config.CODEX_BIN,
            "app-server",
            "--listen",
            "stdio://",
            "--disable",
            "hooks",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
        ]
        if auxiliary or not allow_native_tools:
            argv.extend(["--disable", "shell_tool"])
        if auxiliary:
            argv.extend(["-c", 'web_search="disabled"', "-c", 'sandbox_mode="read-only"'])
        elif allow_native_tools:
            web_mode = "live" if web_search else "disabled"
            argv.extend(["-c", f'web_search="{web_mode}"'])
        return argv

    def _env(self) -> dict[str, str]:
        home = config.resolve_codex_home()
        env = cli_env({"CODEX_HOME": str(home)})
        # Never mutate ~/.codex; only ensure an isolated non-~/.codex home dir exists if configured.
        default_user_codex = Path("~/.codex").expanduser().resolve()
        if home != default_user_codex and not home.exists():
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
        return env

    async def _initialize(
        self,
        proc: asyncio.subprocess.Process,
        cancel_event: asyncio.Event | None = None,
        idle_timeout: float | None = None,
        on_idle=None,
        is_idle_paused=None,
    ) -> JsonRpcChannel:
        rpc = JsonRpcChannel(
            proc,
            idle_timeout=idle_timeout,
            on_idle=on_idle,
            is_idle_paused=is_idle_paused,
        )
        await rpc.request(
            "initialize",
            {"clientInfo": {"name": "neko-agent", "version": "2.0"}},
            cancel_event=cancel_event,
        )
        await rpc.notify("initialized")
        return rpc

    async def probe_health(self) -> RuntimeHealth:
        if not self.is_configured():
            return RuntimeHealth(False, "not_installed", "未检测到 codex CLI")
        try:
            async with (
                asyncio.timeout(8),
                managed_process(self._command(allow_native_tools=False, auxiliary=True), "/", self._env()) as proc,
            ):
                rpc = await self._initialize(proc)
                account = await rpc.request("account/read", {"refreshToken": False})
                requires_auth = bool(account.get("requiresOpenaiAuth", True))
                has_account = bool(account.get("account"))
                ready = has_account or not requires_auth
                if ready:
                    detail = (
                        "Codex 账号已就绪"
                        if has_account
                        else "Codex 本地自定义通道已就绪"
                    )
                    return RuntimeHealth(True, "ready", detail, auth_required=False)
                return RuntimeHealth(
                    False,
                    "not_logged_in",
                    "需要执行 codex login 登录",
                    auth_required=True,
                )
        except (OSError, ValueError, TimeoutError, RuntimeFailure):
            return RuntimeHealth(False, "unavailable", "Codex app-server 暂不可用")

    async def rate_limits(self) -> dict[str, Any]:
        """Query account/rateLimits/read with clean degradation for custom providers."""
        if not self.is_configured():
            return {}
        async with (
            asyncio.timeout(10),
            managed_process(self._command(allow_native_tools=False, auxiliary=True), "/", self._env()) as proc,
        ):
            rpc = await self._initialize(proc)
            account = await rpc.request("account/read", {"refreshToken": False})
            try:
                result = await rpc.request("account/rateLimits/read", {})
                limits = result.get("rateLimits")
                if isinstance(limits, dict):
                    return {"rateLimits": limits, "account": account}
            except RuntimeFailure:
                if account.get("account") or not account.get("requiresOpenaiAuth", True):
                    return {"custom_provider_ready": True, "account": account}
                raise
            return {"custom_provider_ready": not account.get("requiresOpenaiAuth", True), "account": account}

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        if not self.is_configured():
            raise RuntimeFailure("未检测到本地 codex CLI")

        model = (turn.model or "").strip()
        raw_effort = (turn.effort or "").strip()
        effort = (
            codex_catalog.align_effort(raw_effort, codex_catalog.supported_efforts("codex", model or "default"))
            if raw_effort
            else ""
        )

        use_bridge = model.lower().startswith("deepseek")
        if use_bridge and (model not in codex_deepseek.MODELS or not config.DEEPSEEK_API_KEY):
            raise RuntimeFailure("DeepSeek 模型或密钥不可用")

        allow_native_tools = turn.allow_native_tools and not turn.auxiliary
        argv = self._command(
            allow_native_tools=allow_native_tools, auxiliary=turn.auxiliary,
            web_search=turn.web_backend in ("", "native")
        )
        if turn.web_backend and not allow_native_tools and not turn.auxiliary:
            search_mode = "live" if turn.web_backend == "native" else "disabled"
            argv.extend(["-c", f'web_search="{search_mode}"'])
        if turn.web_mcp:
            argv.extend(codex_mcp_args())
        if turn.app_mcp_context:
            argv.extend(
                codex_app_mcp_args(
                    turn.app_mcp_context,
                    safety_hook_url=turn.safety_hook_url,
                    safety_secret=turn.safety_secret,
                )
            )
        base_env = self._env()
        workdir = await asyncio.to_thread(os.path.abspath, turn.workdir or "/")
        control = turn.control
        safe_interrupt = turn.safe_interrupt

        async with (
            codex_deepseek.bridge(model, argv, base_env, allow_tools=allow_native_tools)
            if use_bridge
            else nullcontext(base_env)
        ) as child_env:
            async with (
                turn.timeout_context(),
                managed_process(argv, workdir, child_env, capture_stderr=True) as proc,
            ):
                rpc = await self._initialize(
                    proc, cancel_event, turn.idle_timeout, turn.on_idle, turn.is_idle_paused
                )
                thread_opts: dict[str, Any] = {
                    "cwd": workdir,
                    "approvalPolicy": "never",
                    "sandbox": turn.sandbox if allow_native_tools else "read-only",
                }
                # KV Cache protection: keep developerInstructions strictly static when system_static is set.
                dev_instructions = (turn.system_static or "").strip() or (turn.system_prompt or "").strip()
                if dev_instructions:
                    thread_opts["developerInstructions"] = dev_instructions
                if model and model != "default" and not use_bridge:
                    thread_opts["model"] = model

                resumed = False
                thread_result: dict[str, Any] | None = None
                if turn.session_id:
                    try:
                        valid_uuid = str(uuid.UUID(turn.session_id))
                        thread_result = await rpc.request(
                            "thread/resume",
                            {**thread_opts, "threadId": valid_uuid},
                            cancel_event=cancel_event,
                        )
                        resumed = True
                    except (ValueError, RuntimeFailure):
                        if turn.require_session:
                            raise RuntimeFailure("原生搜索已中断，无法安全续接当前会话") from None
                        thread_result = None

                if thread_result is None:
                    thread_result = await rpc.request(
                        "thread/start", thread_opts, cancel_event=cancel_event
                    )

                thread_id = (thread_result.get("thread") or {}).get("id")
                if not isinstance(thread_id, str) or not thread_id:
                    raise RuntimeFailure("Codex 未返回有效 thread_id")
                yield RuntimeEvent("session", thread_id, {"resumed": resumed})
                yield RuntimeEvent("progress", "已就绪，正在分析任务…")

                current_text = (
                    turn.fallback_prompt
                    if (not resumed and turn.fallback_prompt)
                    else turn.user_text
                )
                current_msg_id = control.initial_message_id if control else None
                include_image = bool(turn.images)
                turns_completed = 0
                total_tokens = 0
                usage_totals: dict[str, int] = {}

                while True:
                    turn_params: dict[str, Any] = {
                        "threadId": thread_id,
                        "input": [
                            {
                                "type": "text",
                                "text": current_text,
                                "text_elements": [],
                            }
                        ],
                    }
                    if include_image:
                        turn_params["input"].extend(
                            {"type": "image", "url": f"data:{mime};base64,{data}"}
                            for mime, data in turn.encoded_images
                        )
                        include_image = False
                    if effort:
                        turn_params["effort"] = effort
                    if model and model != "default" and not use_bridge:
                        turn_params["model"] = model

                    start_res = await rpc.request(
                        "turn/start", turn_params, cancel_event=cancel_event
                    )
                    turn_id = (start_res.get("turn") or {}).get("id")
                    streamed_items: set[str] = set()
                    item_phases: dict[str, str] = {}
                    turn_chunks: list[str] = []
                    turn_segments: list[dict[str, Any]] = []
                    turn_current_seg: dict[str, Any] | None = None
                    turn_by_id: dict[str, dict[str, Any]] = {}
                    turn_action_boundary = 0
                    item_started: dict[str, float] = {}
                    cmd_outputs: dict[str, list[str]] = {}
                    reasoning_bufs: dict[str, list[str]] = {}
                    reported_tokens: int | None = None
                    usage: dict[str, int] = {}
                    first_step_usage: dict[str, int] | None = None
                    steer_sent = False
                    interrupt_sent = False
                    interrupt_deadline = None
                    active_tools = set()
                    wake_interrupt = asyncio.Event()
                    loop = asyncio.get_running_loop()
                    main_notifications = _MainTurnNotifications(rpc, cancel_event, wake_interrupt) if safe_interrupt else None

                    hooks = ExitStack()
                    if safe_interrupt:
                        hooks.enter_context(safe_interrupt.safe_interrupt_hook(
                            partial(loop.call_soon_threadsafe, wake_interrupt.set)
                        ))
                    try:
                        while True:
                            try:
                                async with asyncio.timeout_at(interrupt_deadline if not active_tools else None):
                                    if main_notifications:
                                        packet, steered_now = await main_notifications.next(
                                            allow_interrupt=not interrupt_sent and not active_tools,
                                        )
                                    else:
                                        signal = control.steer_event if control and not steer_sent else None
                                        packet, steered_now = await _next_notification_or_steer(rpc, cancel_event, signal)
                            except TimeoutError:
                                if not interrupt_sent or active_tools:
                                    raise
                                logger.warning("Codex did not acknowledge turn interruption")
                                return
                            if steered_now:
                                if main_notifications:
                                    interrupt_sent = True
                                    if not turn_id:
                                        return
                                    interrupt_deadline = loop.time() + SAFE_INTERRUPT_TIMEOUT
                                    try:
                                        async with asyncio.timeout_at(interrupt_deadline):
                                            await rpc.send_request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                                    except (OSError, TimeoutError, RuntimeFailure):
                                        logger.warning("Could not send Codex turn interruption")
                                        return
                                    continue
                                steer_sent = True
                                if turn_id:
                                    with suppress(OSError, ValueError, RuntimeError, TimeoutError, RuntimeFailure):
                                        async with asyncio.timeout(2.0):
                                            await rpc.request(
                                                "turn/interrupt",
                                                {"threadId": thread_id, "turnId": turn_id},
                                                cancel_event=cancel_event,
                                            )
                                continue
                            assert packet is not None
                            if "method" in packet and "id" in packet:
                                logger.warning("Codex 收到未桥接服务端请求：%s", packet.get("method"))
                                await rpc.reject(packet)
                                continue
                            method = packet.get("method")
                            params = packet.get("params") or {}
                            pkt_thread = params.get("threadId")
                            if pkt_thread and pkt_thread != thread_id:
                                continue
                            pkt_turn = params.get("turnId")
                            if pkt_turn and turn_id and pkt_turn != turn_id:
                                continue

                            if method == "turn/started":
                                yield RuntimeEvent("progress", "正在深度思考与分析…")
                            elif method == "item/agentMessage/delta":
                                item_id = params.get("itemId")
                                delta = params.get("delta")
                                phase = (
                                    _message_phase(params)
                                    or (item_phases.get(item_id) if isinstance(item_id, str) else None)
                                )
                                if isinstance(delta, str) and delta:
                                    if isinstance(item_id, str):
                                        streamed_items.add(item_id)
                                        if phase:
                                            item_phases[item_id] = phase
                                    turn_chunks.append(delta)
                                    seg = turn_by_id.get(item_id) if isinstance(item_id, str) else turn_current_seg
                                    if seg is None or (phase and seg["phase"] and phase != seg["phase"]):
                                        seg = {"phase": phase, "chunks": []}
                                        turn_segments.append(seg)
                                        if isinstance(item_id, str):
                                            turn_by_id[item_id] = seg
                                    turn_current_seg = seg if not isinstance(item_id, str) else None
                                    if phase:
                                        seg["phase"] = phase
                                    seg["chunks"].append(delta)
                                    meta_d: dict[str, Any] = {"message_id": item_id}
                                    if isinstance(phase, str) and phase:
                                        meta_d["phase"] = phase
                                    yield RuntimeEvent("delta", delta, meta_d)
                            elif method in (
                                "item/commandExecution/outputDelta",
                                "item/command_execution/outputDelta",
                            ):
                                item_id = params.get("itemId")
                                delta = params.get("delta")
                                if isinstance(item_id, str) and isinstance(delta, str) and delta:
                                    buf = cmd_outputs.setdefault(item_id, [])
                                    if sum(len(x) for x in buf) < 16384:
                                        buf.append(delta)
                            elif method in (
                                "item/reasoning/summaryTextDelta",
                                "item/reasoning/textDelta",
                            ):
                                item_id = params.get("itemId")
                                delta = params.get("delta")
                                if isinstance(item_id, str) and isinstance(delta, str) and delta:
                                    buf = reasoning_bufs.setdefault(item_id, [])
                                    if sum(len(x) for x in buf) < 2048:
                                        buf.append(delta)
                            elif method == "item/started":
                                item = params.get("item") or {}
                                itype = item.get("type", "")
                                if itype in ("agentMessage", "agent_message"):
                                    aid = item.get("id")
                                    aphase = _message_phase(item)
                                    if isinstance(aid, str) and isinstance(aphase, str) and aphase:
                                        item_phases[aid] = aphase
                                kind = ("web" if item.get("server") == MCP_NAME else _codex_step_kind(itype))
                                if kind:
                                    item_id = item.get("id")
                                    if safe_interrupt and kind not in ("thinking", "reasoning", "plan"):
                                        tool_id = str(item_id)
                                        active_tools.add(tool_id)
                                        safe_interrupt.enter_tool(tool_id, already_started=True)
                                    if item_id is not None:
                                        item_started[str(item_id)] = time.monotonic()
                                    if kind not in ("thinking", "reasoning", "plan"):
                                        turn_action_boundary = len(turn_segments)
                                        turn_current_seg = None
                                    step = summarize_step(
                                        kind, item, workdir=workdir, status="running"
                                    )
                                    yield RuntimeEvent("step", step)
                            elif method == "item/completed":
                                item = params.get("item") or {}
                                itype = item.get("type", "")
                                item_id = item.get("id")
                                tool_id = str(item_id)
                                if safe_interrupt and tool_id in active_tools:
                                    active_tools.remove(tool_id)
                                    safe_interrupt.exit_tool(tool_id)
                                    if interrupt_sent and not active_tools:
                                        interrupt_deadline = loop.time() + SAFE_INTERRUPT_TIMEOUT
                                if itype in ("agentMessage", "agent_message"):
                                    prev_phase = (
                                        item_phases.get(str(item_id))
                                        if item_id is not None
                                        else None
                                    )
                                    aphase = _message_phase(item) or prev_phase
                                    if isinstance(item_id, str) and isinstance(aphase, str) and aphase:
                                        item_phases[item_id] = aphase
                                    if (
                                        isinstance(item.get("text"), str)
                                        and item.get("text")
                                        and item_id not in streamed_items
                                    ):
                                        streamed_items.add(str(item_id))
                                        turn_chunks.append(item["text"])
                                        seg = {"phase": aphase, "chunks": [item["text"]]}
                                        turn_segments.append(seg)
                                        if isinstance(item_id, str):
                                            turn_by_id[item_id] = seg
                                        turn_current_seg = seg if not isinstance(item_id, str) else None
                                        meta_c: dict[str, Any] = {"message_id": item_id}
                                        if isinstance(aphase, str) and aphase:
                                            meta_c["phase"] = aphase
                                        yield RuntimeEvent("delta", item["text"], meta_c)
                                    elif (
                                        item_id in streamed_items
                                        and isinstance(aphase, str)
                                        and aphase
                                        and aphase != prev_phase
                                    ):
                                        if isinstance(item_id, str) and item_id in turn_by_id:
                                            turn_by_id[item_id]["phase"] = aphase
                                        yield RuntimeEvent(
                                            "message_phase",
                                            aphase,
                                            {"message_id": item_id},
                                        )
                                else:
                                    kind = ("web" if item.get("server") == MCP_NAME else _codex_step_kind(itype))
                                    if kind:
                                        enriched = dict(item)
                                        key = str(item_id) if item_id is not None else ""
                                        dur_ms = None
                                        if key and key in item_started:
                                            dur_ms = int((time.monotonic() - item_started.pop(key)) * 1000)
                                        if key in cmd_outputs and not (
                                            enriched.get("stdout")
                                            or enriched.get("aggregatedOutput")
                                            or enriched.get("output")
                                        ):
                                            enriched["output"] = "".join(cmd_outputs.pop(key))
                                        if key in reasoning_bufs and not enriched.get("summary"):
                                            enriched["summary"] = "".join(reasoning_bufs.pop(key))
                                        raw_status = item.get("status")
                                        code = item.get("exitCode", item.get("exit_code"))
                                        st = (
                                            "failed"
                                            if raw_status == "failed" or (isinstance(code, int) and code != 0)
                                            else "done"
                                        )
                                        if kind not in ("thinking", "reasoning", "plan"):
                                            turn_action_boundary = len(turn_segments)
                                            turn_current_seg = None
                                        step = summarize_step(
                                            kind,
                                            enriched,
                                            workdir=workdir,
                                            status=st,
                                            duration_ms=dur_ms,
                                        )
                                        yield RuntimeEvent("step", step)
                                        if kind == "web" and st == "failed" and turn.web_backend == "native":
                                            raise NativeSearchFailure("Codex 原生搜索失败")
                            elif method == "thread/tokenUsage/updated":
                                last = (params.get("tokenUsage") or {}).get("last") or {}
                                total = last.get("totalTokens")
                                if isinstance(total, int) and total > 0:
                                    reported_tokens = total
                                for field, key in (
                                    ("inputTokens", "input_tokens"),
                                    ("outputTokens", "output_tokens"),
                                    ("cachedInputTokens", "cached_input_tokens"),
                                ):
                                    if type(last.get(field)) is int:
                                        usage[key] = last[field]
                                if first_step_usage is None and type(usage.get("input_tokens")) is int and usage["input_tokens"] > 0:
                                    first_step_usage = {
                                        "first_step_input_tokens": usage["input_tokens"],
                                        "first_step_cached_input_tokens": usage.get("cached_input_tokens", 0),
                                    }
                            elif method == "error":
                                if params.get("willRetry"):
                                    continue
                                err = params.get("error") or {}
                                msg = params.get("message") or err.get("message") or str(params)
                                raise RuntimeFailure(f"Codex 流式错误：{msg[:240]}")
                            elif method == "turn/completed":
                                turn_obj = params.get("turn") or {}
                                status = turn_obj.get("status")
                                if status == "failed":
                                    err = turn_obj.get("error") or {}
                                    msg = (
                                        err.get("message")
                                        if isinstance(err, dict)
                                        else str(err)
                                    )
                                    raise RuntimeFailure(
                                        f"Codex 执行失败：{msg or '未知错误'}"[:280]
                                    )
                                if reported_tokens is not None:
                                    total_tokens += reported_tokens
                                    for k, v in usage.items():
                                        usage_totals[k] = usage_totals.get(k, 0) + v
                                    usage_meta = dict(usage_totals)
                                    if first_step_usage:
                                        usage_meta.update(first_step_usage)
                                    yield RuntimeEvent(
                                        "usage",
                                        total_tokens,
                                        usage_meta,
                                    )
                                if safe_interrupt and safe_interrupt.is_safe_interrupt_requested:
                                    if status in ("completed", "interrupted"):
                                        safe_interrupt.interrupt_confirmed = True
                                    return
                                if status == "interrupted":
                                    if steer_sent and control is not None:
                                        await control.complete_turn(
                                            current_msg_id,
                                            _extract_turn_reply(turn_segments, turn_action_boundary, turn_chunks),
                                            "done",
                                        )
                                        next_msg = await control.pop_next()
                                        if next_msg is not None:
                                            current_text = next_msg.content
                                            current_msg_id = next_msg.id
                                            if control.on_message_started:
                                                await control.on_message_started(next_msg)
                                            yield RuntimeEvent(
                                                "turn_boundary",
                                                next_msg.id,
                                                {"mode": next_msg.mode},
                                            )
                                            break
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise asyncio.CancelledError("codex turn interrupted")
                                    raise RuntimeFailure("Codex 本轮执行被中断，未返回最终答复")

                                turns_completed += 1
                                if control is not None:
                                    await control.complete_turn(
                                        current_msg_id,
                                        _extract_turn_reply(turn_segments, turn_action_boundary, turn_chunks),
                                        "done",
                                    )
                                    next_msg = await control.pop_next()
                                    if next_msg is not None:
                                        current_text = next_msg.content
                                        current_msg_id = next_msg.id
                                        if control.on_message_started:
                                            await control.on_message_started(next_msg)
                                        yield RuntimeEvent(
                                            "turn_boundary",
                                            next_msg.id,
                                            {"mode": next_msg.mode},
                                        )
                                        break
                                yield RuntimeEvent(
                                    "done",
                                    None,
                                    {
                                        "thread_id": thread_id,
                                        "turn_id": turn_id,
                                        "num_turns": turns_completed,
                                        "cached_input_tokens": usage_totals.get("cached_input_tokens", 0),
                                    },
                                )
                                return
                    except asyncio.CancelledError:
                        if main_notifications:
                            raise
                        with suppress(OSError, ValueError, RuntimeError, TimeoutError):
                            async with asyncio.timeout(0.4):
                                if turn_id:
                                    await rpc.request(
                                        "turn/interrupt",
                                        {"threadId": thread_id, "turnId": turn_id},
                                    )
                        raise
                    finally:
                        hooks.close()
                        if main_notifications:
                            await main_notifications.close()
                        if safe_interrupt:
                            for tool_id in active_tools:
                                safe_interrupt.exit_tool(tool_id)
