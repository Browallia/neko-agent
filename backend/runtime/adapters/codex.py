"""Codex app-server JSON-RPC runtime adapter (main chat, aux LLM, and subtasks)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import time
import uuid
from base64 import b64encode
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any

from backend.core import config, telemetry
from backend.runtime import codex_catalog, codex_deepseek
from backend.runtime.adapters import codex_resident, resident_common
from backend.runtime.adapters.base import (
    CodexMcpSnapshot,
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeSessionUnavailable,
    RuntimeTurn,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    JsonRpcError,
    RuntimeOutputTooLarge,
    RuntimeTransportClosed,
    cli_env,
    managed_process,
    subtask_env,
)
from backend.runtime.app_mcp import APP_MCP_NAME, codex_app_mcp_args
from backend.runtime.development import effective_workdir, environment
from backend.runtime.request_errors import (
    RuntimeRequestRejected,
    runtime_request_failure,
)
from backend.runtime.step_summary import (
    MAIN_CHAT_STEP_BUDGET,
    counts_for_main_chat_budget,
    is_decision_card_tool,
    summarize_step,
)
from backend.runtime.web_cli import MCP_NAME, codex_mcp_args
from backend.runtime.web_routing import NativeCapability, NativeSearchFailure
from backend.runtime.web_tools import WEB_TOOLS

logger = logging.getLogger(__name__)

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
    "dynamicToolCall": "mcp",
    "dynamic_tool_call": "mcp",
    "webSearch": "web",
    "web_search": "web",
    "todoList": "plan",
    "todo_list": "plan",
    "plan": "plan",
}


_UNSUPPORTED_PARAMS = (-32600, -32601, -32602)
_LIST_SUBTASKS_TIMEOUT = 20.0


def _turn_failure(label, error):
    if isinstance(error, dict):
        message = error.get("message") or ""
        info = error.get("codexErrorInfo") or error.get("codex_error_info")
        status = next(
            (v.get("httpStatusCode") for v in info.values() if isinstance(v, dict)),
            None,
        ) if isinstance(info, dict) else None
    else:
        message, status = str(error or ""), None
    return runtime_request_failure(f"{label}：{message or '未知错误'}", status=status)


def _list_subtasks_dynamic_tools():
    from backend.agent.tool_schemas import TOOLS

    fn = next(schema["function"] for schema in TOOLS if schema["function"]["name"] == "list_subtasks")
    return [{
        "type": "namespace", "name": APP_MCP_NAME, "description": "Neko read-only task lookup.",
        "tools": [{
            "type": "function", "name": fn["name"], "description": fn["description"],
            "inputSchema": fn["parameters"], "deferLoading": False,
        }],
    }]


# Two maximum-size images may be echoed inline (80 MiB of base64 plus framing).
CODEX_LINE_LIMIT = 96 << 20


async def _forward_list_subtasks(rpc, packet, thread_id, turn_id, cancel_event):
    """The only dynamic tool allowed here. MCP still owns execution and audit."""
    if packet.get("method") != "item/tool/call":
        return False
    params = packet.get("params")
    if not (isinstance(params, dict) and turn_id
            and params.get("threadId") == thread_id and params.get("turnId") == turn_id
            and params.get("namespace") == APP_MCP_NAME and params.get("tool") == "list_subtasks"
            and isinstance(params.get("arguments"), dict)):
        return False
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("runtime cancelled")
    try:
        async with asyncio.timeout(_LIST_SUBTASKS_TIMEOUT):
            result = await rpc.request(
                "mcpServer/tool/call",
                {"threadId": thread_id, "server": APP_MCP_NAME, "tool": "list_subtasks",
                 "arguments": params["arguments"]},
                cancel_event=cancel_event,
            )
        content = [
            {"type": "inputText", "text": item["text"]}
            for item in (result.get("content") or [])
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        structured = result.get("structuredContent")
        success = bool(content and not result.get("isError") and isinstance(structured, dict)
                       and structured.get("ok") is True)
    except (JsonRpcError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            rpc.recycle_after_turn = True
        # No local fallback or alternate authority. The original MCP tool is
        # still advertised and can be selected through normal discovery.
        content, success = [], False
    if not success:
        content = [{"type": "inputText", "text": "Fast path unavailable; use the regular MCP list_subtasks."}]
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("runtime cancelled")
    await rpc.respond(packet, {"success": success, "contentItems": content})
    return True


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


def _builtin_web_item(item: dict) -> bool:
    return item.get("server") == MCP_NAME or (
        item.get("server") == APP_MCP_NAME and item.get("tool") in WEB_TOOLS
    )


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


async def _steer_turn(rpc, thread_id, turn_id, inputs, cancel_event):
    try:
        async with asyncio.timeout(2.0):
            result = await rpc.request(
                "turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id, "input": inputs},
                cancel_event=cancel_event,
            )
    except RuntimeOutputTooLarge:
        raise
    except (RuntimeFailure, OSError, TimeoutError):
        return False
    return result.get("turnId") == turn_id


async def _next_notification_or_steer(
    rpc: JsonRpcChannel,
    cancel_event: asyncio.Event | None,
    steer_event: asyncio.Event | None,
    *,
    prioritize_notification: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """Wait for the next JSON-RPC notification, waking early if steer_event fires."""
    if steer_event is None:
        return await rpc.next_notification(cancel_event), False
    if steer_event.is_set() and not prioritize_notification:
        return None, True
    notif_task = asyncio.create_task(rpc.next_notification(cancel_event))
    steer_task = asyncio.create_task(steer_event.wait())
    try:
        done, pending = await asyncio.wait(
            {notif_task, steer_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if (
            prioritize_notification and notif_task in pending
            and isinstance(rpc, JsonRpcChannel) and rpc.has_ready_notification()
        ):
            return await notif_task, False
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


def _thread_id(result, turn: RuntimeTurn) -> str:
    """Validate the resume response before publishing a session or sending input."""
    thread = result.get("thread") if isinstance(result, dict) else None
    value = thread.get("id") if isinstance(thread, dict) else None
    if not isinstance(value, str) or not value:
        raise RuntimeFailure("Codex 未返回有效 thread_id")
    if turn.owner_tools or turn.require_session:
        try:
            actual = str(uuid.UUID(value))
            expected = str(uuid.UUID(turn.session_id)) if turn.session_id else None
        except ValueError:
            raise RuntimeFailure("Codex 会话编号无效，已停止执行") from None
        if expected and actual != expected:
            raise RuntimeFailure("Codex 返回的会话与已绑定会话不匹配，已停止执行")
        return actual
    return value


class CodexAppServerAdapter:
    """Native Codex app-server adapter over local stdio JSON-RPC."""

    name = "codex"
    observes_native_web = True
    native_web_search = True
    supports_mcp = True
    supports_auxiliary_cli = True

    def __init__(self, *, name="codex", profile=None):
        self.profile = profile
        self.name = profile.provider_id if profile else name
        if profile:
            self.native_web_search = profile.supports_web_search

    def _codex_home(self):
        return self.profile.codex_home if self.profile else config.resolve_codex_home()

    def supports_vision(self, model: str = "") -> bool:
        model = model.strip()
        home = self._codex_home()
        if self.profile:
            if model in ("", "default"):
                configured = codex_catalog._read_codex_toml(home).get("model")
                if isinstance(configured, str) and configured.strip():
                    model = configured.strip()
            supported = self.profile.model_vision.get(model)
            if supported is not None:
                return supported
            # A missing declaration (including the legacy descriptor's False)
            # follows Codex's default input modalities: text and image.
            return True

        if model.lower().startswith("deepseek"):
            return False  # The built-in DeepSeek bridge is text-only.
        model = codex_catalog.resolve_default(model or "default")
        provider = codex_catalog.provider_for(model)
        try:
            slug = codex_catalog.upstream_model(model, provider)
        except ValueError:
            # A stale selection is reported by the runtime, not by the image gate.
            return True
        settings = provider or codex_catalog._read_codex_toml(home)
        return codex_catalog.supports_vision(home, settings, slug) is not False

    def web_capability_key(self):
        home = self._codex_home()
        settings = codex_catalog._read_codex_toml(home)
        fields = ("model_provider", "openai_base_url", "chatgpt_base_url", "model")
        providers = settings.get("model_providers")
        provider = settings.get("model_provider")
        upstream = (
            providers.get(provider)
            if isinstance(providers, dict) and isinstance(provider, str)
            else None
        )
        base_url = upstream.get("base_url") if isinstance(upstream, dict) else None
        custom = None if self.profile else config.codex_provider()
        custom_key = (custom["name"], custom["base_url"]) if custom else ("", "")
        return (
            home,
            tuple(str(settings.get(field, "")) for field in fields),
            str(base_url or ""),
            custom_key,
        )

    def _mcp_configs(self, workdir):
        # User and workspace config can expose server tools that call app_mcp
        # before the CLI streams a notification. Be conservative about merges.
        workspace = Path(workdir).resolve()
        homes = (Path("/etc/codex"), self._codex_home(), *(p / ".codex" for p in (workspace, *workspace.parents)))
        for home in dict.fromkeys(homes):
            settings = codex_catalog._read_codex_toml(home)
            servers = settings.get("mcp_servers", {})
            if isinstance(servers, dict):
                yield from servers.items()

    @staticmethod
    def _has_external_mcp(configs):
        return any(
            name not in (APP_MCP_NAME, MCP_NAME) and isinstance(value, dict) and value.get("enabled", True)
            for name, value in configs
        )

    def external_mcp_configured(self, workdir):
        return self._has_external_mcp(self._mcp_configs(workdir))

    def mcp_snapshot(self, workdir):
        configs = list(self._mcp_configs(workdir))
        return CodexMcpSnapshot(
            self._has_external_mcp(configs), any(name == APP_MCP_NAME for name, _ in configs),
            resident_common.digest(configs),
        )

    def _project_overrides(self, workdir, *, auxiliary=False, web_mcp=False):
        # Codex merges TOML tables: `mcp_servers={}` does not clear lower layers.
        argv = ["-c", "features.apps=false", "-c", "features.plugins=false",
                "-c", "features.code_mode=false"]
        if auxiliary:
            argv.extend(["-c", "features.skill_mcp_dependency_install=false",
                         "-c", "features.in_app_browser=false"])
        reserved = set() if auxiliary else {APP_MCP_NAME, MCP_NAME}
        if web_mcp:
            reserved.add(MCP_NAME)
        for name, _ in self._mcp_configs(workdir):
            if name in reserved or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise RuntimeFailure("本机 MCP 配置与项目工具冲突，无法隔离运行")
            argv.extend(["-c", f"mcp_servers.{name}.enabled=false"])
        return argv

    def native_web_capability(self, turn: RuntimeTurn) -> NativeCapability:
        model = (turn.model or "").strip()
        if self.profile:
            return "yes" if self.profile.supports_web_search else "no"
        if model.lower().startswith("deepseek"):
            return "no"
        home = self._codex_home()
        settings = codex_catalog._read_codex_toml(home)
        if settings.get("web_search") == "disabled":
            return "no"
        if model in ("", "default"):
            model = settings.get("model") or ""
            if not isinstance(model, str):
                return "unknown"
            model = model.strip()
        provider = codex_catalog.provider_for(model)
        if provider:
            return "yes" if codex_catalog.supports_web_search(home, provider, codex_catalog.upstream_model(model, provider)) else "no"
        supported = codex_catalog.supports_web_search(home, settings, model)
        if supported is False:
            return "no"
        if (
            settings.get("model_provider") not in (None, "", "openai")
            or settings.get("openai_base_url")
            or settings.get("chatgpt_base_url")
        ):
            return "unknown"
        # The official CLI's own default is supported. Explicit models need metadata.
        return "yes" if supported is True or not model else "unknown"

    def is_configured(self) -> bool:
        return bool(config.CODEX_BIN)

    def _command(
        self,
        *,
        allow_native_tools: bool = False,
        auxiliary: bool = False,
        web_search: bool = True,
        model: str = "",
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
        if not self.profile:
            active_provider = config.codex_provider()
            selected_provider = codex_catalog.provider_for(model or "default")
            if model.startswith("provider/") and not selected_provider:
                raise RuntimeFailure("所选模型来源已不可用，请重新选择模型")
            reg_provider = selected_provider or (
                active_provider
                if active_provider and codex_catalog.provider_models(active_provider)
                else None
            )
            if reg_provider:
                name = reg_provider["name"]
                prefix = f"model_providers.{name}."
                overrides: dict[str, Any] = {
                    prefix + "name": name,
                    prefix + "base_url": reg_provider["base_url"],
                    prefix + "wire_api": "responses",
                    prefix + "requires_openai_auth": False,
                }
                if selected_provider:
                    overrides["model_provider"] = name
                    overrides["model_catalog_json"] = reg_provider["model_catalog_json"]
                for key, value in reg_provider["http_headers"].items():
                    overrides[prefix + "http_headers." + key] = value
                for key, value in overrides.items():
                    argv.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
        if auxiliary or not allow_native_tools:
            argv.extend(["--disable", "shell_tool"])
        if auxiliary:
            argv.extend(["-c", 'web_search="disabled"', "-c", 'sandbox_mode="read-only"'])
        elif allow_native_tools:
            web_mode = "live" if web_search else "disabled"
            argv.extend(["-c", f'web_search="{web_mode}"'])
        return argv

    def _env(self) -> dict[str, str]:
        home = self._codex_home()
        env = cli_env({"CODEX_HOME": str(home)})
        if self.profile:
            for key in list(env):
                if key.lower().endswith('_proxy'):
                    del env[key]
            env.update(self.profile.secret_env_resolver())
            return env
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
        experimental=False,
    ) -> tuple[JsonRpcChannel, bool]:
        """Return the channel and whether experimentalApi was accepted."""
        rpc = JsonRpcChannel(
            proc,
            defer_server_requests=experimental,
            idle_timeout=idle_timeout,
            on_idle=on_idle,
            is_idle_paused=is_idle_paused,
        )
        params: dict[str, Any] = {"clientInfo": {"name": "neko-agent", "version": "2.0"}}
        if experimental:
            params["capabilities"] = {"experimentalApi": True}
        try:
            await rpc.request("initialize", params, cancel_event=cancel_event)
        except JsonRpcError as exc:
            if not experimental or exc.code not in _UNSUPPORTED_PARAMS:
                raise
            experimental = False
            params.pop("capabilities")
            await rpc.request("initialize", params, cancel_event=cancel_event)
        rpc.defer_server_requests = experimental
        await rpc.notify("initialized")
        return rpc, experimental

    async def probe_health(self) -> RuntimeHealth:
        if not self.is_configured():
            return RuntimeHealth(False, "not_installed", "未检测到 codex CLI")
        proc = None
        stage = "startup"
        try:
            async with (
                asyncio.timeout(8),
                managed_process(
                    self._command(allow_native_tools=False, auxiliary=True),
                    "/",
                    self._env(),
                    capture_stderr=True,
                ) as proc,
            ):
                stage = "initialize"
                rpc, _ = await self._initialize(proc)
                stage = "account/read"
                account = await rpc.request("account/read", {"refreshToken": False})
                requires_auth = bool(account.get("requiresOpenaiAuth", True))
                if self.profile and requires_auth:
                    # Some CLI versions recover from invalid config using their default provider.
                    # Never route an isolated profile through a personal OpenAI account.
                    logger.warning("Codex health probe failed: isolated profile was not accepted")
                    return RuntimeHealth(False, "unavailable", "本机 Codex 未接受隔离配置，请检查 wire_api 与模型目录")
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
        except (OSError, ValueError, TimeoutError, RuntimeFailure) as exc:
            # CLI output and exception text can contain arbitrary credentials.
            logger.warning(
                "Codex health probe failed: stage=%s timeout=%s returncode=%s stderr_present=%s",
                stage,
                isinstance(exc, TimeoutError),
                proc.returncode if proc is not None else None,
                bool(getattr(proc, "stderr_tail", b"")),
            )
            return RuntimeHealth(False, "unavailable", "Codex app-server 暂不可用")

    async def rate_limits(self) -> dict[str, Any]:
        """Query account/rateLimits/read with clean degradation for custom providers."""
        if not self.is_configured():
            return {}
        async with (
            asyncio.timeout(10),
            managed_process(self._command(allow_native_tools=False, auxiliary=True), "/", self._env()) as proc,
        ):
            rpc, _ = await self._initialize(proc)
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
        started = time.monotonic()
        if not self.is_configured():
            raise RuntimeFailure("未检测到本地 codex CLI")

        model = (turn.model or "").strip()
        raw_effort = (turn.effort or "").strip()
        effort = (
            codex_catalog.align_effort(raw_effort, codex_catalog.supported_efforts(self.name, model or "default"))
            if raw_effort
            else ""
        )

        use_bridge = not self.profile and model.lower().startswith("deepseek")
        if use_bridge and (model not in codex_deepseek.MODELS or not config.DEEPSEEK_API_KEY):
            raise RuntimeFailure("DeepSeek 模型或密钥不可用")

        allow_native_tools = turn.allow_native_tools and not turn.auxiliary
        argv = self._command(
            model=model, allow_native_tools=allow_native_tools, auxiliary=turn.auxiliary,
            web_search=turn.web_backend in ("", "native", "hybrid")
        )
        if not self.profile and model.startswith("provider/"):
            try:
                model = codex_catalog.upstream_model(model, codex_catalog.provider_for(model))
            except ValueError as exc:
                raise RuntimeFailure(str(exc)) from exc
        if turn.web_backend and not allow_native_tools and not turn.auxiliary:
            search_mode = "live" if turn.web_backend in ("native", "hybrid") else "disabled"
            argv.extend(["-c", f'web_search="{search_mode}"'])
        if allow_native_tools and turn.sandbox == "workspace-write":
            # Managed checkouts can prove local build/test commands stayed offline.
            network = "false" if turn.isolated_checkout else "true"
            argv.extend(["-c", f"sandbox_workspace_write.network_access={network}",
                         "-c", "sandbox_workspace_write.writable_roots=[]"])
        if turn.owner_tools:
            if allow_native_tools:
                raise RuntimeFailure("项目工具配置不可用")
            if not turn.app_mcp_context or turn.app_mcp_web:
                raise RuntimeFailure("项目工具配置不可用")
            if not turn.owner_web and (turn.web_mcp or turn.web_backend != "off"):
                raise RuntimeFailure("项目工具配置不可用")
            argv.extend(self._project_overrides(turn.workdir))
        app_web = bool(turn.web_mcp and turn.app_mcp_context and turn.app_mcp_web)
        standalone_web = turn.web_mcp and not app_web
        workdir = await asyncio.to_thread(os.path.abspath, turn.workdir or "/")
        if turn.isolated_auxiliary and turn.app_mcp_context:
            raise RuntimeFailure("Auxiliary inference does not support app tools")
        if turn.isolated_auxiliary:
            argv.extend(await asyncio.to_thread(self._project_overrides, workdir, auxiliary=True, web_mcp=standalone_web))
        if standalone_web:
            argv.extend(codex_mcp_args(turn.trust_turn_id, public_only=turn.isolated_auxiliary))
        development = bool(turn.development and turn.subtask_id and allow_native_tools
                           and turn.sandbox == "workspace-write")
        base_env = environment({**self._env(), **subtask_env(turn.subtask_id)}, development)
        c1 = bool(
            turn.app_mcp_list_subtasks and turn.app_mcp_context and not use_bridge
            and not (turn.owner_tools or turn.auxiliary or turn.subtask_id is not None)
            and os.getenv("NEKO_CODEX_LIST_SUBTASKS_C1") != "0"
        )
        pool = codex_resident.eligible_host(turn, use_bridge=use_bridge)
        context = resident_common.load_context(turn) if pool else None
        if context is not None and context.get("memory_delivery_retry"):
            pool = None
        pid = None
        mcp_snapshot = turn.codex_mcp_snapshot
        if pool and mcp_snapshot is None:
            mcp_snapshot = await asyncio.to_thread(self.mcp_snapshot, workdir)
        # A user-supplied transport for the reserved server name can merge with
        # our per-thread transport. Let the established cold overrides handle it.
        if mcp_snapshot and mcp_snapshot.reserved_name:
            pool = None
        dev_instructions = (turn.system_static or "").strip() or (turn.system_prompt or "").strip()
        if pool:
            digest = resident_common.digest
            pid = codex_resident.ProcessIdentity(
                await asyncio.to_thread(os.path.realpath, argv[0]), self.name, str(self._codex_home()), workdir,
                digest(base_env), digest(argv), turn.web_backend, app_web, c1,
                digest((bool(turn.app_mcp_context), bool(turn.safety_secret_file),
                        (context or {}).get("core_tools"), (context or {}).get("blocked_tools"))),
                turn.safety_hook_url, os.getenv("NEKO_MCP_COMPACT_RESULT", "1"),
                mcp_snapshot.fingerprint, shell_network=turn.shell_network_enabled,
            )
        tid = (codex_resident.ThreadIdentity(
            codex_resident.rollout_key(turn.session_id), resident_common.digest(dev_instructions), model, turn.sandbox,
        ) if pool else None)

        def app_args(ctx_path, secret_path):
            return codex_app_mcp_args(
                ctx_path, safety_hook_url=turn.safety_hook_url,
                safety_secret_file=secret_path, web_tools=app_web,
            ) if turn.app_mcp_context else []

        @asynccontextmanager
        async def connection():
            if pool:
                async with resident_common.main_slot("codex"), pool.lease(pid, tid) as conn:
                    conn.activate(turn, context, rotate=not conn.matches(tid))
                    if conn.rpc is None:
                        if context is not None:
                            await conn.open_mcp(turn, workdir, web_tools=app_web)
                        resident_env = resident_common.with_loopback_no_proxy(base_env) if context is not None else base_env
                        proc = await conn.stack.enter_async_context(managed_process(
                            argv, workdir, resident_env, limit=CODEX_LINE_LIMIT, capture_stderr=not self.profile,
                        ))
                        conn.rpc, conn.experimental = await self._initialize(
                            proc, cancel_event, turn.idle_timeout, turn.on_idle, turn.is_idle_paused, c1,
                        )
                        conn.stack.push_async_callback(conn.rpc.close)
                    yield conn, conn.rpc, conn.experimental
                return
            cold_argv = argv + app_args(turn.app_mcp_context, turn.safety_secret_file)
            if turn.owner_tools:
                # Do not send the first turn before the scoped tools are ready.
                cold_argv += ["-c", f"mcp_servers.{APP_MCP_NAME}.required=true"]
            bridge = (codex_deepseek.bridge(
                model, cold_argv, base_env, allow_tools=allow_native_tools or turn.owner_tools or turn.web_mcp,
                metered_request=turn.metered_request,
            ) if use_bridge else nullcontext(base_env))
            selection = (resident_common.main_slot("codex")
                         if resident_common.main_turn(turn) else nullcontext())
            async with selection, codex_resident.cold_writer(turn), bridge as child_env:
                async with managed_process(cold_argv, workdir, child_env, limit=CODEX_LINE_LIMIT, capture_stderr=not self.profile) as proc:
                    rpc, experimental = await self._initialize(
                        proc, cancel_event, turn.idle_timeout, turn.on_idle, turn.is_idle_paused, c1,
                    )
                    try:
                        yield None, rpc, experimental
                    finally:
                        if isinstance(rpc, JsonRpcChannel):
                            await rpc.close()

        async with turn.timeout_context():
            for attempt in range(2 if pool else 1):
                submitted = False
                rejected_missing = False
                try:
                    async with connection() as (conn, rpc, experimental):
                        mode = 0
                        if conn:
                            rpc.set_turn_hooks(turn.idle_timeout, turn.on_idle, turn.is_idle_paused)
                        if conn and conn.matches(tid):
                            thread_id, resumed, active_c1 = conn.thread_id, True, conn.thread_c1
                            mode = 1
                        else:
                            rotate_existing = bool(conn and tid.requested_id in conn.held_ids)
                            if conn and conn.thread_id:
                                mode = 2
                                await rpc.request("thread/unsubscribe", {"threadId": conn.thread_id}, cancel_event=cancel_event)
                            if conn and tid.requested_id:
                                conn.held_ids.add(tid.requested_id)
                            thread_id, resumed, active_c1 = await self._prepare_thread(
                                rpc, turn, workdir, development, allow_native_tools,
                                dev_instructions, model, use_bridge, experimental, cancel_event, rotate_existing,
                                conn.thread_config() if conn else {},
                            )
                            if conn:
                                conn.thread_id, conn.thread_identity, conn.thread_c1 = thread_id, tid, active_c1
                                conn.threads += 1
                                conn.held_ids.add(codex_resident.rollout_key(thread_id))
                        if isinstance(rpc, JsonRpcChannel):
                            rpc.defer_server_requests = bool(experimental and active_c1 and c1)
                        meta = {"resumed": resumed}
                        if conn:
                            meta["resident_reused"] = mode
                        yield RuntimeEvent("session", thread_id, meta)
                        yield RuntimeEvent("progress", "已就绪，正在分析任务…")

                        async def start_turn(params, *, mode=mode, attempt=attempt):
                            nonlocal submitted, rejected_missing
                            if conn:
                                if not conn.alive or rpc.proc.stdin.is_closing():
                                    raise RuntimeTransportClosed("Codex 主聊进程在提交轮次前退出")
                                if cancel_event is not None and cancel_event.is_set():
                                    raise asyncio.CancelledError
                            ready_ms = int((time.monotonic() - started) * 1000)
                            submitted = True
                            try:
                                result = await rpc.request("turn/start", params, cancel_event=cancel_event)
                            except JsonRpcError as exc:
                                # Don't confuse JSON-RPC invalid params with an upstream HTTP 400.
                                failure = _turn_failure("Codex 请求失败", exc.detail)
                                if isinstance(failure, RuntimeRequestRejected):
                                    raise failure from exc
                                detail = str(exc).lower()
                                rejected_missing = bool(conn and exc.code in (-32600, -32602, -32000) and
                                    any(x in detail for x in ("thread not found", "no thread with id", "thread is not loaded")))
                                raise
                            ident = (result.get("turn") or {}).get("id")
                            if conn and not ident:
                                raise RuntimeFailure("Codex 未确认本轮编号，已停止以避免重复执行")
                            if conn:
                                await asyncio.to_thread(telemetry.record_event, (
                                    "codex_resident_cold_start", "codex_resident_hit", "codex_resident_thread_rotated",
                                )[mode])
                                if attempt:
                                    await asyncio.to_thread(telemetry.record_event, "codex_resident_crash_recovered")
                            return ident, (ready_ms, mode) if conn else None

                        async with aclosing(self._stream_turn(
                            turn, rpc, thread_id, resumed, active_c1, model, effort, use_bridge,
                            workdir, development, cancel_event, conn, start_turn,
                        )) as events:
                            async for event in events:
                                yield event
                    return
                except (RuntimeTransportClosed, ConnectionError, JsonRpcError) as exc:
                    # Losing a response is not proof that Codex did not run the
                    # turn. Only replay before submission or a negative ack
                    # proving that the thread was never found.
                    if pool and not attempt and (rejected_missing or (
                        not submitted and not isinstance(exc, JsonRpcError)
                    )):
                        continue
                    if pool and submitted and not isinstance(exc, JsonRpcError):
                        raise RuntimeFailure("Codex 已提交本轮后断开，未自动重放") from exc
                    raise

    async def _prepare_thread(self, rpc, turn, workdir, development, allow_native_tools,
                              dev_instructions, model, use_bridge, c1, cancel_event, rotate_existing, config_overrides):
        thread_opts: dict[str, Any] = {
            **config_overrides,
            "cwd": workdir,
            "approvalPolicy": "on-request" if development else "never",
            "sandbox": turn.sandbox if allow_native_tools else "read-only",
        }
        if self.profile:
            thread_opts["modelProvider"] = "custom"
        if turn.isolated_auxiliary:
            thread_opts["ephemeral"] = True
        if dev_instructions:
            thread_opts["developerInstructions"] = dev_instructions
        if model and model != "default" and not use_bridge:
            thread_opts["model"] = model

        resumed = False
        thread_result: dict[str, Any] | None = None
        if turn.session_id and not rotate_existing:
            try:
                valid_uuid = str(uuid.UUID(turn.session_id))
                thread_result = await rpc.request(
                    "thread/resume",
                    {**thread_opts, "threadId": valid_uuid, "excludeTurns": True},
                    cancel_event=cancel_event,
                )
                resumed = True
            except (RuntimeOutputTooLarge, RuntimeTransportClosed):
                raise
            except ValueError as exc:
                if isinstance(exc, JsonRpcError):
                    failure = _turn_failure("Codex 会话恢复失败", exc.detail)
                    if isinstance(failure, RuntimeRequestRejected) and failure.invalid_history:
                        raise failure from exc
                if turn.require_session or turn.owner_tools:
                    raise RuntimeSessionUnavailable("无法安全续接已绑定的原生会话，已阻止新建独立会话") from None
                thread_result = None

        if thread_result is None:
            if turn.require_session or (turn.owner_tools and turn.session_id):
                raise RuntimeSessionUnavailable("缺少已绑定的 Codex 会话，已停止执行")
            if c1:
                thread_opts["dynamicTools"] = _list_subtasks_dynamic_tools()
            try:
                thread_result = await rpc.request("thread/start", thread_opts, cancel_event=cancel_event)
            except JsonRpcError as exc:
                if not c1 or exc.code not in _UNSUPPORTED_PARAMS:
                    raise
                # Older app-servers may reject dynamicTools. Retry only
                # registration, before any model turn or tool execution.
                thread_opts.pop("dynamicTools")
                c1 = False
                rpc.defer_server_requests = False
                thread_result = await rpc.request("thread/start", thread_opts, cancel_event=cancel_event)

        return _thread_id(thread_result, turn), resumed, c1

    async def _stream_turn(self, turn, rpc, thread_id, resumed, c1, model, effort, use_bridge,
                           workdir, development, cancel_event, conn, start_turn):
        control = turn.control
        midloop = turn.midloop_steer if not control and not use_bridge else None
        current_text = turn.user_text
        if not resumed:
            fallback = turn.fallback_prompt_factory() if turn.fallback_prompt_factory else turn.fallback_prompt
            current_text = fallback or current_text
        current_msg_id = control.initial_message_id if control else None
        include_image = bool(turn.images)
        turns_completed = 0
        total_tokens = 0
        usage_totals: dict[str, int] = {}

        worker_command_may_network = not (turn.isolated_checkout and turn.sandbox == "workspace-write")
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
            if turn.sandbox == "read-only" and (turn.shell_network_enabled or turn.main_session):
                turn_params["sandboxPolicy"] = {"type": "readOnly", "networkAccess": turn.shell_network_enabled}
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

            turn_id, ready = await start_turn(turn_params)
            if ready is not None:
                yield RuntimeEvent("meta", meta={"codex_ready": ready})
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
            context_tokens = None
            first_step_usage: dict[str, int] | None = None
            nudge_main = (
                resident_common.main_turn(turn) and turn.allow_native_tools and turn.app_mcp_context
                and not (control or use_bridge) and turn_id
            )
            native_tool_steps = 0
            steer_sent = False
            final_output = False
            empty_assistant_item = False
            steer_wake = midloop.wake_event() if midloop and turn_id else None

            try:
                while True:
                    packet, steered_now = await _next_notification_or_steer(
                        rpc,
                        cancel_event,
                        (
                            control.steer_event if control and not steer_sent
                            else steer_wake if not final_output else None
                        ),
                        prioritize_notification=midloop is not None,
                    )
                    if steered_now and midloop is not None:
                        steer_wake.clear()
                        pending = midloop.peek_pending()
                        if not pending:
                            continue
                        inputs = [{
                            "type": "text",
                            "text": "\n\n".join(message.text for message in pending if message.text),
                            "text_elements": [],
                        }]
                        inputs.extend(
                            {"type": "image", "url": f"data:{mime};base64,{b64encode(data).decode('ascii')}"}
                            for message in pending for mime, data in message.images
                        )
                        ids = [message.id for message in pending]
                        if not await _steer_turn(rpc, thread_id, turn_id, inputs, cancel_event):
                            steer_wake = None
                            continue
                        midloop.commit_claimed(ids)
                        if conn:
                            conn.steer(midloop.reply_id(), inputs[0]["text"])
                        turn_segments.clear()
                        turn_by_id.clear()
                        turn_action_boundary = 0
                        turn_current_seg = None
                        turn_chunks.clear()
                        # Recheck for messages accepted during the RPC.
                        steer_wake.set()
                        yield RuntimeEvent("steered", ids)
                        continue
                    if steered_now:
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
                        if development and packet["method"] == "item/commandExecution/requestApproval":
                            approved = await _approve_command(
                                packet.get("params"), turn, thread_id, turn_id, cancel_event,
                            )
                            if approved and not worker_command_may_network:
                                # Approval may run a command outside the offline sandbox.
                                # Record possible contact even if the worker is interrupted.
                                approval = packet["params"]
                                yield RuntimeEvent("step", summarize_step(
                                    "command", {"id": approval["itemId"], "command": approval["command"]},
                                    workdir=workdir, status="running",
                                ), {"command_may_network": True})
                            await rpc.respond(packet, {"decision": "accept" if approved else "decline"})
                            continue
                        if c1 and await _forward_list_subtasks(rpc, packet, thread_id, turn_id, cancel_event):
                            turn_action_boundary = len(turn_segments)
                            turn_current_seg = None
                            continue
                        logger.warning("Codex 收到未桥接服务端请求：%s", packet.get("method"))
                        await rpc.reject(packet)
                        continue
                    method = packet.get("method")
                    if not method:
                        continue  # A timed-out RPC can still receive a late reply.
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
                            final_output |= phase == "final_answer"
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
                            final_output |= aphase == "final_answer"
                            if isinstance(aid, str) and isinstance(aphase, str) and aphase:
                                item_phases[aid] = aphase
                        builtin_web = _builtin_web_item(item)
                        kind = "web" if builtin_web else _codex_step_kind(itype)
                        if kind:
                            item_id = item.get("id")
                            if item_id is not None:
                                item_started[str(item_id)] = time.monotonic()
                            if kind not in ("thinking", "reasoning", "plan"):
                                turn_action_boundary = len(turn_segments)
                                turn_current_seg = None
                            step = summarize_step(
                                kind, item, workdir=workdir, status="running"
                            )
                            yield RuntimeEvent("step", step, {
                                "builtin_web": builtin_web,
                                "mcp_server": item.get("server") or item.get("namespace"),
                                "command_may_network": worker_command_may_network,
                            })
                    elif method == "item/completed":
                        item = params.get("item") or {}
                        itype = item.get("type", "")
                        item_id = item.get("id")
                        if itype in ("agentMessage", "agent_message"):
                            prev_phase = (
                                item_phases.get(str(item_id))
                                if item_id is not None
                                else None
                            )
                            aphase = _message_phase(item) or prev_phase
                            if isinstance(item.get("text"), str) and not item["text"].strip():
                                empty_assistant_item = True
                            final_output |= aphase == "final_answer"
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
                            # Persist only completed public updates, never partial deltas.
                            if turn.subtask_id is not None and not turn.auxiliary and aphase in ("commentary", "intermediate"):
                                segment = turn_by_id.get(item_id) if isinstance(item_id, str) else turn_current_seg
                                text = item.get("text")
                                if text is None and segment:
                                    text = "".join(segment["chunks"])
                                if isinstance(text, str) and text.strip():
                                    yield RuntimeEvent("progress", text, {"phase": aphase})
                        else:
                            builtin_web = _builtin_web_item(item)
                            kind = "web" if builtin_web else _codex_step_kind(itype)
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
                                    if raw_status == "failed" or item.get("success") is False
                                    or (isinstance(code, int) and code != 0)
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
                                mcp_server = item.get("server") or item.get("namespace")
                                meta = {"builtin_web": builtin_web, "mcp_server": mcp_server,
                                        "command_may_network": worker_command_may_network}
                                if kind == "mcp" and is_decision_card_tool(
                                    item.get("tool"), server=mcp_server, arguments=item.get("arguments"),
                                ):
                                    meta["decision_card_tool"] = True
                                yield RuntimeEvent("step", step, meta)
                                if nudge_main and not final_output and counts_for_main_chat_budget(step, meta):
                                    native_tool_steps += 1
                                    if native_tool_steps == MAIN_CHAT_STEP_BUDGET:
                                        # Host guidance, not a user follow-up: no claim, re-anchor or stream reset.
                                        await _steer_turn(rpc, thread_id, turn_id, [{
                                            "type": "text", "text_elements": [],
                                            "text": f"Main chat has used {native_tool_steps} tool steps. Conclude from the "
                                                    "evidence now, or use dispatch_subtask for remaining authorized "
                                                    "work instead of another local check. You can still use "
                                                    "present_options for confirmation or choices. If a preference write "
                                                    "was blocked by untrusted_source_guard, call present_options with "
                                                    "the returned preference_write before concluding. Do not duplicate "
                                                    "a dispatch or act on a pending choice.",
                                        }], cancel_event)
                                # Hybrid can switch to built-in tools in the same turn
                                # after an item fails. Turn-level rejection is handled separately.
                                if (
                                    kind == "web" and not builtin_web and st == "failed"
                                    and turn.web_backend == "native"
                                ):
                                    raise NativeSearchFailure("Codex 原生搜索失败")
                    elif method == "thread/tokenUsage/updated":
                        last = (params.get("tokenUsage") or {}).get("last") or {}
                        total = last.get("totalTokens")
                        if isinstance(total, int) and total > 0:
                            reported_tokens = (reported_tokens or 0) + total
                        for field, key in (
                            ("inputTokens", "input_tokens"),
                            ("outputTokens", "output_tokens"),
                            ("cachedInputTokens", "cached_input_tokens"),
                        ):
                            if type(last.get(field)) is int:
                                usage[key] = usage.get(key, 0) + last[field]
                        depth = last.get("inputTokens")
                        if type(depth) is not int and type(total) is int and type(last.get("outputTokens")) is int:
                            depth = total - last["outputTokens"]
                        if type(depth) is int and depth >= 0:
                            context_tokens = depth
                        if first_step_usage is None and type(depth) is int and depth > 0:
                            first_step_usage = {
                                "first_step_input_tokens": depth,
                                "first_step_cached_input_tokens": last.get("cachedInputTokens", 0),
                            }
                    elif method == "error":
                        if params.get("willRetry"):
                            continue
                        err = params.get("error")
                        if isinstance(err, dict):
                            err = {**params, **err}
                        raise _turn_failure("Codex 流式错误", err or params)
                    elif method == "turn/completed":
                        turn_obj = params.get("turn") or {}
                        if conn and turn_obj.get("id") != turn_id:
                            continue
                        status = turn_obj.get("status")
                        if status == "failed":
                            raise _turn_failure("Codex 执行失败", turn_obj.get("error"))
                        if reported_tokens is not None or usage or context_tokens is not None:
                            reported_tokens = reported_tokens or sum(usage.get(k, 0) for k in ("input_tokens", "output_tokens"))
                            total_tokens += reported_tokens
                            for k, v in usage.items():
                                usage_totals[k] = usage_totals.get(k, 0) + v
                            usage_meta = dict(usage, context_tokens=context_tokens)
                            if first_step_usage:
                                usage_meta.update(first_step_usage)
                            yield RuntimeEvent(
                                "usage",
                                total_tokens,
                                usage_meta,
                            )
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
                        if conn:
                            conn.deactivate()
                            conn.turns += 1
                            conn.keep = True
                        yield RuntimeEvent(
                            "done",
                            None,
                            {
                                "thread_id": thread_id,
                                "turn_id": turn_id,
                                "num_turns": turns_completed,
                                "cached_input_tokens": usage_totals.get("cached_input_tokens", 0),
                                **({"invalid_native_history": True} if empty_assistant_item else {}),
                            },
                        )
                        return
            except asyncio.CancelledError:
                with suppress(OSError, ValueError, RuntimeError, TimeoutError):
                    async with asyncio.timeout(0.4):
                        if turn_id:
                            await rpc.request(
                                "turn/interrupt",
                                {"threadId": thread_id, "turnId": turn_id},
                            )
                raise


def _command_directory(workdir, turn_dir, cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not turn_dir:
        return None
    try:
        root = Path(effective_workdir(workdir))
        actual = Path(effective_workdir(cwd))
        if (root == Path(effective_workdir(turn_dir)) and actual.is_relative_to(root)
                and str(actual).isprintable()):
            return str(actual)
    except RuntimeFailure:
        pass
    return None


def _command_summary():
    from backend.core import i18n, storage

    with storage.database() as db:
        return i18n.ui_text(db, "subtask.command_permission")


async def _approve_command(params, turn, thread_id, turn_id, cancel_event):
    """Only the current worker may ask for one explicit sandbox exception."""
    from backend.safety.broker import get_approval_broker
    from backend.safety.policy import (
        PolicyDecision,
        compute_fingerprint,
        get_policy_engine,
        get_safety_context,
        redact_preview,
    )

    ctx = get_safety_context()
    if (not turn.development or not isinstance(params, dict) or not turn_id
            or params.get("threadId") != thread_id or params.get("environmentId") not in (None, "local")
            or params.get("turnId") != turn_id or not params.get("itemId")
            or ctx.scope_type != "subtask" or not ctx.subtask_attempt or not ctx.subtask_id
            or ctx.subtask_id != turn.subtask_id
            or params.get("kind", "command") != "command"
            or params.get("networkApprovalContext") or params.get("additionalPermissions")):
        return False
    command = params.get("command")
    if not isinstance(command, str) or not command.strip() or command != redact_preview(command):
        return False
    if any(not c.isprintable() and c not in "\n\t" for c in command):
        return False
    cwd = await asyncio.to_thread(_command_directory, ctx.workdir, turn.workdir, params.get("cwd"))
    if not cwd or redact_preview(cwd) != cwd:
        return False
    policy = get_policy_engine().evaluate("run_command", {"command": command}, cwd=cwd,
                                          session_key=ctx.session_key, adapter=ctx.adapter)
    broker = get_approval_broker()
    if policy.level == "L3":
        await asyncio.to_thread(
            broker.record_audit, ctx=ctx, tool_name="native_command", decision=policy,
            outcome="hard_denied", reason=policy.summary,
        )
        return False
    preview = f"cd {shlex.quote(cwd)}\n{command}"
    if redact_preview(preview) != preview:
        return False
    summary = await asyncio.to_thread(_command_summary)
    decision = PolicyDecision(
        level="L2", category=policy.category, rule_id="l2.native_command", summary=summary,
        preview=preview,
        canonical_resource=cwd, payload_sha256=policy.payload_sha256,
        fingerprint=compute_fingerprint("native_command", f"{cwd}\0{command}"),
    )
    grant = await broker.request_and_wait(
        "native_command", decision, ctx=ctx, cancel_event=cancel_event,
    )
    if not grant.approved or (cancel_event and cancel_event.is_set()):
        return False
    # A symlink may have been retargeted while waiting for the user.
    if cwd != await asyncio.to_thread(_command_directory, ctx.workdir, turn.workdir, params.get("cwd")):
        return False
    consumed = await asyncio.to_thread(broker.verify_and_consume_token, grant.token, decision.fingerprint)
    return consumed and not (cancel_event and cancel_event.is_set())
