"""Loopback bridge connecting Neko's Copilot runtime to native GitHub Copilot Desktop Chats.

Full parity with headless `copilot --acp` CLI capabilities:
- Main chat turns execute natively inside a designated Desktop Chat ("Neko 主会话") via
  `session.send`, while injecting Neko's `system_prompt` (memories, wiki, todos, skills) silently
  via `onUserPromptSubmitted -> additionalContext` so Desktop bubbles stay clean.
- Dynamic `neko_app` toolset (`present_options` decision cards, `dispatch_subtask`,
  `schedule_continuation`, `invoke_app_tool`, `search_tools`, `read_wiki`, `manage_todo`,
  `attach_reply_image`, and all installed Neko plugin tools) registered ONLY on bound Neko
  sessions via `session.setTools(...)` and executed in-process through `app_mcp.execute_mcp_call`.
- Background subtasks call `create_session` from the parent Chat, creating real nested child Chats
  underneath "Neko 主会话" in Desktop's `Sessions -> Chats`, with Queue/Steer, `TurnControl`,
  `workdir` context, and dormant child wake-up.
- Image attachments materialized to private temp files and passed via `session.send({ attachments })`.
- L0-L3 safety policy + phone `ApprovalBroker` forwarded from `permission.requested` and resolved
  via `session.rpc.permissions.handlePendingPermissionRequest`; read-only sandbox enforced via
  `onPreToolUse`.
- Token/context usage (`assistant.usage`, `session.usage_info`), thinking/subagent progress,
  `contextTier` / model / reasoningEffort switching, `idle_timeout` + `on_idle` + `is_idle_paused`,
  and manual PC-to-Phone reverse sync.
- Transparent fallback to headless isolated `copilot --acp` whenever Desktop is offline.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from backend.core import config, fs_security, process_control
from backend.runtime import app_mcp, copilot_catalog
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeTurn,
)
from backend.runtime.step_summary import summarize_step
from backend.runtime.tool_output import POLICIES, format_tool_output

logger = logging.getLogger(__name__)

_SPAWN_WINDOW_SECONDS = 25.0
_SPAWN_TIMEOUT_SECONDS = 45.0
_TURN_IDLE_TIMEOUT_SECONDS = 900.0
_MAX_BUFFERED_EVENTS = 500
_THINKING_PROGRESS_INTERVAL = 4.0
_WAKE_COOLDOWN_SECONDS = 30.0
_INUSE_LOCK_RE = re.compile(r"^inuse\.(\d+)\.(?:lock|hold)$", re.IGNORECASE)


def _desktop_session_dir(session_id: str) -> Path:
    return (Path.home() / ".copilot" / "session-state" / session_id).resolve()


def _desktop_session_locked_by_live_process(session_dir: Path) -> bool:
    if not session_dir.is_dir():
        return False
    try:
        for entry in session_dir.iterdir():
            m = _INUSE_LOCK_RE.match(entry.name)
            if not m:
                continue
            pid = int(m.group(1))
            if process_control.process_alive(pid):
                return True
    except OSError:
        return True
    return False


def _read_workspace_cwd(session_dir: Path) -> str:
    wy = session_dir / "workspace.yaml"
    if not wy.is_file() or fs_security.is_symlink_or_reparse(wy):
        return ""
    try:
        for line in wy.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("cwd:"):
                raw = line.split(":", 1)[1].strip().strip("'\"").removeprefix("\\\\?\\")
                if raw and Path(raw).is_dir():
                    return raw
                break
    except OSError:
        pass
    return ""


def _sync_session_dir(src: Path, dst: Path) -> None:
    """Mirror a single Copilot session directory excluding live process lock files."""
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name.startswith("inuse.") or item.name.endswith((".lock", ".hold")):
            continue
        if fs_security.is_symlink_or_reparse(item):
            continue
        target = dst / item.name
        if item.is_dir():
            _sync_session_dir(item, target)
        elif item.is_file():
            try:
                data = item.read_bytes()
                tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, target)
            except OSError:
                logger.warning("同步 Copilot 会话文件失败: %s", item.name, exc_info=True)

_DESKTOP_BUILTIN_TOOLS = frozenset(
    {
        "bash",
        "powershell",
        "read_powershell",
        "stop_powershell",
        "list_powershell",
        "view",
        "edit",
        "create",
        "grep",
        "glob",
        "sql",
        "task",
        "ask_user",
        "skill",
        "task_complete",
        "web_search",
        "web_fetch",
        "create_session",
        "send_session_message",
        "list_sessions_and_chats",
        "get_session",
        "get_sessions_status",
    }
)


def _bridge_config_path() -> Path:
    return config.ROOT / "desktop_bridge.json"


def _attachments_dir() -> Path:
    d = config.ROOT / "runtime" / "bridge_attachments"
    fs_security.ensure_private_dir(d)
    return d


def _classify_tool_kind(name: str) -> str:
    low = (name or "").lower()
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


def _short_subtask_title(subtask_id: int | None, prompt: str) -> str:
    first = ""
    for line in (prompt or "").splitlines():
        cleaned = line.strip().lstrip("#>-* ").strip()
        if cleaned:
            first = cleaned
            break
    prefix = f"Neko #{subtask_id}: " if subtask_id is not None else "Neko 子任务: "
    avail = max(8, 40 - len(prefix))
    snippet = (first[:avail] if first else "后台任务").strip()
    return f"{prefix}{snippet}"[:40]


def _safe_queue_put(queue: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> None:
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


def _resolve_spawn_future(
    future: asyncio.Future[str], child_sid: str, error: str
) -> None:
    if future.done():
        return
    if error:
        future.set_exception(RuntimeFailure(f"Copilot Desktop 创建子会话失败：{error}"))
    elif child_sid:
        future.set_result(child_sid)
    else:
        future.set_exception(RuntimeFailure("Copilot Desktop 未返回子会话 ID"))


def _build_neko_tools_payload(turn: RuntimeTurn) -> tuple[list[dict[str, Any]], str]:
    """Build JSON-serializable tool definitions from the turn's active app_mcp_context."""
    if not turn.app_mcp_context:
        return [], ""
    ctx_path = Path(turn.app_mcp_context)
    if not ctx_path.is_file():
        return [], ""
    try:
        ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""
    if not isinstance(ctx, dict):
        return [], ""
    mcp_tools = app_mcp.list_mcp_tools(ctx)
    defs: list[dict[str, Any]] = []
    for tool in mcp_tools:
        if tool.name in _DESKTOP_BUILTIN_TOOLS:
            continue
        defs.append(
            {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": (
                    tool.inputSchema
                    if isinstance(tool.inputSchema, dict)
                    else {"type": "object", "properties": {}}
                ),
                "skipPermission": True,
            }
        )
    digest = hashlib.sha256(
        json.dumps(defs, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return defs, digest


def _materialize_attachments(
    turn_id: str, images: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...]
) -> list[dict[str, str]]:
    """Write turn images to private temp files for Copilot Desktop `session.send({ attachments })`."""
    if not images:
        return []
    out_dir = _attachments_dir()
    result: list[dict[str, str]] = []
    for idx, (mime, raw) in enumerate(images, start=1):
        ext = mimetypes.guess_extension(mime or "") or ".bin"
        if ext == ".jpe":
            ext = ".jpg"
        target = out_dir / f"{turn_id}_{idx}{ext}"
        fs_security.atomic_write_bytes(target, raw, private=True)
        result.append(
            {
                "type": "file",
                "path": str(target),
                "displayName": f"image_{idx}{ext}",
            }
        )
    return result


def _cleanup_attachments(items: list[dict[str, str]]) -> None:
    for item in items:
        p = item.get("path")
        if p:
            fs_security.unlink_force(Path(p))


def _parse_desktop_usage(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    mapping = (
        ("input_tokens", ("inputTokens", "input_tokens", "promptTokens")),
        ("output_tokens", ("outputTokens", "output_tokens", "completionTokens")),
        ("cache_read_tokens", ("cacheReadTokens", "cache_read_tokens")),
        ("cache_write_tokens", ("cacheWriteTokens", "cache_write_tokens")),
        ("reasoning_tokens", ("reasoningTokens", "reasoning_tokens")),
        ("context_tokens", ("currentTokens", "contextTokens", "context_tokens", "tokenCount")),
        ("total_tokens", ("totalTokens", "total_tokens")),
    )
    for dest, keys in mapping:
        for k in keys:
            val = data.get(k)
            if type(val) is int and val >= 0:
                out[dest] = val
                break
    if "total_tokens" not in out and ("input_tokens" in out or "output_tokens" in out):
        out["total_tokens"] = out.get("input_tokens", 0) + out.get("output_tokens", 0)
    return out


def _compose_additional_context(turn: RuntimeTurn, *, has_neko_tools: bool) -> str:
    parts: list[str] = []
    if turn.system_prompt:
        parts.append(turn.system_prompt)
    if not turn.main_session and turn.workdir and turn.workdir != "/":
        parts.append(f"[Neko Subtask Working Directory]\n{turn.workdir}")
    if has_neko_tools:
        parts.append(
            "[Neko PA Bridge]\n"
            "Neko 应用工具（如 present_options、dispatch_subtask、schedule_continuation、"
            "invoke_app_tool、search_tools、read_wiki、manage_todo 等）已挂载在当前会话中，可直接按需调用。"
        )
    return "\n\n".join(p for p in parts if p.strip())


@dataclass
class _StreamEntry:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[dict[str, Any]]


@dataclass
class _ActiveTurn:
    turn_id: str
    session_id: str
    loop: asyncio.AbstractEventLoop
    workdir: str = "/"
    sandbox: str = "read-only"
    main_session: bool = False
    subtask_id: int | None = None
    model: str = ""
    app_mcp_context: str = ""
    safety_secret_file: str = ""
    is_idle_paused: Callable[[], bool] | None = None
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _PendingSpawn:
    command_id: str
    subtask_id: int | None
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[str]
    tools: list[dict[str, Any]] = field(default_factory=list)
    tools_digest: str = ""
    additional_context: str = ""
    sandbox: str = "workspace-write"
    created_at: float = field(default_factory=time.monotonic)


class CopilotDesktopBridge:
    """Thread-safe, multi-event-loop coordinator for Copilot Desktop extensions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._enabled: bool = True
        self._auto_wake_desktop: bool = True
        self._strict_single_session: bool = True
        self._last_wake_ts: float = 0.0
        self._main_session_id: str = ""
        self._subtask_sessions: dict[str, str] = {}
        self._session_to_subtask: dict[str, str] = {}
        self._streams: dict[str, list[_StreamEntry]] = {}
        self._spawner_streams: dict[str, list[_StreamEntry]] = {}
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._early_events: dict[str, deque[dict[str, Any]]] = {}
        self._pending_spawns: dict[str, _PendingSpawn] = {}
        self._pending_main_spawn: _PendingSpawn | None = None
        self._child_bootstrap: dict[str, dict[str, Any]] = {}
        self._main_bootstrap: dict[str, Any] = {}
        self._loaded_root: Path | None = None

    def _ensure_loaded(self) -> None:
        with self._lock:
            root = config.ROOT
            if self._loaded_root == root:
                return
            self._loaded_root = root
            self._enabled = True
            self._auto_wake_desktop = True
            self._strict_single_session = True
            self._main_session_id = ""
            self._subtask_sessions = {}
            self._session_to_subtask = {}
            path = _bridge_config_path()
            if not path.is_file() or fs_security.is_symlink_or_reparse(path):
                return
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(raw, dict):
                return
            if isinstance(raw.get("enabled"), bool):
                self._enabled = raw["enabled"]
            if isinstance(raw.get("auto_wake_desktop"), bool):
                self._auto_wake_desktop = raw["auto_wake_desktop"]
            if isinstance(raw.get("strict_single_session"), bool):
                self._strict_single_session = raw["strict_single_session"]
            if isinstance(raw.get("main_session_id"), str):
                self._main_session_id = raw["main_session_id"].strip()
            subs = raw.get("subtask_sessions")
            if isinstance(subs, dict):
                for k, v in subs.items():
                    ks, vs = str(k).strip(), str(v).strip()
                    if ks and vs:
                        self._subtask_sessions[ks] = vs
                        self._session_to_subtask[vs] = ks

    def _save_config(self) -> None:
        with self._lock:
            self._ensure_loaded()
            path = _bridge_config_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "enabled": self._enabled,
                "auto_wake_desktop": self._auto_wake_desktop,
                "strict_single_session": self._strict_single_session,
                "main_session_id": self._main_session_id,
                "subtask_sessions": dict(self._subtask_sessions),
            }
            fs_security.atomic_write_text(
                path,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                private=True,
            )

    def configure(
        self,
        *,
        enabled: bool | None = None,
        main_session_id: str | None = None,
        auto_wake_desktop: bool | None = None,
        strict_single_session: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            if enabled is not None:
                self._enabled = bool(enabled)
            if main_session_id is not None:
                self._main_session_id = main_session_id.strip()
            if auto_wake_desktop is not None:
                self._auto_wake_desktop = bool(auto_wake_desktop)
            if strict_single_session is not None:
                self._strict_single_session = bool(strict_single_session)
            self._save_config()
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            connected = sorted(sid for sid, qs in self._streams.items() if qs)
            spawners = sorted(sid for sid, qs in self._spawner_streams.items() if qs)
            return {
                "enabled": self._enabled,
                "auto_wake_desktop": self._auto_wake_desktop,
                "strict_single_session": self._strict_single_session,
                "main_session_id": self._main_session_id,
                "main_online": self.is_main_online(),
                "spawner_online": bool(spawners),
                "lazy_main_ready": bool(self._enabled and not self._main_session_id and spawners),
                "connected_sessions": connected,
                "subtask_sessions": dict(self._subtask_sessions),
                "active_turns": sorted(self._active_turns.keys()),
            }

    def has_spawner_online(self) -> bool:
        with self._lock:
            self._ensure_loaded()
            return self._enabled and any(bool(qs) for qs in self._spawner_streams.values())

    def is_configured(self) -> bool:
        with self._lock:
            self._ensure_loaded()
            return self._enabled and bool(self._main_session_id)

    async def try_wake_desktop(self, *, wait_seconds: float = 6.0) -> bool:
        """Launch `ghapp://sessions/<main_session_id>` when Desktop is closed so it reconnects."""
        if self.is_main_online():
            return True
        with self._lock:
            self._ensure_loaded()
            if not (self._enabled and self._main_session_id and self._auto_wake_desktop):
                return False
            now = time.monotonic()
            if (now - self._last_wake_ts) < _WAKE_COOLDOWN_SECONDS:
                return False
            self._last_wake_ts = now
            url = f"ghapp://sessions/{self._main_session_id}"

        def _open_deep_link() -> bool:
            try:
                if sys.platform == "win32":
                    os.startfile(url)  # type: ignore[attr-defined]
                    return True
                cmd = ["open", url] if sys.platform == "darwin" else ["xdg-open", url]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except OSError:
                return False

        launched = await asyncio.to_thread(_open_deep_link)
        if not launched:
            return False
        deadline = time.monotonic() + max(0.5, wait_seconds)
        while time.monotonic() < deadline:
            if self.is_main_online():
                return True
            await asyncio.sleep(0.3)
        return self.is_main_online()

    def prepare_headless_unified_session(
        self, turn: RuntimeTurn, isolated_home: Path
    ) -> tuple[RuntimeTurn, str]:
        """Ensure headless CLI fallback resumes the EXACT same Desktop session UUID (no split-brain)."""
        if turn.auxiliary:
            return turn, ""
        with self._lock:
            self._ensure_loaded()
            if not (self._enabled and self._main_session_id):
                return turn, ""
            if turn.main_session:
                canonical_sid = self._main_session_id
            else:
                canonical_sid = ""
                if turn.session_id and turn.session_id in self._session_to_subtask:
                    canonical_sid = turn.session_id
                elif turn.subtask_id is not None:
                    canonical_sid = self._subtask_sessions.get(str(turn.subtask_id), "")
            strict = self._strict_single_session

        if not canonical_sid:
            if strict:
                raise RuntimeFailure(
                    "Copilot 桌面端未在线且无法自动唤醒。为保证主/子会话全局唯一（防止产生分裂的孤立子会话），"
                    "新建子任务需待桌面端上线；主会话与已有子任务仍可在同一 UUID 上无头继续执行。"
                )
            return turn, ""

        desktop_dir = _desktop_session_dir(canonical_sid)
        if not desktop_dir.is_dir():
            if strict:
                raise RuntimeFailure(
                    f"未找到桌面端会话目录 {canonical_sid}，已阻止新建分裂会话。"
                )
            return turn, ""
        if _desktop_session_locked_by_live_process(desktop_dir):
            raise RuntimeFailure(
                "Copilot 桌面端正在占用该会话文件锁但桥接未连接，请点开桌面端「Neko 主会话」恢复连接，避免双写冲突。"
            )

        fs_security.ensure_private_dir(isolated_home)
        iso_dir = isolated_home / "session-state" / canonical_sid
        _sync_session_dir(desktop_dir, iso_dir)
        ws_cwd = _read_workspace_cwd(desktop_dir)
        updated = replace(
            turn,
            session_id=canonical_sid,
            require_session=True,
            workdir=ws_cwd or turn.workdir,
        )
        return updated, canonical_sid

    def commit_headless_unified_session(
        self, canonical_sid: str, isolated_home: Path
    ) -> bool:
        """Mirror headless CLI updates on the canonical UUID back into Desktop's session-state."""
        if not canonical_sid:
            return False
        desktop_dir = _desktop_session_dir(canonical_sid)
        iso_dir = isolated_home / "session-state" / canonical_sid
        if not iso_dir.is_dir() or not desktop_dir.is_dir():
            return False
        if _desktop_session_locked_by_live_process(desktop_dir):
            logger.warning("提交无头同步时检测到桌面端已重新占用会话 %s，已跳过回写以防冲突", canonical_sid)
            return False
        _sync_session_dir(iso_dir, desktop_dir)
        return True

    def is_main_online(self) -> bool:
        with self._lock:
            self._ensure_loaded()
            return (
                self._enabled
                and bool(self._main_session_id)
                and bool(self._streams.get(self._main_session_id))
            )

    def is_session_online(self, session_id: str) -> bool:
        with self._lock:
            return bool(session_id and self._streams.get(session_id))

    def can_handle(self, turn: RuntimeTurn) -> bool:
        if turn.auxiliary:
            return False
        if self.is_main_online():
            return True
        with self._lock:
            self._ensure_loaded()
            return bool(
                self._enabled
                and turn.main_session
                and not self._main_session_id
                and self.has_spawner_online()
            )

    def _prune_stale_spawns(self) -> None:
        now = time.monotonic()
        stale = [
            cid
            for cid, sp in self._pending_spawns.items()
            if sp.future.done() or (now - sp.created_at) > _SPAWN_WINDOW_SECONDS
        ]
        for cid in stale:
            self._pending_spawns.pop(cid, None)
        if self._pending_main_spawn is not None and (
            self._pending_main_spawn.future.done()
            or (now - self._pending_main_spawn.created_at) > _SPAWN_WINDOW_SECONDS
        ):
            self._pending_main_spawn = None

    def hello(self, session_id: str, *, title: str = "") -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            sid = session_id.strip()
            if not sid or not self._enabled:
                return {"role": "ignored"}
            self._prune_stale_spawns()
            if not self._main_session_id:
                if self._pending_main_spawn is not None and sid not in self._spawner_streams:
                    return {"role": "pending_main", "retry_ms": 250}
                return {"role": "spawner", "session_id": sid}
            if sid == self._main_session_id:
                boot = self._main_bootstrap
                self._main_bootstrap = {}
                return {
                    "role": "main",
                    "session_id": sid,
                    "main_session_id": self._main_session_id,
                    **boot,
                }
            if sid in self._session_to_subtask:
                boot = self._child_bootstrap.pop(sid, None) or {}
                return {
                    "role": "child",
                    "session_id": sid,
                    "subtask_id": self._session_to_subtask[sid],
                    "main_session_id": self._main_session_id,
                    **boot,
                }
            if self._pending_spawns:
                return {"role": "pending_child", "retry_ms": 250}
            return {"role": "ignored"}

    def register_stream(
        self, session_id: str, *, role: str = "session"
    ) -> asyncio.Queue[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        entry = _StreamEntry(loop=loop, queue=q)
        with self._lock:
            self._ensure_loaded()
            if role == "spawner":
                self._spawner_streams.setdefault(session_id, []).append(entry)
                logger.info("Copilot Desktop lazy spawner ready: session=%s", session_id)
            else:
                self._streams.setdefault(session_id, []).append(entry)
                logger.info("Copilot Desktop bridge connected: session=%s", session_id)
        return q

    def unregister_stream(
        self, session_id: str, queue: asyncio.Queue[dict[str, Any]], *, role: str = "session"
    ) -> None:
        with self._lock:
            bucket = self._spawner_streams if role == "spawner" else self._streams
            lst = bucket.get(session_id)
            if not lst:
                return
            lst[:] = [e for e in lst if e.queue is not queue]
            if not lst:
                bucket.pop(session_id, None)
                logger.info("Copilot Desktop %s disconnected: session=%s", role, session_id)

    def _enqueue_command(self, session_id: str, cmd: dict[str, Any]) -> bool:
        with self._lock:
            lst = self._streams.get(session_id)
            if not lst:
                return False
            entry = lst[-1]
        try:
            entry.loop.call_soon_threadsafe(_safe_queue_put, entry.queue, cmd)
            return True
        except RuntimeError:
            return False

    def _enqueue_spawner_command(self, cmd: dict[str, Any]) -> bool:
        with self._lock:
            candidates = [entries[-1] for entries in self._spawner_streams.values() if entries]
            if not candidates:
                return False
            entry = candidates[-1]
        try:
            entry.loop.call_soon_threadsafe(_safe_queue_put, entry.queue, cmd)
            return True
        except RuntimeError:
            return False

    def _retire_all_spawners(self) -> None:
        with self._lock:
            entries = [e for lst in self._spawner_streams.values() for e in lst]
        for entry in entries:
            try:
                entry.loop.call_soon_threadsafe(_safe_queue_put, entry.queue, {"type": "retire_spawner"})
            except RuntimeError:
                pass

    def bind_main(
        self,
        *,
        command_id: str = "",
        main_session_id: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            new_sid = main_session_id.strip()
            sp = self._pending_main_spawn
            if sp is not None and (not command_id or sp.command_id == command_id):
                self._pending_main_spawn = None
            else:
                sp = None
            if new_sid:
                self._main_session_id = new_sid
                if sp is not None:
                    self._main_bootstrap = {
                        "sandbox": sp.sandbox,
                        "tools": sp.tools,
                        "tools_digest": sp.tools_digest,
                    }
                self._save_config()

        if new_sid:
            self._retire_all_spawners()
        if sp is not None:
            try:
                sp.loop.call_soon_threadsafe(_resolve_spawn_future, sp.future, new_sid, error)
            except RuntimeError:
                pass
        return {"ok": True, "main_session_id": new_sid}

    def bind_child(
        self,
        *,
        command_id: str = "",
        subtask_id: int | str | None = None,
        child_session_id: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            child_sid = child_session_id.strip()
            sub_key = str(subtask_id).strip() if subtask_id is not None else ""
            sp = self._pending_spawns.pop(command_id, None) if command_id else None
            if child_sid and sub_key:
                self._subtask_sessions[sub_key] = child_sid
                self._session_to_subtask[child_sid] = sub_key
                if sp is not None:
                    self._child_bootstrap[child_sid] = {
                        "sandbox": sp.sandbox,
                        "tools": sp.tools,
                        "tools_digest": sp.tools_digest,
                    }
                self._save_config()

        if sp is not None:
            try:
                sp.loop.call_soon_threadsafe(_resolve_spawn_future, sp.future, child_sid, error)
            except RuntimeError:
                pass
        return {"ok": True, "subtask_id": sub_key, "child_session_id": child_sid}

    def post_event(self, session_id: str, event: dict[str, Any]) -> dict[str, Any]:
        sid = session_id.strip()
        if not sid or not isinstance(event, dict):
            return {"accepted": False}
        with self._lock:
            active = self._active_turns.get(sid)
            if active is None:
                # Buffer early events for freshly spawned child sessions AND freshly spawned main session.
                if sid != self._main_session_id or self._pending_main_spawn is not None or self._main_bootstrap:
                    buf = self._early_events.setdefault(sid, deque(maxlen=_MAX_BUFFERED_EVENTS))
                    buf.append(event)
                    return {"accepted": True, "routed": "buffered"}
                return {"accepted": True, "routed": "ignored_idle"}
        try:
            active.loop.call_soon_threadsafe(_safe_queue_put, active.queue, event)
            return {"accepted": True, "routed": "active_turn"}
        except RuntimeError:
            return {"accepted": False, "routed": "closed_loop"}

    def _update_steered_context(self, active: _ActiveTurn, turn_id: int, text: str) -> None:
        if not active.app_mcp_context:
            return
        ctx_path = Path(active.app_mcp_context)
        if not ctx_path.is_file():
            return
        try:
            data = json.loads(ctx_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("turn", {})["id"] = turn_id
                data["turn"]["content"] = text
                fs_security.atomic_write_text(
                    ctx_path, json.dumps(data, ensure_ascii=False), private=True
                )
        except (OSError, ValueError):
            logger.warning("无法更新 Desktop 桥接转向后的 app_mcp 上下文", exc_info=True)

    def execute_tool_call(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute a Neko `neko_app` tool call on behalf of a bound Desktop session."""
        sid = session_id.strip()
        with self._lock:
            active = self._active_turns.get(sid)
            ctx_file = active.app_mcp_context if active is not None else ""
        if not ctx_file:
            return {
                "ok": False,
                "text": json.dumps(
                    {"ok": False, "error": "当前没有运行中的 Neko 会话上下文"},
                    ensure_ascii=False,
                ),
            }
        ctx_path = Path(ctx_file)
        if not ctx_path.is_file():
            return {
                "ok": False,
                "text": json.dumps(
                    {"ok": False, "error": "Neko 工具上下文文件已失效"},
                    ensure_ascii=False,
                ),
            }
        try:
            ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {
                "ok": False,
                "text": json.dumps(
                    {"ok": False, "error": "Neko 工具上下文读取失败"}, ensure_ascii=False
                ),
            }

        from backend.agent.tool_schemas import BUILTIN_TOOL_NAMES, tool_output_policy

        args = arguments if isinstance(arguments, dict) else {}
        result = app_mcp.execute_mcp_call(tool_name, args, ctx)
        target = args.get("name") if tool_name == "invoke_app_tool" else tool_name
        target_args = args.get("arguments") if tool_name == "invoke_app_tool" else args
        target = target if isinstance(target, str) else tool_name
        policy = tool_output_policy(target, target_args if isinstance(target_args, dict) else {})
        if isinstance(result, dict):
            override = result.pop("_output_policy", None)
            if override in POLICIES and target not in BUILTIN_TOOL_NAMES:
                policy = override
        window = int(ctx.get("context_window") or 128_000)
        formatted = format_tool_output(result, policy, context_window=window)
        text = (
            formatted
            if isinstance(formatted, str)
            else json.dumps(formatted, ensure_ascii=False)
        )
        ok = not (isinstance(result, dict) and result.get("ok") is False)
        return {"ok": ok, "text": text}

    async def evaluate_permission(
        self,
        session_id: str,
        request_id: str,
        permission_request: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate a Desktop `permission.requested` event through Neko's L0-L3 policy & phone ApprovalBroker."""
        sid = session_id.strip()
        with self._lock:
            active = self._active_turns.get(sid)
        if active is None:
            return {"handled": False, "decision": ""}

        kind = str(permission_request.get("kind") or "")
        tool_name = (
            str(permission_request.get("toolName") or "")
            or kind
            or "copilot_tool"
        )
        if active.sandbox == "read-only" and (
            kind in ("write", "edit", "create") or _classify_tool_kind(tool_name) == "file_edit"
        ):
            return {"handled": True, "decision": "reject", "reason": "当前轮次处于只读沙箱"}

        tool_input: dict[str, Any] = dict(permission_request)
        if cmd := permission_request.get("fullCommandText"):
            tool_input["command"] = cmd

        try:
            from backend.safety.broker import get_approval_broker
            from backend.safety.policy import (
                SafetyContext,
                get_policy_engine,
            )

            policy = get_policy_engine()
            decision = policy.evaluate(
                tool_name,
                tool_input,
                cwd=active.workdir,
                adapter="copilot",
                source="native",
            )
            if decision.level in ("L0", "L1"):
                return {"handled": True, "decision": "approve-once"}
            if decision.level == "L2":
                broker = get_approval_broker()
                eff_ctx = SafetyContext(
                    scope_type="main_chat" if active.main_session else "subtask",
                    subtask_id=active.subtask_id,
                    session_key="main" if active.main_session else f"subtask:{active.subtask_id}",
                    turn_key=active.turn_id,
                    workdir=active.workdir,
                    adapter="copilot",
                )
                grant = await broker.request_and_wait(tool_name, decision, ctx=eff_ctx)
                if grant.approved and broker.verify_and_consume_token(
                    grant.token, decision.fingerprint
                ):
                    return {"handled": True, "decision": "approve-once"}
                return {"handled": True, "decision": "reject"}
        except Exception:
            logger.warning("Copilot Desktop 权限审批评估失败，按 fail-closed 拒绝", exc_info=True)
        return {"handled": True, "decision": "reject"}

    async def _spawn_child_session(
        self,
        turn: RuntimeTurn,
        cancel_event: asyncio.Event | None,
        *,
        tools: list[dict[str, Any]],
        tools_digest: str,
        additional_context: str,
        attachments: list[dict[str, str]],
    ) -> str:
        command_id = secrets.token_hex(12)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        with self._lock:
            main_sid = self._main_session_id
            self._pending_spawns[command_id] = _PendingSpawn(
                command_id=command_id,
                subtask_id=turn.subtask_id,
                loop=loop,
                future=fut,
                tools=tools,
                tools_digest=tools_digest,
                additional_context=additional_context,
                sandbox=turn.sandbox,
            )
        title = _short_subtask_title(turn.subtask_id, turn.user_text)
        prompt = turn.user_text
        if turn.workdir and turn.workdir != "/":
            prompt = f"工作目录：{turn.workdir}\n\n{prompt}"
        cmd = {
            "type": "spawn_child",
            "command_id": command_id,
            "subtask_id": turn.subtask_id,
            "title": title,
            "prompt": prompt,
            "model": turn.model or "",
            "effort": turn.effort or "",
            "context_tier": copilot_catalog.default_context_tier(),
            "attachments": attachments,
        }
        if not self._enqueue_command(main_sid, cmd):
            with self._lock:
                self._pending_spawns.pop(command_id, None)
            raise RuntimeFailure("Copilot Desktop 主会话已离线")

        wait_tasks: list[asyncio.Task[Any]] = [asyncio.ensure_future(fut)]
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
        if cancel_task is not None:
            wait_tasks.append(cancel_task)
        try:
            done, pending = await asyncio.wait(
                wait_tasks,
                timeout=_SPAWN_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if cancel_task is not None and cancel_task in done:
                raise asyncio.CancelledError
            if not done:
                raise RuntimeFailure("等待 Copilot Desktop 创建子会话超时")
            return fut.result()
        finally:
            with self._lock:
                self._pending_spawns.pop(command_id, None)
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()

    async def _spawn_main_session(
        self,
        turn: RuntimeTurn,
        cancel_event: asyncio.Event | None,
        *,
        tools: list[dict[str, Any]],
        tools_digest: str,
        additional_context: str,
        attachments: list[dict[str, str]],
    ) -> str:
        command_id = secrets.token_hex(12)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        with self._lock:
            self._pending_main_spawn = _PendingSpawn(
                command_id=command_id,
                subtask_id=None,
                loop=loop,
                future=fut,
                tools=tools,
                tools_digest=tools_digest,
                additional_context=additional_context,
                sandbox=turn.sandbox,
            )
        cmd = {
            "type": "spawn_main",
            "command_id": command_id,
            "title": "Neko 主会话",
            "prompt": turn.user_text,
            "model": turn.model or "",
            "effort": turn.effort or "",
            "context_tier": copilot_catalog.default_context_tier(),
            "attachments": attachments,
        }
        if not self._enqueue_spawner_command(cmd):
            with self._lock:
                self._pending_main_spawn = None
            raise RuntimeFailure("没有可用的 Copilot Desktop 扩展用于按需创建主会话")

        wait_tasks: list[asyncio.Task[Any]] = [asyncio.ensure_future(fut)]
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
        if cancel_task is not None:
            wait_tasks.append(cancel_task)
        try:
            done, pending = await asyncio.wait(
                wait_tasks,
                timeout=_SPAWN_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if cancel_task is not None and cancel_task in done:
                raise asyncio.CancelledError
            if not done:
                raise RuntimeFailure("等待 Copilot Desktop 创建「Neko 主会话」超时")
            return fut.result()
        finally:
            with self._lock:
                if self._pending_main_spawn and self._pending_main_spawn.command_id == command_id:
                    self._pending_main_spawn = None
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()

    async def stream_turn(
        self,
        turn: RuntimeTurn,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        self._ensure_loaded()
        can_lazy_spawn = bool(
            turn.main_session and not self._main_session_id and self.has_spawner_online()
        )
        if not self.is_main_online() and not can_lazy_spawn:
            raise RuntimeFailure("Copilot Desktop 桥接未在线")

        loop = asyncio.get_running_loop()
        turn_id = secrets.token_hex(12)
        target_sid = ""
        resumed = False
        already_kicked_off = False

        tools_defs, tools_digest = _build_neko_tools_payload(turn)
        additional_context = _compose_additional_context(turn, has_neko_tools=bool(tools_defs))
        attachments = _materialize_attachments(turn_id, turn.images)
        context_tier = copilot_catalog.default_context_tier()

        try:
            with self._lock:
                main_sid = self._main_session_id
                if turn.main_session:
                    if main_sid:
                        target_sid = main_sid
                        resumed = True
                else:
                    existing_sid = ""
                    if turn.session_id and turn.session_id in self._session_to_subtask:
                        existing_sid = turn.session_id
                    elif turn.subtask_id is not None:
                        existing_sid = self._subtask_sessions.get(str(turn.subtask_id), "")
                    if existing_sid:
                        target_sid = existing_sid
                        resumed = True

            if not target_sid:
                if turn.main_session:
                    target_sid = await self._spawn_main_session(
                        turn,
                        cancel_event,
                        tools=tools_defs,
                        tools_digest=tools_digest,
                        additional_context=additional_context,
                        attachments=attachments,
                    )
                    main_sid = target_sid
                else:
                    target_sid = await self._spawn_child_session(
                        turn,
                        cancel_event,
                        tools=tools_defs,
                        tools_digest=tools_digest,
                        additional_context=additional_context,
                        attachments=attachments,
                    )
                resumed = False
                already_kicked_off = True

            yield RuntimeEvent(
                "session",
                target_sid,
                {"resumed": resumed, "steering_supported": True, "desktop_native": True},
            )

            active = _ActiveTurn(
                turn_id=turn_id,
                session_id=target_sid,
                loop=loop,
                workdir=turn.workdir,
                sandbox=turn.sandbox,
                main_session=turn.main_session,
                subtask_id=turn.subtask_id,
                model=turn.model or "",
                app_mcp_context=turn.app_mcp_context or "",
                safety_secret_file=turn.safety_secret_file or "",
                is_idle_paused=turn.is_idle_paused,
            )
            with self._lock:
                early = self._early_events.pop(target_sid, None)
                if already_kicked_off and early:
                    for item in early:
                        active.queue.put_nowait(item)
                self._active_turns[target_sid] = active

            if not already_kicked_off:
                send_cmd = {
                    "type": "send",
                    "turn_id": turn_id,
                    "prompt": turn.user_text,
                    "additional_context": additional_context,
                    "tools": tools_defs,
                    "tools_digest": tools_digest,
                    "sandbox": turn.sandbox,
                    "model": turn.model or "",
                    "effort": turn.effort or "",
                    "context_tier": context_tier,
                    "attachments": attachments,
                    "mode": "enqueue",
                }
                if not self._enqueue_command(target_sid, send_cmd):
                    if not turn.main_session and self.is_main_online():
                        wake_cmd = {
                            "type": "wake_child",
                            "turn_id": turn_id,
                            "child_session_id": target_sid,
                            "prompt": turn.user_text,
                            "interrupt": False,
                        }
                        if not self._enqueue_command(main_sid, wake_cmd):
                            with self._lock:
                                if self._active_turns.get(target_sid) is active:
                                    self._active_turns.pop(target_sid, None)
                            raise RuntimeFailure("无法唤醒 Copilot Desktop 子会话")
                    else:
                        with self._lock:
                            if self._active_turns.get(target_sid) is active:
                                self._active_turns.pop(target_sid, None)
                        raise RuntimeFailure("Copilot Desktop 目标会话已断开")

            steer_task: asyncio.Task[None] | None = None
            control, midloop = turn.control, turn.midloop_steer
            active_msg_id = control.initial_message_id if control else None
            steer_attachments: list[dict[str, str]] = []

            async def _forward_steers() -> None:
                nonlocal active_msg_id
                wake = midloop.wake_event() if midloop is not None else None
                while True:
                    if midloop is not None and wake is not None:
                        await wake.wait()
                        wake.clear()
                        items = midloop.peek_pending()
                        if not items:
                            continue
                        text = "\n\n".join(item.text for item in items)
                        midloop.commit_claimed([item.id for item in items])
                        self._update_steered_context(active, midloop.reply_id(), text)
                        imgs = [(m, d) for item in items for m, d in item.images]
                        extra_att = _materialize_attachments(
                            f"{turn_id}_s{len(steer_attachments)}", imgs
                        )
                        steer_attachments.extend(extra_att)
                        self._enqueue_command(
                            target_sid,
                            {
                                "type": "send",
                                "turn_id": turn_id,
                                "prompt": text,
                                "attachments": extra_att,
                                "mode": "immediate",
                            },
                        )
                    elif control is not None:
                        await control.steer_event.wait()
                        control.steer_event.clear()
                        next_msg = await control.pop_next()
                        if next_msg is None:
                            continue
                        if control.on_message_started:
                            await control.on_message_started(next_msg)
                        active_msg_id = next_msg.id
                        if not self._enqueue_command(
                            target_sid,
                            {
                                "type": "send",
                                "turn_id": turn_id,
                                "prompt": next_msg.content,
                                "mode": "immediate" if next_msg.mode == "steer" else "enqueue",
                            },
                        ):
                            self._enqueue_command(
                                main_sid,
                                {
                                    "type": "wake_child",
                                    "turn_id": turn_id,
                                    "child_session_id": target_sid,
                                    "prompt": next_msg.content,
                                    "interrupt": next_msg.mode == "steer",
                                },
                            )
                    else:
                        return

            if midloop is not None or control is not None:
                steer_task = asyncio.create_task(_forward_steers())

            streamed_text = ""
            task_complete_summary = ""
            tool_titles: dict[str, str] = {}
            last_thinking_ts = 0.0
            idle_budget = (
                float(turn.idle_timeout)
                if turn.idle_timeout and turn.idle_timeout > 0
                else _TURN_IDLE_TIMEOUT_SECONDS
            )
            idle_elapsed = 0.0
            poll_step = min(30.0, idle_budget)

            try:
                while True:
                    get_task = asyncio.create_task(active.queue.get())
                    waiters: list[asyncio.Task[Any]] = [get_task]
                    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
                    if cancel_task is not None:
                        waiters.append(cancel_task)
                    try:
                        done, pending = await asyncio.wait(
                            waiters,
                            timeout=poll_step,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if cancel_task is not None and cancel_task in done:
                            self._enqueue_command(target_sid, {"type": "abort", "turn_id": turn_id})
                            raise asyncio.CancelledError
                        if not done:
                            if active.is_idle_paused and active.is_idle_paused():
                                continue
                            idle_elapsed += poll_step
                            if turn.on_idle is not None and idle_elapsed >= 60.0:
                                res = turn.on_idle(idle_elapsed)
                                if asyncio.iscoroutine(res):
                                    await res
                            if idle_elapsed >= idle_budget:
                                raise RuntimeIdleTimeout("等待 Copilot Desktop 响应超时")
                            continue
                        idle_elapsed = 0.0
                        ev = get_task.result()
                    finally:
                        if not get_task.done():
                            get_task.cancel()
                        if cancel_task is not None and not cancel_task.done():
                            cancel_task.cancel()

                    ev_type = str(ev.get("type") or "")
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

                    if ev_type == "assistant.turn_start":
                        yield RuntimeEvent("progress", "Copilot Desktop 正在思考并执行…")
                    elif ev_type == "assistant.reasoning_delta":
                        now = time.monotonic()
                        if now - last_thinking_ts >= _THINKING_PROGRESS_INTERVAL:
                            last_thinking_ts = now
                            yield RuntimeEvent("progress", "正在深度思考…")
                    elif ev_type == "subagent.started":
                        aname = str(data.get("agentDisplayName") or data.get("agentName") or "子代理")
                        yield RuntimeEvent("progress", f"子代理「{aname}」正在执行…")
                    elif ev_type == "subagent.completed":
                        aname = str(data.get("agentDisplayName") or data.get("agentName") or "子代理")
                        yield RuntimeEvent("progress", f"子代理「{aname}」已完成")
                    elif ev_type in ("assistant.usage", "session.usage_info"):
                        sample = _parse_desktop_usage(data)
                        if sample:
                            copilot_catalog.record_usage_sample({**sample, "model": turn.model})
                            total = sample.get("total_tokens")
                            yield RuntimeEvent(
                                "usage",
                                total if (sample.keys() - {"context_tokens"}) else None,
                                sample,
                            )
                    elif ev_type == "assistant.message_delta":
                        chunk = data.get("deltaContent") or data.get("delta") or ""
                        if isinstance(chunk, str) and chunk:
                            streamed_text += chunk
                            yield RuntimeEvent("delta", chunk)
                    elif ev_type == "assistant.message":
                        content = data.get("content") or ""
                        if isinstance(content, str) and content:
                            if not streamed_text:
                                streamed_text = content
                                yield RuntimeEvent("delta", content)
                            elif content.startswith(streamed_text) and len(content) > len(streamed_text):
                                tail = content[len(streamed_text):]
                                streamed_text = content
                                yield RuntimeEvent("delta", tail)
                    elif ev_type == "tool.execution_start":
                        tid = str(data.get("toolCallId") or f"tool-{len(tool_titles) + 1}")
                        tname = str(data.get("toolName") or "tool")
                        tool_titles[tid] = tname
                        args = data.get("arguments")
                        if tname == "task_complete":
                            if isinstance(args, dict) and isinstance(args.get("summary"), str) and args["summary"].strip():
                                task_complete_summary = args["summary"].strip()
                            continue
                        detail = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else ""
                        step = summarize_step(
                            _classify_tool_kind(tname),
                            {"id": tid, "name": tname, "title": tname, **({"input": detail} if detail else {})},
                            workdir=turn.workdir,
                            status="running",
                        )
                        yield RuntimeEvent("step", step, {"tool_name": tname, "desktop_native": True})
                    elif ev_type == "tool.execution_complete":
                        tid = str(data.get("toolCallId") or "")
                        tname = tool_titles.get(tid) or str(data.get("toolName") or "tool")
                        if tname == "task_complete":
                            if not task_complete_summary:
                                res_obj = data.get("result")
                                if isinstance(res_obj, dict) and isinstance(res_obj.get("content"), str):
                                    task_complete_summary = res_obj["content"].strip()
                                elif isinstance(res_obj, str):
                                    task_complete_summary = res_obj.strip()
                            continue
                        ok = data.get("success") is not False
                        step = summarize_step(
                            _classify_tool_kind(tname),
                            {"id": tid or tname, "name": tname, "title": tname},
                            workdir=turn.workdir,
                            status="done" if ok else "failed",
                        )
                        yield RuntimeEvent("step", step, {"tool_name": tname, "desktop_native": True})
                    elif ev_type == "session.error":
                        msg = str(data.get("message") or ev.get("message") or "Copilot Desktop 执行失败")
                        raise RuntimeFailure(msg)
                    elif ev_type == "session.idle":
                        if data.get("aborted"):
                            raise asyncio.CancelledError
                        final_text = streamed_text
                        if task_complete_summary and task_complete_summary not in streamed_text:
                            sep = "\n\n" if streamed_text.strip() else ""
                            final_text = f"{streamed_text}{sep}{task_complete_summary}"
                            yield RuntimeEvent("delta", f"{sep}{task_complete_summary}")
                        if control is not None:
                            await control.complete_turn(active_msg_id, final_text, target_sid)
                            queued = await control.pop_next()
                            if queued is not None:
                                if control.on_message_started:
                                    await control.on_message_started(queued)
                                active_msg_id = queued.id
                                streamed_text = ""
                                task_complete_summary = ""
                                yield RuntimeEvent("turn_boundary", None, {"message_id": queued.id})
                                self._enqueue_command(
                                    target_sid,
                                    {
                                        "type": "send",
                                        "turn_id": turn_id,
                                        "prompt": queued.content,
                                        "mode": "enqueue",
                                    },
                                )
                                continue
                        yield RuntimeEvent(
                            "done",
                            meta={"finish_reason": "end_turn", "desktop_native": True},
                        )
                        return
            finally:
                with self._lock:
                    if self._active_turns.get(target_sid) is active:
                        self._active_turns.pop(target_sid, None)
                if steer_task is not None:
                    steer_task.cancel()
                    await asyncio.gather(steer_task, return_exceptions=True)
                _cleanup_attachments(steer_attachments)
        finally:
            _cleanup_attachments(attachments)


_singleton = CopilotDesktopBridge()


def bridge() -> CopilotDesktopBridge:
    return _singleton
