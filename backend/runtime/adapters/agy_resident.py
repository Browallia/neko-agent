"""AGY ACP protocol atop the shared main-chat slot and HTTP MCP grant."""

import asyncio
import os
import re
import secrets
import shutil
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from pathlib import Path

from backend.runtime import app_mcp, codex_catalog
from backend.runtime.adapters import resident_common as common
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    JsonRpcError,
    managed_process,
    wait_or_cancel,
)
from backend.runtime.web_tools import WEB_TOOLS


def enabled():
    return os.getenv("NEKO_AGY_RESIDENT", "1") != "0"


def main_turn(turn):
    return common.main_turn(turn) and not turn.isolated_checkout


def supports_turn(turn):
    return (enabled() and main_turn(turn) and turn.allow_native_tools and turn.sandbox == "read-only"
            and turn.control is None and turn.midloop_steer is None)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _antigravity(value):
    return _dict(_dict(value.get("_meta")).get("antigravity"))


def _tool_name(call, mount, exposed):
    # AGY 1.6.x emits a structured name, e.g. mcp_neko_app_<mount nonce>_<AGY hash>_search_tools.
    # Titles are display text; do not use them for permission decisions.
    name = call.get("name")
    if call.get("kind") != "other" or not isinstance(name, str):
        return None
    match = re.fullmatch(rf"mcp_{re.escape(mount)}_[0-9a-f]{{8}}_([a-zA-Z0-9_-]+)", name)
    return match[1] if match and match[1] in exposed else None


def _usage(value, used=None):
    data = _dict(value)
    normalized = {}
    for key, aliases in {
        "input_tokens": ("inputTokens", "input_tokens", "prompt_tokens"),
        "output_tokens": ("outputTokens", "output_tokens", "completion_tokens"),
        "cached_input_tokens": ("cachedReadTokens", "cacheReadTokens", "cached_input_tokens"),
        "total_tokens": ("totalTokens", "total_tokens"),
    }.items():
        for alias in aliases:
            if type(amount := data.get(alias)) is int and amount >= 0:
                normalized[key] = amount
                break
    total = normalized.pop("total_tokens", None)
    if total is None and {"input_tokens", "output_tokens"} <= normalized.keys():
        total = normalized["input_tokens"] + normalized["output_tokens"]
    if type(used) is int and used >= 0:
        normalized["context_tokens"] = used
    elif "input_tokens" in normalized:
        normalized["context_tokens"] = normalized["input_tokens"]
    if normalized or total is not None:
        return RuntimeEvent("usage", total, normalized)
    return None


class ResumeRejected(RuntimeFailure):
    """The known session is gone, before sending a prompt."""


@dataclass(frozen=True)
class Thread:
    requested_id: str


