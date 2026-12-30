"""Process-group lifecycle, JSON-RPC stdio transport, and thread-safe cancel bridge."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import signal
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import aclosing, asynccontextmanager, suppress
from contextvars import Context, copy_context
from inspect import isawaitable
from pathlib import Path
from typing import Any, TypeVar

from backend.core import process_control
from backend.runtime.adapters.base import RuntimeFailure, RuntimeIdleTimeout

# Image inputs can be echoed as Base64 in a single JSONL event. Leave room
# for a large image plus JSON framing without unbounded buffering.
STDOUT_LINE_LIMIT = 80 * 1024 * 1024


class RuntimeTransportClosed(RuntimeFailure):
    """The stdio peer has exited or closed its pipe."""


class RuntimeOutputTooLarge(RuntimeFailure):
    """The CLI transport cannot continue after an oversized stdout frame."""


_SAFE_ENV_KEYS = {
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "TMPDIR",
    "NO_COLOR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    # Windows runtime essentials (never secrets)
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "HOMEDRIVE",
    "HOMEPATH",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "COMPUTERNAME",
}
_SAFE_ENV_KEYS_UPPER = {k.upper() for k in _SAFE_ENV_KEYS}


def cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a sanitized child environment that never leaks host secrets."""
    if process_control.IS_WINDOWS:
        env = {k: v for k, v in os.environ.items() if k.upper() in _SAFE_ENV_KEYS_UPPER}
        path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    else:
        env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
        path_key = "PATH"
    local_bin = str(Path.home() / ".local" / "bin")
    path = env.get(path_key, "")
    if local_bin not in path.split(os.pathsep):
        env[path_key] = f"{local_bin}{os.pathsep}{path}" if path else local_bin
    if path_key != "PATH":
        env["PATH"] = env.pop(path_key)
    env.setdefault("NO_COLOR", "1")
    if extra:
        env.update(extra)
    return env


def subtask_env(subtask_id: int | None) -> dict[str, str]:
    if subtask_id is None:
        return {}
    from backend.core.config import ROOT
    from backend.safety.policy import bound_safety_context

    ctx = bound_safety_context()
    env = {"NEKO_SUBTASK_ID": str(subtask_id), "PERSONAL_AGENT_HOME": str(ROOT)}
    if ctx and ctx.subtask_id == subtask_id and ctx.subtask_attempt is not None:
        env.update(NEKO_SUBTASK_ATTEMPT=str(ctx.subtask_attempt), PA_SAFETY_SCOPE="subtask")
    return env


T = TypeVar("T")


async def wait_or_cancel(operation: Awaitable[T], cancel_event: asyncio.Event | None) -> T:
    if cancel_event is None:
        return await operation
    pending = asyncio.ensure_future(operation)
    cancelled = asyncio.create_task(cancel_event.wait())
    try:
        await asyncio.wait((pending, cancelled), return_when=asyncio.FIRST_COMPLETED)
        if cancel_event.is_set():
            raise asyncio.CancelledError("runtime cancelled")
        return pending.result()
    finally:
        pending.cancel()
        cancelled.cancel()
        await asyncio.gather(pending, cancelled, return_exceptions=True)


_reapers = set()
EXIT_TIMEOUT = 2.0


def _reaper(coro):
    from backend.runtime.live_runner import track_process

    task = track_process(asyncio.create_task(coro))
    _reapers.add(task)

    def finished(handle):
        _reapers.discard(handle)
        if not handle.cancelled():
            handle.exception()

    task.add_done_callback(finished)
    return task


async def bounded_cleanup(coro, seconds):
    """Stop waiting even if a transport ignores cancellation. Retain the handle."""
    task = _reaper(coro)
    _, remaining = await asyncio.wait({task}, timeout=seconds)
    if remaining:
        task.cancel()


