"""ACP v1 client and bounded lifetime for an explicitly selected DSH main session."""

import asyncio
import json
import tempfile
import uuid
from base64 import b64encode
from collections import deque
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from pathlib import Path
from threading import Lock

from backend.runtime.adapters import dsh_config, resident_common
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
)
from backend.runtime.adapters.dsh import (
    AcpUnavailable,
    Projection,
    ResumeRejected,
    failure,
    record,
    text_value,
    usage,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    JsonRpcError,
    wait_or_cancel,
)

IDLE_SECONDS = 60
CANCEL_SECONDS = 5


class Connection:
    def __init__(self, turn, env, rows):
        self.main_session = turn.main_session
        self.cwd = str(Path(turn.workdir).resolve())
        self.env = env
        self.rows = rows
        self.stack = AsyncExitStack()
        self.session = ""
        self.channel = None
        self.images = False
        self.broken = False
        self.context = self.secret = None
        if turn.main_session and turn.app_mcp_context:
            directory = Path(
                self.stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="neko-dsh-mcp-")
                )
            )
            self.context, self.secret = (
                directory / "context.json",
                directory / "safety.secret",
            )
            self.rows = dsh_config.patch(
                turn, "acp", app_context=str(self.context), secret_file=str(self.secret)
            )

    def activate(self, turn):
        from backend.runtime.app_mcp import write_private_atomic

        if self.context is None:
            return
        ctx = json.loads(Path(turn.app_mcp_context).read_bytes())
        ctx.update(active=True, turn_nonce=uuid.uuid4().hex, steer_seq=0)
        if turn.safety_secret_file:
            write_private_atomic(self.secret, Path(turn.safety_secret_file).read_bytes())
        else:
            self.secret.unlink(missing_ok=True)
        write_private_atomic(self.context, json.dumps(ctx, ensure_ascii=False).encode())

    def set_steered_context(self, turn_id, text):
        from backend.runtime.app_mcp import write_private_atomic

        if self.context is not None:
            data = json.loads(self.context.read_bytes())
            data["turn"].update(id=turn_id, content=text)
            data["steer_seq"] += 1
            write_private_atomic(self.context, json.dumps(data, ensure_ascii=False).encode())

    def deactivate(self):
        for path in (self.context, self.secret):
            if path is not None:
                path.unlink(missing_ok=True)

    async def open(self, turn, cancel):
        from backend.runtime.adapters.process import managed_process

        await asyncio.to_thread(dsh_config.verify_profile, "acp")
        try:
            with dsh_config.temporary_patch(self.rows) as patch:
                proc = await self.stack.enter_async_context(
                    managed_process(
                        [dsh_config.binary(), "--profile", "acp", "--patch", patch],
                        self.cwd,
                        self.env,
                        capture_stderr=True,
                    )
                )
                self.channel = JsonRpcChannel(proc, version=True)
                async with asyncio.timeout(20):
                    result = await self.channel.request(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientCapabilities": {},
                            "clientInfo": {"name": "neko-agent"},
                        },
                        cancel_event=cancel,
                    )
                if result.get("protocolVersion") != 1:
                    raise AcpUnavailable("DSH 不支持 ACP v1，请检查 CLI 版本")
                caps = record(result.get("agentCapabilities"))
                self.images = (
                    record(caps.get("promptCapabilities")).get("image") is True
                )
                self.channel.drain_notifications()
        except asyncio.CancelledError:
            self.broken = True
            raise
        except (OSError, RuntimeFailure, TimeoutError) as exc:
            self.broken = True
            raise AcpUnavailable(
                str(failure(str(exc), "DSH ACP 初始化失败，请检查 CLI 版本和连接配置"))
            ) from None

    async def select_session(self, sid, cancel):
        if self.session:
            if sid == self.session:
                return sid
            try:
                await self.channel.request(
                    "session/close", {"sessionId": self.session}, cancel_event=cancel
                )
            except JsonRpcError as exc:
                if exc.code != -32601:
                    raise
            self.session = ""
        params = {"cwd": self.cwd, "mcpServers": []}
        if sid:
            try:
                await self.channel.request(
                    "session/resume", {**params, "sessionId": sid}, cancel_event=cancel
                )
            except JsonRpcError as exc:
                detail = str(exc.detail).lower()
                if exc.code == -32601 and not self.main_session:
                    raise AcpUnavailable("DSH ACP 不支持会话恢复") from None
                if exc.code == -32601 or any(
                    phrase in detail
                    for phrase in (
                        "not resumable",
                        "not found",
                        "does not exist",
                        "cwd does not match",
                    )
                ):
                    raise ResumeRejected("DSH ACP 无法恢复该会话") from None
                raise
            self.session = sid
        else:
            try:
                result = await self.channel.request(
                    "session/new", params, cancel_event=cancel
                )
            except JsonRpcError as exc:
                if exc.code == -32601:
                    raise AcpUnavailable("DSH ACP 不支持会话创建") from None
                raise
            self.session = text_value(result.get("sessionId"))
            if not self.session:
                raise RuntimeFailure("DSH ACP 没有返回会话 ID")
        self.channel.drain_notifications()
        return self.session

    async def interrupt(self, task):
        if not task.done():
            await self.channel.notify("session/cancel", {"sessionId": self.session})
        async with asyncio.timeout(CANCEL_SECONDS):
            return await asyncio.shield(task)

    async def close(self):
        try:
            if self.channel:
                async with asyncio.timeout(2):
                    if not self.broken and self.session:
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

    def idle_config(self, turn):
        self.channel.idle_timeout = turn.idle_timeout
        self.channel.on_idle = turn.on_idle
        self.channel.is_idle_paused = turn.is_idle_paused