@dataclass
class AgyConnection(common.ResidentMcpHandle):
    identity: str = ""
    generation: int = 0
    proc: asyncio.subprocess.Process | None = None
    rpc: JsonRpcChannel | None = None
    capabilities: dict = field(default_factory=dict)
    pending_id: str = ""
    held_ids: set[str] = field(default_factory=set)
    turns: int = 0
    idle_since: float | None = None
    rss_mb: float | None = None
    keep: bool = False
    mcp_name: str = ""
    invalidated: bool = False

    @property
    def processes(self):
        return self.proc, self.mcp_proc

    @property
    def alive(self):
        return self.proc is not None and all(p.returncode is None for p in self.processes if p)

    async def prepare(self, turn, ctx, argv, env, cwd, sid, cancel):
        if self.proc is None:
            if ctx is not None:
                await self.open_mcp(turn, cwd, web_tools=turn.app_mcp_web)
            self.proc = await self.stack.enter_async_context(managed_process(argv, cwd, env, capture_stderr=True))
            self.rpc = JsonRpcChannel(self.proc, version=True)
            self.stack.push_async_callback(self.rpc.close)
            result = await self.rpc.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}},
                                            cancel_event=cancel)
            self.capabilities = _dict(result.get("agentCapabilities"))
            append = _dict(_antigravity(self.capabilities).get("systemPrompt"))
            session_caps = _dict(self.capabilities.get("sessionCapabilities"))
            if (result.get("protocolVersion") != 1 or append.get("append") is not True
                    or not {"resume", "close"} <= session_caps.keys()
                    or ctx is not None and _dict(self.capabilities.get("mcpCapabilities")).get("http") is not True):
                raise RuntimeFailure("当前 AGY CLI 未公布所需 ACP 能力；可设 NEKO_AGY_RESIDENT=0 回退")
        if turn.images and _dict(self.capabilities.get("promptCapabilities")).get("image") is not True:
            raise RuntimeFailure("当前 AGY ACP 不支持图片输入")
        system = turn.system_prompt
        options = {"disableBuiltInTools": True}
        params = {"cwd": cwd, "mcpServers": [], "_meta": {"antigravity": options}}
        if self.invalidated:
            raise RuntimeFailure("AGY ACP 会话已失效")
        self.activate(turn, ctx, discovery_only=True)
        if ctx is not None:
            # Scope the wire tool namespace to this grant as well as the session ID.
            self.mcp_name = f"{app_mcp.APP_MCP_NAME}_{secrets.token_hex(8)}"
            system = system.replace(f"`{app_mcp.APP_MCP_NAME}`", f"`{self.mcp_name}`")
            options["eagerMcpServers"] = [self.mcp_name]
            params["mcpServers"].append({
                "type": "http", "name": self.mcp_name, "url": self.url,
                "headers": [{"name": name, "value": value} for name, value in self.headers.items()],
            })
        options["systemPrompt"] = {"append": system}
        if sid:
            try:
                result = await self.rpc.request("session/resume", {**params, "sessionId": sid}, cancel_event=cancel)
            except JsonRpcError as exc:
                if exc.code != -32002 and not any(phrase in str(exc).lower() for phrase in (
                    "not found", "not resumable", "does not exist", "cwd does not match",
                )):
                    raise
                raise ResumeRejected("AGY ACP 无法恢复该会话") from None
            if "sessionId" in result and result["sessionId"] != sid:
                raise RuntimeFailure("AGY ACP 恢复返回了不同的会话编号")
        else:
            result = await self.rpc.request("session/new", params, cancel_event=cancel)
            sid = result.get("sessionId")
            if not isinstance(sid, str) or not sid.strip():
                raise RuntimeFailure("AGY ACP 未返回会话编号")
        # Do not inherit the mode even if the CLI says it is already plan.
        await self.rpc.request("session/set_mode", {"sessionId": sid, "modeId": "plan"}, cancel_event=cancel)
        if turn.model not in ("", "default"):
            await self.rpc.request("session/set_model", {"sessionId": sid, "modelId": turn.model}, cancel_event=cancel)
        updates = self.rpc.drain_notifications()
        config_options = result.get("configOptions") or []
        for packet in updates:
            params = _dict(packet.get("params"))
            update = _dict(params.get("update"))
            if params.get("sessionId") == sid and update.get("sessionUpdate") == "config_option_update":
                config_options = update.get("configOptions") or []
        if turn.effort and isinstance(config_options, list):
            for option in map(_dict, config_options):
                choices = option.get("options")
                if option.get("id") != "thought_level" or not isinstance(choices, list):
                    continue
                levels = [row["value"] for row in map(_dict, choices) if isinstance(row.get("value"), str)]
                effort = codex_catalog.align_effort(turn.effort, levels)
                if effort and effort != option.get("currentValue"):
                    await self.rpc.request("session/set_config_option", {
                        "sessionId": sid, "configId": "thought_level", "value": effort,
                    }, cancel_event=cancel)
                break
        self.rpc.drain_notifications()  # Resume may replay history; never emit it as current text.
        self.held_ids = {sid}
        return sid

    async def stream_prompt(self, turn, ctx, sid, text, cancel):
        # Exact wire tool identifier, not a prefix, prose match, or unscoped name.
        tools = {tool.name for tool in app_mcp.list_mcp_tools(ctx)} if ctx is not None else set()
        if ctx is not None and turn.app_mcp_web and not ctx.get("memory_delivery_retry"):
            tools.update(WEB_TOOLS.difference(ctx.get("blocked_tools") or ()))
        queue = asyncio.Queue(256)
        changed = asyncio.Event()

        async def notify(packet):
            params = _dict(packet.get("params"))
            if packet.get("method") == "session/update" and params.get("sessionId") == sid:
                update = _dict(params.get("update"))
                if update.get("sessionUpdate") == "current_mode_update" and update.get("currentModeId") != "plan":
                    raise RuntimeFailure("AGY ACP 离开规划模式")
                # No stdout read (or idle clock) while downstream is full.
                # During that wait, the RPC read's cancel hook isn't running.
                await wait_or_cancel(queue.put(update), cancel if queue.full() else None)
                changed.set()

        async def permission(packet):
            if packet["method"] != "session/request_permission":
                await self.rpc.reject(packet)
                return
            params = _dict(packet.get("params"))
            call = _dict(params.get("toolCall"))
            grant = (self.context is not None and not self.context["discovery_only"] and params.get("sessionId") == sid
                     and _tool_name(call, self.mcp_name, tools) is not None and not (cancel and cancel.is_set()))
            outcome = {"outcome": "cancelled"}
            options = params.get("options")
            if isinstance(options, list):
                options = list(map(_dict, options))
                for option in options:
                    option_id = option.get("optionId")
                    if (option.get("kind") == ("allow_once" if grant else "reject_once")
                            and isinstance(option_id, str) and option_id
                            and sum(row.get("optionId") == option_id for row in options) == 1):
                        outcome = {"outcome": "selected", "optionId": option_id}
                        break
            await self.rpc.respond(packet, {"outcome": outcome})

        async def prompt():
            try:
                if self.invalidated or (cancel and cancel.is_set()):
                    raise asyncio.CancelledError
                self.enable_tools()
                return await self.rpc.request("session/prompt", {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": text}, *(
                        {"type": "image", "mimeType": mime, "data": data} for mime, data in turn.encoded_images
                    )],
                }, cancel_event=cancel, on_notification=notify, on_server_request=permission)
            finally:
                # Revoke on terminal RPC receipt even if the consumer is still
                # draining queued output. Never wait for session/close.
                self.revoke()
                changed.set()

        self.rpc.set_turn_hooks(turn.idle_timeout, turn.on_idle, turn.is_idle_paused)
        task = asyncio.create_task(prompt())
        try:
            while True:
                if task.done():
                    # Surface failures without first draining the backlog;
                    # successful results still follow all queued updates.
                    result = task.result()
                    if queue.empty():
                        yield None, result
                        return
                if not queue.empty():
                    yield queue.get_nowait(), None
                else:
                    await changed.wait()
                    changed.clear()
        finally:
            self.revoke()  # Generator close/cancellation also revokes before waiting on I/O.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.rpc.set_turn_hooks(None, None, None)


