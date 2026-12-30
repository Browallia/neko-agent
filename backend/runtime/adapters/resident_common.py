"""Shared loop-owned resident slot lifecycle and revocable host HTTP MCP."""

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
from concurrent.futures import Future
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock

from backend.core import file_lock, fs_security, process_control, telemetry
from backend.runtime import app_mcp
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.process import cli_env, managed_process


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def main_turn(turn: RuntimeTurn):
    return turn.main_session and not (turn.auxiliary or turn.subtask_id is not None)


def with_loopback_no_proxy(env):
    # This bearer is a local grant, never send the request to a configured
    # upstream HTTP proxy. Preserve the user's other proxy bypasses.
    hosts = [host.strip() for key in ("NO_PROXY", "no_proxy")
             for host in env.get(key, "").split(",") if host.strip()]
    bypass = ",".join(dict.fromkeys([*hosts, "127.0.0.1"]))
    return {**env, "NO_PROXY": bypass, "no_proxy": bypass}


def load_context(turn):
    if not turn.app_mcp_context:
        return None
    try:
        ctx = json.loads(app_mcp._read_secure_file(turn.app_mcp_context))
        if (not isinstance(ctx, dict) or not isinstance(ctx.get("turn"), dict)
                or ctx.get("plugin_only") or ctx.get("unavailable")):
            raise ValueError
        return ctx
    except (OSError, ValueError) as exc:
        raise RuntimeFailure("主聊 MCP 上下文不可用") from exc


@dataclass
class ResidentMcpHandle:
    directory: Path
    stack: AsyncExitStack
    mcp_proc: asyncio.subprocess.Process | None = None
    mcp_port: int | None = None
    transport_token: str = ""
    context: dict | None = None
    epoch: int = 0

    @property
    def url(self):
        return f"http://127.0.0.1:{self.mcp_port}/mcp"

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.transport_token}"}

    def activate(self, turn, ctx, *, discovery_only=False):
        """Issue a new grant, even on same-session reuse. No old bearer can re-enter."""
        self.revoke()
        if not self.mcp_quiescent():
            raise RuntimeFailure("上一轮 MCP 请求尚未结束")
        self.epoch += 1
        self._activate(turn, ctx, rotate=True, epoch=self.epoch, discovery_only=discovery_only)

    def revoke(self):
        """Host-side revocation; does NOT depend on peer session/close or socket EOF."""
        self.deactivate()
        self.transport_token = ""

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

    async def open_mcp(self, turn, workdir, *, web_tools, spawn=managed_process, post_only=True):
        """Pass a prebound listener to one child; stdin is kept only as a life pipe."""
        app_mcp.write_private_atomic(self.request_lock, b"")
        server = app_mcp.app_mcp_server(
            str(self.context_path), safety_hook_url=turn.safety_hook_url,
            safety_secret_file=str(self.secret_path) if turn.safety_secret_file else "",
            web_tools=web_tools, reload_context=True,
        )
        if process_control.IS_WINDOWS:
            env = with_loopback_no_proxy(cli_env({
                **server["env"], "NEKO_APP_LISTENER_FD": "self-bind",
                "NEKO_APP_REQUEST_LOCK": str(self.request_lock),
                "NEKO_APP_HTTP_POST_ONLY": "1" if post_only else "0",
            }))
            self.mcp_proc = await self.stack.enter_async_context(spawn(
                [server["command"], *server["args"]], workdir, env,
                stdout=asyncio.subprocess.PIPE, capture_stderr=True,
            ))
            assert self.mcp_proc.stdout is not None
            async with asyncio.timeout(10):
                line = await self.mcp_proc.stdout.readline()
            try:
                ready = json.loads(line.decode("utf-8"))
                port = ready.get("port")
            except (UnicodeError, ValueError, AttributeError):
                port = None
            if type(port) is not int or not 1 <= port <= 65535:
                raise RuntimeFailure("常驻 MCP 监听端口初始化失败")
            self.mcp_port = port
            return
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            fd = listener.fileno()
            self.mcp_port = listener.getsockname()[1]
            env = with_loopback_no_proxy(cli_env({
                **server["env"], "NEKO_APP_LISTENER_FD": str(fd),
                "NEKO_APP_REQUEST_LOCK": str(self.request_lock),
                "NEKO_APP_HTTP_POST_ONLY": "1" if post_only else "0",
            }))
            self.mcp_proc = await self.stack.enter_async_context(spawn(
                [server["command"], *server["args"]], workdir, env, pass_fds=(fd,),
                stdout=asyncio.subprocess.DEVNULL, capture_stderr=True,
            ))

    def _activate(self, turn, ctx, *, rotate, epoch, discovery_only=False):
        if ctx is None:
            return
        if rotate or not self.transport_token:
            self.transport_token = secrets.token_urlsafe(32)
        self.context = {**ctx, "transport_token": self.transport_token, "turn": dict(ctx["turn"]), "active": True,
                        "turn_nonce": uuid.uuid4().hex, "turn_epoch": epoch, "steer_seq": 0,
                        "discovery_only": discovery_only}
        if not turn.safety_secret_file and not app_mcp.matches_session(ctx, ""):
            raise RuntimeFailure("会话工具授权不可用")
        if turn.safety_secret_file:
            secret = app_mcp._read_secure_file(turn.safety_secret_file)
            if not secret.strip() or not app_mcp.matches_session(ctx, secret.decode().strip()):
                raise RuntimeFailure("主聊 MCP 授权不可用")
            app_mcp.write_private_atomic(self.secret_path, secret)
        self._publish()

    def enable_tools(self):
        if self.context is not None and self.context["discovery_only"]:
            # A request admitted during discovery must not inherit execution rights.
            self.context.update(discovery_only=False, turn_nonce=uuid.uuid4().hex)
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
        # A failed disk revocation must not look like a successfully idle slot.
        fs_security.unlink_force(self.context_path)
        fs_security.unlink_force(self.secret_path)
        self.context = None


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


