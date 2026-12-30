"""DeepSeek Harness background and interactive execution."""

import asyncio
import json
import re
import time
from contextlib import aclosing
from dataclasses import replace

from backend.runtime.adapters import dsh_config
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeTurn,
)
from backend.runtime.adapters.claude import _claude_tool_kind, _tool_step_meta
from backend.runtime.adapters.process import managed_process, read_jsonl, wait_or_cancel
from backend.runtime.step_summary import summarize_step


class ResumeRejected(RuntimeFailure):
    pass


class AcpUnavailable(RuntimeFailure):
    pass


def failure(detail: str, default="DSH 执行失败，请检查连接或重试") -> RuntimeFailure:
    text = detail.lower()
    if "sandbox_unavailable" in text:
        return RuntimeFailure("DSH 沙箱不可用，请检查 bwrap 或 Seatbelt")
    if "context_window_exceeded" in text:
        return RuntimeFailure("DSH 会话超出模型上下文，请整理上下文后重试")
    if any(word in text for word in ("401", "403", "no api key", "unauthorized")):
        return RuntimeFailure("DSH 鉴权失败，请检查 API Key 和接口地址")
    return RuntimeFailure(default)


def record(value) -> dict:
    return value if isinstance(value, dict) else {}


def text_value(*values) -> str:
    return next((value for value in values if isinstance(value, str) and value), "")


def _resume_rejected(detail: str) -> bool:
    return any(
        phrase in detail.lower()
        for phrase in ("does not exist", "not resumable", "not found", "cwd does not match")
    )


def usage(value) -> dict[str, int]:
    data = record(value)
    result = {}
    fields = {
        "input_tokens": ("inputTokens", "input_tokens"),
        "output_tokens": ("outputTokens", "output_tokens"),
        "cached_input_tokens": (
            "cacheReadTokens",
            "cache_read_input_tokens",
            "cached_input_tokens",
        ),
        "total_tokens": ("totalTokens", "total_tokens"),
    }
    for field, aliases in fields.items():
        for alias in aliases:
            amount = data.get(alias)
            if type(amount) is int and amount >= 0:
                result[field] = amount
                break
    return result


class Projection:
    def __init__(self, workdir):
        self.workdir = workdir
        self.tools = {}
        self.chunks = []
        self.context_tokens: int | None = None

    def delta(self, text, message_id=None):
        self.chunks.append(text)
        return RuntimeEvent(
            "delta",
            text,
            {"message_id": message_id} if isinstance(message_id, str) else {},
        )

    def tool(self, item_id, name="", *, title="", status="running", detail="", output=""):
        if not isinstance(item_id, str) or not item_id:
            return None
        previous = self.tools.pop(item_id, None)
        if previous:
            name, previous_title, started = previous
            title = title or previous_title
        else:
            started = time.monotonic()
        title = title or name or "DSH 工具"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            name = ""
        if status == "running":
            self.tools[item_id] = (name, title, started)
        kind = _claude_tool_kind(name) if name else "mcp"
        return RuntimeEvent(
            "step",
            summarize_step(
                kind,
                {"id": item_id, "title": title, "detail": detail, "output": output},
                status=status,
                workdir=self.workdir,
                duration_ms=int((time.monotonic() - started) * 1000)
                if previous
                else None,
            ),
            _tool_step_meta(name) if name else {},
        )


async def _frame_or_steer(proc, turn, cancel, steer):
    async def read():
        return await read_jsonl(
            proc,
            cancel,
            turn.idle_timeout,
            turn.on_idle,
            is_idle_paused=turn.is_idle_paused,
            allow_eof=True,
        )

    if steer is None:
        return await read(), False
    reading = asyncio.create_task(read())
    steering = asyncio.create_task(steer.wait())
    try:
        await asyncio.wait((reading, steering), return_when=asyncio.FIRST_COMPLETED)
        if cancel and cancel.is_set():
            raise asyncio.CancelledError
        if reading.done():
            return reading.result(), False
        steer.clear()
        return None, True
    finally:
        reading.cancel()
        steering.cancel()
        await asyncio.gather(reading, steering, return_exceptions=True)


