"""Adapter for AGY stream-json output."""

import asyncio
import json
import os
import time
from contextlib import aclosing, nullcontext
from pathlib import Path

from backend.core import config
from backend.runtime import codex_catalog
from backend.runtime.adapters import agy_resident, resident_common
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeTurn,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    _stderr_suffix,
    cli_env,
    managed_process,
    read_stdout_line,
    subtask_env,
    wait_or_cancel,
)
from backend.runtime.development import environment
from backend.runtime.step_summary import (
    is_decision_card_tool,
    redact_sensitive,
    summarize_step,
)
from backend.runtime.web_routing import (
    NativeCapability,
    NativeSearchFailure,
    search_rejected,
)


def _turn_env(turn):
    # Preserve the CLI's local account, never forward unrelated provider secrets to a worker.
    isolated = turn.subtask_id is not None or turn.isolated_auxiliary
    env = cli_env() if isolated else agy_env()
    if isolated and os.environ.get("AGY_HOME"):
        env["AGY_HOME"] = os.environ["AGY_HOME"]
    return environment({**env, **subtask_env(turn.subtask_id)}, turn.development)


def agy_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "AGENT_TOKEN", "PERSONAL_AGENT_TOKEN", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY",
        "WEB_SEARCH_TAVILY_API_KEY", "WEB_SEARCH_BRAVE_API_KEY",
    ):
        env.pop(key, None)
    local_bin = str(Path.home() / ".local/bin")
    path = env.get("PATH", "")
    if local_bin not in path.split(":"):
        env["PATH"] = f"{local_bin}:{path}" if path else local_bin
    env.setdefault("NO_COLOR", "1")
    return env


_READ_ONLY_PROMPT = (
    "本轮为非交互只读模式。检查工作区时请使用 list_dir、read_file、view_file、"
    "grep_search 或 find_by_name。不要调用 run_command、Bash 或其他终端工具，"
    "包括执行 ls、cat、grep 等只读命令。若无法通过只读工具取得资料，请使用已有资料完成正文并说明缺口。"
)


def _human_agy_progress(step_type: str, tool_name: str, has_delta: bool) -> str:
    st = (step_type or "").lower()
    if st == "agent_response":
        return "生成分析结果…" if has_delta else "整理回复…"
    if st in ("thinking", "thought", "reasoning"):
        return "深度推理中…"
    if st in ("plan", "planning"):
        return "规划执行步骤…"
    if "tool" in st or "function" in st or "call" in st:
        raw_tool = tool_name.lower()
        if raw_tool in {
            "read_file",
            "write_file",
            "edit_file",
            "run_command",
            "list_dir",
            "grep_search",
            "search_web",
            "view_file",
        }:
            return "调用工具 · " + raw_tool
        if any(
            k in raw_tool for k in ("web", "search", "fetch", "browse", "url", "http")
        ):
            return "联网检索资料…"
        if any(k in raw_tool for k in ("read", "grep", "find", "list", "view", "glob")):
            return "检索上下文…"
        if any(
            k in raw_tool for k in ("run", "cmd", "command", "bash", "shell", "exec")
        ):
            return "执行环境检查…"
        if any(k in raw_tool for k in ("write", "edit", "patch", "create")):
            return "生成与整理内容…"
        return "调用工具…"
    return "执行分析中…"


def _agy_step_kind(step_type: str, tool_name: str) -> str | None:
    st = (step_type or "").lower()
    if not st or st in ("user_input", "agent_response"):
        return None
    if st in ("thinking", "thought", "reasoning"):
        return "thinking"
    if st in ("plan", "planning"):
        return "plan"
    raw_tool = tool_name.lower()
    if raw_tool.startswith(("mcp__", "mcp_")):
        return "mcp"
    if raw_tool in ("grep", "grep_search", "find", "find_by_name", "list_dir", "glob", "search_files"):
        return "search"
    if any(k in raw_tool for k in ("web", "search", "fetch", "browse", "url", "http")):
        return "web"
    if raw_tool in ("run_command", "command", "bash", "shell", "exec"):
        return "command"
    if raw_tool in ("write_file", "edit_file", "patch", "apply_patch", "create_file", "replace_file_content",
                    "multi_replace_file_content"):
        return "file_edit"
    if raw_tool in ("read_file", "view_file", "read", "view", "cat", "view_file_outline", "view_code_item"):
        return "file_read"
    if "tool" in st or "function" in st or "call" in st or raw_tool:
        return "mcp"
    return "message"