class MainConnection:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.stopping = False
        self.lock = asyncio.Lock()
        self.current = None
        self.expiry = None

    async def close(self):
        expiry, self.expiry = self.expiry, None
        if expiry and expiry != asyncio.current_task():
            expiry.cancel()
            await asyncio.gather(expiry, return_exceptions=True)
        current, self.current = self.current, None
        if current:
            await current.close()

    async def expire(self, current):
        with suppress(TimeoutError):
            await asyncio.wait_for(current.channel.proc.wait(), IDLE_SECONDS)
        async with self.lock:
            if self.current is current:
                await self.close()

    @asynccontextmanager
    async def lease(self, turn, cancel):
        env = dsh_config.env(turn)
        rows = dsh_config.patch(
            turn, "acp", app_context="context", secret_file="secret"
        )
        cwd = str(await asyncio.to_thread(Path(turn.workdir).resolve))
        schemas = ()
        if turn.app_mcp_context:
            context = json.loads(
                await asyncio.to_thread(Path(turn.app_mcp_context).read_text)
            )
            schemas = (
                tuple(context.get("core_tools") or ()),
                tuple(context.get("blocked_tools") or ()),
            )
        identity = (dsh_config.binary(), cwd, env, rows, schemas)
        async with self.lock:
            if self.stopping:
                raise RuntimeFailure("DSH 主聊进程正在停止")
            if self.expiry:
                self.expiry.cancel()
                await asyncio.gather(self.expiry, return_exceptions=True)
                self.expiry = None
            current = self.current
            if current is not None and (
                current.channel.proc.returncode is not None
                or current.broken
                or current.identity != identity
            ):
                await self.close()
                current = None
            try:
                if current is None:
                    current = Connection(turn, env, rows)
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


_main_pool = None
_binding_lock = Lock()


def bind_main_loop():
    global _main_pool
    with _binding_lock:
        if _main_pool is not None and not _main_pool.loop.is_closed():
            return None
        if _main_pool is not None and _main_pool.current is not None:
            raise RuntimeError("Closed DSH loop still owns resources")
        _main_pool = MainConnection()
        return _main_pool