class DshAdapter:
    name = "dsh"
    supports_mcp = True
    observes_native_web = True
    native_web_search = False
    probe_health = staticmethod(dsh_config.probe_health)
    supports_auxiliary_cli = True

    def is_configured(self) -> bool:
        # Routing is synchronous and hot. The full probe runs when a turn starts
        # or the auth endpoint is queried; it must not block unrelated chats.
        return bool(dsh_config.binary() and dsh_config.credentials()[0])

    async def stream(self, turn: RuntimeTurn, cancel_event=None):
        from backend.runtime.adapters.dsh_acp import stream_acp

        health = await self.probe_health()
        if not health.available:
            raise RuntimeFailure(health.detail)
        worker_profile = dsh_config.dsh_catalog.options().get(
            "worker_profile", "headless"
        )
        use_acp = not turn.isolated_auxiliary and (turn.main_session or worker_profile == "acp")
        current = turn
        async with turn.timeout_context():
            while True:
                try:
                    mode = stream_acp if use_acp else _stream_headless
                    async with aclosing(mode(current, cancel_event)) as events:
                        async for event in events:
                            yield event
                    return
                except AcpUnavailable:
                    if turn.main_session or not use_acp:
                        raise
                    use_acp = False
                except ResumeRejected:
                    if current.require_session or not current.session_id:
                        raise
                    current = replace(
                        current,
                        session_id="",
                        messages=[
                            {
                                "role": "user",
                                "content": current.fallback_prompt or current.user_text,
                            },
                        ],
                    )
                except OSError as exc:
                    raise failure(str(exc)) from None


