"""Native GitHub Copilot CLI ACP v1 runtime adapter (`copilot --acp`).

Supports:
- Isolated COPILOT_HOME ($AGENT_HOME/native/copilot) so Neko never pollutes ~/.copilot/session-state
- ACP v1 initialize handshake with github.com/copilot events
- Native Queue (TurnControl.pop_next) & in-place `_session/steering` (with session/cancel fallback)
- Session resume via ACP `session/load` only
- `elicitation/create` (mode="form") only when an interactive responder is bound
- `session/request_permission` gated fail-closed through Neko L0-L3 safety policy & ApprovalBroker
- `session/set_config_option` for `contextTier` (`default` / `long_context`), `model`, `reasoning_effort`
- `--additional-mcp-config`, `--disable-builtin-mcps`, `--secret-env-vars`, per-prompt usage events
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from base64 import b64encode
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from contextvars import Context
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from backend.core import config, file_lock, fs_security, i18n, process_control
from backend.runtime import app_mcp, copilot_catalog
from backend.runtime.adapters import resident_common
from backend.runtime.adapters.base import (
    PendingMessage,
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
    RuntimeTurn,
    SteerMessage,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    JsonRpcError,
    RuntimeTransportClosed,
    cli_env,
    managed_process,
    read_jsonl,
    send_jsonl,
    subtask_env,
    wait_or_cancel,
)
from backend.runtime.step_summary import (
    is_decision_card_tool,
    redact_sensitive,
    summarize_step,
)
from backend.safety import policy
from backend.safety.secret_detector import (
    redact_peer_text,
    redact_secret_fields,
    safe_identifier,
)
from backend.version import VERSION

logger = logging.getLogger(__name__)

IDLE_SECONDS = 90
CANCEL_SECONDS = 5
SETUP_SECONDS = 30
_BINARY_TTL = 10.0
_BINARY_LOCK = threading.Lock()
_BINARY_CACHE: tuple[tuple, str, float] | None = None
_STARTUP_BIN = config.COPILOT_BIN
_ANSI_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_SETUP_METHODS = {"session/new", "session/load", "session/close", "session/set_model", "session/set_config_option"}
_PRE_EXECUTION_REJECTIONS = frozenset({-32600, -32601, -32602})
_AUTH_ENV_KEYS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
_SECRET_ENV_REDACT_NAMES = (
    "COPILOT_GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "PERSONAL_AGENT_TOKEN",
    "AGENT_TOKEN",
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "PA_SAFETY_SECRET",
)


class CopilotFailure(RuntimeFailure):
    """Only a host-owned message key and a normalized stop reason cross the UI boundary."""

    def __init__(self, key: str = "chat.provider_error", *, reason: str = "") -> None:
        self.message_key = key
        self.stop_reason = reason
        super().__init__(self.user_message())

    def user_message(self, language: str = i18n.DEFAULT_LANGUAGE) -> str:
        return i18n.t(self.message_key, language, provider="GitHub Copilot")


class CopilotAcpUnavailable(CopilotFailure):
    """Raised when `copilot --acp` cannot initialize on this host."""


class CopilotResumeRejected(CopilotFailure):
    """Raised when `session/load` rejects a stale or mismatched sessionId."""


class CopilotTurnFailed(CopilotFailure):
    def __init__(self, reason: str) -> None:
        super().__init__("copilot.incomplete", reason=reason)


class CopilotIndeterminateTurn(CopilotFailure, RuntimeIndeterminateTurn):
    """A submitted operation must not be retried without user confirmation."""


class CopilotIdleTimeout(CopilotIndeterminateTurn, RuntimeIdleTimeout):
    """Preserve idle-timeout handling while preventing automatic replay."""


def _rpc_error_key(code: int | None) -> str:
    if code == -32000:
        return "copilot.sign_in"
    if code == -32602:
        return "chat.invalid_request"
    return "chat.provider_error"


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _validate_initialize(result: dict[str, Any]) -> None:
    version = result.get("protocolVersion")
    if type(version) is not int or version != 1:
        raise CopilotAcpUnavailable("copilot.install")


def _new_session_id(result: dict[str, Any]) -> str:
    sid = safe_identifier(result.get("sessionId"))
    if not sid:
        raise CopilotAcpUnavailable()
    return sid


def _stop_reason(result: dict[str, Any]) -> str:
    reason = _text(result.get("stopReason"))
    if reason in ("cancelled", "refusal", "max_turn_requests", "max_tokens"):
        return reason
    if not result.get("error") and reason in ("end_turn", "stop_sequence"):
        return reason
    return "error"


def invalidate_copilot_binary_cache() -> None:
    global _BINARY_CACHE
    with _BINARY_LOCK:
        _BINARY_CACHE = None


def _resolve_copilot_binary(raw: str, configured: str) -> str:
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return str(candidate.absolute())
        return shutil.which(raw, path=cli_env().get("PATH")) or ""
    # Honor an in-process override, but don't pin the PATH result from config import.
    if configured and configured != _STARTUP_BIN and Path(configured).is_file():
        return str(Path(configured).absolute())
    return config.detect_copilot_binary()


def copilot_binary() -> str:
    """Cache discovery, not launcher trust. An explicitly empty COPILOT_BIN disables discovery."""
    global _BINARY_CACHE
    raw = _text(copilot_catalog.options().get("bin"))
    configured = config.COPILOT_BIN
    key = (
        os.getenv("COPILOT_BIN"), os.getenv("PATH", ""), os.getenv("APPDATA", ""),
        os.getenv("LOCALAPPDATA", ""), configured, raw,
    )
    with _BINARY_LOCK:
        if _BINARY_CACHE is not None:
            prior, binary, until = _BINARY_CACHE
            if prior == key and time.monotonic() < until and (not binary or Path(binary).is_file()):
                return binary
        binary = _resolve_copilot_binary(raw, configured)
        _BINARY_CACHE = (key, binary, time.monotonic() + _BINARY_TTL)
        return binary


def check_isolated_home_path(home: Path) -> None:
    if home.is_relative_to((Path.home() / ".copilot").resolve()):
        raise RuntimeFailure("COPILOT_HOME 不能直接指向用户默认 ~/.copilot 目录")


def ensure_isolated_home(home: Path | None = None) -> Path:
    """Use only Neko's configured home; never import a personal CLI account."""
    target = (home or config.resolve_copilot_home()).resolve()
    check_isolated_home_path(target)
    fs_security.ensure_private_dir(target)
    # --additional-mcp-config augments (never replaces) the user's JSONC configuration.
    # Refuse it rather than modifying a user-managed file or launching unknown servers.
    mcp = target / "mcp-config.json"
    if mcp.exists() or fs_security.is_symlink_or_reparse(mcp):
        raise CopilotAcpUnavailable("copilot.isolation")
    for name in ("config.json", "settings.json"):
        path = target / name
        if fs_security.is_symlink_or_reparse(path):
            raise CopilotAcpUnavailable("copilot.isolation")
        if not path.exists():
            continue
        if not path.is_file() or path.stat().st_nlink != 1 or not fs_security.is_owned_by_current_user(path):
            raise CopilotAcpUnavailable("copilot.isolation")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise CopilotAcpUnavailable("copilot.isolation") from None
        if not isinstance(data, dict):
            raise CopilotAcpUnavailable("copilot.isolation")
        # Old isolated homes may still carry workspace trust from an interactive login.
        clean = {}
        for key, value in data.items():
            field = key.lower().replace("_", "")
            if field in {"installedplugins", "enabledplugins", "plugins", "hooks", "permissions"} and value:
                raise CopilotAcpUnavailable("copilot.isolation")
            if field not in {"trustedfolders", "mcpservers", "mcpconfig", "mcp"}:
                clean[key] = value
        if clean != data:
            fs_security.atomic_write_text(path, json.dumps(clean, ensure_ascii=False), private=True)
    return target


def copilot_env(
    *,
    home: Path | None = None,
    subtask_id: int | None = None,
    extra: dict[str, str] | None = None,
    interactive_auth: bool = False,
) -> dict[str, str]:
    """Build sanitized child environment with isolated COPILOT_HOME and auth pass-through."""
    isolated = ensure_isolated_home(home)
    env = cli_env(subtask_env(subtask_id), interactive_auth=interactive_auth)
    for key in _AUTH_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            env[key] = val
    if extra:
        env.update(extra)
    env.pop("COPILOT_ALLOW_ALL", None)
    env["COPILOT_HOME"] = str(isolated)
    env["COPILOT_MCP_TOOL_CACHE"] = "false"
    return env


def parse_usage(raw: Any) -> dict[str, Any]:
    """Extract normalized token, reasoning, and Copilot billing usage from ACP or usage file."""
    data = _record(raw)
    out: dict[str, Any] = {}
    for target, keys in (
        ("input_tokens", ("inputTokens", "input_tokens", "promptTokens", "prompt_tokens")),
        ("output_tokens", ("outputTokens", "output_tokens", "completionTokens", "completion_tokens")),
        ("cached_input_tokens", ("cachedReadTokens", "cacheReadTokens", "cached_input_tokens", "cachedInputTokens")),
        ("reasoning_tokens", ("reasoningTokens", "reasoning_tokens", "thoughtTokens")),
        ("total_tokens", ("totalTokens", "total_tokens")),
    ):
        for k in keys:
            val = data.get(k)
            if type(val) is int and val >= 0:
                out[target] = val
                break
    for target, keys in (
        ("premium_requests", ("premiumRequests", "premium_requests", "totalPremiumRequests")),
        ("ai_credits", ("aiCredits", "ai_credits", "creditsUsed", "cost")),
    ):
        for k in keys:
            val = data.get(k)
            if type(val) in (int, float) and val >= 0:
                out[target] = float(val)
                break
    return out