def main_loop():
    pool = _main_pool
    return pool.loop if pool and not pool.stopping and not pool.loop.is_closed() else None


async def _retire(pool):
    async with pool.lock:
        await pool.close()


async def _retire_all():
    if (pool := _main_pool) is not None and not pool.loop.is_closed():
        await resident_common.on_owner_loop(pool, _retire(pool))


def retire_main_session():
    if (pool := _main_pool) is not None:
        with suppress(RuntimeError):
            pool.loop.call_soon_threadsafe(lambda: asyncio.create_task(_retire(pool)))


async def shutdown(pool=None):
    global _main_pool
    pool = _main_pool if pool is None else pool
    if pool is None or pool is not _main_pool or asyncio.get_running_loop() is not pool.loop:
        return
    pool.stopping = True
    reap = asyncio.create_task(_retire(pool))
    try:
        await asyncio.shield(reap)
    finally:
        await reap
        with _binding_lock:
            if _main_pool is pool:
                _main_pool = None


@asynccontextmanager
async def resident_scope():
    pool = bind_main_loop()
    try:
        yield
    finally:
        if pool is not None:
            await shutdown(pool)


resident_common.register_provider("dsh", _retire_all)


@asynccontextmanager
async def _connection(turn, cancel):
    pool = _main_pool
    if (resident_common.main_turn(turn) and pool is not None
            and asyncio.get_running_loop() is main_loop()):
        async with resident_common.main_slot("dsh"):
            if not pool.stopping:
                async with pool.lease(turn, cancel) as current:
                    yield current
                return
    current = Connection(turn, dsh_config.env(turn), dsh_config.patch(turn, "acp"))
    try:
        current.activate(turn)
        await current.open(turn, cancel)
        yield current
    finally:
        current.deactivate()
        await current.close()


def _content(text, images=()):
    return [
        {"type": "text", "text": text},
        *({"type": "image", "mimeType": mime, "data": data} for mime, data in images),
    ]


def _update(packet, sid, projection):
    params = record(packet.get("params"))
    if packet.get("method") != "session/update" or params.get("sessionId") != sid:
        return None
    update = record(params.get("update"))
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        content = record(update.get("content"))
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return projection.delta(content["text"], update.get("messageId"))
    elif kind == "agent_thought_chunk":
        return RuntimeEvent("progress", "正在深度思考…")
    elif kind in ("tool_call", "tool_call_update"):
        state = update.get("status")
        status = (
            "done"
            if state == "completed"
            else "failed"
            if state == "failed"
            else "running"
        )
        title = text_value(update.get("title"))
        # The shipped DSH ACP bridge copies the committed tool registry name to
        # title on the initial generic call. Later titles are display-only.
        name = title if kind == "tool_call" and update.get("kind") == "other" else ""
        return projection.tool(
            update.get("toolCallId"), name, title=title,
            status=status,
            detail=json.dumps(update.get("rawInput") or {}, ensure_ascii=False)
            if kind == "tool_call"
            else "",
        )
    elif kind == "usage_update":
        sample = usage(update.get("usage"))
        used = update.get("used")
        if type(used) is int and used >= 0:
            projection.context_tokens = used
        if sample or projection.context_tokens is not None:
            sample["context_tokens"] = projection.context_tokens
            if sample["context_tokens"] is None:
                sample["context_tokens"] = sample.get("input_tokens")
            tokens = sample.get(
                "total_tokens",
                sample.get("input_tokens", 0) + sample.get("output_tokens", 0),
            )
            return RuntimeEvent("usage", tokens if sample.keys() - {"context_tokens"} else None, sample)
    return None


