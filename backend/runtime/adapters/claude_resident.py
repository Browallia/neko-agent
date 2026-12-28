"""Single main-chat Claude Code stream-json process, with one HTTP grant per turn."""

from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from dataclasses import dataclass, field

from backend.core import storage
from backend.runtime.adapters import resident_common as common
from backend.runtime.adapters.base import RuntimeFailure
from backend.runtime.adapters.process import managed_process, read_jsonl, send_jsonl
from backend.runtime.app_mcp import APP_MCP_NAME


class ResidentUnavailable(RuntimeFailure):
    """The SDK control plane failed before any user frame was sent."""


def enabled():
    return os.getenv("NEKO_CLAUDE_RESIDENT", "1") != "0"


def main_turn(turn):
    return common.main_turn(turn) and not turn.isolated_checkout


def session_key(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return ""


def preferences():
    return common.digest((storage.read_behavior(), storage.read_profile()))


def executable_identity(executable):
    path = os.path.realpath(shutil.which(executable) or executable)
    try:
        stat = os.stat(path)
        return path, stat.st_ino, stat.st_mtime_ns, stat.st_size
    except OSError:
        return path,


def mcp_schema(ctx):
    ctx = ctx or {}
    return tuple(ctx.get(key) for key in ("core_tools", "blocked_tools", "memory_delivery_retry"))


@dataclass(frozen=True)
class ThreadIdentity:
    requested_id: str
    prefix: str
    preferences: str


@dataclass
class ClaudeConnection(common.ResidentMcpHandle):
    identity: str = ""
    generation: int = 0
    proc: asyncio.subprocess.Process | None = None
    thread_id: str = ""
    thread_identity: ThreadIdentity | None = None
    held_ids: set[str] = field(default_factory=set)
    pending_id: str = ""
    turns: int = 0
    idle_since: float | None = None
    rss_mb: float | None = None
    keep: bool = False

    @property
    def processes(self):
        return self.proc, self.mcp_proc

    @property
    def alive(self):
        return self.proc is not None and all(p.returncode is None for p in self.processes if p)

    async def _control(self, cancel_event, subtype, **fields):
        request_id = uuid.uuid4().hex
        await send_jsonl(self.proc, {
            "type": "control_request", "request_id": request_id,
            "request": {"subtype": subtype, **fields},
        })
        while True:
            frame = await read_jsonl(self.proc, cancel_event)
            if frame.get("type") == "system":
                continue
            response = frame.get("response")
            if (frame.get("type") != "control_response" or not isinstance(response, dict)
                    or response.get("request_id") != request_id or response.get("subtype") != "success"
                    or not isinstance(response.get("response"), dict)):
                raise ResidentUnavailable("Claude Code 不支持常驻控制协议")
            return response["response"]

    async def prepare(self, turn, ctx, argv, workdir, env, thread, *, web_tools, cancel_event):
        # Keep control negotiation separate from user submission. An unknown
        # command, failed HTTP handshake or old CLI is safe to downgrade here.
        try:
            async with asyncio.timeout(8):
                if self.proc is None:
                    self.thread_identity = thread
                    self.thread_id = thread.requested_id or str(uuid.uuid4())
                    self.held_ids.add(self.thread_id)
                    env = {**env, "CLAUDE_CODE_ENTRYPOINT": "sdk"}
                    if ctx is not None:
                        await self.open_mcp(turn, workdir, web_tools=web_tools)
                        env = common.with_loopback_no_proxy(env)
                    session_args = ["--resume" if thread.requested_id else "--session-id", self.thread_id]
                    self.proc = await self.stack.enter_async_context(managed_process(
                        argv + session_args, workdir, env, capture_stderr=True,
                    ))
                    await self._control(cancel_event, "initialize")
                if turn.on_native_session:
                    await turn.on_native_session(self.thread_id, bool(thread.requested_id))
                self.activate(turn, ctx)
                if ctx is not None:
                    # Forge no continuity across credentials: dynamic MCP lives
                    # in SDK control, not the immutable --mcp-config argument.
                    status = await self._control(cancel_event, "mcp_set_servers", servers={APP_MCP_NAME: {
                        "type": "http", "url": self.url, "headers": self.headers,
                    }})
                    if status.get("errors") != {} or not self.alive:
                        raise ResidentUnavailable("Claude Code 无法挂载主聊 HTTP MCP")
                    servers = await self._control(cancel_event, "mcp_status")
                    rows = servers.get("mcpServers")
                    if not isinstance(rows, list) or not any(row.get("name") == APP_MCP_NAME and row.get("status") == "connected"
                               for row in rows if isinstance(row, dict)):
                        raise ResidentUnavailable("Claude Code 未连接主聊 HTTP MCP")
        except (RuntimeFailure, TimeoutError, OSError) as exc:
            raise ResidentUnavailable("Claude Code 常驻连接未就绪，使用冷启动") from exc


class ClaudeMainHost(common.ResidentHost, name="claude"):
    connection_type = ClaudeConnection

    def reuse_reason(self, conn, identity, thread):
        return super().reuse_reason(conn, identity, thread) or (
            "thread_identity" if conn.thread_id != thread.requested_id
            or conn.thread_identity.prefix != thread.prefix
            or conn.thread_identity.preferences != thread.preferences else None
        )

    async def finish_reason(self, conn):
        conn.revoke()
        conn.pending_id = ""
        if not conn.keep or not conn.alive or not conn.mcp_quiescent():
            return "rebuild_broken"
        if conn.turns >= self.limit("MAX_TURNS", 100):
            return "rebuild_max_turns"
        return await self._resource_reason(conn)


_binding = common.ResidentBinding(ClaudeMainHost, enabled, session_key)
main_loop = _binding.main_loop
host = _binding.host
retire_main_session = _binding.retire_main_session
cold_writer = _binding.cold_writer
resident_scope = _binding.resident_scope
has_slot = _binding.has_slot
common.register_provider("claude", _binding.retire_all)


def eligible_host(turn):
    pool = host()
    if (enabled() and main_turn(turn) and turn.allow_native_tools
            and turn.sandbox == "read-only"
            and turn.control is None and turn.midloop_steer is None
            and not (turn.web_mcp and not (turn.app_mcp_web and turn.app_mcp_context))
            and (not turn.require_session or session_key(turn.session_id))
            and pool and not pool.stopping and asyncio.get_running_loop() is pool.loop):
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
