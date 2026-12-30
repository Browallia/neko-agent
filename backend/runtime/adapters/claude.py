"""Claude Code --bare stream-json runtime adapter."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Any

from backend.core import config
from backend.runtime import codex_catalog
from backend.runtime.adapters import claude_resident, resident_common
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
    RuntimeTurn,
)
from backend.runtime.adapters.process import (
    RuntimeOutputTooLarge,
    cli_env,
    managed_process,
    read_jsonl,
    send_jsonl,
    subtask_env,
)
from backend.runtime.app_mcp import APP_MCP_NAME, app_mcp_server
from backend.runtime.development import environment
from backend.runtime.step_summary import is_decision_card_tool, summarize_step
from backend.runtime.web_cli import MCP_NAME, mcp_server
from backend.runtime.web_routing import (
    NativeCapability,
    NativeSearchFailure,
    search_rejected,
)


def _builtin_web_tool(name: str) -> bool:
    name = (name or "").strip().lower()
    return name.startswith(f"mcp__{MCP_NAME}__") or name in (
        f"mcp__{APP_MCP_NAME}__web_search", f"mcp__{APP_MCP_NAME}__web_fetch",
    )


def _tool_step_meta(name: str) -> dict:
    return {"builtin_web": _builtin_web_tool(name), "tool_name": name}


def _claude_tool_kind(name: str) -> str:
    low = (name or "").strip().lower()
    if low in ("bash", "shell", "execute", "run_command", "terminal"):
        return "command"
    if low in ("read", "view", "cat", "read_file", "notebookread"):
        return "file_read"
    if low in ("edit", "write", "multiedit", "write_file", "edit_file", "notebookedit", "patch"):
        return "file_edit"
    if low in ("grep", "glob", "search", "find", "ls", "search_files"):
        return "search"
    if _builtin_web_tool(low) or low in ("websearch", "webfetch", "web_search", "web_fetch", "fetch"):
        return "web"
    if low in ("todowrite", "todo", "plan"):
        return "plan"
    if low.startswith("mcp__") or low.startswith("mcp_"):
        return "mcp"
    return "mcp"


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


async def _read_frame_or_steer(
    proc: asyncio.subprocess.Process,
    cancel_event: asyncio.Event | None,
    idle_timeout: float | None,
    on_idle,
    steer_event: asyncio.Event | None,
    is_idle_paused=None,
) -> tuple[dict[str, Any] | None, bool]:
    if steer_event is None:
        return await read_jsonl(proc, cancel_event, idle_timeout, on_idle, is_idle_paused=is_idle_paused), False
    if steer_event.is_set():
        return None, True
    read_task = asyncio.create_task(
        read_jsonl(proc, cancel_event, idle_timeout, on_idle, is_idle_paused=is_idle_paused)
    )
    steer_task = asyncio.create_task(steer_event.wait())
    try:
        done, pending = await asyncio.wait(
            {read_task, steer_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if read_task in done:
            return read_task.result(), False
        return None, True
    except BaseException:
        for t in (read_task, steer_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(read_task, steer_task, return_exceptions=True)
        raise


class ClaudeBareAdapter:
    """Isolated Claude Code CLI adapter using --bare stream-json protocol."""

    name = "claude"
    observes_native_web = True
    native_web_search = True
    supports_mcp = True
    binds_native_session_before_tools = True
    supports_auxiliary_cli = True

    def web_capability_key(self):
        return (config.ANTHROPIC_BASE_URL or os.getenv("ANTHROPIC_BASE_URL", "")).strip().rstrip("/")

    def native_web_capability(self, turn: RuntimeTurn) -> NativeCapability:
        return "yes" if self.web_capability_key() in ("", "https://api.anthropic.com") else "unknown"

    @staticmethod
    def _permission_args(turn: RuntimeTurn) -> list[str]:
        if turn.auxiliary:
            return ["--tools", ""]
        if not turn.allow_native_tools:
            return [
                "--tools",
                "" if turn.web_backend in ("off", "builtin") else "WebSearch,WebFetch",
                "--disallowedTools",
                "Bash,Edit,Write,MultiEdit,NotebookEdit",
                "--permission-mode",
                "dontAsk",
            ]
        if turn.sandbox == "read-only":
            tools = "Read,Glob,Grep"
            if turn.web_backend in ("native", "hybrid"):
                tools += ",WebSearch,WebFetch"
            return ["--tools", tools, "--permission-mode", "dontAsk"]
        if turn.sandbox == "workspace-write":
            return ["--permission-mode", "acceptEdits"]
        return ["--permission-mode", "bypassPermissions"]

    def _api_key(self) -> str:
        return config.ANTHROPIC_API_KEY or os.getenv("ANTHROPIC_API_KEY", "").strip()

    def is_configured(self) -> bool:
        return bool(config.CLAUDE_BIN and self._api_key())

    async def probe_health(self) -> RuntimeHealth:
        if not config.CLAUDE_BIN:
            return RuntimeHealth(False, "not_installed", "未检测到 claude CLI")
        if not self._api_key():
            return RuntimeHealth(
                False,
                "unconfigured",
                "需要配置 ANTHROPIC_API_KEY",
                auth_required=True,
            )
        return RuntimeHealth(True, "ready", "Claude Code (--bare) 已就绪")

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        if not self.is_configured():
            raise RuntimeFailure("Claude Code --bare 需要安装 claude CLI 并配置 ANTHROPIC_API_KEY")

        started = time.monotonic()
        argv = [
            config.CLAUDE_BIN,
            "--print",
            "--bare",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--setting-sources",
            "",
        ]
        argv.extend(self._permission_args(turn))
        if turn.isolated_auxiliary:
            argv.append("--no-session-persistence")
        allowed_tools: list[str] = []
        if turn.allow_native_tools and turn.web_backend in ("builtin", "off"):
            argv.extend(["--disallowedTools", "WebSearch,WebFetch"])
        elif turn.web_backend in ("native", "hybrid"):
            allowed_tools.extend(["WebSearch", "WebFetch"])
        mcp_servers: dict[str, Any] = {}
        app_web = bool(turn.web_mcp and turn.app_mcp_context and turn.app_mcp_web)
        if turn.web_mcp and not app_web:
            mcp_servers[MCP_NAME] = mcp_server(turn.trust_turn_id, public_only=turn.isolated_auxiliary)
            allowed_tools.append(f"mcp__{MCP_NAME}__*")
        if turn.app_mcp_context:
            mcp_servers[APP_MCP_NAME] = app_mcp_server(
                turn.app_mcp_context,
                safety_hook_url=turn.safety_hook_url,
                safety_secret_file=turn.safety_secret_file,
                web_tools=app_web,
            )
            allowed_tools.append(f"mcp__{APP_MCP_NAME}__*")
        config_arg = argv.index("--mcp-config") + 1
        if allowed_tools:
            argv.extend(["--allowedTools", ",".join(allowed_tools)])
        # KV Cache protection: lock --system-prompt to static instructions when system_static is provided.
        sys_prompt = (turn.system_static or "").strip() or (turn.system_prompt or "").strip()
        if sys_prompt:
            argv.extend(["--system-prompt", sys_prompt])
        resume_id = ""
        if turn.session_id:
            try:
                resume_id = str(uuid.UUID(turn.session_id))
            except ValueError:
                pass
        model = (turn.model or "").strip()
        if model and model != "default":
            argv.extend(["--model", model])
        raw_effort = (turn.effort or "").strip()
        if raw_effort:
            levels = await asyncio.to_thread(
                codex_catalog.supported_efforts, "claude", model or "default"
            )
            aligned_effort = codex_catalog.align_effort(raw_effort, levels)
            if aligned_effort:
                argv.extend(["--effort", aligned_effort])

        claude_dir = turn.workdir
        if not turn.isolated_auxiliary:
            claude_dir = config.ROOT / "native" / "claude"
            claude_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        extra_env = {
            "ANTHROPIC_API_KEY": self._api_key(),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
        }
        base_url = self.web_capability_key()
        if base_url:
            extra_env["ANTHROPIC_BASE_URL"] = base_url

        workdir = await asyncio.to_thread(os.path.abspath, turn.workdir or "/")
        deadline = (
            asyncio.get_running_loop().time() + turn.timeout_seconds
            if turn.timeout_seconds is not None
            else None
        )
        env = environment(cli_env({**extra_env, **subtask_env(turn.subtask_id)}), turn.development)
        pool = claude_resident.eligible_host(turn)
        force_fresh = False
        cold_argv = argv.copy()
        cold_argv[config_arg] = json.dumps({"mcpServers": mcp_servers})

        @asynccontextmanager
        async def connection(session_id):
            nonlocal force_fresh
            selection = (resident_common.main_slot("claude")
                         if claude_resident.main_turn(turn) else nullcontext())
            async with selection:
                if pool is None:
                    sid = "" if force_fresh else session_id
                    async with claude_resident.cold_writer(turn, all_slots=claude_resident.main_turn(turn)):
                        async with managed_process(
                            cold_argv + (["--resume", sid] if sid else []), workdir, env, capture_stderr=True,
                        ) as proc:
                            yield proc, None, sid, False
                    return
                context = resident_common.load_context(turn)
                thread = claude_resident.ThreadIdentity(
                    session_id, resident_common.digest(sys_prompt), await asyncio.to_thread(claude_resident.preferences),
                )
                previous = pool.current
                if previous and previous.thread_id == session_id and (
                    previous.thread_identity.prefix, previous.thread_identity.preferences
                ) != (thread.prefix, thread.preferences):
                    if turn.require_session:
                        raise RuntimeIndeterminateTurn("Claude Code 上下文已变更，不能继续旧会话")
                    force_fresh = True
                    thread = claude_resident.ThreadIdentity("", thread.prefix, thread.preferences)
                identity = resident_common.digest((
                    await asyncio.to_thread(claude_resident.executable_identity, argv[0]),
                    argv, workdir, env, turn.provider_id, turn.web_backend, app_web,
                    bool(turn.app_mcp_context), turn.safety_hook_url, bool(turn.safety_secret_file),
                    os.getenv("NEKO_MCP_COMPACT_RESULT", "1"),
                    claude_resident.mcp_schema(context),
                ))
                async with pool.lease(identity, thread) as conn:
                    reused = conn.proc is not None
                    await conn.prepare(turn, context, argv, workdir, env, thread,
                                       web_tools=app_web, cancel_event=cancel_event)
                    yield conn.proc, conn, thread.requested_id, reused

        control = turn.control
        current_text = turn.user_text
        current_msg_id = control.initial_message_id if control else None
        include_image = bool(turn.images)
        active_session_id = resume_id
        turn_num = 0
        total_tokens = 0
        context_tokens = None

        # Outer loop supports both initial resume-fallback and steer restarts via --resume
        session_candidates = ([resume_id] if turn.require_session else [resume_id, ""]) if resume_id else [""]
        candidate_idx = 0

        while candidate_idx < len(session_candidates):
            session_id = session_candidates[candidate_idx]
            saw_session = False
            sent_images = include_image
            steered_restart = False
            submitted_resident = False
            received_resident_result = False
            try:
                async with (
                    asyncio.timeout_at(deadline) if deadline is not None else turn.timeout_context(),
                    connection(session_id) as (proc, conn, session_id, reused),
                ):
                    prompt_for_start = current_text
                    if not session_id and turn_num == 0:
                        if turn.fallback_prompt_factory:
                            prompt_for_start = turn.fallback_prompt_factory()
                        elif turn.fallback_prompt:
                            prompt_for_start = turn.fallback_prompt
                    content: Any = prompt_for_start
                    if include_image:
                        content = [
                            {"type": "text", "text": prompt_for_start},
                            *[
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": mime, "data": data},
                                }
                                for mime, data in turn.encoded_images
                            ],
                        ]
                        include_image = False
                    if conn and (not conn.alive or proc.stdin.is_closing()):
                        raise claude_resident.ResidentUnavailable("Claude Code 在提交前退出")
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError
                    if conn:
                        active_session_id = conn.thread_id
                    if turn.on_native_session and not conn and session_id:
                        await turn.on_native_session(session_id, True)
                    if conn:
                        mode = int(reused)
                        # Mark BEFORE the write: even a broken pipe/drain can
                        # mean the peer already consumed the user frame.
                        submitted_resident = True
                        ready_ms = int((time.monotonic() - started) * 1000)
                    await send_jsonl(
                        proc,
                        {
                            "type": "user",
                            "message": {"role": "user", "content": content},
                        },
                    )

                    if conn:
                        yield RuntimeEvent("session", active_session_id, {
                            "resumed": bool(session_id), "resident_reused": mode,
                        })
                        yield RuntimeEvent("meta", None, {"runtime_ready": (ready_ms, mode)})
                    streamed = False
                    message_id = 0
                    message_start = None
                    milestone_emitted = False
                    public_updates = turn.subtask_id is not None and not turn.auxiliary
                    turn_chunks: list[str] = []
                    blocks: dict[int, dict[str, Any]] = {}
                    pending_tools: dict[str, dict[str, Any]] = {}

                    while True:
                        frame, steered_now = await _read_frame_or_steer(
                            proc,
                            cancel_event,
                            turn.idle_timeout,
                            turn.on_idle,
                            control.steer_event if control else None,
                            turn.is_idle_paused,
                        )
                        if steered_now and control is not None:
                            await control.complete_turn(
                                current_msg_id, "".join(turn_chunks), "done"
                            )
                            next_msg = await control.pop_next()
                            if next_msg is not None:
                                current_text = next_msg.content
                                current_msg_id = next_msg.id
                                turn_num += 1
                                if control.on_message_started:
                                    await control.on_message_started(next_msg)
                                yield RuntimeEvent(
                                    "turn_boundary",
                                    next_msg.id,
                                    {"mode": next_msg.mode},
                                )
                                steered_restart = True
                                break
                            continue

                        assert frame is not None
                        kind = frame.get("type")
                        if conn and kind != "system" and frame.get("session_id", active_session_id) != active_session_id:
                            raise RuntimeFailure("Claude Code 返回了其他会话的帧")
                        if (
                            kind == "system"
                            and frame.get("subtype") == "init"
                            and isinstance(frame.get("session_id"), str)
                        ):
                            saw_session = True
                            if conn and frame["session_id"] != active_session_id:
                                raise RuntimeFailure("Claude Code 会话标识与请求不符")
                            active_session_id = frame["session_id"]
                            tools = frame.get("tools")
                            if (
                                turn.web_backend == "native" and isinstance(tools, list)
                                and "WebSearch" not in tools
                            ):
                                raise NativeSearchFailure("Claude 当前通道未提供原生 WebSearch")
                            if not conn:
                                yield RuntimeEvent("session", active_session_id, {"resumed": bool(session_id)})
                        elif kind == "stream_event":
                            event = frame.get("event") or {}
                            etype = event.get("type")
                            idx = event.get("index", 0)
                            if etype == "message_start":
                                message_id += 1
                                message_start = len(turn_chunks)
                                milestone_emitted = False
                                streamed = False
                            elif etype == "content_block_start":
                                block = event.get("content_block") or {}
                                btype = block.get("type")
                                if btype in ("tool_use", "server_tool_use"):
                                    # A tool in the current native message classifies its preceding
                                    # public text as intermediate. A plain delta is never enough.
                                    if public_updates and message_start is not None and not milestone_emitted:
                                        text = "".join(turn_chunks[message_start:])
                                        if text.strip():
                                            milestone_emitted = True
                                            yield RuntimeEvent("progress", text, {"phase": "intermediate"})
                                    tname = str(block.get("name") or "")
                                    tid = str(block.get("id") or f"claude-tool-{turn_num}-{idx}")
                                    skind = _claude_tool_kind(tname)
                                    started_at = time.monotonic()
                                    blocks[idx] = {
                                        "type": "tool_use",
                                        "id": tid,
                                        "name": tname,
                                        "kind": skind,
                                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                                        "input_buf": "",
                                        "started_at": started_at,
                                    }
                                    pending_tools[tid] = blocks[idx]
                                    step = summarize_step(
                                        skind,
                                        {"id": tid, "name": tname, "input": blocks[idx]["input"]},
                                        workdir=workdir,
                                        status="running",
                                    )
                                    yield RuntimeEvent(
                                        "step", step, _tool_step_meta(tname)
                                    )
                                elif btype == "thinking":
                                    tid = f"claude-thinking-{turn_num}-{idx}"
                                    started_at = time.monotonic()
                                    init_text = str(block.get("thinking") or "")
                                    blocks[idx] = {
                                        "type": "thinking",
                                        "id": tid,
                                        "thinking_buf": init_text,
                                        "started_at": started_at,
                                    }
                                    step = summarize_step(
                                        "thinking",
                                        {"id": tid, "summary": init_text},
                                        workdir=workdir,
                                        status="running",
                                    )
                                    yield RuntimeEvent("step", step)
                            elif etype == "content_block_delta":
                                delta = event.get("delta") or {}
                                dtype = delta.get("type")
                                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                                    streamed = True
                                    turn_chunks.append(delta["text"])
                                    yield RuntimeEvent("delta", delta["text"], {"message_id": message_id})
                                elif dtype == "input_json_delta" and idx in blocks:
                                    part = delta.get("partial_json")
                                    if isinstance(part, str):
                                        blocks[idx]["input_buf"] = (
                                            blocks[idx].get("input_buf", "") + part
                                        )[:8192]
                                elif dtype == "thinking_delta" and idx in blocks:
                                    part = delta.get("thinking")
                                    if isinstance(part, str) and len(blocks[idx].get("thinking_buf", "")) < 2048:
                                        blocks[idx]["thinking_buf"] = (
                                            blocks[idx].get("thinking_buf", "") + part
                                        )
                            elif etype == "content_block_stop" and idx in blocks:
                                info = blocks.pop(idx)
                                dur_ms = int((time.monotonic() - info["started_at"]) * 1000)
                                if info["type"] == "thinking":
                                    step = summarize_step(
                                        "thinking",
                                        {"id": info["id"], "summary": info.get("thinking_buf", "")},
                                        workdir=workdir,
                                        status="done",
                                        duration_ms=dur_ms,
                                    )
                                    yield RuntimeEvent("step", step)
                                elif info["type"] == "tool_use":
                                    parsed_inp = info.get("input") or {}
                                    raw_buf = info.get("input_buf", "").strip()
                                    if raw_buf:
                                        try:
                                            decoded = json.loads(raw_buf)
                                            if isinstance(decoded, dict):
                                                parsed_inp = decoded
                                        except json.JSONDecodeError:
                                            pass
                                    info["input"] = parsed_inp
                                    pending_tools[info["id"]] = info
                                    step = summarize_step(
                                        info["kind"],
                                        {"id": info["id"], "name": info["name"], "input": parsed_inp},
                                        workdir=workdir,
                                        status="running",
                                    )
                                    yield RuntimeEvent(
                                        "step", step, _tool_step_meta(info["name"])
                                    )
                        elif kind == "assistant":
                            message = frame.get("message") or {}
                            step_usage = message.get("usage") or {}
                            if type(step_usage.get("input_tokens")) is int:
                                context_tokens = sum(
                                    step_usage.get(key) or 0 for key in (
                                        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
                                    )
                                )
                            msg_content = message.get("content")
                            # A tool-bearing assistant frame is an intermediate turn, not the final answer.
                            # Complete frames also cover runners that omit partial stream events.
                            if public_updates and not milestone_emitted and isinstance(msg_content, list) and (
                                message.get("stop_reason") == "tool_use" or any(
                                    isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use")
                                    for block in msg_content
                                )
                            ):
                                public_text = "\n".join(
                                    block["text"] for block in msg_content if isinstance(block, dict)
                                    and block.get("type") == "text" and isinstance(block.get("text"), str)
                                )
                                if public_text.strip():
                                    milestone_emitted = True
                                    yield RuntimeEvent("progress", public_text, {"phase": "intermediate"})
                            if isinstance(msg_content, list):
                                for b_idx, blk in enumerate(msg_content):
                                    if not isinstance(blk, dict):
                                        continue
                                    if blk.get("type") == "tool_use":
                                        tid = str(blk.get("id") or f"claude-asst-{turn_num}-{b_idx}")
                                        tname = str(blk.get("name") or "")
                                        skind = _claude_tool_kind(tname)
                                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                                        if tid not in pending_tools:
                                            pending_tools[tid] = {
                                                "id": tid,
                                                "name": tname,
                                                "kind": skind,
                                                "input": inp,
                                                "started_at": time.monotonic(),
                                            }
                                        else:
                                            pending_tools[tid]["input"] = inp or pending_tools[tid].get("input", {})
                                        step = summarize_step(
                                            skind,
                                            {"id": tid, "name": tname, "input": pending_tools[tid]["input"]},
                                            workdir=workdir,
                                            status="running",
                                        )
                                        yield RuntimeEvent(
                                            "step", step, _tool_step_meta(tname)
                                        )
                        elif kind in ("user", "tool_result"):
                            items = (
                                (frame.get("message") or {}).get("content")
                                if kind == "user"
                                else [frame]
                            )
                            if isinstance(items, list):
                                for blk in items:
                                    if not isinstance(blk, dict):
                                        continue
                                    if kind == "user" and blk.get("type") != "tool_result":
                                        continue
                                    # The next assistant frame is a new response even if
                                    # the CLI omits partial message_start notifications.
                                    message_start = None
                                    milestone_emitted = False
                                    tid = str(blk.get("tool_use_id") or blk.get("id") or "")
                                    info = pending_tools.pop(tid, None)
                                    if info is None:
                                        continue
                                    is_err = bool(blk.get("is_error"))
                                    out_text = _extract_tool_result_text(blk.get("content"))
                                    dur_ms = int((time.monotonic() - info["started_at"]) * 1000)
                                    item_payload = {
                                        "id": info["id"],
                                        "name": info["name"],
                                        "input": info.get("input") or {},
                                        "output": out_text if not is_err else "",
                                        "stderr": out_text if is_err else "",
                                        "exit_code": 1 if is_err else 0,
                                    }
                                    step = summarize_step(
                                        info["kind"],
                                        item_payload,
                                        workdir=workdir,
                                        status="failed" if is_err else "done",
                                        duration_ms=dur_ms,
                                    )
                                    meta = _tool_step_meta(info["name"])
                                    if is_decision_card_tool(info["name"], arguments=info.get("input")):
                                        meta["decision_card_tool"] = True
                                    yield RuntimeEvent("step", step, meta)
                                    # In hybrid, an individual failure leaves the model free to
                                    # use the built-in tools in this turn. Turn-level rejection
                                    # is handled by the result frame.
                                    if (
                                        is_err and info["kind"] == "web" and not meta["builtin_web"]
                                        and turn.web_backend == "native"
                                    ):
                                        raise NativeSearchFailure("Claude 原生搜索失败")
                        elif kind == "result":
                            if conn:
                                conn.revoke()  # Before emitting any result/usage to the caller.
                                if frame.get("session_id") != active_session_id:
                                    raise RuntimeFailure("Claude Code 结果缺少有效会话标识")
                                received_resident_result = True
                            if frame.get("is_error") or frame.get("subtype") != "success":
                                details = frame.get("errors") or frame.get("result") or ""
                                if turn.web_backend in ("native", "hybrid") and search_rejected(
                                    RuntimeFailure(str(details))
                                ):
                                    raise NativeSearchFailure("Claude 上游拒绝原生搜索")
                                raise RuntimeFailure("Claude Code 执行失败")
                            if (
                                not streamed
                                and isinstance(frame.get("result"), str)
                                and frame["result"]
                            ):
                                turn_chunks.append(frame["result"])
                                yield RuntimeEvent("delta", frame["result"], {"message_id": message_id})
                            usage = frame.get("usage") or {}
                            in_tok = usage.get("input_tokens")
                            out_tok = usage.get("output_tokens")
                            if isinstance(in_tok, int) and isinstance(out_tok, int):
                                total_tokens += in_tok + out_tok
                                cache_read = usage.get("cache_read_input_tokens", 0)
                                cache_create = usage.get("cache_creation_input_tokens", 0)
                                in_tok += cache_read + cache_create
                                yield RuntimeEvent(
                                    "usage",
                                    total_tokens,
                                    {
                                        "raw_usage": usage,
                                        "input_tokens": in_tok,
                                        "output_tokens": out_tok,
                                        "cached_input_tokens": cache_read,
                                        "context_tokens": context_tokens,
                                    },
                                )
                            elif context_tokens is not None:
                                yield RuntimeEvent("usage", total_tokens, {"context_tokens": context_tokens})
                            context_tokens = None
                            turn_num += 1
                            if control is not None:
                                await control.complete_turn(
                                    current_msg_id, "".join(turn_chunks), "done"
                                )
                                next_msg = await control.pop_next()
                                if next_msg is not None:
                                    current_text = next_msg.content
                                    current_msg_id = next_msg.id
                                    streamed = False
                                    turn_chunks = []
                                    message_start = None
                                    milestone_emitted = False
                                    blocks.clear()
                                    pending_tools.clear()
                                    if control.on_message_started:
                                        await control.on_message_started(next_msg)
                                    yield RuntimeEvent(
                                        "turn_boundary",
                                        next_msg.id,
                                        {"mode": next_msg.mode},
                                    )
                                    received_resident_result = False
                                    await send_jsonl(
                                        proc,
                                        {
                                            "type": "user",
                                            "message": {"role": "user", "content": current_text},
                                        },
                                    )
                                    continue
                            if conn:
                                conn.turns += 1
                                conn.keep = True
                            yield RuntimeEvent("done", None, {"num_turns": turn_num})
                            return
                if steered_restart:
                    session_candidates = [active_session_id, ""] if active_session_id else [""]
                    candidate_idx = 0
                    continue
                return
            except claude_resident.ResidentUnavailable:
                if submitted_resident:
                    raise RuntimeIndeterminateTurn("Claude Code 已提交请求，未能确认结果；未自动重试") from None
                pool = None
                include_image = sent_images
                if force_fresh:
                    session_candidates, candidate_idx = [""], 0
                continue
            except (RuntimeFailure, OSError, TimeoutError) as exc:
                if submitted_resident:
                    # Do not fall through to the cold resume retry. Web routing
                    # owns any retry for a native-search rejection or stall.
                    if received_resident_result or isinstance(exc, (
                        NativeSearchFailure, RuntimeIdleTimeout, RuntimeOutputTooLarge,
                        RuntimeIndeterminateTurn, TimeoutError,
                    )):
                        raise
                    raise RuntimeIndeterminateTurn("Claude Code 已提交请求，未能确认结果；未自动重试") from exc
                if not isinstance(exc, RuntimeFailure):
                    raise
                if turn.require_session or not session_id or saw_session or isinstance(
                    exc, (RuntimeIdleTimeout, RuntimeOutputTooLarge, RuntimeIndeterminateTurn)
                ):
                    raise
                include_image = sent_images
                candidate_idx += 1