def _form_text(text: str, workdir: str | None = None) -> str:
    cleaned = redact_sensitive(redact_peer_text(_ANSI_CSI.sub("", text)), workdir)
    if cleaned.isprintable():
        return cleaned
    return "".join(ch if ch.isprintable() else " " for ch in cleaned)


def _safe_agent_id(value: object) -> str:
    # A rejected subagent ID must never route its text into the foreground reply.
    return "" if value in (None, "") else safe_identifier(value) or "[已隐藏]"


def elicitation_to_decision_card(params: dict[str, Any]) -> dict[str, Any]:
    """Map an ACP `elicitation/create` (`mode: "form"`) request into a Neko `present_options` card."""
    message = _form_text(_text(params.get("message"))) or "请确认以下选项以继续："
    schema = _record(params.get("requestedSchema"))
    props = _record(schema.get("properties"))
    questions: list[dict[str, Any]] = []
    options: list[dict[str, Any]] = []

    if len(props) == 1:
        field_name, raw_spec = next(iter(props.items()))
        spec = _record(raw_spec)
        choices = _schema_choices(spec)
        if choices:
            default_val = spec.get("default")
            for idx, (val, label) in enumerate(choices[:6]):
                options.append(
                    {
                        "id": f"opt_{idx}",
                        "label": _form_text(label),
                        "value": _form_text(str(val)),
                        "recommended": (default_val == val) if default_val is not None else idx == 0,
                    }
                )
            return {
                "body": message,
                "field": _form_text(field_name),
                "options": options,
                "allow_freeform": spec.get("type") == "string" and not spec.get("enum"),
            }

    for idx, (field_name, raw_spec) in enumerate(props.items()):
        spec = _record(raw_spec)
        q_title = _form_text(_text(spec.get("title")) or _text(spec.get("description")) or field_name)
        choices = _schema_choices(spec)
        default = spec.get("default")
        if isinstance(default, str):
            default = _form_text(default)
        elif type(default) not in (bool, int, float):
            default = None
        questions.append(
            {
                "id": f"field_{idx}",
                "title": q_title,
                "type": _form_text(_text(spec.get("type"))) or "string",
                "default": default,
                "options": [
                    {"id": f"opt_{i}", "label": _form_text(label)}
                    for i, (_, label) in enumerate(choices[:6])
                ],
            }
        )
    return {
        "body": message,
        "questions": questions,
        "options": options,
    }


def _schema_choices(spec: dict[str, Any]) -> list[tuple[Any, str]]:
    if isinstance(spec.get("oneOf"), list):
        out = []
        for item in spec["oneOf"]:
            if isinstance(item, dict) and "const" in item:
                out.append((item["const"], _text(item.get("title")) or str(item["const"])))
        if out:
            return out
    if isinstance(spec.get("enum"), list):
        return [(v, str(v)) for v in spec["enum"]]
    if spec.get("type") == "boolean":
        return [(True, "是"), (False, "否")]
    items = _record(spec.get("items"))
    if isinstance(items.get("anyOf"), list):
        return [
            (item["const"], _text(item.get("title")) or str(item["const"]))
            for item in items["anyOf"]
            if isinstance(item, dict) and "const" in item
        ]
    if isinstance(items.get("enum"), list):
        return [(v, str(v)) for v in items["enum"]]
    return []


def decision_choice_to_elicitation_response(
    params: dict[str, Any],
    choice: dict[str, Any] | None,
) -> dict[str, Any]:
    """Convert a user's Neko decision card response into an ACP elicitation result."""
    if not choice:
        return {"action": "decline"}
    action = str(choice.get("action") or "accept").strip().lower()
    if action in ("decline", "cancel"):
        return {"action": action}
    if isinstance(choice.get("content"), dict):
        return {"action": "accept", "content": choice["content"]}
    schema = _record(params.get("requestedSchema"))
    props = _record(schema.get("properties"))
    if len(props) == 1 and "value" in choice:
        field_name, raw_spec = next(iter(props.items()))
        spec = _record(raw_spec)
        val = choice["value"]
        if spec.get("type") == "boolean" and isinstance(val, str):
            val = val.strip().lower() in ("true", "yes", "1", "是")
        return {"action": "accept", "content": {field_name: val}}
    return {"action": "decline"}


def _permission_cancelled() -> dict[str, Any]:
    return {"outcome": {"outcome": "cancelled"}}