async def _stream_headless(turn: RuntimeTurn, cancel):
    await asyncio.to_thread(dsh_config.verify_profile, "headless")
    if turn.images:
        raise RuntimeFailure("DSH Headless 仅支持文本输入")
    control = turn.control
    sid, prompt = turn.session_id, turn.user_text
    message_id = control.initial_message_id if control else None
    mode = dsh_config.permission_mode(turn)
    total_tokens = 0
    steered_restart = False
    with dsh_config.temporary_patch(dsh_config.patch(turn, "headless")) as path:
        while True:
            args = [
                dsh_config.binary(),
                "--profile",
                "headless",
                "--patch",
                path,
                "--json",
                "--permission-mode",
                mode,
                "--approval-policy",
                "never",
            ]
            if sid:
                args.extend(("--session-id", sid))
            args.append("-")
            projection = Projection(turn.workdir)
            next_message = None
            final = None
            version_usage = {}
            usage_seen = False
            context_tokens = None
            last_step_input = None
            opened = False
            resume_error = False
            async with managed_process(
                args, turn.workdir, dsh_config.env(turn), capture_stderr=True
            ) as proc:
                try:
                    proc.stdin.write(prompt.encode())
                    await wait_or_cancel(proc.stdin.drain(), cancel)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    proc.stdin.close()
                while True:
                    frame, steered = await _frame_or_steer(
                        proc,
                        turn,
                        cancel,
                        control.steer_event if control and opened else None,
                    )
                    if steered:
                        next_message = await control.pop_next()
                        if next_message:
                            break
                        continue
                    if frame is None:
                        break
                    kind = frame.get("type")
                    if kind == "session":
                        found = text_value(
                            frame.get("sessionId"),
                            frame.get("session_id"),
                            frame.get("id"),
                        )
                        if found:
                            resumed = bool(sid)
                            sid, opened = found, True
                            yield RuntimeEvent("session", sid, {"resumed": resumed})
                    elif kind == "text":
                        chunk = text_value(
                            frame.get("text"), frame.get("delta"), frame.get("content")
                        )
                        if chunk:
                            yield projection.delta(chunk)
                    elif kind == "thinking":
                        yield RuntimeEvent("progress", "正在深度思考…")
                    elif kind in ("tool_call", "tool_result"):
                        starting = kind == "tool_call"
                        item_id = text_value(
                            frame.get("callId"),
                            frame.get("tool_call_id"),
                            frame.get("id"),
                        )
                        step = projection.tool(
                            item_id,
                            text_value(frame.get("tool"), frame.get("name")),
                            status=(
                                "running"
                                if starting
                                else "failed"
                                if frame.get("error") or frame.get("status") == "error"
                                else "done"
                            ),
                            detail=json.dumps(
                                frame.get("input") or frame.get("arguments") or {},
                                ensure_ascii=False,
                            )
                            if starting
                            else "",
                            output=text_value(frame.get("result"), frame.get("output"))
                            if not starting
                            else "",
                        )
                        if step:
                            yield step
                    elif kind in ("usage", "status", "final"):
                        sample = usage(
                            frame.get("usage") or (frame if kind == "usage" else {})
                        )
                        used = frame.get("used")
                        if type(used) is int and used >= 0:
                            context_tokens = used
                        if sample:
                            usage_seen = True
                            if kind != "final" and "input_tokens" in sample:
                                last_step_input = sample["input_tokens"]
                        if kind == "final":
                            final = frame
                            if sample:
                                version_usage = sample
                        else:
                            for field, amount in sample.items():
                                version_usage[field] = (
                                    version_usage.get(field, 0) + amount
                                )
                    elif kind == "error":
                        detail = json.dumps(frame, ensure_ascii=False)
                        if sid and not opened and _resume_rejected(detail):
                            resume_error = True
                            break
                        raise failure(detail)
                if not next_message and not resume_error:
                    code = await wait_or_cancel(proc.wait(), cancel)
                    stderr = bytes(getattr(proc, "stderr_tail", b"")).decode(
                        errors="replace"
                    )
                    reason = record(final).get("reason")
                    detail = stderr + json.dumps(reason, ensure_ascii=False)
                    if sid and not opened and _resume_rejected(detail):
                        resume_error = True
                    elif code or str(record(reason).get("kind") or "").lower() == "error":
                        raise failure(
                            detail, f"DSH Headless 执行失败（退出码 {code}）",
                        )
                    if final is None and not resume_error:
                        raise RuntimeFailure("DSH Headless 流缺少 final 事件")
            if resume_error:
                if steered_restart:
                    sid = ""
                    steered_restart = False
                    continue
                raise ResumeRejected("DSH 无法恢复该会话")
            streamed = "".join(projection.chunks)
            answer = (
                text_value(
                    record(final).get("text"),
                    record(final).get("result"),
                    record(final).get("content"),
                )
                or streamed
            )
            if not next_message and not answer.strip():
                raise RuntimeFailure("dsh CLI 输出为空")
            if answer != streamed:
                if answer.startswith(streamed):
                    yield RuntimeEvent("delta", answer[len(streamed) :])
                else:
                    yield RuntimeEvent("replace_text", answer)
            if usage_seen or context_tokens is not None:
                total_tokens += version_usage.get(
                    "total_tokens", version_usage.get("input_tokens", 0) + version_usage.get("output_tokens", 0)
                )
                yield RuntimeEvent(
                    "usage",
                    total_tokens,
                    dict(version_usage, context_tokens=(
                        context_tokens if context_tokens is not None else
                        last_step_input if last_step_input is not None else version_usage.get("input_tokens")
                    )),
                )
            if control is not None:
                await control.complete_turn(message_id, answer, "done")
                next_message = next_message or await control.pop_next()
            if not next_message:
                yield RuntimeEvent("done")
                return
            if control.on_message_started:
                await control.on_message_started(next_message)
            yield RuntimeEvent(
                "turn_boundary", next_message.id, {"mode": next_message.mode}
            )
            message_id, prompt = next_message.id, next_message.content
            steered_restart = True