async def _prompt(current, content, cancel, wake, peek_pending=None):
    """Read one RPC at a time while streaming notifications and accepting an interrupt."""
    channel = current.channel
    changed = asyncio.Event()
    frames = deque()

    def receive(packet):
        if len(frames) >= 2000:
            raise RuntimeFailure("DSH ACP 流事件积压")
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
    waiters = [
        waiter for waiter in (waiting_cancel, waiting_steer) if waiter is not None
    ]
    final_output = False
    try:
        while True:
            while frames:
                frame = frames.popleft()
                update = record(record(frame.get("params")).get("update"))
                if update.get("sessionUpdate") == "agent_message_chunk":
                    final_output = True
                yield "frame", frame
            if task.done():
                yield "result", task.result()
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
                wake.clear()
                waiting_steer = asyncio.create_task(wake.wait())
                waiters = [waiter for waiter in (waiting_cancel, waiting_steer) if waiter]
                if peek_pending is not None and (final_output or not peek_pending()):
                    continue
                result = await current.interrupt(task)
                while frames:
                    yield "frame", frames.popleft()
                yield "steer", result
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


async def stream_acp(turn, cancel):
    try:
        async with _connection(turn, cancel) as current:
            try:
                sid = await wait_or_cancel(
                    current.select_session(turn.session_id, cancel), cancel
                )
            except (asyncio.CancelledError, OSError, RuntimeFailure) as exc:
                current.broken = not isinstance(exc, ResumeRejected)
                raise
            if turn.images and not current.images:
                raise RuntimeFailure("当前 DSH ACP 模型未公布图片输入能力")
            yield RuntimeEvent("session", sid, {"resumed": bool(turn.session_id)})
            control, midloop = turn.control, turn.midloop_steer
            wake = (
                control.steer_event
                if control
                else midloop.wake_event()
                if midloop
                else None
            )
            content = _content(turn.user_text, turn.encoded_images)
            message_id = control.initial_message_id if control else None
            while True:
                if midloop and wake.is_set() and not midloop.peek_pending():
                    wake.clear()
                projection = Projection(turn.workdir)
                current.idle_config(turn)
                outcome, result = "", {}
                async with aclosing(
                    _prompt(current, content, cancel, wake, midloop.peek_pending if midloop else None)
                ) as stream:
                    async for kind, frame in stream:
                        if kind == "frame":
                            event = _update(frame, sid, projection)
                            if event:
                                yield event
                        else:
                            outcome, result = kind, frame
                reason = result.get("stopReason")
                if control:
                    await control.complete_turn(
                        message_id, "".join(projection.chunks), "done"
                    )
                    pending = await control.pop_next()
                    if pending:
                        if control.on_message_started:
                            await control.on_message_started(pending)
                        message_id, content = pending.id, _content(pending.content)
                        yield RuntimeEvent(
                            "turn_boundary", message_id, {"mode": pending.mode}
                        )
                        continue
                if midloop and not projection.chunks and (outcome == "steer" or wake.is_set()):
                    pending = midloop.peek_pending()
                    wake.clear()
                    if pending:
                        images = [
                            (mime, b64encode(data).decode())
                            for item in pending
                            for mime, data in item.images
                        ]
                        if images and not current.images:
                            raise RuntimeFailure("当前 DSH ACP 模型未公布图片输入能力")
                        text = "\n\n".join(item.text for item in pending)
                        midloop.commit_claimed([item.id for item in pending])
                        current.set_steered_context(midloop.reply_id(), text)
                        content = _content(text, images)
                        yield RuntimeEvent("steered")
                        continue
                if reason == "cancelled":
                    raise asyncio.CancelledError
                if reason in ("refusal", "max_turn_requests") and not projection.chunks:
                    raise RuntimeFailure("DSH ACP 未能完成本轮回复")
                yield RuntimeEvent("done", meta={"finish_reason": reason})
                return
    except (AcpUnavailable, ResumeRejected):
        raise
    except RuntimeIdleTimeout:
        raise RuntimeIdleTimeout("DSH ACP 长时间无响应，已关闭连接") from None
    except JsonRpcError as exc:
        raise failure(str(exc), "DSH ACP 会话失败，请重试") from None
    except RuntimeFailure:
        raise
    except OSError as exc:
        raise failure(str(exc), "DSH ACP 会话失败，请重试") from None