class _CopilotRpcChannel(JsonRpcChannel):
    """Full-duplex ACP v1 JSON-RPC channel with single-reader demultiplexing.

    Allows concurrent in-flight RPCs (e.g. `_session/steering` while `session/prompt`
    is running) plus bidirectional server-to-client requests (`elicitation/create`,
    `session/request_permission`) without contending on `proc.stdout`.
    """

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        on_server_request: Callable[[dict[str, Any]], Any] | None = None,
        permission_cancelled: Callable[[], bool] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(proc, version=True, **kwargs)
        self._on_server_request = on_server_request
        self._pending: dict[int, tuple[
            asyncio.Future[dict[str, Any]], Callable[[], asyncio.Future[bool]] | None,
        ]] = {}
        self._injection_ready: asyncio.Future[bool] | None = None
        self.prompt_id: int | None = None
        self._notif_callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._reader_task: asyncio.Task[None] | None = None
        self._reader_error: BaseException | None = None
        self._server_tasks: set[asyncio.Task[None]] = set()
        self._permissions: dict[asyncio.Task[None], Any] = {}
        self._permission_cancelled = permission_cancelled
        self._write_lock = asyncio.Lock()

    def _ensure_reader(self) -> None:
        if self._reader_error is not None:
            raise self._reader_error
        if self._reader_task is None:
            # The reader outlives the originating chat's SafetyContext.
            self._reader_task = asyncio.create_task(self._read_loop(), context=Context())

    async def _send(self, payload: dict[str, Any], on_sent: Callable[[], None] | None = None) -> None:
        async with self._write_lock:
            await send_jsonl(self.proc, payload, on_written=on_sent)

    async def cancel_permissions(self) -> None:
        # Answer ACP immediately, without waiting for the broker's database cleanup.
        if not self._permissions:
            return
        async with self._write_lock:
            pending, self._permissions = self._permissions, {}
            for rid in pending.values():
                await send_jsonl(
                    self.proc, {**self.version, "id": rid, "result": _permission_cancelled()}
                )

    async def _dispatch_server_request(
        self, packet: dict[str, Any], prompt_id: int | None, injection_ready: asyncio.Future[bool] | None,
    ) -> None:
        permission = packet["method"] == "session/request_permission"
        task = asyncio.current_task()
        if permission and task not in self._permissions:
            return
        response = {**self.version, "id": packet["id"]}
        ready = injection_ready is None or await asyncio.shield(injection_ready)
        if permission and (not ready or prompt_id is None or prompt_id != self.prompt_id
                           or injection_ready is not self._injection_ready):
            response["result"] = _permission_cancelled()
        elif not ready and packet["method"] == "elicitation/create":
            response["result"] = {"action": "decline"}
        elif self._on_server_request is not None:
            try:
                reply = await self._on_server_request(packet)
                if reply is not None:
                    response["result"] = reply
            except Exception:
                logger.warning("Copilot ACP 服务端回调处理异常")
                response["error"] = {"code": -32000, "message": "Host callback failed"}
        if "result" not in response and "error" not in response:
            response["error"] = {"code": -32601, "message": "Host does not grant this request"}
        with suppress(OSError, RuntimeError, RuntimeFailure):
            async with self._write_lock:
                if permission:
                    if task not in self._permissions:
                        return
                    del self._permissions[task]
                    if (prompt_id != self.prompt_id or injection_ready is not self._injection_ready
                            or self._permission_cancelled and self._permission_cancelled()):
                        response = {**self.version, "id": packet["id"], "result": _permission_cancelled()}
                await send_jsonl(self.proc, response)

    async def _read_loop(self) -> None:
        try:
            while True:
                packet = await read_jsonl(self.proc)
                if packet is None:
                    raise RuntimeTransportClosed("Copilot closed the connection")
                if "method" in packet and "id" in packet:
                    task = asyncio.create_task(
                        self._dispatch_server_request(packet, self.prompt_id, self._injection_ready)
                    )
                    if packet["method"] == "session/request_permission":
                        self._permissions[task] = packet["id"]
                    self._server_tasks.add(task)
                    task.add_done_callback(self._server_tasks.discard)
                elif "id" in packet and packet["id"] in self._pending:
                    if packet["id"] == self.prompt_id:
                        self.prompt_id = None
                    fut, on_injected = self._pending[packet["id"]]
                    if not fut.done():
                        if on_injected is not None and _record(packet.get("result")).get("outcome") == "injected":
                            # Gate requests after the ACK, even if they arrived in the same read.
                            self._injection_ready = on_injected()
                        fut.set_result(packet)
                    self._pending.pop(packet["id"])
                elif "method" in packet:
                    if self._notif_callbacks:
                        for cb in list(self._notif_callbacks):
                            cb(packet)
                    else:
                        if len(self._queued_packets) >= self.max_queued:
                            self._queued_packets.pop(0)
                        self._queued_packets.append(packet)
        except BaseException as exc:
            self._reader_error = exc
            for fut, _ in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            self._pending.clear()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        cancel_event: asyncio.Event | None = None,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
        on_sent: Callable[[], None] | None = None,
        on_injected: Callable[[], asyncio.Future[bool]] | None = None,
    ) -> dict[str, Any]:
        self._ensure_reader()
        self._seq += 1
        seq = self._seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[seq] = (fut, on_injected)
        if method == "session/prompt":
            self._injection_ready = None
            self.prompt_id = seq
        if on_notification is not None:
            self._notif_callbacks.append(on_notification)
        try:
            async with asyncio.timeout(SETUP_SECONDS if method in _SETUP_METHODS else None):
                await self._send(
                    {**self.version, "id": seq, "method": method, "params": params or {}}, on_sent
                )
                packet = await wait_or_cancel(fut, cancel_event)
        finally:
            self._pending.pop(seq, None)
            if self.prompt_id == seq:
                self.prompt_id = None
            if on_notification is not None and on_notification in self._notif_callbacks:
                self._notif_callbacks.remove(on_notification)
        if "error" in packet:
            code = _record(packet["error"]).get("code")
            code = code if type(code) is int else None
            logger.warning("Copilot request rejected", extra={"rpc_method": method, "rpc_code": code})
            raise JsonRpcError(i18n.t(_rpc_error_key(code), provider="GitHub Copilot"), code, None)
        result = packet.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._send({**self.version, "method": method, "params": params or {}})

    async def close(self) -> None:
        tasks = list(self._server_tasks)
        if self._reader_task is not None and not self._reader_task.done():
            tasks.append(self._reader_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reader_task = None
        self._permissions.clear()
        self._server_tasks.clear()
        await super().close()


def _copilot_launch_prefix(exe: str) -> list[str]:
    if not process_control.IS_WINDOWS:
        return [exe]
    from backend.runtime.adapters.copilot_windows import resolve_shim

    path = Path(exe)
    try:
        if (path.suffix.lower() == ".exe" and path.name.lower() != "cmd.exe"
                and path.is_file() and not fs_security.is_symlink_or_reparse(path)):
            return [str(path.absolute())]
        if path.suffix.lower() in (".cmd", ".bat"):
            return resolve_shim(path, cli_env().get("PATH", ""))
    except (OSError, ValueError):
        pass
    raise CopilotAcpUnavailable("copilot.wrapper")


_SENSITIVE_READS = (
    ".env", ".env.*", ".envrc", ".ssh/**", ".aws/credentials", ".gnupg/private-keys-v1.d/**",
    ".kube/config", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".docker/config.json",
    "secrets.json", "server.env", "token", "plugin_secrets/**", "policy.toml", "audit/safety.jsonl",
)


def _is_sensitive_read(path: Path) -> bool:
    for pattern in _SENSITIVE_READS:
        if pattern.endswith("/**"):
            # Path.match does not give ** recursive semantics. Match the
            # directory segment(s) on any ancestor instead.
            if any(parent.match(pattern.removesuffix("/**")) for parent in path.parents):
                return True
        elif path.match(pattern):
            return True
    return False


def _build_acp_argv(
    exe: str,
    turn: RuntimeTurn,
    *,
    mcp_config_path: Path | None,
) -> list[str]:
    argv = [*_copilot_launch_prefix(exe), "--acp", "--disable-builtin-mcps"]

    model = (turn.model or "").strip()
    if model and model != "default":
        argv.extend(["--model", model])
        if model == "auto" and (tier := copilot_catalog.auto_tier()):
            argv.extend(["--auto-tier", tier])
    if turn.effort and turn.effort in copilot_catalog.ALL_REASONING_EFFORTS:
        argv.extend(["--reasoning-effort", turn.effort])

    if mcp_config_path is not None:
        argv.extend(["--additional-mcp-config", f"@{mcp_config_path}"])
        argv.extend(["--allow-tool", app_mcp.APP_MCP_NAME])

    native = turn.allow_native_tools and not turn.auxiliary
    read_only = turn.sandbox == "read-only" or turn.auxiliary
    if not native or read_only:
        argv.extend(["--deny-tool", "write", "--deny-tool", "shell", "--deny-tool", "url", "--disallow-temp-dir"])
        tools = ["view", "grep", "rg", "glob"] if native else []
        if not native:
            argv.extend(["--deny-tool", "read", "--no-custom-instructions"])
        if mcp_config_path is not None:
            tools.append(app_mcp.APP_MCP_NAME)
        # An empty --available-tools is interpreted as *unrestricted* by the CLI.
        argv.extend(["--available-tools", *(tools or ["__neko_no_tools__"])])
    if native:
        # The CLI can perform workspace reads without sending a permission request.
        for pattern in _SENSITIVE_READS:
            argv.extend(["--deny-tool", f"read({pattern})"])
    if not read_only and (not native or turn.sandbox != "danger-full-access"):
        argv.append("--sandbox")

    present_secrets = [k for k in _SECRET_ENV_REDACT_NAMES if os.environ.get(k)]
    if present_secrets:
        argv.append("--secret-env-vars=" + ",".join(present_secrets))
    return argv


class _Projection:
    """Projects ACP `session/update` and `github.com/copilot/sessionEvent` frames into RuntimeEvents."""

    def __init__(self, workdir: str, *, app_mcp_enabled: bool = False) -> None:
        self.workdir = workdir
        self.app_mcp_enabled = app_mcp_enabled
        self.chunks: list[str] = []
        self.message_id: str | None = None
        self.context_tokens: int | None = None
        self.usage_totals: dict[str, Any] = {}
        self.assistant_idle = False
        self.session_idle = False
        self._tool_titles: dict[tuple[str, str], str] = {}
        self._tool_identity: dict[tuple[str, str], tuple[str, bool, bool]] = {}

    def usage_event(self) -> RuntimeEvent | None:
        sample = self.usage_totals.copy()
        context = self.context_tokens if self.context_tokens is not None else sample.get("input_tokens")
        if not sample and context is None:
            return None
        tokens = sample.get("total_tokens", sample.get("input_tokens", 0) + sample.get("output_tokens", 0))
        if context is not None:
            sample["context_tokens"] = context
        return RuntimeEvent("usage", tokens if self.usage_totals else None, sample)

    def delta(self, text: str, message_id: object = None) -> RuntimeEvent | None:
        if not text:
            return None
        self.chunks.append(text)
        if message_id is not None:
            self.message_id = safe_identifier(message_id)
        meta = {"message_id": self.message_id} if self.message_id else {}
        return RuntimeEvent("delta", text, meta)

    def tool(
        self,
        tool_id: Any,
        title: str,
        *,
        status: str,
        detail: Any = None,
        agent_id: object = None,
        identity: tuple[str, bool, bool] | None = None,
    ) -> RuntimeEvent:
        call_id = safe_identifier(tool_id)
        tid = call_id or "copilot-tool"
        safe_agent_id = _safe_agent_id(agent_id)
        cache_id = call_id if agent_id is None or agent_id == safe_agent_id else ""
        key = (safe_agent_id, cache_id)
        safe_title = _form_text(title, self.workdir) if title else ""
        if safe_title and cache_id:
            self._tool_titles[key] = safe_title
        resolved_title = safe_title or self._tool_titles.get(key) or "工具调用"
        # Updates often omit structured identity. Cache it by call and agent,
        # but never let a display title classify a step or exempt it from taint.
        if identity is not None and cache_id:
            self._tool_identity[key] = identity
        kind, is_app_mcp, decision_card_tool = self._tool_identity.get(key, ("mcp", False, False))
        payload: dict[str, Any] = {
            "id": tid,
            "name": resolved_title,
            "title": resolved_title,
        }
        if isinstance(detail, (dict, list, str)) and detail:
            payload["input"] = redact_secret_fields(
                detail, redact_text=lambda text: _form_text(text, self.workdir)
            )
        if safe_agent_id:
            payload["subagent_id"] = safe_agent_id
        step = summarize_step(kind, payload, workdir=self.workdir, status=status)
        meta: dict[str, Any] = {}
        if decision_card_tool:
            meta["decision_card_tool"] = True
        if safe_agent_id:
            meta["agent_id"] = safe_agent_id
        if is_app_mcp:
            meta["mcp_server"] = app_mcp.APP_MCP_NAME
        return RuntimeEvent("step", step, meta)


_ACP_SHELL_NAMES = frozenset({"bash", "shell", "powershell", "pwsh", "terminal", "run_command", "exec_command"})
_ACP_WRITE_NAMES = frozenset({"edit", "create", "write", "write_file", "edit_file", "multi_edit", "apply_patch", "patch", "delete", "remove"})
_ACP_READ_NAMES = frozenset({"read", "read_file", "view", "view_file", "glob", "grep", "list_dir", "search"})


def _canonicalize_acp_tool_call(
    tool_call: dict[str, Any], *, app_mcp_enabled: bool, request_meta: dict[str, Any] | None = None
) -> tuple[str | None, dict[str, Any], bool]:
    """Map an ACP `toolCall` object to `(canonical_tool_name, normalized_args, is_app_mcp)`.

    Never trusts display `title` for exemptions or PolicyEngine routing.
    Returns `(None, raw_input, False)` for unmapped tools so callers fail closed.
    """
    raw_input = _record(tool_call.get("rawInput"))
    kind = _text(tool_call.get("kind")).lower()
    meta = _record(tool_call.get("_meta"))
    outer = _record(request_meta)
    sources = (tool_call, meta, _record(meta.get("github.com/copilot")), outer, _record(outer.get("github.com/copilot")))
    servers = [
        src[key] for src in sources for key in ("mcpServer", "mcpServerName", "serverName", "server")
        if key in src
    ]
    names = [_text(src[key]) for src in sources for key in ("name", "toolName") if key in src]
    if any(not name for name in names):
        return None, raw_input, False
    raw_name = names[0] if names else ""
    lower_name = raw_name.lower()
    if servers:
        app = app_mcp.APP_MCP_NAME
        if (not app_mcp_enabled or any(server != app for server in servers) or not raw_name
                or kind in ("execute", "edit", "write", "delete")):
            return None, raw_input, False
        # A conflicting qualified name cannot be laundered by a second, trusted server field.
        for name in names:
            tool = name.removeprefix(f"mcp__{app}__").removeprefix(f"{app}__").removeprefix(f"{app}-")
            if (not tool.isidentifier() or "__" in tool
                    or tool.lower() in _ACP_SHELL_NAMES | _ACP_WRITE_NAMES | _ACP_READ_NAMES):
                return None, raw_input, False
        return raw_name, raw_input, True
    if any(name.lower() != lower_name for name in names):
        return None, raw_input, False
    if raw_name and lower_name not in _ACP_SHELL_NAMES | _ACP_WRITE_NAMES | _ACP_READ_NAMES:
        return None, raw_input, False
    normalized = dict(raw_input)
    if kind == "execute" or lower_name in _ACP_SHELL_NAMES:
        if "command" not in normalized and "cmd" in normalized:
            normalized["command"] = normalized["cmd"]
        return "run_command", normalized, False
    if kind in ("edit", "write", "delete") or lower_name in _ACP_WRITE_NAMES:
        if "path" not in normalized and "file_path" in normalized:
            normalized["path"] = normalized["file_path"]
        return "write_file", normalized, False
    if kind in ("read", "search") or lower_name in _ACP_READ_NAMES:
        if "path" not in normalized and "file_path" in normalized:
            normalized["path"] = normalized["file_path"]
        return "read_file", normalized, False
    return None, normalized, False


def _valid_native_input(tool: str, args: dict[str, Any], cwd: str) -> bool:
    def valid_path(value: Any) -> bool:
        return (
            isinstance(value, str) and value.isprintable()
            and policy._normalize_path(value, cwd) is not None
        )

    if tool == "run_command":
        command = args.get("command")
        return (
            bool(_text(command)) and args.get("cmd", command) == command
            and all(ch.isprintable() or ch in "\n\t" for ch in command)
            and ("cwd" not in args or valid_path(args["cwd"]))
        )
    path = args.get("path")
    if "path" in args and (not valid_path(path) or args.get("file_path", path) != path):
        return False
    if tool == "read_file":
        return bool(path)
    patch = args.get("patch", args.get("input"))
    if patch is None:
        return bool(path)
    if not isinstance(patch, str) or args.get("input", patch) != patch:
        return False
    targets = policy.PolicyEngine._extract_patch_paths(patch)
    return bool(targets) and all(valid_path(p) and (not path or p == path) for p in targets)


_ACP_NATIVE_STEP_KINDS = {
    "run_command": "command", "write_file": "file_edit", "read_file": "file_read",
}


class Connection:
    """Single `copilot --acp` stdio process with isolated COPILOT_HOME and MCP bridge."""

    def __init__(self, turn: RuntimeTurn, env: dict[str, str], *, home: Path) -> None:
        self.main_session = turn.main_session
        self.interactive = turn.main_session and not turn.auxiliary
        self.cwd = str(Path(turn.workdir).resolve())
        self.env = env
        self.home = home
        self.stack = AsyncExitStack()
        self.session = ""
        self.context_tier: str | None = "default"
        self.prompt_has_permission_request = False
        self.channel: _CopilotRpcChannel | None = None
        self.images = False
        self.load_session_supported = False
        self.steering_supported = False
        self.broken = False
        self.identity: Any = None
        self.context: Path | None = None
        self.secret: Path | None = None
        self.request_lock: Path | None = None
        self.mcp_config_path: Path | None = None
        self.elicitation_handler: Callable[[dict[str, Any]], Any] | None = None
        self._active_turn: RuntimeTurn | None = None
        self._safety_ctx: policy.SafetyContext | None = None
        self._user_cancel: asyncio.Event | None = None
        self._turn_cancel_event = asyncio.Event()
        self._turn_active = False
        self._turn_nonce = ""

        if turn.app_mcp_context:
            temp_dir = Path(
                self.stack.enter_context(tempfile.TemporaryDirectory(prefix="neko-copilot-"))
            )
            fs_security.protect_private_path(temp_dir, is_dir=True)
            self.context = temp_dir / "context.json"
            self.secret = temp_dir / "safety.secret"
            server_def = app_mcp.app_mcp_server(
                str(self.context),
                safety_hook_url=turn.safety_hook_url,
                safety_secret_file=str(self.secret) if turn.safety_secret_file else "",
                web_tools=turn.app_mcp_web,
                reload_context=turn.main_session,
            )
            if turn.main_session:
                self.request_lock = temp_dir / "requests.lock"
                app_mcp.write_private_atomic(self.request_lock, b"")
                server_def["env"]["NEKO_APP_REQUEST_LOCK"] = str(self.request_lock)
            self.mcp_config_path = temp_dir / "mcp-config.json"
            fs_security.atomic_write_text(
                self.mcp_config_path,
                json.dumps({"mcpServers": {app_mcp.APP_MCP_NAME: server_def}}, ensure_ascii=False),
                private=True,
            )

    def activate(
        self,
        turn: RuntimeTurn,
        *,
        cancel_event: asyncio.Event | None = None,
        safety_ctx: policy.SafetyContext | None = None,
    ) -> None:
        if self._active_turn is not None:
            self.deactivate()
        ctx = safety_ctx or policy.get_safety_context()
        if ctx.subtask_id is not None and ctx.subtask_id != turn.subtask_id:
            raise RuntimeFailure("Copilot 任务授权上下文不匹配")
        self._safety_ctx = replace(
            ctx,
            scope_type="main_chat" if turn.main_session else "subtask",
            subtask_id=turn.subtask_id if turn.subtask_id is not None else ctx.subtask_id,
            workdir=ctx.workdir or self.cwd,
            adapter="copilot",
            cancel_event=ctx.cancel_event or cancel_event,
        )
        self._user_cancel = cancel_event
        self._active_turn = turn
        self._turn_nonce = uuid.uuid4().hex
        self._turn_cancel_event = asyncio.Event()
        if self.context is not None:
            assert self.secret is not None
            if self.main_session:
                data = resident_common.load_context(turn)
                if not data or data["turn"].get("subtask_id"):
                    raise RuntimeFailure("主聊 MCP 上下文不可用")
                if self._safety_ctx.message_id is None and type(data["turn"].get("id")) is int:
                    self._safety_ctx.message_id = data["turn"]["id"]
                data.update(
                    turn=dict(data["turn"]), active=True, turn_nonce=self._turn_nonce, steer_seq=0
                )
                raw = json.dumps(data, ensure_ascii=False).encode()
            else:
                # Worker grants are static and retain their plugin-only scope.
                raw = Path(turn.app_mcp_context).read_bytes()
            if turn.safety_secret_file:
                secret = app_mcp._read_secure_file(turn.safety_secret_file)
                if not secret.strip() or (
                    self.main_session and secret.strip().startswith((b"owner:", b"worker:"))
                ):
                    raise RuntimeFailure("MCP 授权不可用")
                app_mcp.write_private_atomic(self.secret, secret)
            else:
                fs_security.unlink_force(self.secret)
            app_mcp.write_private_atomic(self.context, raw)
        self._turn_active = True

    def set_steered_context(self, turn_id: int, text: str) -> None:
        if self.context is None or self.request_lock is None:
            return
        with self.request_lock.open("rb") as lock, file_lock.locked_fd(lock.fileno(), shared=False):
            data = json.loads(app_mcp._read_secure_file(self.context))
            data["turn"].update(id=turn_id, content=text)
            data["steer_seq"] += 1
            app_mcp.write_private_atomic(self.context, json.dumps(data, ensure_ascii=False).encode())

    def _revoke_mcp(self) -> None:
        for path in (self.context, self.secret):
            if path is not None:
                fs_security.unlink_force(path)
        if self.request_lock is not None:
            # Requests admitted before unlink still hold ReloadingContext.borrow().
            with self.request_lock.open("rb") as lock, file_lock.locked_fd(lock.fileno(), shared=False):
                pass

    def _is_cancelled(self) -> bool:
        ctx = self._safety_ctx
        return bool(
            not self._turn_active or self._turn_cancel_event.is_set()
            or self._user_cancel and self._user_cancel.is_set()
            or ctx and ctx.cancel_event and ctx.cancel_event.is_set()
            or ctx and ctx.cancel_token and ctx.cancel_token.is_cancelled
        )

    def _clear_turn(self) -> None:
        self._turn_active = False
        self._turn_cancel_event.set()
        self._active_turn = None
        self._safety_ctx = None
        self._user_cancel = None
        if self.channel is not None:
            self.channel.set_turn_hooks(None, None, None)

    def deactivate(self) -> None:
        self._clear_turn()
        self._revoke_mcp()

    async def release(self) -> None:
        self._clear_turn()
        if self.context is not None:
            # An in-flight tool may itself need the host loop to finish.
            await _settle(asyncio.to_thread(self._revoke_mcp))

    def begin_prompt(self, *, renew: bool = False) -> None:
        if not self._turn_active or renew:
            self._turn_cancel_event.set()
            self._turn_nonce = uuid.uuid4().hex
            self._turn_cancel_event = asyncio.Event()
            self._turn_active = True

    async def end_prompt(self) -> None:
        self._turn_active = False
        self._turn_cancel_event.set()
        if self.channel is not None:
            self.channel.set_turn_hooks(None, None, None)
            try:
                async with asyncio.timeout(CANCEL_SECONDS):
                    await self.channel.cancel_permissions()
            except (RuntimeFailure, RuntimeError, OSError, TimeoutError):
                self.broken = True

    async def rebind_steer(self, turn_id: int, text: str) -> None:
        if self._safety_ctx is not None:
            self._safety_ctx = replace(
                self._safety_ctx,
                message_id=turn_id,
                user_message_id=policy.get_safety_context().user_message_id,
            )
        if self.context is not None:
            await _settle(asyncio.to_thread(self.set_steered_context, turn_id, text))

    async def _handle_server_request(self, packet: dict[str, Any]) -> dict[str, Any] | None:
        method = packet.get("method")
        params = _record(packet.get("params"))
        if method == "elicitation/create":
            return await self._handle_elicitation(params)
        if method == "session/request_permission":
            if params.get("sessionId") == self.session:
                self.prompt_has_permission_request = True
            return await self._handle_permission(params)
        return None

    async def _handle_elicitation(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = _text(params.get("mode")) or "form"
        if mode != "form" or not self.interactive or self._is_cancelled():
            return {"action": "decline"}
        if self.elicitation_handler is None:
            logger.info("Declined unsolicited Copilot form: no interactive responder is bound")
            return {"action": "decline"}
        result = self.elicitation_handler(params)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, dict) and result.get("action") in ("accept", "decline", "cancel"):
            return result
        return {"action": "decline"}

    async def _handle_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Only a live, structured call can receive a single-use authorization."""
        options = params.get("options") if isinstance(params.get("options"), list) else []

        def once(kind: str) -> str:
            for opt in options:
                if not isinstance(opt, dict) or opt.get("kind") != kind:
                    continue
                oid = opt.get("optionId")
                if not _text(oid) or oid != oid.strip():
                    continue
                if sum(_record(o).get("optionId") == oid for o in options) == 1:
                    return oid
            return ""

        def select(oid: str) -> dict[str, Any]:
            if not oid:
                return _permission_cancelled()
            return {"outcome": {"outcome": "selected", "optionId": oid}}

        allow_id, deny = once("allow_once"), select(once("reject_once"))
        turn_nonce, turn_cancel = self._turn_nonce, self._turn_cancel_event
        turn, ctx = self._active_turn, self._safety_ctx

        def expired() -> bool:
            return (
                self._turn_nonce != turn_nonce or self._is_cancelled()
                or self.session != params.get("sessionId")
                or self.channel is not None and self.channel.prompt_id is None
            )

        if not self.session or params.get("sessionId") != self.session or not allow_id:
            return deny
        if turn is None or ctx is None or expired():
            return _permission_cancelled()
        tool_call = _record(params.get("toolCall"))
        if not _text(tool_call.get("toolCallId")) or not isinstance(tool_call.get("rawInput"), dict):
            return deny
        canonical_tool, eval_input, is_app_mcp = _canonicalize_acp_tool_call(
            tool_call, app_mcp_enabled=self.mcp_config_path is not None, request_meta=params.get("_meta")
        )
        if canonical_tool is None:
            return deny
        if is_app_mcp:
            # The configured app server runs its own policy and approval checks.
            return _permission_cancelled() if expired() else select(allow_id)
        if not turn.allow_native_tools or turn.auxiliary:
            return deny
        if turn.sandbox == "read-only" and canonical_tool != "read_file":
            return deny

        try:
            from backend.safety.broker import get_approval_broker

            if not _valid_native_input(canonical_tool, eval_input, self.cwd):
                return deny
            with policy.safety_context(ctx):
                decision = policy.get_policy_engine().evaluate(
                    canonical_tool,
                    eval_input,
                    cwd=self.cwd,
                    session_key=ctx.session_key,
                    adapter="copilot",
                    source="native",
                    sandbox=turn.sandbox,
                )
                if canonical_tool == "read_file":
                    path = policy._normalize_path(eval_input["path"], self.cwd)
                    if path is None or _is_sensitive_read(path):
                        return deny
                if decision.level in ("L1", "L2"):
                    broker = get_approval_broker()

                    async def link_cancel(source: asyncio.Event) -> None:
                        await source.wait()
                        turn_cancel.set()

                    # The consumer may be suspended at a yield when a user stops.
                    sources = {self._user_cancel, ctx.cancel_event} - {None}
                    links = [asyncio.create_task(link_cancel(source)) for source in sources]
                    try:
                        grant = await broker.request_and_wait(
                            canonical_tool, decision, ctx=ctx, cancel_event=turn_cancel
                        )
                    finally:
                        for link in links:
                            link.cancel()
                        await asyncio.gather(*links, return_exceptions=True)
                    if expired() or getattr(grant, "status", "") == "cancelled":
                        return _permission_cancelled()
                    if not grant.approved or not await asyncio.to_thread(
                        broker.verify_and_consume_token,
                        grant.token,
                        decision.fingerprint,
                        action=canonical_tool,
                        payload=eval_input,
                        resource=decision.canonical_resource,
                        attempt=ctx.subtask_attempt,
                    ):
                        return deny
                elif decision.level != "L0":
                    return deny
            return _permission_cancelled() if expired() else select(allow_id)
        except Exception:
            logger.warning("Copilot 权限审批评估失败，按 fail-closed 拒绝")
            return _permission_cancelled() if expired() else deny

    async def open(self, turn: RuntimeTurn, cancel: asyncio.Event | None) -> None:
        exe = await asyncio.to_thread(copilot_binary)
        if not exe:
            raise CopilotAcpUnavailable("copilot.install")
        argv = await asyncio.to_thread(
            _build_acp_argv,
            exe,
            turn,
            mcp_config_path=self.mcp_config_path,
        )
        try:
            proc = await self.stack.enter_async_context(
                managed_process(argv, self.cwd, self.env, capture_stderr=True)
            )
            self.channel = _CopilotRpcChannel(
                proc, on_server_request=self._handle_server_request, permission_cancelled=self._is_cancelled
            )
            client_caps: dict[str, Any] = {
                "_meta": {
                    "github.com/copilot": {
                        "interactive": self.interactive,
                        "events": [
                            "assistant.turn_start",
                            "assistant.idle",
                            "session.idle",
                        ],
                    }
                },
            }
            if self.interactive and self.elicitation_handler is not None:
                client_caps["elicitation"] = {"form": {}}
            async with asyncio.timeout(25):
                result = await self.channel.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientInfo": {"name": "neko-agent", "version": VERSION},
                        "clientCapabilities": client_caps,
                    },
                    cancel_event=cancel,
                )
            _validate_initialize(result)
            caps = _record(result.get("agentCapabilities"))
            self.images = _record(caps.get("promptCapabilities")).get("image") is True
            self.load_session_supported = caps.get("loadSession") is True
            meta = _record(result.get("_meta"))
            self.steering_supported = _record(meta.get("steering")).get("supported") is True
            self.channel.drain_notifications()
        except (asyncio.CancelledError, CopilotFailure):
            self.broken = True
            raise
        except (OSError, RuntimeFailure, TimeoutError) as exc:
            self.broken = True
            key = _rpc_error_key(exc.code) if isinstance(exc, JsonRpcError) else "chat.provider_error"
            raise CopilotAcpUnavailable(key) from None

    async def select_session(
        self,
        sid: str,
        cancel: asyncio.Event | None,
    ) -> str:
        assert self.channel is not None
        if sid and not safe_identifier(sid):
            raise CopilotResumeRejected("copilot.resume")
        if self.session:
            if sid and sid == self.session:
                await self._apply_context_tier(cancel)
                return sid
            with suppress(JsonRpcError):
                await self.channel.request(
                    "session/close", {"sessionId": self.session}, cancel_event=cancel
                )
            self.session = ""

        params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": []}
        if sid:
            if not self.load_session_supported:
                raise CopilotResumeRejected("copilot.resume")
            try:
                res = await self.channel.request(
                    "session/load",
                    {**params, "sessionId": sid},
                    cancel_event=cancel,
                )
            except JsonRpcError as exc:
                if exc.code in (-32601, -32602, -32002):
                    raise CopilotResumeRejected("copilot.resume") from None
                raise
            if "sessionId" in res and res["sessionId"] != sid:
                raise CopilotResumeRejected("copilot.resume")
            self.session = sid
        else:
            res = await self.channel.request("session/new", params, cancel_event=cancel)
            self.session = _new_session_id(res)

        await asyncio.to_thread(copilot_catalog.update_from_session, res, prompt_images=self.images)
        self.context_tier = next((
            value for item in res.get("configOptions") or ()
            if _record(item).get("id") == "contextTier"
            and (value := _text(item.get("currentValue")))
        ), None if sid else "default")
        # A loaded session without a reported tier may still remember long_context.
        await self._apply_context_tier(cancel)
        self.channel.drain_notifications()
        return self.session

    async def _apply_context_tier(self, cancel: asyncio.Event | None) -> None:
        tier = await asyncio.to_thread(copilot_catalog.default_context_tier)
        if tier == self.context_tier:
            return
        try:
            await self.set_config_option("contextTier", tier, cancel)
        except JsonRpcError:
            if tier == "default":
                # Do not run a default-tier turn in a session that could not be reset.
                raise CopilotResumeRejected("copilot.resume") from None
            raise CopilotFailure("copilot.context_tier") from None

    async def set_config_option(
        self, config_id: str, value: str, cancel: asyncio.Event | None = None
    ) -> dict[str, Any]:
        """Explicitly update an ACP session configuration option (e.g., contextTier)."""
        if self.channel is None or not self.session:
            raise RuntimeFailure("Copilot 会话未就绪")
        result = await self.channel.request(
            "session/set_config_option",
            {"sessionId": self.session, "configId": config_id, "value": value},
            cancel_event=cancel,
        )
        if config_id == "contextTier":
            if result.get("ok") is False or any(
                _record(opt).get("id") == config_id and opt.get("currentValue", value) != value
                for opt in result.get("configOptions") or ()
            ):
                if value == "default":
                    raise CopilotResumeRejected("copilot.resume")
                raise CopilotFailure("copilot.context_tier")
            self.context_tier = value
        return result

    async def steer_in_place(
        self,
        prompt_blocks: list[dict[str, Any]],
        cancel: asyncio.Event | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
        on_injected: Callable[[], asyncio.Future[bool]] | None = None,
    ) -> dict[str, Any]:
        """Send native `_session/steering` on an active Copilot turn without killing the process."""
        if self.channel is None or not self.session:
            return {"outcome": "promptRequired", "reason": "noRunningTurn"}
        return await self.channel.request(
            "_session/steering",
            {"sessionId": self.session, "prompt": prompt_blocks},
            cancel_event=cancel,
            on_sent=on_sent,
            on_injected=on_injected,
        )

    async def interrupt(self, task: asyncio.Task[Any]) -> bool:
        assert self.channel is not None
        async with asyncio.timeout(CANCEL_SECONDS):
            await self.end_prompt()
            sent = not task.done()
            if sent:
                await self.channel.notify("session/cancel", {"sessionId": self.session})
            await asyncio.shield(task)
            return sent

    async def close(self) -> None:
        try:
            if self._active_turn is not None:
                await self.release()
            if self.channel and not self.broken:
                async with asyncio.timeout(2):
                    if self.session:
                        with suppress(JsonRpcError):
                            await self.channel.request(
                                "session/close", {"sessionId": self.session}
                            )
                    if self.channel.proc.stdin:
                        self.channel.proc.stdin.close()
                    await self.channel.proc.wait()
        except (OSError, RuntimeFailure, TimeoutError):
            pass
        finally:
            if self.channel:
                await self.channel.close()
            await self.stack.aclose()


class MainConnection:
    """Idle-reused `copilot --acp` connection pool for the main chat session."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.current: Connection | None = None
        self.expiry: asyncio.Task[None] | None = None
        self.retire_tasks: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        expiry, self.expiry = self.expiry, None
        if expiry and expiry != asyncio.current_task():
            expiry.cancel()
            await asyncio.gather(expiry, return_exceptions=True)
        current, self.current = self.current, None
        if current:
            await current.close()

    async def expire(self, current: Connection) -> None:
        if current.channel is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(current.channel.proc.wait(), IDLE_SECONDS)
        async with self.lock:
            if self.current is current:
                await self.close()

    @asynccontextmanager
    async def lease(
        self, turn: RuntimeTurn, cancel: asyncio.Event | None
    ) -> AsyncIterator[Connection]:
        home = await asyncio.to_thread(config.resolve_copilot_home)
        env = await asyncio.to_thread(copilot_env, home=home, subtask_id=turn.subtask_id)
        cwd = str(await asyncio.to_thread(Path(turn.workdir).resolve))
        schemas: tuple[Any, ...] = ()
        if turn.app_mcp_context:
            try:
                context = json.loads(
                    await asyncio.to_thread(
                        Path(turn.app_mcp_context).read_text, encoding="utf-8"
                    )
                )
                schemas = (
                    tuple(context.get("core_tools") or ()),
                    tuple(context.get("blocked_tools") or ()),
                )
            except (OSError, ValueError):
                schemas = ()
        identity = (
            await asyncio.to_thread(copilot_binary),
            cwd,
            str(home),
            turn.model,
            turn.effort,
            turn.sandbox,
            turn.allow_native_tools,
            turn.auxiliary,
            turn.app_mcp_web,
            bool(turn.app_mcp_context),
            turn.safety_hook_url,
            bool(turn.safety_secret_file),
            schemas,
        )
        async with self.lock:
            if self.expiry:
                self.expiry.cancel()
                await asyncio.gather(self.expiry, return_exceptions=True)
                self.expiry = None
            current = self.current
            if current is not None and (
                current.channel is None
                or current.channel.proc.returncode is not None
                or current.broken
                or current.identity != identity
                or any(current.env.get(key) != env.get(key) for key in _AUTH_ENV_KEYS)
            ):
                await self.close()
                current = None
            try:
                if current is None:
                    current = Connection(turn, env, home=home)
                    current.identity = identity
                    self.current = current
                current.activate(turn, cancel_event=cancel, safety_ctx=policy.get_safety_context())
                if current.channel is None:
                    await current.open(turn, cancel)
                yield current
            finally:
                if current is not None:
                    try:
                        await current.release()
                    except BaseException:
                        await self.close()
                        raise
                    if (
                        current.broken
                        or current.channel is None
                        or current.channel.proc.returncode is not None
                    ):
                        await self.close()
                    else:
                        self.expiry = asyncio.create_task(self.expire(current), context=Context())


_main_loop: asyncio.AbstractEventLoop | None = None
_main_connection: MainConnection | None = None


def bind_main_loop() -> None:
    global _main_loop, _main_connection
    _main_loop = asyncio.get_running_loop()
    _main_connection = MainConnection()


def main_loop() -> asyncio.AbstractEventLoop | None:
    return _main_loop


def retire_main_session() -> None:
    loop, pool = _main_loop, _main_connection
    if loop is None or pool is None:
        return

    async def retire() -> None:
        async with pool.lock:
            await pool.close()

    def schedule() -> None:
        if _main_connection is pool:
            task = asyncio.create_task(retire(), context=Context())
            pool.retire_tasks.add(task)
            task.add_done_callback(pool.retire_tasks.discard)

    with suppress(RuntimeError):
        loop.call_soon_threadsafe(schedule)


async def shutdown() -> None:
    global _main_loop, _main_connection
    pool = _main_connection
    _main_loop = _main_connection = None
    if pool is not None:
        async with pool.lock:
            await pool.close()
        await asyncio.gather(*pool.retire_tasks, return_exceptions=True)


@asynccontextmanager
async def resident_scope() -> AsyncIterator[None]:
    """Bind the main-chat Copilot ACP pool for the lifetime of the server loop."""
    bind_main_loop()
    try:
        yield
    finally:
        await shutdown()


@asynccontextmanager
async def _connection(
    turn: RuntimeTurn, cancel: asyncio.Event | None, *, allow_pool: bool = True
) -> AsyncIterator[Connection]:
    sandbox = policy.effective_local_sandbox(turn.sandbox)
    if sandbox != turn.sandbox:
        turn = replace(turn, sandbox=sandbox)
    if (
        allow_pool
        and turn.main_session
        and _main_connection is not None
        and asyncio.get_running_loop() is _main_loop
    ):
        async with _main_connection.lease(turn, cancel) as current:
            yield current
        return
    home = await asyncio.to_thread(config.resolve_copilot_home)
    current = Connection(
        turn,
        await asyncio.to_thread(copilot_env, home=home, subtask_id=turn.subtask_id),
        home=home,
    )
    try:
        current.activate(turn, cancel_event=cancel, safety_ctx=policy.get_safety_context())
        await current.open(turn, cancel)
        yield current
    finally:
        await current.close()


def _prompt_blocks(
    text: str,
    images: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    system_prefix: str = "",
) -> list[dict[str, Any]]:
    body = f"{system_prefix}\n\n{text}" if system_prefix.strip() else text
    blocks = [{"type": "text", "text": body}] if body or not images else []
    blocks.extend({"type": "image", "mimeType": mime, "data": data} for mime, data in images)
    return blocks


def _translate_notification(
    packet: dict[str, Any], sid: str, projection: _Projection
) -> RuntimeEvent | None:
    method = packet.get("method")
    params = _record(packet.get("params"))
    if params.get("sessionId") and params.get("sessionId") != sid:
        return None

    # Copilot-specific lifecycle events (`assistant.turn_start`, `assistant.idle`, `session.idle`)
    if method == "github.com/copilot/sessionEvent":
        agent_id = _safe_agent_id(params.get("agentId"))
        ev_type = _text(params.get("type")) or _text(_record(params.get("event")).get("type"))
        if agent_id:
            if ev_type == "assistant.turn_start":
                return RuntimeEvent("progress", f"子代理 {agent_id} 正在执行…", {"agent_id": agent_id})
            return None
        if ev_type == "assistant.turn_start":
            projection.assistant_idle = False
            return RuntimeEvent("progress", "Copilot 正在思考并响应…")
        if ev_type == "assistant.idle":
            projection.assistant_idle = True
            return RuntimeEvent("meta", {"copilot_assistant_idle": True})
        if ev_type == "session.idle":
            projection.session_idle = True
            return RuntimeEvent("meta", {"copilot_session_idle": True})
        return None

    if method != "session/update":
        return None

    update = _record(params.get("update"))
    kind = update.get("sessionUpdate")

    if kind == "agent_message_chunk":
        if agent_id := _safe_agent_id(params.get("agentId")):
            # Keep subagent text separate from the main foreground reply stream.
            return RuntimeEvent("progress", f"子代理 {agent_id} 输出中…", {"agent_id": agent_id})
        content = _record(update.get("content"))
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return projection.delta(content["text"], update.get("messageId"))
        return None

    if kind == "agent_thought_chunk":
        return RuntimeEvent("progress", "正在深度思考…")

    if kind in ("tool_call", "tool_call_update"):
        state = update.get("status")
        status = (
            "done"
            if state == "completed"
            else "failed"
            if state == "failed"
            else "running"
        )
        raw_input = update.get("rawInput") if kind == "tool_call" else None
        identity = None
        if kind == "tool_call":
            tool_name, arguments, is_app_mcp = _canonicalize_acp_tool_call(
                update, app_mcp_enabled=projection.app_mcp_enabled, request_meta=params.get("_meta"),
            )
            step_kind = "mcp" if is_app_mcp else _ACP_NATIVE_STEP_KINDS.get(tool_name, "mcp")
            if not is_app_mcp and update.get("kind") == "fetch":
                step_kind = "web"
            decision_card_tool = is_app_mcp and is_decision_card_tool(
                tool_name, server=app_mcp.APP_MCP_NAME, arguments=arguments,
            )
            identity = (step_kind, is_app_mcp, decision_card_tool)
        return projection.tool(
            update.get("toolCallId"),
            _text(update.get("title")),
            status=status,
            detail=raw_input,
            agent_id=params.get("agentId"),
            identity=identity,
        )

    if kind == "usage_update":
        sample = parse_usage(update.get("usage") or update)
        used = update.get("used")
        if type(used) is int and used >= 0:
            projection.context_tokens = used
        # ACP reports partial cumulative snapshots; runner and telemetry sum events.
        projection.usage_totals.update(sample)
    return None


async def _settle(operation: Awaitable[Any]) -> Any:
    """Do not abandon a durable claim or a file fence in a worker thread."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    finally:
        await task


@dataclass(eq=False)
class _Delivery:
    blocks: list[dict[str, Any]]
    message: PendingMessage | None = None
    items: tuple[SteerMessage, ...] = ()
    unconfirmed: bool = False

    def sent(self) -> None:
        self.unconfirmed = True


class _Inbox:
    """One ordered queue for unacknowledged steers and deferred prompts."""

    def __init__(self, turn: RuntimeTurn) -> None:
        self.model = turn.model
        self.control = turn.control
        self.midloop = None if self.control else turn.midloop_steer
        self.wake = (
            self.control.steer_event if self.control
            else self.midloop.wake_event() if self.midloop else None
        )
        self.deferred_prompts: deque[_Delivery] = deque()
        self.prompt_transmitted = False
        self.message_id = self.control.initial_message_id if self.control else None
        self.running = self.control is not None

    async def _pop_control(self) -> _Delivery | None:
        assert self.control is not None
        message = await self.control.pop_next()
        if message is None:
            self.control.steer_event.clear()
            return None
        delivery = _Delivery(_prompt_blocks(message.content), message=message)
        self.deferred_prompts.append(delivery)
        if message.mode != "steer":
            self.control.steer_event.clear()
        return delivery

    async def reserve(self, current: Connection) -> _Delivery | None:
        if self.control is not None:
            # pop_next moves the row to processing. Register it even if cancelled
            # while awaiting SQLite; there is no independent pop/notify bridge.
            return await _settle(self._pop_control())
        if not self.midloop or not self.wake or not self.wake.is_set():
            return None
        self.wake.clear()
        reserved = {item.id for entry in self.deferred_prompts for item in entry.items}
        items = tuple(item for item in self.midloop.peek_pending() if item.id not in reserved)
        if not items:
            return None
        images = [
            (mime, b64encode(data).decode("ascii"))
            for item in items for mime, data in item.images
        ]
        text = "\n\n".join(item.text for item in items)
        if images and not (current.images and copilot_catalog.supports_vision(self.model)):
            # A live capability downgrade must not consume an image-only queued request.
            if any(item.images and (not item.text.strip() or not item.image_hints) for item in items):
                return None
            text += "\n\n" + "\n".join(hint for item in items for hint in item.image_hints)
            images = []
        delivery = _Delivery(_prompt_blocks(text, images), items=items)
        self.deferred_prompts.append(delivery)
        return delivery

    async def started(
        self, delivery: _Delivery, current: Connection, *,
        injection_ready: asyncio.Future[bool] | None = None, previous_text: str = "",
    ) -> RuntimeEvent:
        if delivery.message is not None:
            assert self.control is not None
            msg = delivery.message
            if injection_ready is not None:
                # The worker grant stays bound to its subtask, not the inbox row.
                # Renew the approval lifetime without cancelling the live ACP prompt.
                current.begin_prompt(renew=True)
                injection_ready.set_result(True)
                await self.complete(previous_text, "done")
            self.deferred_prompts.remove(delivery)
            self.message_id, self.running = msg.id, True
            if self.control.on_message_started:
                await self.control.on_message_started(msg)
            return RuntimeEvent("turn_boundary", msg.id, {"mode": msg.mode})
        assert self.midloop is not None
        ids = [item.id for item in delivery.items]
        self.midloop.commit_claimed(ids)
        self.deferred_prompts.remove(delivery)
        await current.rebind_steer(self.midloop.reply_id(), delivery.blocks[0].get("text", ""))
        if injection_ready is not None:
            current.begin_prompt(renew=True)
            injection_ready.set_result(True)
        return RuntimeEvent("steered", ids)

    async def complete(self, text: str, status: str) -> None:
        if self.control and self.running:
            self.running = False
            await _settle(self.control.complete_turn(self.message_id, text, status))

    async def restore(self) -> None:
        for entry in self.deferred_prompts:
            if self.control and entry.message:
                await self.control.complete_turn(entry.message.id, "", "failed" if entry.unconfirmed else "pending")
            elif entry.unconfirmed and self.midloop and self.midloop.mark_indeterminate:
                self.midloop.mark_indeterminate([item.id for item in entry.items])


async def _run_prompt_with_steering(
    current: Connection,
    content: list[dict[str, Any]],
    cancel: asyncio.Event | None,
    inbox: _Inbox,
    delivery: _Delivery | None,
) -> AsyncIterator[tuple[str, Any]]:
    """Own the idle timer and all RPCs for exactly one prompt."""
    assert current.channel is not None and current._active_turn is not None
    channel, turn = current.channel, current._active_turn
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    frames: deque[tuple[str, Any]] = deque()
    last_activity = loop.time()
    interrupted = False
    execution_observed = False
    current.prompt_has_permission_request = False

    def receive(packet: dict[str, Any]) -> None:
        nonlocal last_activity, delivery, execution_observed
        if packet.get("method") not in ("session/update", "github.com/copilot/sessionEvent"):
            return
        params = _record(packet.get("params"))
        if params.get("sessionId", current.session) != current.session:
            return
        last_activity = loop.time()
        if (packet["method"] == "session/update"
                and _record(params.get("update")).get("sessionUpdate") not in
                (None, "config_option_update", "available_commands_update", "current_mode_update")) or (
                    packet["method"] == "github.com/copilot/sessionEvent" and not params.get("agentId")
                    and (params.get("type") or _record(params.get("event")).get("type")) == "assistant.turn_start"
                ):
            execution_observed = True
        if len(frames) >= 2000:
            raise RuntimeFailure("Copilot ACP 流事件积压")
        # Account/config changes and late subagent traffic are not prompt acknowledgements.
        if (delivery is not None and delivery.unconfirmed and channel.prompt_id is not None
                and packet["method"] == "session/update" and params.get("sessionId") == current.session
                and not params.get("agentId") and _record(params.get("update")).get("sessionUpdate") in (
                    "user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call",
                )):
            frames.append(("started", delivery))
            delivery = None
        frames.append(("frame", packet))
        changed.set()

    async def watch_idle() -> None:
        nonlocal last_activity

        def paused() -> bool:
            return bool(channel._permissions or turn.is_idle_paused and turn.is_idle_paused())

        limit = turn.idle_timeout if turn.idle_timeout and turn.idle_timeout > 0 else float("inf")
        interval = min(60.0, limit) if turn.on_idle else float("inf")
        last_probe = last_activity
        while True:
            now = loop.time()
            was_paused = paused()
            remaining = min(
                limit - (now - last_activity),
                interval - (now - max(last_activity, last_probe)),
            )
            await asyncio.sleep(0.25 if was_paused else max(0, min(remaining, 0.5)))
            if task.done() and (steering is None or steering.done()):
                return
            tick = loop.time()
            if was_paused or paused():
                last_activity = min(tick, last_activity + tick - now)
                last_probe = min(tick, last_probe + tick - now)
                continue
            elapsed = tick - last_activity
            if turn.on_idle and tick - max(last_activity, last_probe) >= interval:
                last_probe = tick
                await turn.on_idle(elapsed)
            if tick - last_activity >= limit:
                raise RuntimeIdleTimeout("Copilot ACP 长时间无响应")

    def sent() -> None:
        inbox.prompt_transmitted = True
        if delivery is not None:
            delivery.sent()

    injection_ready: asyncio.Future[bool] | None = None
    accepting_injection = True

    async def steer() -> None:
        nonlocal interrupted
        item = await inbox.reserve(current)
        if not item or task.done() or current._is_cancelled() or item.message and item.message.mode != "steer":
            return
        if current.steering_supported:
            def on_injected() -> asyncio.Future[bool]:
                nonlocal injection_ready
                ready = loop.create_future()
                if not accepting_injection:
                    ready.set_result(False)
                else:
                    injection_ready = ready
                    frames.append(("injected", (item, ready)))
                    changed.set()
                return ready

            try:
                result = await current.steer_in_place(item.blocks, on_sent=item.sent, on_injected=on_injected)
            except JsonRpcError as exc:
                if exc.code in _PRE_EXECUTION_REJECTIONS:
                    item.unconfirmed = False
                if exc.code != -32601:
                    raise
                current.steering_supported = False
            else:
                outcome = _text(result.get("outcome"))
                if outcome == "promptRequired":
                    item.unconfirmed = False
                elif outcome != "injected":
                    raise CopilotIndeterminateTurn("chat.unconfirmed_turn")
                return
        if not task.done():
            interrupted = await current.interrupt(task)

    current.begin_prompt()
    task = asyncio.create_task(
        channel.request(
            "session/prompt",
            {"sessionId": current.session, "prompt": content},
            on_notification=receive,
            on_sent=sent,
        )
    )
    guards = [asyncio.create_task(cancel.wait())] if cancel else []
    watchdog = None
    if turn.on_idle or turn.idle_timeout and turn.idle_timeout > 0:
        watchdog = asyncio.create_task(watch_idle())
        guards.append(watchdog)
    steering: asyncio.Task[None] | None = None
    try:
        while True:
            while frames:
                yield frames.popleft()
            if cancel and cancel.is_set():
                raise asyncio.CancelledError
            if watchdog and watchdog.done():
                watchdog.result()
            if steering and steering.done():
                steering.result()
                steering = None
            if task.done():
                try:
                    result = task.result()
                except JsonRpcError as exc:
                    if (exc.code in _PRE_EXECUTION_REJECTIONS and not execution_observed
                            and not current.prompt_has_permission_request):
                        inbox.prompt_transmitted = False
                        if delivery is not None:
                            delivery.unconfirmed = False
                    raise
                reason = _stop_reason(result)
                if not _text(result.get("stopReason")):
                    raise CopilotIndeterminateTurn("chat.unconfirmed_turn")
                inbox.prompt_transmitted = False
                if delivery is not None and reason != "error":
                    confirmed, delivery = delivery, None
                    yield "started", confirmed
                if steering is not None and current.steering_supported and reason in (
                    "cancelled", "refusal", "max_turn_requests", "max_tokens", "error",
                ):
                    # The original terminal response can precede a promptRequired ACK
                    # on the wire. Give the reader a bounded chance to disambiguate it.
                    if any(entry.unconfirmed for entry in inbox.deferred_prompts):
                        ready, _ = await asyncio.wait([steering, *guards], timeout=CANCEL_SECONDS,
                                                      return_when=asyncio.FIRST_COMPLETED)
                        if ready:
                            continue
                        current.broken = True
                    yield "result", result
                    return
                if steering is None:
                    yield ("interrupted" if interrupted else "result"), result
                    return
            if delivery is None and not task.done() and steering is None and inbox.wake and inbox.wake.is_set():
                steering = asyncio.create_task(steer())
            changed.clear()
            waiters = [asyncio.create_task(changed.wait())]
            if delivery is None and inbox.wake and steering is None:
                waiters.append(asyncio.create_task(inbox.wake.wait()))
            pending = [*guards, *waiters]
            if steering:
                pending.append(steering)
            if not task.done():
                pending.append(task)
            try:
                await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
    except (asyncio.CancelledError, GeneratorExit):
        try:
            await current.interrupt(task)
        except (OSError, RuntimeFailure, TimeoutError):
            current.broken = True
        raise
    except BaseException:
        current.broken = True
        raise
    finally:
        accepting_injection = False
        if injection_ready is not None and not injection_ready.done():
            injection_ready.set_result(False)
        await current.end_prompt()
        tasks = [task, *guards]
        if steering:
            tasks.append(steering)
        for pending_task in tasks:
            pending_task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def probe_isolated_health(
    *, timeout: float = 25.0, dedicated_thread: bool = False  # noqa: ASYNC109 - bounded subprocess probe
) -> RuntimeHealth:
    """Use a scratch working directory but exactly the runtime's account and ACP checks."""
    async def io(fn, *args, **kwargs):
        # A standalone daemon must not start executor threads joined at exit.
        if dedicated_thread:
            return fn(*args, **kwargs)
        return await asyncio.to_thread(fn, *args, **kwargs)

    exe = await io(copilot_binary)
    if not exe:
        return RuntimeHealth(
            available=False,
            status="not_installed",
            detail="未检测到 copilot CLI，请运行 `npm i -g @github/copilot` 安装",
            auth_required=False,
        )

    try:
        env = await io(copilot_env)
        argv = await io(_build_acp_argv, exe, RuntimeTurn(messages=[], auxiliary=True), mcp_config_path=None)
        with tempfile.TemporaryDirectory(prefix="neko-copilot-probe-") as cwd:
            async with asyncio.timeout(timeout), AsyncExitStack() as stack:
                proc = await stack.enter_async_context(managed_process(argv, cwd, env, capture_stderr=True))
                rpc = JsonRpcChannel(proc, version=True)
                stack.push_async_callback(rpc.close)
                init = await rpc.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientInfo": {"name": "neko-agent-probe", "version": VERSION},
                        "clientCapabilities": {},
                    },
                )
                _validate_initialize(init)
                raw_version = _text(_record(init.get("agentInfo")).get("version"))
                version = " ".join(_form_text(raw_version).split())[:40] if raw_version else ""
                res = await rpc.request("session/new", {"cwd": cwd, "mcpServers": []})
                sid = _new_session_id(res)
                with suppress(JsonRpcError):
                    await rpc.request("session/close", {"sessionId": sid})
                caps = _record(init.get("agentCapabilities"))
                await io(
                    copilot_catalog.update_from_session, res,
                    prompt_images=_record(caps.get("promptCapabilities")).get("image") is True,
                )
        label = f"Copilot CLI {version}" if version else "Copilot CLI"
        return RuntimeHealth(available=True, status="ready", detail=f"{label} 已就绪")
    except JsonRpcError as exc:
        if exc.code == -32000:
            return RuntimeHealth(False, "not_logged_in", "请在 Neko 中完成 GitHub 授权", True)
        return RuntimeHealth(False, "unavailable", "Copilot 会话探测失败，请稍后重试")
    except CopilotAcpUnavailable as exc:
        return RuntimeHealth(False, "unavailable", str(exc))
    except TimeoutError:
        return RuntimeHealth(
            available=False,
            status="unavailable",
            detail="Copilot CLI 检测超时",
        )
    except (OSError, ValueError):
        return RuntimeHealth(
            available=False,
            status="unavailable",
            detail="无法启动 copilot CLI，请检查安装路径",
        )


