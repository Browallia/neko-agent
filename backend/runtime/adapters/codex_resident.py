"""One loop-owned Codex process for main chat; never a worker process pool."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import socket
import sys
import tempfile
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock

from backend.core import file_lock, telemetry
from backend.runtime import app_mcp
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.process import JsonRpcChannel, cli_env, managed_process


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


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


def main_turn(turn: RuntimeTurn):
    return turn.main_session and not (turn.auxiliary or turn.owner_tools or turn.subtask_id is not None)


def eligible_host(turn: RuntimeTurn, *, use_bridge=False):
    pool = _host
    if (
        enabled() and main_turn(turn) and turn.allow_native_tools and not use_bridge
        and turn.control is None and not (turn.web_mcp and not turn.app_mcp_web)
        and pool is not None and not pool.stopping and asyncio.get_running_loop() is pool.loop
    ):
        return pool
    return None


def eligible(turn: RuntimeTurn, *, use_bridge=False):
    return eligible_host(turn, use_bridge=use_bridge) is not None


def with_loopback_no_proxy(env):
    # This bearer is a local grant, never send the request to a configured
    # upstream HTTP proxy. Preserve the user's other proxy bypasses.
    hosts = [host.strip() for key in ("NO_PROXY", "no_proxy")
             for host in env.get(key, "").split(",") if host.strip()]
    bypass = ",".join(dict.fromkeys([*hosts, "127.0.0.1"]))
    return {**env, "NO_PROXY": bypass, "no_proxy": bypass}


def _limit(name, default, minimum=1, maximum=2**31-1):
    try:
        return max(minimum, min(maximum, int(os.getenv(f"NEKO_CODEX_{name}", default))))
    except ValueError:
        return default


def _idle_ttl():
    return _limit("IDLE_TTL_SECONDS", 600, 30, 3600)


def load_context(turn):
    if not turn.app_mcp_context:
        return None
    try:
        ctx = json.loads(app_mcp._read_secure_file(turn.app_mcp_context))
        if (not isinstance(ctx, dict) or not isinstance(ctx.get("turn"), dict)
                or ctx.get("plugin_only") or "owner_tools" in ctx or ctx.get("unavailable")):
            raise ValueError
        return ctx
    except (OSError, ValueError) as exc:
        raise RuntimeFailure("主聊 MCP 上下文不可用") from exc


@dataclass
class CodexConnection:
    identity: ProcessIdentity
    generation: int
    directory: Path
    stack: AsyncExitStack
    rpc: JsonRpcChannel | None = None
    mcp_proc: asyncio.subprocess.Process | None = None
    mcp_port: int | None = None
    thread_token: str = ""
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
    context: dict | None = None
    keep: bool = False

    @property
    def context_path(self):
        return self.directory / "context.json"

    @property
    def secret_path(self):
        return self.directory / "safety.secret"

    @property
    def request_lock(self):
        return self.directory / "requests.lock"

    def mcp_quiescent(self):
        if self.mcp_proc is None:
            return True
        try:
            with self.request_lock.open("rb") as lock, file_lock.locked_fd(
                lock.fileno(), blocking=False
            ):
                pass
            return True
        except OSError:
            return False

    async def open_mcp(self, turn, workdir, *, web_tools):
        app_mcp.write_private_atomic(self.request_lock, b"")
        server = app_mcp.app_mcp_server(
            str(self.context_path), safety_hook_url=turn.safety_hook_url,
            safety_secret_file=str(self.secret_path) if turn.safety_secret_file else "",
            web_tools=web_tools, reload_context=True,
        )
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            fd = listener.fileno()
            self.mcp_port = listener.getsockname()[1]
            env = with_loopback_no_proxy(cli_env({**server["env"], "NEKO_APP_LISTENER_FD": str(fd),
                                                  "NEKO_APP_REQUEST_LOCK": str(self.request_lock)}))
            self.mcp_proc = await self.stack.enter_async_context(managed_process(
                [server["command"], *server["args"]], workdir, env, pass_fds=(fd,),
                stdout=asyncio.subprocess.DEVNULL, capture_stderr=True,
            ))

    def thread_config(self):
        if self.mcp_port is None:
            return {}
        return {"config": {"mcp_servers": {app_mcp.APP_MCP_NAME: {
            "url": f"http://127.0.0.1:{self.mcp_port}/mcp",
            "http_headers": {"Authorization": f"Bearer {self.thread_token}"},
            "required": True, "enabled": True,
            "default_tools_approval_mode": "approve",
        }}}}

    def activate(self, turn, ctx, *, rotate):
        self.keep = False
        if ctx is None:
            return
        if rotate or not self.thread_token:
            self.thread_token = secrets.token_urlsafe(32)
        self.context = {**ctx, "transport_token": self.thread_token, "turn": dict(ctx["turn"]), "active": True,
                        "turn_nonce": uuid.uuid4().hex, "turn_epoch": self.turns + 1, "steer_seq": 0}
        if turn.safety_secret_file:
            secret = app_mcp._read_secure_file(turn.safety_secret_file)
            if not secret.strip() or secret.strip().startswith((b"owner:", b"worker:")):
                raise RuntimeFailure("主聊 MCP 授权不可用")
            app_mcp.write_private_atomic(self.secret_path, secret)
        self._publish()

    def _publish(self):
        app_mcp.write_private_atomic(self.context_path, json.dumps(self.context, ensure_ascii=False).encode())

    def steer(self, mid, text):
        if self.context is not None:
            turn = self.context["turn"]
            turn["id"] = mid
            turn["content"] = "\n\n".join(filter(None, (turn.get("content"), text)))
            self.context["steer_seq"] += 1
            self._publish()

    def deactivate(self):
        self.context = None
        self.context_path.unlink(missing_ok=True)
        self.secret_path.unlink(missing_ok=True)

    def matches(self, identity):
        previous = self.thread_identity
        return bool(previous and identity.requested_id and identity.requested_id == rollout_key(self.thread_id)
                    and (identity.instructions, identity.model, identity.sandbox)
                    == (previous.instructions, previous.model, previous.sandbox))

    @property
    def alive(self):
        return (self.rpc is not None and self.rpc.proc.returncode is None
                and (self.mcp_proc is None or self.mcp_proc.returncode is None))


def _linux_resources(groups):
    rss = fds = 0
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) not in groups:
                continue
            status = (entry / "status").read_text().splitlines()
            rss += next((int(line.split()[1]) for line in status if line.startswith("VmRSS:")), 0)
            fds += sum(1 for _ in (entry / "fd").iterdir())
        except (OSError, ValueError, IndexError):
            continue
    return rss, fds


async def _resources(groups):
    if sys.platform.startswith("linux"):
        return await asyncio.to_thread(_linux_resources, groups)
    if sys.platform == "darwin":
        proc = await asyncio.create_subprocess_exec(
            "/bin/ps", "-axo", "pgid=,rss=", stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(1):
                raw, _ = await proc.communicate()
            return sum(int(parts[1]) for line in raw.splitlines()
                       if len(parts := line.split()) == 2 and int(parts[0]) in groups), 0
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.communicate()
    return 0, 0


class CodexMainHost:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.current: CodexConnection | None = None
        self.generation = 0
        self.watcher = None
        self.stopping = False
        self.shutdown_task = None
        self.cold_writers: dict[str, Event] = {}
        self.cold_changed = asyncio.Event()
        self.retire_tasks = set()

    async def _stop_watcher(self):
        task, self.watcher = self.watcher, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self, reason=None):
        await self._stop_watcher()
        conn = self.current
        if conn is not None:
            async def reap():
                try:
                    conn.deactivate()
                finally:
                    await conn.stack.aclose()
            task = asyncio.create_task(reap())
            try:
                await asyncio.shield(task)
            finally:
                try:
                    await task
                finally:
                    self.current = None
            if reason:
                await asyncio.to_thread(telemetry.record_event, f"codex_resident_{reason}")

    async def _resource_reason(self, conn):
        try:
            groups = {proc.pid for proc in (conn.rpc.proc, conn.mcp_proc) if proc is not None}
            rss, fds = await _resources(groups)
        except (OSError, TimeoutError, ValueError):
            return None
        conn.rss_mb = round(rss / 1024, 1)
        if conn.rss_mb > _limit("MAX_RSS_MB", 768):
            return "rebuild_rss_limit"
        if fds > 512:
            return "rebuild_fd_limit"
        return None

    async def _watch(self, conn):
        deadline = conn.idle_since + _idle_ttl()
        waits = [asyncio.create_task(proc.wait()) for proc in (conn.rpc.proc, conn.mcp_proc) if proc is not None]
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason = "idle_expired"
                    break
                done, _ = await asyncio.wait(waits, timeout=min(60, remaining), return_when=asyncio.FIRST_COMPLETED)
                if done:
                    reason = "rebuild_dead"
                    break
                reason = await self._resource_reason(conn)
                if reason:
                    break
        finally:
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
        # Do not wait for lock inside a task the lock owner may be joining.
        self.schedule_retire(reason, conn.generation, exact=True)

    def schedule_retire(self, reason, generation, *, exact=False):
        async def retire():
            async with self.lock:
                conn = self.current
                if conn and (conn.generation == generation or (not exact and conn.generation <= generation)):
                    await self.close(reason)

        if not self.stopping:
            task = asyncio.create_task(retire(), context=Context())
            self.retire_tasks.add(task)
            task.add_done_callback(self.retire_tasks.discard)

    @asynccontextmanager
    async def lease(self, identity, thread):
        while True:
            await self.lock.acquire()
            if self.stopping or not ({thread.requested_id, ""} & self.cold_writers.keys()):
                break
            changed = self.cold_changed
            self.lock.release()
            await changed.wait()
        try:
            if self.stopping:
                raise RuntimeFailure("Codex 主聊进程正在停止")
            await self._stop_watcher()
            conn = self.current
            if conn:
                reason = ("dead" if not conn.alive else
                          "process_identity" if conn.identity != identity else
                          "idle_expired" if conn.idle_since and time.monotonic() - conn.idle_since >= _idle_ttl() else
                          "max_threads" if not conn.matches(thread) and conn.threads >= _limit("MAX_THREADS", 8)
                          else None)
                if reason:
                    await self.close(f"rebuild_{reason}")
                    conn = None
            self.generation += 1  # Each *lease*, including a hit, supersedes old retire callbacks.
            if conn is None:
                stack = AsyncExitStack()
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="neko-codex-mcp-")))
                conn = self.current = CodexConnection(identity, self.generation, directory, stack)
            else:
                conn.generation = self.generation
            conn.pending_id = thread.requested_id
            conn.idle_since = None
            conn.keep = False
            try:
                yield conn
            finally:
                cleanup = asyncio.create_task(self._finish_lease(conn))
                try:
                    await asyncio.shield(cleanup)
                finally:
                    await cleanup
        finally:
            self.lock.release()

    async def _finish_lease(self, conn):
        try:
            conn.deactivate()
            conn.pending_id = ""
            clean_rpc = conn.rpc is not None and await conn.rpc.reset_turn_hooks()
            reason = ("rebuild_broken" if not conn.keep or not conn.alive else
                      "rebuild_c1_timeout" if conn.rpc.recycle_after_turn else
                      "rebuild_broken" if not clean_rpc or not conn.mcp_quiescent() else
                      "rebuild_max_turns" if conn.turns >= _limit("MAX_TURNS", 100) else
                      await self._resource_reason(conn))
        except BaseException:
            await self.close("rebuild_broken")
            raise
        if reason:
            await self.close(reason)
        else:
            conn.idle_since = time.monotonic()
            self.watcher = asyncio.create_task(self._watch(conn), context=Context())

    async def retire_if_holding(self, thread_id, *, all_slots=False):
        async with self.lock:
            await self._retire_if_holding(thread_id, all_slots=all_slots)

    async def _retire_if_holding(self, thread_id, *, all_slots):
        conn = self.current
        if conn and (all_slots or (thread_id and (
            thread_id == conn.pending_id or thread_id in conn.held_ids
        ))):
            await self.close("rebuild_cold_path")

    async def claim_cold(self, sid, *, all_slots, claim):
        # Empty key is a slot-wide fence for main chat with reuse disabled.
        keys = {sid} if sid else set()
        if all_slots:
            keys.add("")
        while True:
            if self.stopping:
                raise RuntimeFailure("Codex 主聊进程正在停止")
            async with self.lock:
                if self.stopping:
                    raise RuntimeFailure("Codex 主聊进程正在停止")
                if not (keys & self.cold_writers.keys()):
                    await self._retire_if_holding(sid, all_slots=all_slots)
                    if self.stopping:
                        raise RuntimeFailure("Codex 主聊进程正在停止")
                    # Cross-loop cancellation can race with completion of
                    # retirement. Never publish a claim the caller abandoned.
                    if claim.is_set():
                        raise asyncio.CancelledError
                    self.cold_writers.update(dict.fromkeys(keys, claim))
                    return
                changed = self.cold_changed
            await changed.wait()

    def release_cold(self, claim):
        keys = [sid for sid, owner in self.cold_writers.items() if owner is claim]
        if keys:
            for sid in keys:
                del self.cold_writers[sid]
            self.notify_cold_changed()
            if self.shutdown_task is not None and self.shutdown_task.done():
                _unbind_if_drained(self)

    def notify_cold_changed(self):
        changed, self.cold_changed = self.cold_changed, asyncio.Event()
        changed.set()


_host: CodexMainHost | None = None
_binding_lock = Lock()  # Protect publication/ownership; never held across an await.


def bind_main_loop():
    """Return the newly owned slot, or None when borrowing the existing binding."""
    global _host
    with _binding_lock:
        if (previous := _host) is not None:
            # An overlapping lifespan must not take over a live loop or open a
            # second slot. Its cold requests still fence against this host.
            if not previous.loop.is_closed():
                return None
            if (previous.current is not None or previous.lock.locked() or previous.watcher
                    or previous.cold_writers or previous.retire_tasks):
                raise RuntimeError("Closed Codex resident loop still owns resources")
            # Never reuse the old loop's asyncio primitives on the new loop.
        _host = CodexMainHost()
        return _host


def main_loop():
    pool = _host
    return pool.loop if pool is not None and not pool.stopping and not pool.loop.is_closed() else None


def host():
    return _host


def retire_main_session():
    pool = _host
    if pool is not None:
        generation = pool.generation
        with suppress(RuntimeError):
            pool.loop.call_soon_threadsafe(pool.schedule_retire, "rebuild_invalidated", generation)


async def _on_host(pool, operation):
    if asyncio.get_running_loop() is pool.loop:
        return await operation
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(operation, pool.loop))


async def retire_if_holding(thread_id):
    if (pool := _host) is not None:
        await _on_host(pool, pool.retire_if_holding(rollout_key(thread_id)))


@asynccontextmanager
async def cold_writer(turn):
    pool = _host
    sid = rollout_key(turn.session_id)
    all_slots = main_turn(turn) and not enabled()
    if pool is None or not (sid or all_slots):
        yield
        return

    claim = Event()
    try:
        await _on_host(pool, pool.claim_cold(sid, all_slots=all_slots, claim=claim))
        yield
    finally:
        claim.set()
        if asyncio.get_running_loop() is pool.loop:
            pool.release_cold(claim)
        else:
            # The release itself must not be cancellable by the caller.
            with suppress(RuntimeError):
                pool.loop.call_soon_threadsafe(pool.release_cold, claim)


def _unbind_if_drained(pool):
    global _host
    # A cold writer from an overlapping loop may still hold a rollout fence.
    # Do not publish a replacement slot until that writer has released it.
    if pool.current is None and not pool.cold_writers:
        with _binding_lock:
            if _host is pool:
                _host = None


async def _close_host(pool):
    try:
        async with pool.lock:
            await pool.close()
    finally:
        await asyncio.gather(*pool.retire_tasks, return_exceptions=True)
        _unbind_if_drained(pool)


async def shutdown(pool=None):
    if pool is None:
        pool = _host
    if pool is None or _host is not pool:
        return
    if asyncio.get_running_loop() is not pool.loop:
        raise RuntimeError("Codex resident shutdown must run on its owner loop")
    if pool.shutdown_task is None:
        pool.stopping = True
        pool.notify_cold_changed()
        pool.shutdown_task = asyncio.create_task(_close_host(pool))
    try:
        await asyncio.shield(pool.shutdown_task)
    finally:
        await pool.shutdown_task


@asynccontextmanager
async def resident_scope():
    owned = bind_main_loop()
    try:
        yield
    finally:
        if owned is not None:
            await shutdown(owned)
            # Leave the owner loop available for any cross-loop writer releases
            # before exiting this lifespan and letting the loop close.
            while owned.cold_writers:
                await owned.cold_changed.wait()


def has_slot():
    pool = _host
    return pool is not None and pool.current is not None


def diagnostic():
    pool = _host
    conn = pool.current if pool else None
    return {"enabled": enabled(), "state": ("absent" if conn is None else
            "idle" if conn.idle_since is not None else "active" if conn.alive else "starting"),
            "pid": conn.rpc.proc.pid if conn and conn.rpc else None,
            "thread_id_prefix": conn.thread_id[:8] if conn else "",
            "turns_served": conn.turns if conn else 0, "threads_created": conn.threads if conn else 0,
            "idle_seconds": round(time.monotonic() - conn.idle_since, 1) if conn and conn.idle_since else 0,
            "rss_mb": conn.rss_mb if conn else None}