async def resources(groups):
    if sys.platform.startswith("linux"):
        return await asyncio.to_thread(_linux_resources, groups)
    if sys.platform == "win32":
        return await asyncio.to_thread(process_control.windows_rss_kib, groups), 0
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


class ResidentHost:
    """Subclasses own protocol identity matching and per-lease cleanup."""

    def __init_subclass__(cls, *, name):
        cls.name = name

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.current = None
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
                    conn.revoke()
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
                await asyncio.to_thread(telemetry.record_event, f"{self.name}_resident_{reason}")

    async def _resource_reason(self, conn):
        try:
            groups = {proc.pid for proc in conn.processes if proc is not None}
            if process_control.IS_WINDOWS:
                for proc in conn.processes:
                    job = getattr(proc, "_neko_job", None)
                    if job is not None:
                        groups.update(job.process_ids())
            rss, fds = await resources(groups)
        except (OSError, TimeoutError, ValueError):
            return "rebuild_resources_unavailable" if process_control.IS_WINDOWS else None
        conn.rss_mb = round(rss / 1024, 1)
        if conn.rss_mb > self.limit("MAX_RSS_MB", 768):
            return "rebuild_rss_limit"
        if fds > 512:
            return "rebuild_fd_limit"
        return None

    async def _watch(self, conn):
        deadline = conn.idle_since + self.idle_ttl()
        waits = [asyncio.create_task(proc.wait()) for proc in conn.processes if proc is not None]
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

    def invalidate_active_grant(self, generation):
        """Optional provider hook: fence an active grant before waiting for the lease lock."""

    def invalidate(self, generation):
        self.invalidate_active_grant(generation)
        self.schedule_retire("rebuild_invalidated", generation)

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
                raise RuntimeFailure(f"{self.name} 主聊进程正在停止")
            await self._stop_watcher()
            conn = self.current
            if conn:
                reason = self.reuse_reason(conn, identity, thread)
                if reason:
                    await self.close(f"rebuild_{reason}")
                    conn = None
            self.generation += 1  # Each *lease*, including a hit, supersedes old retire callbacks.
            if conn is None:
                stack = AsyncExitStack()
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=f"neko-{self.name}-mcp-")))
                conn = self.current = self.connection_type(directory, stack, identity=identity, generation=self.generation)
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

    def idle_ttl(self):
        return self.limit("IDLE_TTL_SECONDS", 600, 30, 3600)

    def limit(self, name, default, minimum=1, maximum=2**31-1):
        try:
            return max(minimum, min(maximum, int(os.getenv(f"NEKO_{self.name.upper()}_{name}", default))))
        except ValueError:
            return default

    def reuse_reason(self, conn, identity, thread):
        if not conn.alive:
            return "dead"
        if conn.identity != identity:
            return "process_identity"
        if conn.idle_since and time.monotonic() - conn.idle_since >= self.idle_ttl():
            return "idle_expired"
        return None

    async def _finish_lease(self, conn):
        try:
            reason = await self.finish_reason(conn)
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
                raise RuntimeFailure(f"{self.name} 主聊进程正在停止")
            async with self.lock:
                if self.stopping:
                    raise RuntimeFailure(f"{self.name} 主聊进程正在停止")
                if not (keys & self.cold_writers.keys()):
                    await self._retire_if_holding(sid, all_slots=all_slots)
                    if self.stopping:
                        raise RuntimeFailure(f"{self.name} 主聊进程正在停止")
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
                self.binding.unbind_if_drained(self)

    def notify_cold_changed(self):
        changed, self.cold_changed = self.cold_changed, asyncio.Event()
        changed.set()


