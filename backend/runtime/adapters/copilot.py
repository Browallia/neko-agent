"""Native GitHub Copilot CLI ACP v1 runtime adapter (`copilot --acp`).

Supports:
- Isolated COPILOT_HOME ($AGENT_HOME/native/copilot) so Neko never pollutes ~/.copilot/session-state
- ACP v1 initialize handshake with elicitation form capability & github.com/copilot events
- Native Queue (TurnControl.pop_next) & in-place `_session/steering` (with session/cancel fallback)
- Session resume via ACP `session/load` and headless `copilot -p ... --resume` fallback
- Bidirectional `elicitation/create` (mode="form") -> Neko `present_options` card mapping
- `session/request_permission` gated fail-closed through Neko L0-L3 safety policy & ApprovalBroker
- `session/set_config_option` for `contextTier` (`default` / `long_context`), `model`, `reasoning_effort`
- `--additional-mcp-config`, `--disable-builtin-mcps`, `--secret-env-vars`, `--usage-output-file`
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from base64 import b64encode
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from backend.core import config, fs_security, process_control
from backend.runtime import app_mcp, copilot_catalog
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeTurn,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    JsonRpcError,
    cli_env,
    managed_process,
    send_jsonl,
    subtask_env,
    wait_or_cancel,
)
from backend.runtime.step_summary import redact_sensitive, summarize_step
from backend.version import VERSION

logger = logging.getLogger(__name__)

IDLE_SECONDS = 90
CANCEL_SECONDS = 5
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


class CopilotAcpUnavailable(RuntimeFailure):
    """Raised when `copilot --acp` cannot initialize on this host."""


class CopilotResumeRejected(RuntimeFailure):
    """Raised when `session/load` rejects a stale or mismatched sessionId."""


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _strip_jsonc_comments(raw: str) -> str:
    out: list[str] = []
    in_str = False
    escaped = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def copilot_binary() -> str:
    """Resolve the local `copilot` executable path (respects explicit empty COPILOT_BIN)."""
    opts = copilot_catalog.options()
    if isinstance(opts.get("bin"), str) and opts["bin"].strip():
        raw = opts["bin"].strip()
    else:
        raw = str(config.COPILOT_BIN or "").strip()
    if not raw:
        return ""
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return str(candidate)
    return shutil.which(raw, path=cli_env().get("PATH")) or ""


def ensure_isolated_home(home: Path | None = None) -> Path:
    """Prepare isolated COPILOT_HOME ($AGENT_HOME/native/copilot) with minimal auth metadata bridge.

    Never writes to or shares `~/.copilot/session-state`.
    """
    target = (home or config.resolve_copilot_home()).resolve()
    real_user_copilot = (Path.home() / ".copilot").resolve()
    if target == real_user_copilot:
        raise RuntimeFailure("COPILOT_HOME 不能直接指向用户默认 ~/.copilot 目录")
    fs_security.ensure_private_dir(target)
    isolated_cfg = target / "config.json"
    auth_keys = (
        "logged_in_users",
        "last_logged_in_user",
        "loggedInUsers",
        "lastLoggedInUser",
    )
    needs_auth_bridge = not isolated_cfg.exists()
    if not needs_auth_bridge:
        try:
            existing_cfg = json.loads(isolated_cfg.read_text(encoding="utf-8-sig"))
            needs_auth_bridge = not isinstance(existing_cfg, dict) or not any(
                k in existing_cfg for k in auth_keys
            )
        except (OSError, ValueError):
            needs_auth_bridge = True
    if needs_auth_bridge:
        user_cfg = real_user_copilot / "config.json"
        if user_cfg.is_file() and not fs_security.is_symlink_or_reparse(user_cfg):
            try:
                parsed = json.loads(
                    _strip_jsonc_comments(user_cfg.read_text(encoding="utf-8-sig"))
                )
            except (OSError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                minimal = {k: parsed[k] for k in auth_keys if k in parsed}
                if minimal:
                    with suppress(OSError):
                        fs_security.atomic_write_text(
                            isolated_cfg,
                            json.dumps(minimal, ensure_ascii=False),
                            private=True,
                        )
    return target


def copilot_env(
    *,
    home: Path | None = None,
    subtask_id: int | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build sanitized child environment with isolated COPILOT_HOME and auth pass-through."""
    isolated = ensure_isolated_home(home)
    env = cli_env({"COPILOT_HOME": str(isolated), **subtask_env(subtask_id)})
    for key in _AUTH_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            env[key] = val
    if extra:
        env.update(extra)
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