class AgyHost(common.ResidentHost, name="agy"):
    connection_type = AgyConnection

    def reuse_reason(self, conn, identity, thread):
        return "invalidated" if conn.invalidated else super().reuse_reason(conn, identity, thread)

    def invalidate_active_grant(self, generation):
        conn = self.current
        if conn is not None and conn.generation <= generation:
            conn.invalidated = True
            conn.revoke()

    async def finish_reason(self, conn):
        conn.revoke()
        conn.pending_id = ""
        if conn.invalidated or not conn.keep or not conn.alive or not conn.mcp_quiescent():
            return "rebuild_broken"
        if conn.turns >= self.limit("MAX_TURNS", 100):
            return "rebuild_max_turns"
        return await self._resource_reason(conn)


_binding = common.ResidentBinding(AgyHost, enabled, lambda sid: sid)
main_loop = _binding.main_loop
host = _binding.host
retire_main_session = _binding.retire_main_session
cold_writer = _binding.cold_writer
resident_scope = _binding.resident_scope
has_slot = _binding.has_slot
common.register_provider("agy", _binding.retire_all)


def selected():
    return enabled() and main_loop() is not None


def eligible_host(turn):
    pool = host()
    if supports_turn(turn) and pool and not pool.stopping and asyncio.get_running_loop() is pool.loop:
        return pool
    return None