async def on_owner_loop(pool, operation):
    if asyncio.get_running_loop() is pool.loop:
        return await operation
    try:
        future = asyncio.run_coroutine_threadsafe(operation, pool.loop)
    except RuntimeError:
        operation.close()
        raise
    return await asyncio.wrap_future(future)


class ResidentBinding:
    def __init__(self, factory, enabled, key):
        self.factory = factory
        self.enabled = enabled
        self.key = key
        self.current = None
        self.binding_lock = Lock()

    def bind_main_loop(self):
        """Return the newly owned slot, or None when borrowing the existing binding."""
        with self.binding_lock:
            if (previous := self.current) is not None:
                # An overlapping lifespan must not take over a live loop or open a
                # second slot. Its cold requests still fence against this host.
                if not previous.loop.is_closed():
                    return None
                if (previous.current is not None or previous.lock.locked() or previous.watcher
                        or previous.cold_writers or previous.retire_tasks):
                    raise RuntimeError("Closed resident loop still owns resources")
                # Never reuse the old loop's asyncio primitives on the new loop.
            self.current = self.factory()
            self.current.binding = self
            return self.current

    def main_loop(self):
        pool = self.current
        return pool.loop if pool is not None and not pool.stopping and not pool.loop.is_closed() else None

    def host(self):
        return self.current

    def retire_main_session(self):
        pool = self.current
        if pool is not None:
            generation = pool.generation
            with suppress(RuntimeError):
                pool.loop.call_soon_threadsafe(pool.invalidate, generation)


    async def retire_all(self):
        if (pool := self.current) is not None and not pool.loop.is_closed():
            await on_owner_loop(pool, pool.retire_if_holding("", all_slots=True))

    async def retire_if_holding(self, thread_id):
        if (pool := self.current) is not None:
            await on_owner_loop(pool, pool.retire_if_holding(self.key(thread_id)))


    @asynccontextmanager
    async def cold_writer(self, turn, *, all_slots=False):
        pool = self.current
        sid = self.key(turn.session_id)
        all_slots = all_slots or (main_turn(turn) and not self.enabled())
        if pool is None or not (sid or all_slots):
            yield
            return

        claim = Event()
        try:
            await on_owner_loop(pool, pool.claim_cold(sid, all_slots=all_slots, claim=claim))
            yield
        finally:
            claim.set()
            if asyncio.get_running_loop() is pool.loop:
                pool.release_cold(claim)
            else:
                # The release itself must not be cancellable by the caller.
                with suppress(RuntimeError):
                    pool.loop.call_soon_threadsafe(pool.release_cold, claim)

    def unbind_if_drained(self, pool):
        # A cold writer from an overlapping loop may still hold a rollout fence.
        # Do not publish a replacement slot until that writer has released it.
        if pool.current is None and not pool.cold_writers:
            with self.binding_lock:
                if self.current is pool:
                    self.current = None


    async def _close_host(self, pool):
        try:
            async with pool.lock:
                await pool.close()
        finally:
            await asyncio.gather(*pool.retire_tasks, return_exceptions=True)
            self.unbind_if_drained(pool)


    async def shutdown(self, pool=None):
        if pool is None:
            pool = self.current
        if pool is None or self.current is not pool:
            return
        if asyncio.get_running_loop() is not pool.loop:
            raise RuntimeError("Resident shutdown must run on its owner loop")
        if pool.shutdown_task is None:
            pool.stopping = True
            pool.invalidate_active_grant(pool.generation)
            pool.notify_cold_changed()
            pool.shutdown_task = asyncio.create_task(self._close_host(pool))
        try:
            await asyncio.shield(pool.shutdown_task)
        finally:
            await pool.shutdown_task


    @asynccontextmanager
    async def resident_scope(self):
        owned = self.bind_main_loop()
        try:
            yield
        finally:
            if owned is not None:
                await self.shutdown(owned)
                # Leave the owner loop available for any cross-loop writer releases
                # before exiting this lifespan and letting the loop close.
                while owned.cold_writers:
                    await owned.cold_changed.wait()

    def has_slot(self):
        pool = self.current
        return pool is not None and pool.current is not None



# Held for an entire resident lease. A threading lock only protects the
# handoff notification; waiting for a different owner loop never blocks it.
_selection_lock = Lock()
_released = None
_retire = {}


def register_provider(name, retire):
    _retire[name] = retire


@asynccontextmanager
async def main_slot(name):
    global _released
    while True:
        with _selection_lock:
            if _released is None:
                _released = Future()
                break
            released = _released
        await asyncio.shield(asyncio.wrap_future(released))
    try:
        for other, retire in tuple(_retire.items()):
            if name != other:
                await retire()
        yield
    finally:
        with _selection_lock:
            released, _released = _released, None
        released.set_result(None)