def _agy_acp_tool_step(update: dict, tool_kinds: dict[str, str], workdir: str) -> RuntimeEvent:
    tid = update.get("toolCallId")
    tid = tid if isinstance(tid, str) and tid else None
    name = update.get("name")
    if update.get("kind") == "fetch":
        kind = "web"
    elif isinstance(name, str) and name:
        kind = _agy_step_kind("tool", name) or "mcp"
    elif tid is not None and update.get("sessionUpdate") == "tool_call_update":
        kind = tool_kinds.get(tid, "mcp")
    else:
        kind = "mcp"
    if tid is not None:
        tool_kinds[tid] = kind
    state = update.get("status")
    status = "done" if state == "completed" else "failed" if state == "failed" else "running"
    return RuntimeEvent("step", summarize_step(
        kind, {"id": tid, "title": update.get("title")}, workdir=workdir, status=status,
    ))


def _agy_error_message(error: object) -> str:
    if isinstance(error, dict):
        message = error.get("message")
        error = message if isinstance(message, str) and message.strip() else error.get("type")
    return error.strip() if isinstance(error, str) else ""


def _agy_denied_actions(value: object, workdir: str) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    # Keep the action identifiers without carrying arbitrary tool payloads into metadata.
    actions = []
    for action in value:
        if isinstance(action, str) and action.strip():
            action = {"action": action}
        if not isinstance(action, dict):
            continue
        actions.append({
            key: redact_sensitive(label.strip(), workdir)
            for key in ("action", "display_name")
            if isinstance(label := action.get(key), str) and label.strip()
        })
    return actions


def _agy_step_item(update: dict) -> dict:
    tc = update.get("tool_call") if isinstance(update.get("tool_call"), dict) else {}
    info = update.get("tool_info") if isinstance(update.get("tool_info"), dict) else {}
    args = (
        update.get("arguments")
        or update.get("input")
        or info.get("parameters")
        or tc.get("arguments")
        or tc.get("input")
        or {}
    )
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    error = _agy_error_message(update.get("error") or info.get("error"))
    names = (update.get("tool_name"), info.get("name"), update.get("name"), tc.get("name"))
    exit_code = update.get("exit_code", update.get("exitCode"))
    return {
        "id": update.get("step_id") or tc.get("id"),
        "name": next((name for name in names if isinstance(name, str) and name), ""),
        "input": args,
        "command": update.get("command") or args.get("command") or args.get("cmd") or args.get("CommandLine"),
        "path": update.get("path") or args.get("path") or args.get("file_path") or args.get("Path"),
        "query": update.get("query") or args.get("query") or args.get("pattern") or args.get("Query"),
        "url": update.get("url") or args.get("url") or args.get("Url"),
        "summary": update.get("summary") or update.get("thought") or update.get("thinking") or "",
        "output": update.get("output") or update.get("result") or info.get("output") or "",
        "error": error,
        "stderr": update.get("stderr") or error,
        "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
        "status": update.get("state") or update.get("status"),
    }


def _permission_args(turn: RuntimeTurn, *, acp: bool = False) -> list[str]:
    deny = ["read_url(*)", "execute_url(*)", "search_web(*)", "google_search(*)"]
    if turn.auxiliary and not turn.allow_native_tools:
        deny += ["read_file(*)", "write_file(*)", "command(*)", "mcp(*)", "download_url(*)"]
    elif acp or turn.web_backend not in ("builtin", "off"):
        return []
    return ["--settings", json.dumps({"permissions": {"deny": deny}})]