async def terminate_process_group(
    proc: asyncio.subprocess.Process, *, grace: float = 0.8
) -> None:
    """Reclaim a child process and its entire process group/Job Object without leaving zombies."""
    job: process_control.ProcessJob | None = getattr(proc, "_neko_job", None)
    if proc.stdin is not None:
        with suppress(OSError, RuntimeError):
            proc.stdin.close()
    if process_control.IS_WINDOWS:
        try:
            try:
                if job and job.contains(proc.pid) and proc.returncode is None and grace > 0:
                    # Let a cooperative child exit on stdin EOF first.
                    with suppress(TimeoutError, OSError):
                        await asyncio.wait_for(proc.wait(), timeout=min(grace, 0.8))
            finally:
                try:
                    # The leader may be gone while its descendants still own pipes.
                    process_control.terminate_process_tree(proc.pid, job=job, force=True)
                finally:
                    if job is not None:
                        job.close()
                        proc._neko_job = None
            with suppress(TimeoutError):
                async with asyncio.timeout(1.5):
                    await _drain_process(proc)
        finally:
            # Even cancellation or a failed wait must release captured pipes.
            proc._transport.close()
        return

    def send(sig):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            if proc.returncode is None:
                with suppress(ProcessLookupError, PermissionError):
                    (proc.terminate if sig == signal.SIGTERM else proc.kill)()

    async def drain(pipe):
        with suppress(OSError, RuntimeError):
            while await pipe.read(65536):
                pass

    deadline = asyncio.get_running_loop().time() + EXIT_TIMEOUT
    waiter = _reaper(proc.wait())
    pipes = [pipe for pipe in (proc.stdout, None if hasattr(proc, "stderr_tail") else proc.stderr)
             if pipe is not None]
    readers = [_reaper(drain(pipe)) for pipe in pipes]
    try:
        if proc.returncode is None:
            send(signal.SIGTERM)
            await asyncio.wait({waiter}, timeout=min(grace, EXIT_TIMEOUT / 2))
    finally:
        # A descendant may ignore TERM even after its leader exits.
        send(signal.SIGKILL)
    _, pending = await asyncio.wait([waiter, *readers], timeout=max(0, deadline - asyncio.get_running_loop().time()))
    if pending:
        for pipe in pipes:
            transport = getattr(pipe, "_transport", None)
            if transport:
                transport.close()
        for reader in readers:
            reader.cancel()
        # Keep the real wait handle registered. An unconfirmed process
        # exit must still isolate the owner after its caller returns.


async def _drain_process(proc: asyncio.subprocess.Process) -> None:
    for pipe in (proc.stdout, None if hasattr(proc, "stderr_tail") else proc.stderr):
        if pipe is not None:
            with suppress(OSError, RuntimeError):
                while await pipe.read(65536):
                    pass
    # A full pipe can keep an already exiting subprocess from finishing wait().
    with suppress(OSError):
        await proc.wait()


@asynccontextmanager
async def managed_process(
    argv: list[str] | tuple[str, ...],
    cwd: str,
    env: dict[str, str] | None = None,
    *,
    stdout: int = asyncio.subprocess.PIPE,
    stderr: int = asyncio.subprocess.DEVNULL,
    capture_stderr: bool = False,
    limit: int = STDOUT_LINE_LIMIT,
    pass_fds: tuple[int, ...] = (),
) -> AsyncIterator[asyncio.subprocess.Process]:
    if pass_fds and process_control.IS_WINDOWS:
        raise NotImplementedError("pass_fds is not supported on Windows")
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=stdout,
        stderr=asyncio.subprocess.PIPE if capture_stderr else stderr,
        limit=limit,
        **process_control.subprocess_isolation_kwargs(suspended=True),
        **({"pass_fds": pass_fds} if pass_fds else {}),
    ))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # The OS may already have spawned the leader before asyncio returns its handle.
        async def late_exit():
            await terminate_process_group(await spawn)

        await asyncio.wait({_reaper(late_exit())}, timeout=EXIT_TIMEOUT)
        raise
    stderr_task = None
    try:
        if process_control.IS_WINDOWS:
            proc._neko_job = process_control.ProcessJob()
            proc._neko_job.start_suspended(proc.pid)
        if capture_stderr and proc.stderr is not None:
            proc.stderr_tail = bytearray()

            async def drain_stderr() -> None:
                while chunk := await proc.stderr.read(4096):
                    proc.stderr_tail.extend(chunk)
                    del proc.stderr_tail[:-2048]

            stderr_task = asyncio.create_task(drain_stderr(), context=Context())
        yield proc
    finally:
        reap = _reaper(terminate_process_group(proc))
        try:
            await asyncio.shield(reap)
        finally:
            try:
                await reap
            finally:
                if stderr_task is not None:
                    stderr_task.cancel()
                    drained = asyncio.gather(stderr_task, return_exceptions=True)
                    if process_control.IS_WINDOWS:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(drained, 0.25)
                    else:
                        await drained


def _stderr_suffix(proc: asyncio.subprocess.Process, workdir: str | None = None) -> str:
    from backend.runtime import step_summary

    tail = getattr(proc, "stderr_tail", b"")
    text = bytes(tail).decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    lines = [step_summary.redact_sensitive(line, workdir) for line in text.splitlines()[-5:]]
    return "；错误输出：" + " | ".join(lines)[-500:]