def diagnostic():
    pool = host()
    conn = pool.current if pool else None
    return {
        "enabled": enabled(),
        "state": ("absent" if conn is None else "idle" if conn.idle_since is not None
                  else "active" if conn.alive else "starting"),
        "pid": conn.proc.pid if conn and conn.proc else None,
        "turns_served": conn.turns if conn else 0,
        "rss_mb": conn.rss_mb if conn else None,
    }


def _binary_identity(exe, env):
    path = Path(shutil.which(exe, path=env.get("PATH")) or exe).resolve()
    try:
        info = path.stat()
        return str(path), info.st_ino, info.st_mtime_ns, info.st_size
    except OSError:
        return str(path),


async def stream(pool, turn, argv, env, cancel):
    ctx = common.load_context(turn)
    cwd = str(await asyncio.to_thread(Path(turn.workdir).resolve))
    env = common.with_loopback_no_proxy(env)
    identity = common.digest((await asyncio.to_thread(_binary_identity, argv[0], env), argv, env, cwd,
                              ctx is not None, turn.app_mcp_web, turn.safety_hook_url, bool(turn.safety_secret_file)))
    if turn.require_session and not turn.session_id:
        raise RuntimeFailure("AGY ACP 缺少必须恢复的会话编号")
    candidates = [turn.session_id, ""] if turn.session_id and not turn.require_session else [turn.session_id]
    for requested in candidates:
        try:
            async with pool.lease(identity, Thread(requested)) as conn:
                try:
                    try:
                        async with asyncio.timeout(12):
                            sid = await wait_or_cancel(conn.prepare(turn, ctx, argv, env, cwd, requested, cancel), cancel)
                            if turn.on_native_session:
                                await turn.on_native_session(sid, bool(requested))
                    except ResumeRejected:
                        raise
                    except (JsonRpcError, OSError, TimeoutError):
                        # RPC diagnostics can embed mount headers and local config.
                        raise RuntimeFailure("AGY ACP 会话未就绪；请检查 CLI 登录或设 NEKO_AGY_RESIDENT=0 回退") from None
                    text = turn.user_text
                    if not requested:
                        text = (turn.fallback_prompt_factory() if turn.fallback_prompt_factory else turn.fallback_prompt) or text
                    yield RuntimeEvent("session", sid, {"resumed": bool(requested), "bound_before_tools": True})
                    reason = None
                    try:
                        async with aclosing(conn.stream_prompt(turn, ctx, sid, text, cancel)) as events:
                            async for update, result in events:
                                if result is not None:
                                    reason = result.get("stopReason")
                                    if reason == "cancelled":
                                        raise asyncio.CancelledError
                                    if event := _usage(_antigravity(result).get("turnUsage") or result.get("usage")):
                                        yield event
                                    continue
                                kind = update.get("sessionUpdate")
                                content = _dict(update.get("content"))
                                if kind == "agent_message_chunk" and content.get("type") == "text" and isinstance(content.get("text"), str):
                                    if content["text"]:
                                        yield RuntimeEvent("delta", content["text"])
                                elif kind == "agent_thought_chunk":
                                    yield RuntimeEvent("progress", "正在深度思考…")
                                elif kind == "usage_update":
                                    usage = _antigravity(update).get("turnUsage") or update.get("usage")
                                    if event := _usage(usage, update.get("used")):
                                        yield event
                    except RuntimeIdleTimeout:
                        raise RuntimeIdleTimeout("AGY ACP 长时间无响应，已撤销授权并关闭连接") from None
                    except (RuntimeFailure, OSError):
                        raise RuntimeIndeterminateTurn("AGY ACP 已提交本轮但未确认结果；未自动重试") from None
                    # close is resource hygiene, never a grant boundary. If it
                    # fails, keep the result but let the shared lease reap the slot.
                    with suppress(RuntimeFailure, TimeoutError, OSError):
                        async with asyncio.timeout(2):
                            await conn.rpc.request("session/close", {"sessionId": sid}, cancel_event=cancel)
                            conn.rpc.drain_notifications()
                            conn.turns += 1
                            conn.keep = True
                finally:
                    conn.revoke()
            yield RuntimeEvent("done", meta={"finish_reason": reason})
            return
        except ResumeRejected:
            if turn.require_session:
                raise