class AgyAdapter:
    name = "agy"
    # A subset of tool notifications is observable, not a guarantee of all native web use.
    native_web_search = True
    supports_mcp = False
    supports_auxiliary_cli = True

    binds_native_session_before_tools = True

    def supports_mcp_for(self, turn: RuntimeTurn) -> bool:
        return agy_resident.eligible_host(turn) is not None

    def native_web_search_for(self, turn: RuntimeTurn) -> bool:
        return not self.supports_mcp_for(turn)

    def native_web_capability(self, turn: RuntimeTurn) -> NativeCapability:
        return "unknown" if self.native_web_search_for(turn) else "no"

    def is_configured(self) -> bool:
        return bool(config.AGY_BIN)

    async def probe_health(self) -> RuntimeHealth:
        if self.is_configured():
            return RuntimeHealth(True, "ready", "AGY CLI 已配置")
        return RuntimeHealth(False, "not_installed", "未检测到本地 agy CLI")

    async def _isolated_acp_reply(self, turn, cancel_event):
        # --settings is a global flag, not an acp subcommand flag.
        cmd = [config.AGY_BIN, *_permission_args(turn, acp=True), "acp", "--sandbox"]
        if turn.isolated_auxiliary:
            cmd.extend([
                "--disable-telemetry", "--include-default-customizations=false",
                "--log-file", str(Path(turn.workdir) / "acp.log"),
            ])
        async with (
            turn.timeout_context(),
            managed_process(cmd, turn.workdir,
                            _turn_env(turn), capture_stderr=True) as proc,
        ):
            rpc = JsonRpcChannel(proc, version=True)
            response = await rpc.request(
                "initialize", {"protocolVersion": 1, "clientCapabilities": {}},
                cancel_event=cancel_event,
            )
            caps = agy_resident._dict(agy_resident._dict(response).get("agentCapabilities"))
            if turn.images and agy_resident._dict(caps.get("promptCapabilities")).get("image") is not True:
                raise RuntimeFailure("当前 AGY CLI 不支持图片输入")
            options = {"disableBuiltInTools": True} if turn.isolated_auxiliary else {}
            if system := turn.system_prompt:
                prompt_cap = agy_resident._dict(agy_resident._antigravity(caps).get("systemPrompt"))
                if prompt_cap.get("append") is not True:
                    raise RuntimeFailure("当前 AGY CLI 不支持 ACP 系统提示词")
                options["systemPrompt"] = {"append": system}
            params = {"cwd": turn.workdir, "mcpServers": []}
            if options:
                params["_meta"] = {"antigravity": options}
            session = await rpc.request("session/new", params, cancel_event=cancel_event)
            session_id = session.get("sessionId")
            if not session_id:
                raise RuntimeFailure("AGY 未返回会话编号")
            modes = session.get("modes") or {}
            plan = next((mode["id"] for mode in modes.get("availableModes", [])
                         if mode.get("id") == "plan"), None)
            if not plan and modes.get("currentModeId") != "plan":
                raise RuntimeFailure("AGY 图片会话未提供只读规划模式")
            await rpc.request("session/set_mode", {"sessionId": session_id, "modeId": "plan"},
                              cancel_event=cancel_event)
            yield RuntimeEvent("session", session_id)
            if turn.model not in ("", "default"):
                models = session.get("models") or {}
                available = next((model["modelId"] for model in models.get("availableModels", [])
                                  if model.get("modelId") == turn.model), None)
                if available and available != models.get("currentModelId"):
                    await rpc.request("session/set_model", {"sessionId": session_id, "modelId": available},
                                      cancel_event=cancel_event)
                elif not available and models.get("currentModelId") != turn.model:
                    raise RuntimeFailure("AGY 图片会话未提供所选模型，请选择默认模型")
            prompt_result = await rpc.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [
                    {"type": "text", "text": turn.user_text},
                    *[
                        {"type": "image", "mimeType": mime, "data": data}
                        for mime, data in turn.encoded_images
                    ],
                ],
            }, cancel_event=cancel_event)
            emitted_text = False
            usage_meta: dict[str, int] = {}
            tool_kinds: dict[str, str] = {}
            for packet in rpc.drain_notifications():
                params = packet.get("params")
                if (packet.get("method") != "session/update" or not isinstance(params, dict)
                        or params.get("sessionId") != session_id):
                    continue
                update = params.get("update")
                if not isinstance(update, dict):
                    continue
                kind = update.get("sessionUpdate")
                if kind in ("tool_call", "tool_call_update"):
                    yield _agy_acp_tool_step(update, tool_kinds, turn.workdir)
                if kind == "agent_message_chunk":
                    content = update.get("content") or {}
                    if content.get("type") == "text" and isinstance(content.get("text"), str) and content["text"]:
                        emitted_text = True
                        yield RuntimeEvent("delta", content["text"])
                if kind == "usage_update" and type(update.get("used")) is int:
                    usage_meta["context_tokens"] = update["used"]
                if isinstance(update.get("usage"), dict):
                    usage_meta.update(
                        {k: v for k, v in update["usage"].items() if isinstance(v, int)}
                    )
            if isinstance(prompt_result, dict):
                if isinstance(prompt_result.get("usage"), dict):
                    usage_meta.update(
                        {k: v for k, v in prompt_result["usage"].items() if isinstance(v, int)}
                    )
                if not emitted_text:
                    fallback = ""
                    if isinstance(prompt_result.get("response"), str):
                        fallback = prompt_result["response"]
                    elif isinstance(prompt_result.get("text"), str):
                        fallback = prompt_result["text"]
                    elif isinstance(prompt_result.get("content"), list):
                        fallback = "".join(
                            block.get("text", "")
                            for block in prompt_result["content"]
                            if isinstance(block, dict) and block.get("type") == "text"
                        )
                    if fallback.strip():
                        emitted_text = True
                        yield RuntimeEvent("delta", fallback)
            if usage_meta:
                def amount(*keys):
                    return next((usage_meta[k] for k in keys
                                 if type(usage_meta.get(k)) is int and usage_meta[k] >= 0), None)

                inp = amount("input_tokens", "inputTokens", "prompt_tokens")
                out = amount("output_tokens", "outputTokens", "completion_tokens")
                total = amount("total_tokens", "totalTokens")
                if total is None and inp is not None and out is not None:
                    total = inp + out
                meta = {
                    "input_tokens": inp, "output_tokens": out,
                    "context_tokens": amount("context_tokens", "input_tokens", "inputTokens", "prompt_tokens"),
                    "cached_input_tokens": amount("cached_input_tokens", "cachedInputTokens", "cacheReadTokens"),
                }
                norm_meta = {k: v for k, v in meta.items() if v is not None}
                if total is not None or norm_meta:
                    yield RuntimeEvent("usage", total, norm_meta)
            yield RuntimeEvent("done")

    async def stream(self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None):
        if not self.is_configured():
            raise RuntimeFailure("未检测到本地 agy CLI")
        main = agy_resident.main_turn(turn)
        async with (resident_common.main_slot("agy") if main else nullcontext()):
            if not turn.isolated_auxiliary and (pool := agy_resident.eligible_host(turn)):
                env = environment(cli_env({"AGY_HOME": os.environ["AGY_HOME"]} if os.environ.get("AGY_HOME") else None),
                                  turn.development)
                cmd = [config.AGY_BIN, "acp", "--sandbox", "--disable-telemetry", "--include-default-customizations=false"]
                async with turn.timeout_context(), aclosing(agy_resident.stream(pool, turn, cmd, env, cancel_event)) as events:
                    async for event in events:
                        yield event
                return
            if turn.require_session:
                raise RuntimeFailure("AGY 非常驻路径不能恢复必须的 ACP 会话")
            async with agy_resident.cold_writer(turn, all_slots=main):
                source = self._isolated_acp_reply if turn.images or turn.isolated_auxiliary else self._print_reply
                async with aclosing(source(turn, cancel_event)) as events:
                    async for event in events:
                        yield event

    async def _print_reply(self, turn, cancel_event):
        read_only = (not turn.allow_native_tools) or turn.sandbox == "read-only"
        cmd = [
            config.AGY_BIN, "--mode", "plan" if read_only else "auto",
            "--output-format", "stream-json",
        ]
        if turn.timeout_seconds is not None:
            cmd.extend(["--print-timeout", f"{turn.timeout_seconds:g}s"])
        if turn.model and turn.model != "default":
            cmd.extend(["--model", turn.model])
        raw_effort = (turn.effort or "").strip()
        if raw_effort:
            levels = await asyncio.to_thread(
                codex_catalog.supported_efforts, "agy", turn.model or "default"
            )
            aligned_effort = codex_catalog.align_effort(raw_effort, levels)
            if aligned_effort:
                cmd.extend(["--effort", aligned_effort])
        if read_only:
            cmd.extend(["--disable-slash-commands", "--sandbox"])
        elif turn.development:
            cmd.append("--sandbox")
        cmd.extend(_permission_args(turn))
        prompt = turn.user_text
        if turn.system_static and turn.system_prompt:
            prompt = turn.system_prompt + "\n\n" + prompt
        if read_only:
            prompt += "\n\n" + _READ_ONLY_PROMPT
        cmd.extend(["--print", prompt])

        response = ""
        fallback = ""
        chunks: list[str] = []
        denied_actions: list[dict[str, str]] = []
        result_error = ""
        meta = {}
        usage = {}
        last_step = None
        step_started: dict[str, float] = {}
        yield RuntimeEvent("progress", "正在准备分析环境…")
        timeout = turn.timeout_seconds
        async with (
            asyncio.timeout(timeout + 15) if timeout is not None else nullcontext(),
            managed_process(cmd, turn.workdir, _turn_env(turn), capture_stderr=True) as proc,
        ):
            assert proc.stdout is not None
            assert proc.stdin is not None
            proc.stdin.close()
            while raw := await read_stdout_line(
                proc, cancel_event, turn.idle_timeout, turn.on_idle,
                is_idle_paused=turn.is_idle_paused, allow_eof=True,
            ):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("response"), str) and event["response"].strip():
                    fallback = event["response"].strip()
                match event.get("event"):
                    case "init":
                        meta["conversation_id"] = event.get("conversation_id")
                        yield RuntimeEvent("progress", "已就绪，正在分析任务…")
                    case "step_update":
                        update = event.get("step_update")
                        if not isinstance(update, dict):
                            continue
                        kind = update.get("step_type")
                        if not isinstance(kind, str):
                            kind = ""
                        # AGY's unqualified agent_response can be the final reply. Only
                        # a complete, explicitly public stage is eligible for a milestone.
                        phase = update.get("phase") or kind.lower()
                        if (
                            turn.subtask_id is not None and not turn.auxiliary
                            and kind.lower() in ("agent_response", "commentary", "intermediate")
                            and phase in ("commentary", "intermediate")
                        ):
                            text = update.get("text") or update.get("summary")
                            if isinstance(text, str) and update.get("status") in ("completed", "done", "success", "ok"):
                                yield RuntimeEvent("progress", text, {"phase": phase})
                            continue
                        delta = update.get("text_delta")
                        if isinstance(delta, str) and delta:
                            chunks.append(delta)
                            yield RuntimeEvent("live_delta", delta)
                        if kind and kind != "user_input":
                            item_payload = _agy_step_item(update)
                            tool_name = item_payload["name"]
                            skind = _agy_step_kind(kind, tool_name)
                            if skind:
                                sid = item_payload["id"]
                                if not sid:
                                    index = update.get("step_index")
                                    if isinstance(index, int) and not isinstance(index, bool):
                                        sid = f"agy-{index}"
                                    else:
                                        sid = f"agy-{kind}-{len(step_started)}"
                                sid = str(sid)
                                raw_st = str(item_payload["status"] or "").lower()
                                st = (
                                    "failed"
                                    if raw_st in ("failed", "error")
                                    else ("done" if raw_st in ("completed", "done", "success", "ok") else "running")
                                )
                                dur_ms = None
                                if st == "running":
                                    step_started.setdefault(sid, time.monotonic())
                                else:
                                    started = step_started.pop(sid, None)
                                    duration = update.get("duration_seconds")
                                    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                                        milliseconds = duration * 1000
                                        if 0 <= milliseconds < float("inf"):
                                            dur_ms = int(milliseconds)
                                    if dur_ms is None and started is not None:
                                        dur_ms = int((time.monotonic() - started) * 1000)
                                item_payload["id"] = sid
                                step_obj = summarize_step(
                                    skind,
                                    item_payload,
                                    workdir=turn.workdir,
                                    status=st,
                                    duration_ms=dur_ms,
                                )
                                step_key = (
                                    sid, step_obj["status"], step_obj["title"],
                                    step_obj["summary"], step_obj["output_preview"],
                                )
                                if step_key != last_step:
                                    last_step = step_key
                                    meta = {}
                                    if is_decision_card_tool(tool_name, arguments=item_payload["input"]):
                                        meta["decision_card_tool"] = True
                                    yield RuntimeEvent("step", step_obj, meta)
                                if skind == "web" and st == "failed" and turn.web_backend == "native":
                                    raise NativeSearchFailure("AGY 原生搜索失败")
                            else:
                                label = _human_agy_progress(kind, tool_name, bool(chunks))
                                step_key = (update.get("step_id"), label)
                                if step_key != last_step:
                                    last_step = step_key
                                    yield RuntimeEvent("progress", label)
                    case "result":
                        result = event.get("result")
                        if not isinstance(result, dict):
                            continue
                        denied_actions = _agy_denied_actions(result.get("denied_actions"), turn.workdir)
                        result_error = redact_sensitive(
                            _agy_error_message(result.get("error")) or _agy_error_message(event.get("error")),
                            turn.workdir,
                        )
                        meta.update(
                            conversation_id=result.get("conversation_id") or meta.get("conversation_id"),
                            status=result.get("status"),
                            num_turns=result.get("num_turns"),
                            denied_actions=denied_actions,
                            error=result_error or None,
                        )
                        response = result.get("response")
                        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            exit_code = await wait_or_cancel(proc.wait(), cancel_event)
            meta["exit_code"] = exit_code
            answer = response.strip() if isinstance(response, str) else ""
            answer = answer or "".join(chunks).strip() or fallback
            denied_without_answer = not answer and bool(denied_actions)
            stderr = _stderr_suffix(proc, turn.workdir)
            native_rejected = (
                turn.web_backend == "native" and exit_code != 0 and search_rejected(RuntimeFailure(stderr))
            )
            if native_rejected and not denied_without_answer:
                raise NativeSearchFailure("AGY 上游拒绝原生搜索")
            if usage:
                inp = usage.get("prompt_tokens", usage.get("input_tokens"))
                out = usage.get("completion_tokens", usage.get("output_tokens"))
                total = usage.get("total_tokens")
                if type(total) is not int and type(inp) is int and type(out) is int:
                    total = inp + out
                if type(total) is int or type(inp) is int:
                    yield RuntimeEvent("usage", total if type(total) is int else None, {
                        "input_tokens": inp, "output_tokens": out, "context_tokens": inp,
                        "cached_input_tokens": usage.get("cached_input_tokens"),
                    })
            yield RuntimeEvent("meta", meta)
            if denied_without_answer:
                actions = (action.get("display_name") or action.get("action") for action in denied_actions)
                names = "、".join(dict.fromkeys(action for action in actions if action))
                label = f"（{names}）" if names else ""
                detail = f"agy CLI 权限被拒绝{label}且未返回有效正文"
                if result_error:
                    detail += f"（{result_error}）"
                if exit_code != 0:
                    detail += f"；退出码 {exit_code}"
                detail += stderr
                if native_rejected:
                    raise NativeSearchFailure(detail)
                raise RuntimeFailure(detail)
            if not answer or (exit_code != 0 and not turn.allow_native_tools):
                detail = f"agy CLI 退出码 {exit_code}{stderr}" if exit_code else "agy CLI 输出为空"
                if result_error:
                    detail += f"（{result_error}）"
                raise RuntimeFailure(detail)
        yield RuntimeEvent("delta", answer)
        yield RuntimeEvent("done")
