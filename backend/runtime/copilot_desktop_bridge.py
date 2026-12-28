"""Loopback bridge connecting Neko's Copilot runtime to native GitHub Copilot Desktop Chats.

When a designated Copilot Desktop Chat ("Neko 主会话") runs the companion user extension and
connects over authenticated loopback HTTP/SSE:
- Main chat turns execute natively inside that Desktop Chat via `session.send`, so Desktop
  renders every message, thinking block, tool call, terminal run, and file diff natively.
- Background subtasks call `create_session` from inside that parent Desktop Chat, creating real
  nested child Chats under "Neko 主会话" in Desktop's `Sessions -> Chats` sidebar, and stream
  deltas/steps/completions back to Neko in real time (with Queue & Steer support).
- Manual turns typed directly inside "Neko 主会话" on PC mirror back to Neko's message history.
- When Copilot Desktop is closed or disconnected, `CopilotAcpAdapter` falls back transparently
  to its headless isolated `copilot --acp` subprocess.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.core import config, fs_security
from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure, RuntimeTurn
from backend.runtime.step_summary import summarize_step

logger = logging.getLogger(__name__)

_SPAWN_WINDOW_SECONDS = 25.0
_SPAWN_TIMEOUT_SECONDS = 45.0
_TURN_IDLE_TIMEOUT_SECONDS = 900.0
_MAX_BUFFERED_EVENTS = 500


def _bridge_config_path() -> Path:
    return config.ROOT / "desktop_bridge.json"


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


@dataclass
class _StreamEntry:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[dict[str, Any]]


@dataclass
class _ActiveTurn:
    turn_id: str
    session_id: str
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _PendingSpawn:
    command_id: str
    subtask_id: int | None
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[str]
    created_at: float = field(default_factory=time.monotonic)


class CopilotDesktopBridge:
    """Thread-safe, multi-event-loop coordinator for Copilot Desktop extensions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._enabled: bool = True
        self._main_session_id: str = ""
        self._subtask_sessions: dict[str, str] = {}
        self._session_to_subtask: dict[str, str] = {}
        self._streams: dict[str, list[_StreamEntry]] = {}
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._early_events: dict[str, deque[dict[str, Any]]] = {}
        self._pending_spawns: dict[str, _PendingSpawn] = {}
        self._loaded_root: Path | None = None

    def _ensure_loaded(self) -> None:
        with self._lock:
            root = config.ROOT
            if self._loaded_root == root:
                return
            self._loaded_root = root
            self._enabled = True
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
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            if enabled is not None:
                self._enabled = bool(enabled)
            if main_session_id is not None:
                self._main_session_id = main_session_id.strip()
            self._save_config()
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            connected = sorted(sid for sid, qs in self._streams.items() if qs)
            return {
                "enabled": self._enabled,
                "main_session_id": self._main_session_id,
                "main_online": self.is_main_online(),
                "connected_sessions": connected,
                "subtask_sessions": dict(self._subtask_sessions),
                "active_turns": sorted(self._active_turns.keys()),
            }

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
        if turn.encoded_images:
            return False
        return self.is_main_online()

    def _prune_stale_spawns(self) -> None:
        now = time.monotonic()
        stale = [
            cid
            for cid, sp in self._pending_spawns.items()
            if sp.future.done() or (now - sp.created_at) > _SPAWN_WINDOW_SECONDS
        ]
        for cid in stale:
            self._pending_spawns.pop(cid, None)

    def hello(self, session_id: str, *, title: str = "") -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            sid = session_id.strip()
            if not sid or not self._enabled:
                return {"role": "ignored"}
            if sid == self._main_session_id:
                return {
                    "role": "main",
                    "session_id": sid,
                    "main_session_id": self._main_session_id,
                }
            if sid in self._session_to_subtask:
                return {
                    "role": "child",
                    "session_id": sid,
                    "subtask_id": self._session_to_subtask[sid],
                    "main_session_id": self._main_session_id,
                }
            self._prune_stale_spawns()
            if self._pending_spawns:
                return {"role": "pending_child", "retry_ms": 250}
            return {"role": "ignored"}

    def register_stream(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        entry = _StreamEntry(loop=loop, queue=q)
        with self._lock:
            self._ensure_loaded()
            self._streams.setdefault(session_id, []).append(entry)
        logger.info("Copilot Desktop bridge connected: session=%s", session_id)
        return q

    def unregister_stream(self, session_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            lst = self._streams.get(session_id)
            if not lst:
                return
            lst[:] = [e for e in lst if e.queue is not queue]
            if not lst:
                self._streams.pop(session_id, None)
                logger.info("Copilot Desktop bridge disconnected: session=%s", session_id)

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
            if child_sid and sub_key:
                self._subtask_sessions[sub_key] = child_sid
                self._session_to_subtask[child_sid] = sub_key
                self._save_config()
            sp = self._pending_spawns.pop(command_id, None) if command_id else None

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
                if sid != self._main_session_id:
                    buf = self._early_events.setdefault(sid, deque(maxlen=_MAX_BUFFERED_EVENTS))
                    buf.append(event)
                    return {"accepted": True, "routed": "buffered"}
                return {"accepted": True, "routed": "ignored_idle"}
        try:
            active.loop.call_soon_threadsafe(_safe_queue_put, active.queue, event)
            return {"accepted": True, "routed": "active_turn"}
        except RuntimeError:
            return {"accepted": False, "routed": "closed_loop"}

    async def _spawn_child_session(
        self,
        turn: RuntimeTurn,
        cancel_event: asyncio.Event | None,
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
            )
        title = _short_subtask_title(turn.subtask_id, turn.user_text)
        cmd = {
            "type": "spawn_child",
            "command_id": command_id,
            "subtask_id": turn.subtask_id,
            "title": title,
            "prompt": turn.user_text,
            "model": turn.model or "",
            "effort": turn.effort or "",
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

    async def stream_turn(
        self,
        turn: RuntimeTurn,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        self._ensure_loaded()
        if not self.is_main_online():
            raise RuntimeFailure("Copilot Desktop 桥接未在线")

        loop = asyncio.get_running_loop()
        turn_id = secrets.token_hex(12)
        target_sid = ""
        resumed = False
        already_kicked_off = False

        with self._lock:
            main_sid = self._main_session_id
            if turn.main_session:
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
            target_sid = await self._spawn_child_session(turn, cancel_event)
            resumed = False
            already_kicked_off = True

        yield RuntimeEvent(
            "session",
            target_sid,
            {"resumed": resumed, "steering_supported": True, "desktop_native": True},
        )

        active = _ActiveTurn(turn_id=turn_id, session_id=target_sid, loop=loop)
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
                "model": turn.model or "",
                "effort": turn.effort or "",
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

        async def _forward_steers() -> None:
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
                    self._enqueue_command(
                        target_sid,
                        {
                            "type": "send",
                            "turn_id": turn_id,
                            "prompt": text,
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
                    if not self._enqueue_command(
                        target_sid,
                        {
                            "type": "send",
                            "turn_id": turn_id,
                            "prompt": next_msg.content,
                            "mode": "immediate",
                        },
                    ):
                        self._enqueue_command(
                            main_sid,
                            {
                                "type": "wake_child",
                                "turn_id": turn_id,
                                "child_session_id": target_sid,
                                "prompt": next_msg.content,
                                "interrupt": True,
                            },
                        )
                else:
                    return

        if midloop is not None or control is not None:
            steer_task = asyncio.create_task(_forward_steers())

        streamed_text = ""
        task_complete_summary = ""
        tool_titles: dict[str, str] = {}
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
                        timeout=_TURN_IDLE_TIMEOUT_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if cancel_task is not None and cancel_task in done:
                        self._enqueue_command(target_sid, {"type": "abort", "turn_id": turn_id})
                        raise asyncio.CancelledError
                    if not done:
                        raise RuntimeFailure("等待 Copilot Desktop 响应超时")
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
                    if task_complete_summary and task_complete_summary not in streamed_text:
                        sep = "\n\n" if streamed_text.strip() else ""
                        yield RuntimeEvent("delta", f"{sep}{task_complete_summary}")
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


_singleton = CopilotDesktopBridge()


def bridge() -> CopilotDesktopBridge:
    return _singleton