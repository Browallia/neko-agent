"""One loop-owned Codex process for main chat; never a worker process pool."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field

from backend.runtime import app_mcp
from backend.runtime.adapters import resident_common
from backend.runtime.adapters.base import RuntimeTurn
from backend.runtime.adapters.process import JsonRpcChannel, managed_process


@dataclass(frozen=True)
class ProcessIdentity:
    executable: str
    provider: str
    home: str
    workdir: str
    env: str
    argv: str
    web_backend: str
    app_web: bool
    c1: bool
    mcp_schema: str
    safety_url: str
    compact_result: str
    mcp_config: str
    shell_network: bool = False


@dataclass(frozen=True)
class ThreadIdentity:
    requested_id: str
    instructions: str
    model: str
    sandbox: str


def rollout_key(thread_id):
    try:
        return str(uuid.UUID(thread_id))
    except ValueError:
        return thread_id


def enabled():
    return os.getenv("NEKO_CODEX_RESIDENT", "1") != "0"


def eligible_host(turn: RuntimeTurn, *, use_bridge=False):
    pool = host()
    if (
        enabled() and resident_common.main_turn(turn) and turn.allow_native_tools and not use_bridge
        and turn.control is None and not (turn.web_mcp and not turn.app_mcp_web)
        and pool is not None and not pool.stopping and asyncio.get_running_loop() is pool.loop
    ):
        return pool
    return None


def eligible(turn: RuntimeTurn, *, use_bridge=False):
    return eligible_host(turn, use_bridge=use_bridge) is not None


def _idle_ttl():
    return host().limit("IDLE_TTL_SECONDS", 1800, 30, 3600)


@dataclass
class CodexConnection(resident_common.ResidentMcpHandle):
    identity: ProcessIdentity | None = None
    generation: int = 0
    rpc: JsonRpcChannel | None = None
    experimental: bool = False
    thread_c1: bool = False
    thread_id: str = ""
    thread_identity: ThreadIdentity | None = None
    held_ids: set[str] = field(default_factory=set)
    pending_id: str = ""
    turns: int = 0
    threads: int = 0
    idle_since: float | None = None
    rss_mb: float | None = None
    keep: bool = False

    async def open_mcp(self, turn, workdir, *, web_tools):
        await super().open_mcp(turn, workdir, web_tools=web_tools, spawn=managed_process, post_only=False)

    def activate(self, turn, ctx, *, rotate):
        # Phase 3 pins the transport credential to the native thread; a fresh
        # nonce and an unlink/quiescence fence still isolate each turn's context.
        self.keep = False
        self._activate(turn, ctx, rotate=rotate, epoch=self.turns + 1)

    @property
    def processes(self):
        return (self.rpc.proc if self.rpc else None, self.mcp_proc)

    def thread_config(self):
        if self.mcp_port is None:
            return {}
        return {"config": {"mcp_servers": {app_mcp.APP_MCP_NAME: {
            "url": self.url,
            "http_headers": self.headers,
            "required": True, "enabled": True, "tool_timeout_sec": app_mcp.APP_TOOL_TIMEOUT,
            "default_tools_approval_mode": "approve",
        }}}}

    def matches(self, identity):
        previous = self.thread_identity
        return bool(previous and identity.requested_id and identity.requested_id == rollout_key(self.thread_id)
                    and (identity.instructions, identity.model, identity.sandbox)
                    == (previous.instructions, previous.model, previous.sandbox))

    @property
    def alive(self):
        return (self.rpc is not None and self.rpc.proc.returncode is None
                and (self.mcp_proc is None or self.mcp_proc.returncode is None))


class CodexMainHost(resident_common.ResidentHost, name="codex"):
    connection_type = CodexConnection

    def idle_ttl(self):
        return _idle_ttl()

    def reuse_reason(self, conn, identity, thread):
        return super().reuse_reason(conn, identity, thread) or (
            "max_threads" if not conn.matches(thread) and conn.threads >= self.limit("MAX_THREADS", 8) else None
        )

    async def finish_reason(self, conn):
        conn.deactivate()
        conn.pending_id = ""
        clean_rpc = conn.rpc is not None and await conn.rpc.reset_turn_hooks()
        return ("rebuild_broken" if not conn.keep or not conn.alive else
                  "rebuild_c1_timeout" if conn.rpc.recycle_after_turn else
                  "rebuild_broken" if not clean_rpc or not conn.mcp_quiescent() else
                  "rebuild_max_turns" if conn.turns >= self.limit("MAX_TURNS", 100) else
                  await self._resource_reason(conn))


_binding = resident_common.ResidentBinding(CodexMainHost, enabled, rollout_key)
bind_main_loop = _binding.bind_main_loop
main_loop = _binding.main_loop
host = _binding.host
retire_main_session = _binding.retire_main_session
retire_if_holding = _binding.retire_if_holding
cold_writer = _binding.cold_writer
shutdown = _binding.shutdown
resident_scope = _binding.resident_scope
has_slot = _binding.has_slot
resident_common.register_provider("codex", _binding.retire_all)


def diagnostic():
    pool = host()
    conn = pool.current if pool else None
    return {"enabled": enabled(), "state": ("absent" if conn is None else
            "idle" if conn.idle_since is not None else "active" if conn.alive else "starting"),
            "pid": conn.rpc.proc.pid if conn and conn.rpc else None,
            "thread_id_prefix": conn.thread_id[:8] if conn else "",
            "turns_served": conn.turns if conn else 0, "threads_created": conn.threads if conn else 0,
            "idle_seconds": round(time.monotonic() - conn.idle_since, 1) if conn and conn.idle_since else 0,
            "rss_mb": conn.rss_mb if conn else None}