async def _stream_prompts(
    current: Connection, turn: RuntimeTurn, cancel: asyncio.Event | None, *, resumed: bool,
    deadline: asyncio.Timeout | None = None,
) -> AsyncIterator[RuntimeEvent]:
    inbox = _Inbox(turn)
    delivery = None
    text = turn.fallback_prompt if turn.session_id and not resumed and turn.fallback_prompt else turn.user_text
    content = _prompt_blocks(text, turn.encoded_images, "" if resumed else turn.system_prompt)
    try:
        while True:
            projection = _Projection(turn.workdir, app_mcp_enabled=current.mcp_config_path is not None)
            if cancel and cancel.is_set():
                raise asyncio.CancelledError
            interrupted = False
            result: dict[str, Any] = {}
            async with aclosing(
                _run_prompt_with_steering(current, content, cancel, inbox, delivery)
            ) as stream:
                async for kind, payload in stream:
                    if kind == "frame":
                        update = _record(_record(payload.get("params")).get("update"))
                        if payload.get("method") == "session/update" and update.get("sessionUpdate") == "config_option_update":
                            await asyncio.to_thread(
                                copilot_catalog.update_from_session, {"configOptions": update.get("configOptions")}
                            )
                            continue
                        event = _translate_notification(payload, current.session, projection)
                        if event is not None:
                            yield event
                    elif kind == "injected":
                        injected, ready = payload
                        previous_text = "".join(projection.chunks)
                        projection.chunks.clear()
                        yield await inbox.started(injected, current, injection_ready=ready, previous_text=previous_text)
                    elif kind == "started":
                        yield await inbox.started(payload, current)
                    else:
                        interrupted, result = kind == "interrupted", payload

            reason = _stop_reason(result)
            turn_text = "".join(projection.chunks)
            cancelled = (cancel and cancel.is_set()) or reason == "cancelled" and not interrupted
            failed = reason in ("refusal", "max_turn_requests", "max_tokens", "error")
            if usage := projection.usage_event():
                yield usage
            await inbox.complete(turn_text, "cancelled" if cancelled else "failed" if failed else "done")
            if projection.usage_totals:
                await asyncio.to_thread(
                    copilot_catalog.record_usage_sample, {**projection.usage_totals, "model": turn.model}
                )
            if cancelled or cancel and cancel.is_set():
                raise asyncio.CancelledError
            if reason == "max_tokens":
                raise CopilotIndeterminateTurn("copilot.truncated", reason=reason)
            if failed:
                raise CopilotTurnFailed(reason)

            if not inbox.deferred_prompts:
                await inbox.reserve(current)
            if inbox.deferred_prompts:
                delivery = inbox.deferred_prompts[0]
                content = delivery.blocks
                continue
            yield RuntimeEvent(
                "done",
                meta={
                    "finish_reason": reason,
                    "steering_supported": current.steering_supported,
                },
            )
            return
    except BaseException as exc:
        timed_out = deadline is not None and deadline.expired()
        cancelled = not timed_out and (
            isinstance(exc, (asyncio.CancelledError, GeneratorExit)) or cancel and cancel.is_set()
        )
        unresolved = inbox.prompt_transmitted or any(entry.unconfirmed for entry in inbox.deferred_prompts)
        try:
            await inbox.complete("".join(projection.chunks), "cancelled" if cancelled else "failed")
        finally:
            if inbox.deferred_prompts:
                await _settle(inbox.restore())
        if unresolved and not cancelled and not isinstance(exc, RuntimeIndeterminateTurn):
            if isinstance(exc, RuntimeIdleTimeout):
                raise CopilotIdleTimeout("chat.unconfirmed_turn") from None
            if timed_out or isinstance(exc, (RuntimeFailure, OSError, RuntimeError)):
                raise CopilotIndeterminateTurn("chat.unconfirmed_turn") from None
        raise