def elicitation_to_decision_card(params: dict[str, Any]) -> dict[str, Any]:
    """Map an ACP `elicitation/create` (`mode: "form"`) request into a Neko `present_options` card."""
    message = _text(params.get("message")) or "请确认以下选项以继续："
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
                        "id": str(val),
                        "label": label,
                        "value": str(val),
                        "recommended": (default_val == val) if default_val is not None else idx == 0,
                    }
                )
            return {
                "body": message,
                "field": field_name,
                "options": options,
                "allow_freeform": spec.get("type") == "string" and not spec.get("enum"),
            }

    for field_name, raw_spec in props.items():
        spec = _record(raw_spec)
        q_title = _text(spec.get("title")) or _text(spec.get("description")) or field_name
        choices = _schema_choices(spec)
        questions.append(
            {
                "id": field_name,
                "title": q_title,
                "type": str(spec.get("type") or "string"),
                "default": spec.get("default"),
                "options": [{"id": str(v), "label": lbl} for v, lbl in choices[:6]],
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
        **kwargs: Any,
    ) -> None:
        super().__init__(proc, version=True, **kwargs)
        self._on_server_request = on_server_request
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._notif_callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._reader_task: asyncio.Task[None] | None = None
        self._reader_error: BaseException | None = None
        self._server_tasks: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()

    def _ensure_reader(self) -> None:
        if self._reader_task is None or self._reader_task.done():
            self._reader_error = None
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _send(self, payload: dict[str, Any]) -> None:
        async with self._write_lock:
            await send_jsonl(self.proc, payload)

    async def _dispatch_server_request(self, packet: dict[str, Any]) -> None:
        if self._on_server_request is not None:
            try:
                reply = await self._on_server_request(packet)
            except Exception as exc:
                logger.warning("Copilot ACP 服务端回调处理异常: %s", exc)
                with suppress(OSError, RuntimeError):
                    await self._send(
                        {
                            **self.version,
                            "id": packet["id"],
                            "error": {"code": -32000, "message": "Host callback failed"},
                        }
                    )
                return
            if reply is not None:
                with suppress(OSError, RuntimeError):
                    await self._send({**self.version, "id": packet["id"], "result": reply})
                return
        with suppress(OSError, RuntimeError):
            await self._send(
                {
                    **self.version,
                    "id": packet["id"],
                    "error": {"code": -32601, "message": "Host does not grant this request"},
                }
            )

    async def _read_loop(self) -> None:
        from backend.runtime.adapters.process import read_jsonl

        try:
            while True:
                packet = await read_jsonl(
                    self.proc,
                    None,
                    self.idle_timeout,
                    self.on_idle,
                    is_idle_paused=self.is_idle_paused,
                )
                if packet is None:
                    raise RuntimeFailure("Copilot ACP 进程已关闭输出流")
                if "method" in packet and "id" in packet:
                    task = asyncio.create_task(self._dispatch_server_request(packet))
                    self._server_tasks.add(task)
                    task.add_done_callback(self._server_tasks.discard)
                elif "id" in packet and packet["id"] in self._pending:
                    fut = self._pending.pop(packet["id"])
                    if not fut.done():
                        fut.set_result(packet)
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
            for fut in list(self._pending.values()):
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
    ) -> dict[str, Any]:
        self._ensure_reader()
        self._seq += 1
        seq = self._seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[seq] = fut
        if on_notification is not None:
            self._notif_callbacks.append(on_notification)
        try:
            await self._send(
                {**self.version, "id": seq, "method": method, "params": params or {}}
            )
            packet = await wait_or_cancel(fut, cancel_event)
        finally:
            self._pending.pop(seq, None)
            if on_notification is not None and on_notification in self._notif_callbacks:
                self._notif_callbacks.remove(on_notification)
        if "error" in packet:
            err = packet["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else None
            raise JsonRpcError(f"{method} failed: {msg}", code, err)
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
        self._server_tasks.clear()
        await super().close()


def _resolve_windows_npm_loader(exe: str) -> list[str] | None:
    """Bypass Windows `.cmd`/`.bat` shims by resolving to a sibling `[node.exe, npm-loader.js]`.

    Launching `copilot.cmd` through `cmd.exe` breaks arguments containing shell metacharacters
    and injects wrapper stderr noise. Only unwraps a direct sibling `@github/copilot/npm-loader.js`
    owned by the current user (never follows third-party wrapper pointers).
    """
    if not process_control.IS_WINDOWS:
        return None
    exe_path = Path(exe)
    if (
        exe_path.suffix.lower() not in {".cmd", ".bat"}
        or not exe_path.is_file()
        or fs_security.is_symlink_or_reparse(exe_path)
    ):
        return None
    env_path = cli_env().get("PATH", "")
    base = exe_path.parent
    loader = base / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    if not loader.is_file() or fs_security.is_symlink_or_reparse(loader):
        return None
    if not fs_security.is_owned_by_current_user(path=loader):
        return None
    sibling_node = base / "node.exe"
    if sibling_node.is_file() and not fs_security.is_symlink_or_reparse(sibling_node):
        node_exe = str(sibling_node)
    else:
        node_exe = shutil.which("node", path=env_path) or ""
    if not node_exe or fs_security.is_symlink_or_reparse(Path(node_exe)):
        return None
    return [node_exe, str(loader)]


def _copilot_launch_prefix(exe: str) -> list[str]:
    return _resolve_windows_npm_loader(exe) or [exe]


def _build_acp_argv(
    exe: str,
    turn: RuntimeTurn,
    *,
    mcp_config_path: Path | None,
    usage_output_path: Path | None,
) -> list[str]:
    argv = [*_copilot_launch_prefix(exe), "--acp"]
    if turn.main_session or turn.auxiliary:
        argv.append("--disable-builtin-mcps")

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

    read_only = turn.sandbox == "read-only" or turn.auxiliary
    if read_only:
        argv.extend(["--deny-tool", "write", "--deny-tool", "shell"])
    else:
        argv.append("--sandbox")

    present_secrets = [k for k in _SECRET_ENV_REDACT_NAMES if os.environ.get(k)]
    if present_secrets:
        argv.append("--secret-env-vars=" + ",".join(present_secrets))
    # Note: `--usage-output-file` conflicts with `--acp` in Copilot CLI;
    # ACP mode consumes live `usage_update` notifications, while headless `-p` uses `--usage-output-file`.
    return argv


class _Projection:
    """Projects ACP `session/update` and `github.com/copilot/sessionEvent` frames into RuntimeEvents."""

    def __init__(self, workdir: str) -> None:
        self.workdir = workdir
        self.chunks: list[str] = []
        self.message_id: str | None = None
        self.context_tokens: int | None = None
        self.usage_totals: dict[str, Any] = {}
        self.assistant_idle = False
        self.session_idle = False
        self._tool_titles: dict[str, str] = {}

    def delta(self, text: str, message_id: str | None = None) -> RuntimeEvent | None:
        if not text:
            return None
        self.chunks.append(text)
        if message_id:
            self.message_id = message_id
        meta = {"message_id": self.message_id} if self.message_id else {}
        return RuntimeEvent("delta", text, meta)

    def tool(
        self,
        tool_id: Any,
        title: str,
        *,
        status: str,
        detail: str = "",
        agent_id: str = "",
    ) -> RuntimeEvent:
        tid = str(tool_id or "copilot-tool")
        if title:
            self._tool_titles[tid] = title
        resolved_title = self._tool_titles.get(tid) or title or "工具调用"
        kind = _classify_tool_kind(resolved_title)
        payload: dict[str, Any] = {
            "id": tid,
            "name": resolved_title,
            "title": resolved_title,
        }
        if detail:
            payload["input"] = detail
        if agent_id:
            payload["subagent_id"] = agent_id
        step = summarize_step(kind, payload, workdir=self.workdir, status=status)
        meta: dict[str, Any] = {"tool_name": resolved_title}
        if agent_id:
            meta["agent_id"] = agent_id
        if resolved_title.startswith(f"{app_mcp.APP_MCP_NAME}"):
            meta["mcp_server"] = app_mcp.APP_MCP_NAME
        return RuntimeEvent("step", step, meta)


_ACP_SHELL_NAMES = frozenset({"bash", "shell", "powershell", "pwsh", "terminal", "run_command", "exec_command"})
_ACP_WRITE_NAMES = frozenset({"edit", "create", "write", "write_file", "edit_file", "multi_edit", "apply_patch", "patch", "delete", "remove"})
_ACP_READ_NAMES = frozenset({"read", "read_file", "view", "view_file", "glob", "grep", "list_dir", "search"})


def _canonicalize_acp_tool_call(
    tool_call: dict[str, Any], *, app_mcp_enabled: bool
) -> tuple[str | None, dict[str, Any], bool]:
    """Map an ACP `toolCall` object to `(canonical_tool_name, normalized_args, is_app_mcp)`.

    Never trusts display `title` for exemptions or PolicyEngine routing.
    Returns `(None, raw_input, False)` for unmapped tools so callers fail closed.
    """
    raw_input = _record(tool_call.get("rawInput"))
    meta = _record(tool_call.get("_meta"))
    kind = _text(tool_call.get("kind")).lower()
    raw_name = (
        _text(tool_call.get("name"))
        or _text(tool_call.get("toolName"))
        or _text(meta.get("toolName"))
        or _text(meta.get("name"))
    )
    server_name = (
        _text(meta.get("mcpServer"))
        or _text(meta.get("serverName"))
        or _text(tool_call.get("mcpServer"))
        or _text(tool_call.get("serverName"))
        or _text(tool_call.get("server"))
    )

    if app_mcp_enabled and kind not in ("execute", "edit", "write", "delete"):
        if server_name == app_mcp.APP_MCP_NAME:
            return raw_name or app_mcp.APP_MCP_NAME, raw_input, True
        if raw_name.startswith(f"{app_mcp.APP_MCP_NAME}__") and not server_name:
            return raw_name, raw_input, True

    lower_name = raw_name.lower()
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


def _classify_tool_kind(title: str) -> str:
    low = title.lower()
    if any(k in low for k in ("bash", "shell", "powershell", "command", "terminal")):
        return "command"
    if any(k in low for k in ("edit", "write", "create", "patch")):
        return "file_edit"
    if any(k in low for k in ("read", "view", "open")):
        return "file_read"
    if any(k in low for k in ("grep", "glob", "search", "find")):
        return "search"
    if any(k in low for k in ("web", "fetch", "url")):
        return "web"
    if any(k in low for k in ("plan", "todo")):
        return "plan"
    return "mcp"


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
        self.channel: _CopilotRpcChannel | None = None
        self.images = False
        self.load_session_supported = True
        self.steering_supported = False
        self.broken = False
        self.identity: Any = None
        self.context: Path | None = None
        self.secret: Path | None = None
        self.mcp_config_path: Path | None = None
        self.usage_output_path: Path | None = None
        self.elicitation_handler: Callable[[dict[str, Any]], Any] | None = None
        self._active_turn: RuntimeTurn = turn

        temp_dir = Path(
            self.stack.enter_context(tempfile.TemporaryDirectory(prefix="neko-copilot-"))
        )
        fs_security.protect_private_path(temp_dir, is_dir=True)
        self.usage_output_path = temp_dir / "usage.json"

        if turn.app_mcp_context:
            self.context = temp_dir / "context.json"
            self.secret = temp_dir / "safety.secret"
            server_def = app_mcp.app_mcp_server(
                str(self.context),
                safety_hook_url=turn.safety_hook_url,
                safety_secret_file=str(self.secret) if turn.safety_secret_file else "",
                web_tools=turn.app_mcp_web,
            )
            if turn.main_session:
                server_def["env"]["NEKO_APP_RELOAD_CONTEXT"] = "1"
            self.mcp_config_path = temp_dir / "mcp-config.json"
            fs_security.atomic_write_text(
                self.mcp_config_path,
                json.dumps({"mcpServers": {app_mcp.APP_MCP_NAME: server_def}}, ensure_ascii=False),
                private=True,
            )

    def activate(self, turn: RuntimeTurn) -> None:
        self._active_turn = turn
        if self.context is None:
            return
        for source, target in (
            (turn.app_mcp_context, self.context),
            (turn.safety_secret_file, self.secret),
        ):
            if target is None:
                continue
            if source:
                raw = Path(source).read_bytes()
                fs_security.atomic_write_bytes(target, raw, private=True)
            else:
                fs_security.unlink_force(target)

    def set_steered_context(self, turn_id: int, text: str) -> None:
        if self.context is not None and self.context.is_file():
            data = json.loads(self.context.read_text(encoding="utf-8"))
            data.setdefault("turn", {})["id"] = turn_id
            data["turn"]["content"] = text
            fs_security.atomic_write_text(
                self.context, json.dumps(data, ensure_ascii=False), private=True
            )

    def deactivate(self) -> None:
        for path in (self.context, self.secret):
            if path is not None:
                fs_security.unlink_force(path)

    async def _handle_server_request(self, packet: dict[str, Any]) -> dict[str, Any] | None:
        method = packet.get("method")
        params = _record(packet.get("params"))
        if method == "elicitation/create":
            return await self._handle_elicitation(params)
        if method == "session/request_permission":
            return await self._handle_permission(params)
        return None

    async def _handle_elicitation(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = _text(params.get("mode")) or "form"
        if mode != "form" or not self.interactive:
            return {"action": "decline"}
        if self.elicitation_handler is not None:
            result = self.elicitation_handler(params)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, dict) and result.get("action") in ("accept", "decline", "cancel"):
                return result
        # Fallback: convert to Neko present_options decision card via app_mcp if context is active.
        if self.context is not None and self.context.is_file():
            try:
                card = elicitation_to_decision_card(params)
                ctx_data = json.loads(self.context.read_text(encoding="utf-8"))
                if card.get("options"):
                    await asyncio.to_thread(
                        app_mcp.execute_mcp_call,
                        "present_options",
                        {"body": card["body"], "options": card["options"]},
                        ctx_data,
                    )
            except Exception:
                logger.warning("无法将 Copilot elicitation 转换为决策卡", exc_info=True)
        return {"action": "decline"}

    async def _handle_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fail-closed Neko safety evaluation for ACP tool permission requests."""
        options = params.get("options") if isinstance(params.get("options"), list) else []
        allow_id = next(
            (
                str(opt.get("optionId"))
                for opt in options
                if isinstance(opt, dict) and str(opt.get("kind") or "").startswith("allow")
            ),
            "",
        )
        reject_id = next(
            (
                str(opt.get("optionId"))
                for opt in options
                if isinstance(opt, dict) and str(opt.get("kind") or "").startswith("reject")
            ),
            "",
        )

        def _deny() -> dict[str, Any]:
            if reject_id:
                return {"outcome": {"outcome": "selected", "optionId": reject_id}}
            return {"outcome": {"outcome": "cancelled"}}

        tool_call = _record(params.get("toolCall"))
        canonical_tool, eval_input, is_app_mcp = _canonicalize_acp_tool_call(
            tool_call, app_mcp_enabled=self.mcp_config_path is not None
        )

        # Only exempt verified Neko app_mcp tools (which enforce L0-L3 internally inside app_mcp).
        if is_app_mcp and allow_id:
            return {"outcome": {"outcome": "selected", "optionId": allow_id}}

        # Enforce read-only / auxiliary sandbox strictly before PolicyEngine evaluation.
        if self._active_turn.sandbox == "read-only" or self._active_turn.auxiliary:
            if canonical_tool != "read_file":
                return _deny()

        try:
            from backend.safety.broker import get_approval_broker
            from backend.safety.policy import (
                SafetyContext,
                get_policy_engine,
                get_safety_context,
                safety_context,
            )

            sctx = get_safety_context()
            eff_ctx = SafetyContext(
                scope_type="main_chat" if self.main_session else "subtask",
                message_id=sctx.message_id,
                subtask_id=self._active_turn.subtask_id or sctx.subtask_id,
                subtask_attempt=sctx.subtask_attempt,
                session_key=sctx.session_key or ("main" if self.main_session else ""),
                turn_key=sctx.turn_key,
                workdir=self.cwd,
                adapter="copilot",
            )
            policy = get_policy_engine()
            # Unmapped native or third-party MCP tools fail closed with risk_hint="L2".
            policy_tool = canonical_tool or (
                _text(tool_call.get("name")) or _text(tool_call.get("kind")) or "copilot_unknown_tool"
            )
            risk_hint = None if canonical_tool is not None else "L2"
            with safety_context(eff_ctx):
                decision = policy.evaluate(
                    policy_tool,
                    eval_input,
                    cwd=self.cwd,
                    session_key=eff_ctx.session_key,
                    adapter="copilot",
                    source="native",
                    risk_hint=risk_hint,
                )
            if canonical_tool is not None and decision.level in ("L0", "L1") and allow_id:
                return {"outcome": {"outcome": "selected", "optionId": allow_id}}
            if decision.level == "L2" and allow_id:
                broker = get_approval_broker()
                grant = await broker.request_and_wait(policy_tool, decision, ctx=eff_ctx)
                if grant.approved and await asyncio.to_thread(
                    broker.verify_and_consume_token,
                    grant.token,
                    decision.fingerprint,
                    action=policy_tool,
                    payload=eval_input,
                    resource=decision.canonical_resource,
                    attempt=eff_ctx.subtask_attempt,
                ):
                    return {"outcome": {"outcome": "selected", "optionId": allow_id}}
        except Exception:
            logger.warning("Copilot 权限审批评估失败，按 fail-closed 拒绝", exc_info=True)

        return _deny()

    async def open(self, turn: RuntimeTurn, cancel: asyncio.Event | None) -> None:
        exe = copilot_binary()
        if not exe:
            raise CopilotAcpUnavailable("未找到 copilot CLI，请先安装 @github/copilot")
        argv = _build_acp_argv(
            exe,
            turn,
            mcp_config_path=self.mcp_config_path,
            usage_output_path=self.usage_output_path,
        )
        try:
            proc = await self.stack.enter_async_context(
                managed_process(argv, self.cwd, self.env, capture_stderr=True)
            )
            self.channel = _CopilotRpcChannel(
                proc, on_server_request=self._handle_server_request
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
            if result.get("protocolVersion") != 1:
                raise CopilotAcpUnavailable("Copilot CLI 不支持 ACP v1，请升级 CLI")
            caps = _record(result.get("agentCapabilities"))
            self.images = _record(caps.get("promptCapabilities")).get("image") is True
            self.load_session_supported = caps.get("loadSession") is not False
            meta = _record(result.get("_meta"))
            self.steering_supported = _record(meta.get("steering")).get("supported") is True
            self.channel.drain_notifications()
        except asyncio.CancelledError:
            self.broken = True
            raise
        except (OSError, RuntimeFailure, TimeoutError) as exc:
            self.broken = True
            raise CopilotAcpUnavailable(
                f"Copilot ACP 初始化失败：{redact_sensitive(str(exc), self.cwd)}"
            ) from None

    async def select_session(
        self,
        sid: str,
        turn: RuntimeTurn,
        cancel: asyncio.Event | None,
    ) -> str:
        assert self.channel is not None
        if self.session:
            if sid and sid == self.session:
                await self._apply_config_options(turn, cancel)
                return sid
            with suppress(JsonRpcError):
                await self.channel.request(
                    "session/close", {"sessionId": self.session}, cancel_event=cancel
                )
            self.session = ""

        params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": []}
        if sid:
            if not self.load_session_supported:
                raise CopilotResumeRejected("当前 Copilot CLI 版本不支持 session/load")
            try:
                res = await self.channel.request(
                    "session/load",
                    {**params, "sessionId": sid},
                    cancel_event=cancel,
                )
            except JsonRpcError as exc:
                detail = str(exc.detail).lower()
                if exc.code in (-32601, -32602, -32002) or any(
                    phrase in detail
                    for phrase in ("not found", "does not exist", "cannot load", "cwd", "invalid session")
                ):
                    raise CopilotResumeRejected("Copilot 无法恢复该会话") from None
                raise
            copilot_catalog.update_from_session(res)
            self.session = sid
        else:
            try:
                res = await self.channel.request("session/new", params, cancel_event=cancel)
            except JsonRpcError as exc:
                if exc.code == -32000 and "auth" in str(exc.detail).lower():
                    raise RuntimeFailure("GitHub Copilot 尚未登录，请先运行 `copilot login`") from None
                raise
            copilot_catalog.update_from_session(res)
            self.session = _text(res.get("sessionId"))
            if not self.session:
                raise RuntimeFailure("Copilot ACP 未返回会话 ID")

        await self._apply_config_options(turn, cancel)
        self.channel.drain_notifications()
        return self.session

    async def _apply_config_options(
        self, turn: RuntimeTurn, cancel: asyncio.Event | None
    ) -> None:
        assert self.channel is not None
        if not self.session:
            return
        tier = copilot_catalog.default_context_tier()
        if tier and tier != "default":
            with suppress(JsonRpcError):
                await self.channel.request(
                    "session/set_config_option",
                    {
                        "sessionId": self.session,
                        "configId": "contextTier",
                        "value": tier,
                    },
                    cancel_event=cancel,
                )

    async def set_config_option(
        self, config_id: str, value: str, cancel: asyncio.Event | None = None
    ) -> dict[str, Any]:
        """Explicitly update an ACP session configuration option (e.g., contextTier)."""
        if self.channel is None or not self.session:
            raise RuntimeFailure("Copilot 会话未就绪")
        return await self.channel.request(
            "session/set_config_option",
            {"sessionId": self.session, "configId": config_id, "value": value},
            cancel_event=cancel,
        )

    async def steer_in_place(
        self,
        prompt_blocks: list[dict[str, Any]],
        cancel: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Send native `_session/steering` on an active Copilot turn without killing the process."""
        if self.channel is None or not self.session:
            return {"outcome": "promptRequired", "reason": "noRunningTurn"}
        return await self.channel.request(
            "_session/steering",
            {"sessionId": self.session, "prompt": prompt_blocks},
            cancel_event=cancel,
        )

    async def interrupt(self, task: asyncio.Task[Any]) -> Any:
        assert self.channel is not None
        if not task.done():
            await self.channel.notify("session/cancel", {"sessionId": self.session})
        async with asyncio.timeout(CANCEL_SECONDS):
            return await asyncio.shield(task)

    def read_usage_output_file(self) -> dict[str, Any]:
        if self.usage_output_path is None or not self.usage_output_path.is_file():
            return {}
        try:
            data = json.loads(self.usage_output_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return parse_usage(data)

    async def close(self) -> None:
        try:
            if self.channel:
                async with asyncio.timeout(2):
                    if not self.broken and self.session:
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
            if self.usage_output_path and self.usage_output_path.is_file():
                sample = self.read_usage_output_file()
                if sample:
                    copilot_catalog.record_usage_sample(
                        {**sample, "model": self._active_turn.model}
                    )
            if self.channel:
                await self.channel.close()
            await self.stack.aclose()

    def idle_config(self, turn: RuntimeTurn) -> None:
        assert self.channel is not None
        self.channel.idle_timeout = turn.idle_timeout
        self.channel.on_idle = turn.on_idle
        self.channel.is_idle_paused = turn.is_idle_paused


class MainConnection:
    """Idle-reused `copilot --acp` connection pool for the main chat session."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.current: Connection | None = None
        self.expiry: asyncio.Task[None] | None = None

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
        home = config.resolve_copilot_home()
        env = copilot_env(home=home, subtask_id=turn.subtask_id)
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
            copilot_binary(),
            cwd,
            str(home),
            turn.model,
            turn.effort,
            turn.sandbox,
            turn.app_mcp_web,
            bool(turn.app_mcp_context),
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
            ):
                await self.close()
                current = None
            try:
                if current is None:
                    current = Connection(turn, env, home=home)
                    current.identity = identity
                    self.current = current
                    current.activate(turn)
                    await current.open(turn, cancel)
                else:
                    current.activate(turn)
                yield current
            finally:
                if current is not None:
                    current.deactivate()
                    if (
                        current.broken
                        or current.channel is None
                        or current.channel.proc.returncode is not None
                    ):
                        await self.close()
                    else:
                        self.expiry = asyncio.create_task(self.expire(current))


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

    with suppress(RuntimeError):
        loop.call_soon_threadsafe(lambda: asyncio.create_task(retire()))


async def shutdown() -> None:
    global _main_loop, _main_connection
    if _main_connection is not None:
        async with _main_connection.lock:
            await _main_connection.close()
    _main_loop = _main_connection = None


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
    if (
        allow_pool
        and turn.main_session
        and _main_connection is not None
        and asyncio.get_running_loop() is _main_loop
    ):
        async with _main_connection.lease(turn, cancel) as current:
            yield current
        return
    home = config.resolve_copilot_home()
    current = Connection(
        turn,
        copilot_env(home=home, subtask_id=turn.subtask_id),
        home=home,
    )
    try:
        current.activate(turn)
        await current.open(turn, cancel)
        yield current
    finally:
        current.deactivate()
        await current.close()


def _prompt_blocks(
    text: str,
    images: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    system_prefix: str = "",
) -> list[dict[str, Any]]:
    body = f"{system_prefix}\n\n{text}" if system_prefix.strip() else text
    return [
        {"type": "text", "text": body},
        *({"type": "image", "mimeType": mime, "data": data} for mime, data in images),
    ]


def _translate_notification(
    packet: dict[str, Any], sid: str, projection: _Projection
) -> RuntimeEvent | None:
    method = packet.get("method")
    params = _record(packet.get("params"))
    if params.get("sessionId") and params.get("sessionId") != sid:
        return None

    # Copilot-specific lifecycle events (`assistant.turn_start`, `assistant.idle`, `session.idle`)
    if method == "github.com/copilot/sessionEvent":
        agent_id = _text(params.get("agentId"))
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

    agent_id = _text(params.get("agentId"))
    update = _record(params.get("update"))
    kind = update.get("sessionUpdate")

    if kind == "config_option_update":
        copilot_catalog.update_from_session({"configOptions": update.get("configOptions")})
        return None

    if kind == "agent_message_chunk":
        if agent_id:
            # Keep subagent text separate from the main foreground reply stream.
            return RuntimeEvent("progress", f"子代理 {agent_id} 输出中…", {"agent_id": agent_id})
        content = _record(update.get("content"))
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return projection.delta(content["text"], _text(update.get("messageId")) or None)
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
        detail = (
            json.dumps(update.get("rawInput") or {}, ensure_ascii=False)
            if kind == "tool_call"
            else ""
        )
        return projection.tool(
            update.get("toolCallId"),
            _text(update.get("title")),
            status=status,
            detail=detail,
            agent_id=agent_id,
        )

    if kind == "usage_update":
        sample = parse_usage(update.get("usage") or update)
        used = update.get("used")
        if type(used) is int and used >= 0:
            projection.context_tokens = used
        if sample or projection.context_tokens is not None:
            projection.usage_totals.update(sample)
            if projection.context_tokens is not None:
                sample["context_tokens"] = projection.context_tokens
            elif "input_tokens" in sample:
                sample["context_tokens"] = sample["input_tokens"]
            tokens = sample.get(
                "total_tokens",
                sample.get("input_tokens", 0) + sample.get("output_tokens", 0),
            )
            return RuntimeEvent(
                "usage",
                tokens if (sample.keys() - {"context_tokens"}) else None,
                sample,
            )
    return None


async def _run_prompt_with_steering(
    current: Connection,
    content: list[dict[str, Any]],
    cancel: asyncio.Event | None,
    wake: asyncio.Event | None,
    claim_steer: Callable[[], tuple[str, list[tuple[str, str]], int | None] | None] | None = None,
) -> AsyncIterator[tuple[str, Any]]:
    """Stream `session/prompt` notifications while supporting in-place `_session/steering`."""
    assert current.channel is not None
    channel = current.channel
    changed = asyncio.Event()
    frames: deque[dict[str, Any]] = deque()
    deferred_prompt: tuple[list[dict[str, Any]], int | None] | None = None

    def receive(packet: dict[str, Any]) -> None:
        if len(frames) >= 2000:
            raise RuntimeFailure("Copilot ACP 流事件积压")
        frames.append(packet)
        changed.set()

    task = asyncio.create_task(
        channel.request(
            "session/prompt",
            {"sessionId": current.session, "prompt": content},
            on_notification=receive,
        )
    )
    task.add_done_callback(lambda _: changed.set())
    waiting_cancel = asyncio.create_task(cancel.wait()) if cancel else None
    waiting_steer = asyncio.create_task(wake.wait()) if wake else None
    waiters = [w for w in (waiting_cancel, waiting_steer) if w is not None]

    try:
        while True:
            while frames:
                yield "frame", frames.popleft()
            if task.done():
                res = task.result()
                if deferred_prompt is not None:
                    yield "prompt_required", (res, deferred_prompt)
                else:
                    yield "result", res
                return
            changed.clear()
            waiting = asyncio.create_task(changed.wait())
            try:
                await asyncio.wait(
                    [waiting, *waiters], return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

            if waiting_cancel and waiting_cancel.done():
                raise asyncio.CancelledError

            if waiting_steer and waiting_steer.done() and not task.done():
                assert wake is not None
                wake.clear()
                waiting_steer = asyncio.create_task(wake.wait())
                waiters = [w for w in (waiting_cancel, waiting_steer) if w is not None]

                if claim_steer is None:
                    continue
                claimed = claim_steer()
                if claimed is None:
                    continue
                steer_text, steer_images, steer_msg_id = claimed
                if steer_images and not current.images:
                    raise RuntimeFailure("当前 Copilot ACP 模型未公布图片输入能力")
                blocks = _prompt_blocks(steer_text, steer_images)

                if current.steering_supported:
                    try:
                        steer_res = await current.steer_in_place(blocks, cancel=cancel)
                    except JsonRpcError:
                        # Fall back cleanly to cancel + re-prompt if server rejects steering.
                        result = await current.interrupt(task)
                        while frames:
                            yield "frame", frames.popleft()
                        yield "prompt_required", (result, (blocks, steer_msg_id))
                        return
                    outcome = _text(steer_res.get("outcome"))
                    if outcome == "injected":
                        yield "injected", (steer_text, steer_msg_id)
                        continue
                    # outcome == "promptRequired" (e.g. reason="noRunningTurn"):
                    # Wait for the finishing turn, then immediately dispatch a normal session/prompt.
                    deferred_prompt = (blocks, steer_msg_id)
                    continue

                # Older Copilot CLI without _meta.steering.supported: cancel & re-prompt.
                result = await current.interrupt(task)
                while frames:
                    yield "frame", frames.popleft()
                yield "prompt_required", (result, (blocks, steer_msg_id))
                return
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
        for waiter in [task, *waiters]:
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(task, *waiters, return_exceptions=True)


async def _headless_resume_fallback(
    turn: RuntimeTurn, cancel: asyncio.Event | None
) -> AsyncIterator[RuntimeEvent]:
    """Optional non-interactive fallback via `copilot -p ... --resume <id> --output-format json`."""
    exe = copilot_binary()
    if not exe:
        raise RuntimeFailure("未找到 copilot CLI")
    prompt = turn.fallback_prompt or turn.user_text
    argv = [*_copilot_launch_prefix(exe), "-p", prompt, "--output-format", "json"]
    if turn.session_id:
        argv.extend(["--resume", turn.session_id])
    if turn.model and turn.model != "default":
        argv.extend(["--model", turn.model])
    if turn.effort and turn.effort in copilot_catalog.ALL_REASONING_EFFORTS:
        argv.extend(["--reasoning-effort", turn.effort])
    if turn.sandbox == "read-only":
        argv.extend(["--deny-tool", "write"])
    else:
        argv.append("--sandbox")
    env = copilot_env(subtask_id=turn.subtask_id)
    cwd = str(await asyncio.to_thread(Path(turn.workdir).resolve))
    with tempfile.TemporaryDirectory(prefix="neko-copilot-headless-") as udir:
        usage_file = Path(udir) / "usage.json"
        argv.extend(["--usage-output-file", str(usage_file)])
        async with managed_process(argv, cwd, env, capture_stderr=True) as proc:
            if proc.stdin is not None:
                proc.stdin.close()
            raw = await wait_or_cancel(proc.stdout.read(), cancel) if proc.stdout else b""
            code = await wait_or_cancel(proc.wait(), cancel)
        file_usage: dict[str, Any] = {}
        if usage_file.is_file():
            with suppress(OSError, ValueError):
                file_usage = parse_usage(json.loads(usage_file.read_text(encoding="utf-8")))
    text = raw.decode("utf-8", errors="replace").strip()
    if code != 0:
        raise RuntimeFailure(f"Copilot 无头回退执行失败（退出码 {code}）")
    answer = text
    sid = turn.session_id
    emitted_usage = False
    with suppress(ValueError):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            answer = str(parsed.get("result") or parsed.get("text") or parsed.get("content") or text)
            sid = _text(parsed.get("sessionId") or parsed.get("session_id")) or sid
            if sample := parse_usage(parsed.get("usage")):
                copilot_catalog.record_usage_sample({**sample, "model": turn.model})
                yield RuntimeEvent("usage", sample.get("total_tokens"), sample)
                emitted_usage = True
    if not emitted_usage and file_usage:
        copilot_catalog.record_usage_sample({**file_usage, "model": turn.model})
        yield RuntimeEvent("usage", file_usage.get("total_tokens"), file_usage)
    if sid:
        yield RuntimeEvent("session", sid, {"resumed": bool(turn.session_id)})
    if answer:
        yield RuntimeEvent("delta", answer)
    yield RuntimeEvent("done", meta={"finish_reason": "end_turn"})


async def probe_isolated_health(*, timeout: float = 25.0) -> RuntimeHealth:  # noqa: ASYNC109 - bounded subprocess probe
    """Probe `copilot --acp` availability and auth asynchronously using an isolated COPILOT_HOME.

    Never blocks a worker thread on `readline()` and never writes to `~/.copilot/session-state`.
    """
    exe = copilot_binary()
    if not exe:
        return RuntimeHealth(
            available=False,
            status="not_installed",
            detail="未检测到 copilot CLI，请运行 `npm i -g @github/copilot` 安装",
            auth_required=False,
        )

    tmp = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="neko-copilot-probe-"))
    probe_home = tmp / "home"
    proc: asyncio.subprocess.Process | None = None
    try:
        env = await asyncio.to_thread(copilot_env, home=probe_home)
        argv = [*_copilot_launch_prefix(exe), "--acp", "--disable-builtin-mcps"]
        async with asyncio.timeout(timeout):
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                **process_control.subprocess_isolation_kwargs(),
            )
            assert proc.stdin is not None and proc.stdout is not None

            async def _rpc(rid: int, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
                payload = json.dumps(
                    {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
                ).encode("utf-8") + b"\n"
                proc.stdin.write(payload)
                await proc.stdin.drain()
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        return None
                    try:
                        pkt = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(pkt, dict) and pkt.get("id") == rid:
                        return pkt

            init = await _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "neko-agent-probe", "version": VERSION},
                    "clientCapabilities": {},
                },
            )
            if not init or "error" in init:
                return RuntimeHealth(
                    available=False,
                    status="unavailable",
                    detail="Copilot ACP 初始化失败，请检查 CLI 版本",
                )
            version = _text(_record(_record(init.get("result")).get("agentInfo")).get("version"))
            sess = await _rpc(2, "session/new", {"cwd": str(tmp), "mcpServers": []})
            if not sess:
                return RuntimeHealth(
                    available=False,
                    status="unavailable",
                    detail="Copilot ACP 探测无响应",
                )
            if "error" in sess:
                err_msg = str(_record(sess.get("error")).get("message") or "").lower()
                if "auth" in err_msg or "login" in err_msg or "token" in err_msg:
                    return RuntimeHealth(
                        available=False,
                        status="not_logged_in",
                        detail="请先在终端运行 `copilot login` 完成 GitHub 授权",
                        auth_required=True,
                    )
                return RuntimeHealth(
                    available=False,
                    status="unavailable",
                    detail="Copilot 会话探测失败，请稍后重试",
                )
            res = _record(sess.get("result"))
            copilot_catalog.update_from_session(res)
            if sid := _text(res.get("sessionId")):
                with suppress(OSError, TimeoutError):
                    await _rpc(3, "session/close", {"sessionId": sid})
            label = f"Copilot CLI {version}" if version else "Copilot CLI"
            return RuntimeHealth(available=True, status="ready", detail=f"{label} 已就绪")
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
    finally:
        if proc is not None and proc.returncode is None:
            process_control.terminate_process_tree(proc.pid, force=False)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                process_control.terminate_process_tree(proc.pid, force=True)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
        await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)


class CopilotAcpAdapter:
    """Native GitHub Copilot CLI ACP v1 adapter."""

    name = "copilot"
    native_web_search = False
    supports_mcp = True
    supports_auxiliary_cli = True

    def is_configured(self) -> bool:
        return bool(copilot_binary())

    async def probe_health(self) -> RuntimeHealth:
        return await probe_isolated_health()

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        try:
            async with turn.timeout_context():
                async with _connection(turn, cancel_event) as current:
                    resumed = False
                    try:
                        sid = await wait_or_cancel(
                            current.select_session(turn.session_id, turn, cancel_event),
                            cancel_event,
                        )
                        resumed = bool(turn.session_id)
                    except CopilotResumeRejected:
                        if turn.require_session:
                            raise
                        sid = await wait_or_cancel(
                            current.select_session("", turn, cancel_event),
                            cancel_event,
                        )
                        resumed = False
                    except (asyncio.CancelledError, OSError, RuntimeFailure):
                        current.broken = True
                        raise

                    if turn.images and not current.images:
                        raise RuntimeFailure("当前 Copilot ACP 模型未公布图片输入能力")

                    yield RuntimeEvent(
                        "session",
                        sid,
                        {"resumed": resumed, "steering_supported": current.steering_supported},
                    )

                    control, midloop = turn.control, turn.midloop_steer
                    wake = (
                        control.steer_event
                        if control
                        else midloop.wake_event()
                        if midloop
                        else None
                    )
                    system_prefix = "" if resumed else turn.system_prompt
                    initial_text = (
                        turn.fallback_prompt
                        if (turn.session_id and not resumed and turn.fallback_prompt)
                        else turn.user_text
                    )
                    content = _prompt_blocks(
                        initial_text, turn.encoded_images, system_prefix=system_prefix
                    )
                    message_id = control.initial_message_id if control else None
                    pending_control_steer: list[Any] = []
                    started_control_ids: set[int] = set()

                    def claim_steer_sync() -> tuple[str, list[tuple[str, str]], int | None] | None:
                        if midloop is not None:
                            items = midloop.peek_pending()
                            if not items:
                                return None
                            images = [
                                (mime, b64encode(data).decode("ascii"))
                                for item in items
                                for mime, data in item.images
                            ]
                            text = "\n\n".join(item.text for item in items)
                            midloop.commit_claimed([item.id for item in items])
                            current.set_steered_context(midloop.reply_id(), text)
                            return text, images, None
                        if pending_control_steer:
                            msg = pending_control_steer.pop(0)
                            return msg.content, [], msg.id
                        return None

                    while True:
                        if midloop and wake and wake.is_set() and not midloop.peek_pending():
                            wake.clear()
                        projection = _Projection(turn.workdir)
                        current.idle_config(turn)
                        outcome = ""
                        result: dict[str, Any] = {}
                        next_deferred: tuple[list[dict[str, Any]], int | None] | None = None

                        # For TurnControl subtasks, bridge async pop_next before in-place steer.
                        steer_bridge = wake
                        bridge_task: asyncio.Task[None] | None = None
                        if control is not None and midloop is None:
                            internal_wake = asyncio.Event()
                            steer_bridge = internal_wake

                            async def _watch_control_steer(wake_evt: asyncio.Event = internal_wake) -> None:
                                while True:
                                    await control.steer_event.wait()
                                    control.steer_event.clear()
                                    next_msg = await control.pop_next()
                                    if next_msg is None:
                                        continue
                                    if control.on_message_started and next_msg.id not in started_control_ids:
                                        started_control_ids.add(next_msg.id)
                                        await control.on_message_started(next_msg)
                                    pending_control_steer.append(next_msg)
                                    wake_evt.set()

                            bridge_task = asyncio.create_task(_watch_control_steer())

                        try:
                            async with aclosing(
                                _run_prompt_with_steering(
                                    current,
                                    content,
                                    cancel_event,
                                    steer_bridge,
                                    claim_steer_sync if (midloop or control) else None,
                                )
                            ) as stream:
                                async for kind, payload in stream:
                                    if kind == "frame":
                                        event = _translate_notification(payload, sid, projection)
                                        if event is not None:
                                            yield event
                                    elif kind == "injected":
                                        _, steered_mid = payload
                                        if control is not None and steered_mid is not None:
                                            await control.complete_turn(
                                                message_id, "".join(projection.chunks), "done"
                                            )
                                            projection.chunks.clear()
                                            message_id = steered_mid
                                            yield RuntimeEvent(
                                                "turn_boundary", message_id, {"mode": "steer"}
                                            )
                                        else:
                                            yield RuntimeEvent("steered")
                                    elif kind == "prompt_required":
                                        outcome = "prompt_required"
                                        result, next_deferred = payload
                                    else:
                                        outcome, result = kind, payload
                        finally:
                            if bridge_task is not None:
                                bridge_task.cancel()
                                await asyncio.gather(bridge_task, return_exceptions=True)

                        if projection.usage_totals:
                            copilot_catalog.record_usage_sample(
                                {**projection.usage_totals, "model": turn.model}
                            )

                        if outcome == "prompt_required" and next_deferred is not None:
                            deferred_blocks, deferred_mid = next_deferred
                            if control is not None:
                                await control.complete_turn(
                                    message_id, "".join(projection.chunks), "done"
                                )
                                projection.chunks.clear()
                                message_id = deferred_mid
                                yield RuntimeEvent(
                                    "turn_boundary", message_id, {"mode": "steer"}
                                )
                            else:
                                yield RuntimeEvent("steered")
                            content = deferred_blocks
                            continue

                        if control is not None:
                            await control.complete_turn(
                                message_id, "".join(projection.chunks), "done"
                            )
                            projection.chunks.clear()
                            pending = (
                                pending_control_steer.pop(0)
                                if pending_control_steer
                                else await control.pop_next()
                            )
                            if pending is not None:
                                if control.on_message_started and pending.id not in started_control_ids:
                                    started_control_ids.add(pending.id)
                                    await control.on_message_started(pending)
                                message_id = pending.id
                                content = _prompt_blocks(pending.content)
                                yield RuntimeEvent(
                                    "turn_boundary", message_id, {"mode": pending.mode}
                                )
                                continue

                        reason = _text(result.get("stopReason"))
                        if reason == "cancelled":
                            raise asyncio.CancelledError
                        if reason in ("refusal", "max_turn_requests") and not projection.chunks:
                            raise RuntimeFailure("Copilot ACP 未能完成本轮回复")
                        yield RuntimeEvent(
                            "done",
                            meta={
                                "finish_reason": reason or "end_turn",
                                "steering_supported": current.steering_supported,
                            },
                        )
                        return
        except CopilotAcpUnavailable:
            if turn.session_id and not turn.main_session and not turn.control:
                async with turn.timeout_context():
                    async for evt in _headless_resume_fallback(turn, cancel_event):
                        yield evt
                return
            raise
        except RuntimeIdleTimeout:
            raise RuntimeIdleTimeout("Copilot ACP 长时间无响应，已关闭连接") from None
        except JsonRpcError as exc:
            msg = redact_sensitive(str(exc), turn.workdir)
            if "auth" in msg.lower():
                raise RuntimeFailure("GitHub Copilot 尚未登录，请先运行 `copilot login`") from None
            raise RuntimeFailure(f"Copilot ACP 会话失败：{msg}") from None