async def send_jsonl(
    proc: asyncio.subprocess.Process,
    payload: dict[str, Any],
    *,
    on_written: Callable[[], None] | None = None,
) -> None:
    if proc.stdin is None:
        raise RuntimeFailure("Subprocess stdin is unavailable")
    proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
    # The peer can start acting on a request even if drain subsequently fails.
    if on_written:
        on_written()
    await proc.stdin.drain()


async def read_stdout_line(
    proc: asyncio.subprocess.Process,
    cancel_event: asyncio.Event | None = None,
    idle_timeout: float | None = None,
    on_idle: Callable[[float], Awaitable[None]] | None = None,
    idle_interval: float = 60,
    is_idle_paused: Callable[[], bool] | None = None,
    *,
    allow_eof: bool = False,
) -> bytes:
    if proc.stdout is None:
        raise RuntimeFailure("Subprocess stdout is unavailable")
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("runtime cancelled")
    loop = asyncio.get_running_loop()
    last_tick = loop.time()
    elapsed = 0.0
    next_probe = idle_interval if on_idle and idle_interval > 0 else None
    read_task = asyncio.create_task(proc.stdout.readline())
    exit_task = asyncio.create_task(proc.wait()) if not allow_eof and hasattr(proc, "wait") else None
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
    tasks = [task for task in (read_task, exit_task, cancel_task) if task is not None]
    try:
        while True:
            paused = bool(is_idle_paused()) if is_idle_paused is not None else False
            remaining = (
                None
                if paused or not (idle_timeout and idle_timeout > 0)
                else idle_timeout - elapsed
            )
            if remaining is not None and remaining <= 0:
                raise RuntimeIdleTimeout(
                    f"模型长时间无响应（已静默 {idle_timeout:g} 秒），已自动终止，可点击重试续接"
                    + _stderr_suffix(proc)
                )
            delay = remaining
            if not paused and next_probe is not None:
                probe_delay = max(0, next_probe - elapsed)
                delay = min(delay, probe_delay) if delay is not None else probe_delay
            if is_idle_paused is not None:
                poll = 0.25 if paused else 0.5
                delay = min(delay, poll) if delay is not None else poll
            done, _ = await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            now_t = loop.time()
            dt = max(0.0, now_t - last_tick)
            last_tick = now_t
            if not paused and not (is_idle_paused() if is_idle_paused is not None else False):
                elapsed += dt
            if cancel_task and (cancel_task in done or cancel_event.is_set()):
                raise asyncio.CancelledError("runtime cancelled")
            if read_task in done:
                try:
                    line = read_task.result()
                except ValueError as exc:
                    if not isinstance(exc.__context__, asyncio.LimitOverrunError):
                        raise
                    raise RuntimeOutputTooLarge(
                        "模型进程单条输出超过安全上限，已停止本轮。请减少或压缩附件后重试。"
                    ) from None
                break
            if not allow_eof and (
                (exit_task is not None and exit_task in done)
                or getattr(proc, "returncode", None) is not None
            ):
                raise RuntimeTransportClosed(
                    f"模型进程意外退出（退出码 {proc.returncode}）" + _stderr_suffix(proc)
                )
            paused_now = bool(is_idle_paused()) if is_idle_paused is not None else False
            if not paused_now and idle_timeout and idle_timeout > 0 and elapsed >= idle_timeout:
                raise RuntimeIdleTimeout(
                    f"模型长时间无响应（已静默 {idle_timeout:g} 秒），已自动终止，可点击重试续接"
                    + _stderr_suffix(proc)
                )
            if not paused_now and next_probe is not None and elapsed >= next_probe:
                await on_idle(elapsed)
                next_probe += idle_interval
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if not line and not allow_eof:
        if exit_task is not None:
            await proc.wait()
        raise RuntimeTransportClosed(
            f"模型进程已结束（退出码 {getattr(proc, 'returncode', '?')}）" + _stderr_suffix(proc)
        )
    return line


async def read_jsonl(
    proc: asyncio.subprocess.Process,
    cancel_event: asyncio.Event | None = None,
    idle_timeout: float | None = None,
    on_idle: Callable[[float], Awaitable[None]] | None = None,
    idle_interval: float = 60,
    is_idle_paused: Callable[[], bool] | None = None,
    *,
    allow_eof: bool = False,
) -> dict[str, Any] | None:
    while True:
        line = await read_stdout_line(
            proc, cancel_event, idle_timeout, on_idle, idle_interval, is_idle_paused, allow_eof=allow_eof
        )
        if not line:
            return None
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            packet = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(packet, dict):
            return packet


def _observe_rpc_read(task: asyncio.Task):
    if not task.cancelled():
        task.exception()