class CopilotAcpAdapter:
    """Native GitHub Copilot CLI ACP v1 adapter."""

    name = "copilot"
    observes_native_web = True
    native_web_search = False
    supports_mcp = True
    supports_auxiliary_cli = True

    def is_configured(self) -> bool:
        return bool(copilot_binary())

    def supports_vision(self, model: str = "") -> bool:
        return copilot_catalog.supports_vision(model)

    async def probe_health(self) -> RuntimeHealth:
        return await probe_isolated_health()

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        if turn.require_session and not turn.session_id:
            raise CopilotResumeRejected("copilot.resume")
        try:
            async with turn.timeout_context() as deadline:
                async with _connection(turn, cancel_event) as current:
                    resumed = bool(turn.session_id)
                    try:
                        try:
                            sid = await wait_or_cancel(
                                current.select_session(turn.session_id, cancel_event), cancel_event
                            )
                        except CopilotResumeRejected:
                            if turn.require_session or not resumed:
                                raise
                            sid = await wait_or_cancel(current.select_session("", cancel_event), cancel_event)
                            resumed = False
                    except BaseException:
                        current.broken = True
                        raise

                    if turn.images and not (current.images and self.supports_vision(turn.model)):
                        raise CopilotFailure("chat.no_vision")

                    yield RuntimeEvent(
                        "session",
                        sid,
                        {"resumed": resumed, "steering_supported": current.steering_supported},
                    )

                    async with aclosing(
                        _stream_prompts(current, turn, cancel_event, resumed=resumed, deadline=deadline)
                    ) as prompts:
                        async for event in prompts:
                            yield event
        except CopilotFailure:
            raise
        except JsonRpcError as exc:
            raise CopilotFailure(_rpc_error_key(exc.code)) from None
        except RuntimeIdleTimeout:
            raise CopilotIdleTimeout("chat.timeout") from None
        except TimeoutError:
            raise CopilotFailure("chat.timeout") from None
        except (RuntimeFailure, OSError, ValueError):
            raise CopilotFailure() from None