class JsonRpcError(RuntimeFailure):
    def __init__(self, message, code, detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


class JsonRpcChannel:
    """Minimal newline-delimited JSON-RPC client over local stdio.

    Set defer_server_requests only when the caller dispatches incoming requests
    via next_notification(); other clients reject them while waiting for replies.
    """

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        version: bool = False,
        defer_server_requests: bool = False,
        max_queued: int = 2000,
        idle_timeout: float | None = None,
        on_idle: Callable[[float], Awaitable[None]] | None = None,
        is_idle_paused: Callable[[], bool] | None = None,
    ):
        self.proc = proc
        self.version = {"jsonrpc": "2.0"} if version else {}
        self.defer_server_requests = defer_server_requests
        self.max_queued = max_queued
        self.idle_timeout = idle_timeout
        self.on_idle = on_idle
        self.is_idle_paused = is_idle_paused
        self.recycle_after_turn = False
        self._seq = 0
        self._queued_packets: list[dict[str, Any]] = []
        self._pending_read: asyncio.Task | None = None

    def has_ready_notification(self) -> bool:
        return bool(self._queued_packets or (self._pending_read and self._pending_read.done()))

    async def _read(self, cancel_event: asyncio.Event | None) -> dict[str, Any]:
        # A steer wake can cancel the notification waiter while stdout is delivering
        # a packet. The next RPC or notification waiter must consume that same read.
        while True:
            if self._pending_read is None:
                self._pending_read = asyncio.create_task(read_jsonl(
                    self.proc, cancel_event, self.idle_timeout, self.on_idle,
                    is_idle_paused=self.is_idle_paused,
                ))
                self._pending_read.add_done_callback(_observe_rpc_read)
            task = self._pending_read
            try:
                packet = await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
                self._pending_read = None
                if cancel_event is not None or asyncio.current_task().cancelling():
                    raise
                # turn/interrupt may take over a read whose previous token was cancelled.
                continue
            except Exception:
                self._pending_read = None
                raise
            self._pending_read = None
            return packet

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        cancel_event: asyncio.Event | None = None,
        on_notification: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        on_server_request: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        seq = self._seq
        await send_jsonl(
            self.proc,
            {**self.version, "id": seq, "method": method, "params": params or {}},
        )
        while True:
            packet = await self._read(cancel_event)
            if "method" in packet:
                if "id" in packet:
                    if on_server_request is not None:
                        await on_server_request(packet)
                        continue
                    if not self.defer_server_requests:
                        await self.reject(packet)
                        continue
                    # The turn loop owns server request dispatch. Keep these in
                    # wire order with notifications, even if the IDs overlap.
                elif on_notification is not None:
                    handled = on_notification(packet)
                    if isawaitable(handled):
                        await handled
                    continue
                if len(self._queued_packets) >= self.max_queued:
                    # Never evict an unanswered server request silently.
                    for index, queued in enumerate(self._queued_packets):
                        if "id" not in queued:
                            self._queued_packets.pop(index)
                            break
                    else:
                        if "id" in packet:
                            raise RuntimeFailure("JSON-RPC 服务端请求积压")
                        continue
                self._queued_packets.append(packet)
            elif packet.get("id") == seq:
                if "error" in packet:
                    err = packet["error"]
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    code = err.get("code") if isinstance(err, dict) else None
                    raise JsonRpcError(f"{method} failed: {msg}", code, err)
                result = packet.get("result")
                return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await send_jsonl(
            self.proc,
            {**self.version, "method": method, "params": params or {}},
        )

    def drain_notifications(self) -> list[dict[str, Any]]:
        queued, self._queued_packets = self._queued_packets, []
        return queued

    async def next_notification(
        self, cancel_event: asyncio.Event | None = None
    ) -> dict[str, Any]:
        if self._queued_packets:
            return self._queued_packets.pop(0)
        return await self._read(cancel_event)

    def set_turn_hooks(self, idle_timeout, on_idle, is_idle_paused):
        self.idle_timeout, self.on_idle, self.is_idle_paused = idle_timeout, on_idle, is_idle_paused

    async def reset_turn_hooks(self) -> bool:
        clean = self._pending_read is None and not self.recycle_after_turn
        await self.close()
        self.set_turn_hooks(None, None, None)
        self.defer_server_requests = False
        for packet in self.drain_notifications():
            if "method" in packet and "id" in packet:
                clean = False
                try:
                    async with asyncio.timeout(.4):
                        await self.reject(packet)
                except (OSError, RuntimeError, TimeoutError):
                    pass
        return clean

    async def close(self) -> None:
        if self._pending_read is not None:
            self._pending_read.cancel()
            await asyncio.gather(self._pending_read, return_exceptions=True)
            self._pending_read = None

    async def respond(self, packet: dict[str, Any], result: dict[str, Any]) -> None:
        await send_jsonl(self.proc, {**self.version, "id": packet["id"], "result": result})

    async def reject(self, packet: dict[str, Any]) -> None:
        await send_jsonl(
            self.proc,
            {
                **self.version,
                "id": packet["id"],
                "error": {
                    "code": -32601,
                    "message": "Host does not grant this request",
                },
            },
        )


_CURRENT_CANCEL_TOKEN: threading.local = threading.local()


class StreamCancelToken:
    """Thread-safe cancellation token bridging explicit stop requests to async runtime loops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._callbacks: list[Callable[[], None]] = []

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def add_callback(self, cb: Callable[[], None]) -> None:
        call_now = False
        with self._lock:
            if self._cancelled:
                call_now = True
            else:
                self._callbacks.append(cb)
        if call_now:
            with suppress(Exception):
                cb()

    def remove_callback(self, cb: Callable[[], None]) -> None:
        with self._lock:
            if cb in self._callbacks:
                self._callbacks.remove(cb)

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for cb in callbacks:
            with suppress(Exception):
                cb()


def set_current_cancel_token(token: StreamCancelToken | None) -> None:
    _CURRENT_CANCEL_TOKEN.token = token


def get_current_cancel_token() -> StreamCancelToken | None:
    return getattr(_CURRENT_CANCEL_TOKEN, "token", None)


def run_async_stream(
    factory: Callable[[asyncio.Event], AsyncIterator[Any]],
    *,
    cancel_token: StreamCancelToken | None = None,
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> Iterator[Any]:
    """Bridge an async generator to a synchronous iterator with thread-safe cancellation.

    If the synchronous consumer closes early or its cancellation token fires,
    signals `cancel_event` via `loop.call_soon_threadsafe` immediately so
    child process groups terminate promptly without waiting for the next token.
    """
    token = cancel_token or get_current_cancel_token()
    out_q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=258)
    loop_ready = threading.Event()
    state: dict[str, Any] = {"loop": None, "cancel": None}

    def _trigger_cancel() -> None:
        loop = state.get("loop")
        cancel = state.get("cancel")
        if loop is not None and cancel is not None and not loop.is_closed():
            with suppress(RuntimeError):
                def cancel_drive():
                    if cancel.is_set():
                        return
                    cancel.set()
                    task = state.get("task")
                    if task is not None and not task.done():
                        task.cancel()

                loop.call_soon_threadsafe(cancel_drive)

    async def emit(item) -> None:
        while True:
            if out_q.qsize() < 256:
                out_q.put_nowait(("item", item))
                return
            await asyncio.sleep(0.01)

    async def drive() -> None:
        loop = asyncio.get_running_loop()
        cancel = asyncio.Event()
        state["loop"] = loop
        state["cancel"] = cancel
        state["task"] = asyncio.current_task()
        if token is not None:
            token.add_callback(_trigger_cancel)
            if token.is_cancelled:
                cancel.set()
        loop_ready.set()
        try:
            if cancel.is_set():
                return
            async with aclosing(factory(cancel)) as events:
                async for item in events:
                    if token is not None and token.is_cancelled:
                        break
                    await emit(item)
        except asyncio.CancelledError:
            pass
        except BaseException as exc:  # noqa: BLE001
            if not (token is not None and token.is_cancelled):
                out_q.put(("err", exc))
        finally:
            if token is not None:
                token.remove_callback(_trigger_cancel)
            out_q.put(("done", None))


    def runner() -> None:
        try:
            if event_loop is None:
                asyncio.run(drive())
            else:
                asyncio.run_coroutine_threadsafe(drive(), event_loop).result()
        finally:
            loop_ready.set()

    # Preserve the caller's turn identity when crossing into either runtime loop.
    thread = threading.Thread(
        target=copy_context().run, args=(runner,), name="runtime-stream-bridge", daemon=True
    )
    thread.start()
    try:
        while True:
            if token is not None and token.is_cancelled:
                break
            try:
                kind, payload = out_q.get(timeout=0.1)
            except queue.Empty:
                if not thread.is_alive():
                    break
                continue
            if kind == "item":
                yield payload
            elif kind == "err":
                raise payload
            else:
                break
    finally:
        loop_ready.wait(timeout=1.0)
        _trigger_cancel()
        while thread.is_alive():
            try:
                kind, _ = out_q.get(timeout=0.05)
                if kind == "done":
                    break
            except queue.Empty:
                thread.join(timeout=0.1)
                if not thread.is_alive():
                    break
        thread.join(timeout=3.0)
