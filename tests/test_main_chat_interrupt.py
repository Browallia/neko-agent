import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from backend import app as web
from backend.agent import cli_chat, runtime_chat
from backend.core import config, events, storage
from backend.runtime.adapters import RuntimeEvent
from backend.runtime.adapters import openai_compat
from backend.runtime.adapters.codex import CodexAppServerAdapter
from backend.safety.broker import get_approval_broker
from backend.safety.policy import PolicyDecision
from test_main_chat_queue import client, next_event, queue_home, send  # noqa: F401


async def interrupt(http, mid, *, reason="stop", mode="safe_point"):
    result = await http.post(f"/api/chat/{mid}/cancel", params={"mode": mode, "reason": reason})
    assert result.status_code == 200
    return result.json()


def test_deepseek_interrupt_closes_idle_http_stream_preserves_long_reply_and_drains_queue(queue_home, monkeypatch):
    original_client = httpx.AsyncClient
    closed = threading.Event()
    requests = []
    prose = "当前只生成了一半。" * 1000

    class ModelStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunk = {
                "content": prose,
                "tool_calls": [{"index": 0, "id": "never", "function": {
                    "name": "dispatch_subtask", "arguments": '{"partial":',
                }}],
            }
            yield f"data: {json.dumps({'choices': [{'delta': chunk}]})}\n\n".encode()
            await asyncio.Future()

        async def aclose(self):
            closed.set()

    async def handle(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, stream=ModelStream())
        return httpx.Response(200, content=(
            'data: {"choices":[{"delta":{"content":"已转向新消息"},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ).encode())

    def model_client(**kwargs):
        return original_client(transport=httpx.MockTransport(handle), **kwargs)

    # Only the model requests use the fake upstream.
    monkeypatch.setattr(openai_compat, "httpx", type("ModelHTTP", (), {"AsyncClient": staticmethod(model_client)}))
    adapter = openai_compat.OpenAICompatAdapter(url="https://model.invalid/chat/completions")
    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: adapter)
    monkeypatch.setattr(web.reply_sanitizer, "should_archive_main_reply", lambda _: True)
    reports = []
    monkeypatch.setattr(web.reply_sanitizer, "save_main_report", lambda mid, _: reports.append(mid) or "report.md")

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "请先分析", provider="deepseek")
                mid = first["id"]
                await next_event(subscriber, "chat_started", mid)
                delta = await next_event(subscriber, "chat_delta", mid)
                assert delta["delta"] == prose
                second = await send(http, "改问另一个问题", provider="deepseek")
                result = await interrupt(http, mid, reason="steer")
                assert result == {"ok": True, "supports_safe_interrupt": True, "waiting_for_tool": False}
                stopped = await next_event(subscriber, "chat_done", mid)
                assert stopped["stopped"] and stopped["turn"]["reply"].startswith(prose)
                assert "已于安全点停止" in stopped["turn"]["reply"]
                assert stopped["turn"]["tool_calls"] == []
                assert stopped["turn"]["report_path"] is None
                assert closed.is_set()
                await next_event(subscriber, "chat_done", second["id"])
                assert reports == [second["id"]]
        finally:
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())
    assert len(requests) == 2


@pytest.mark.parametrize(("active_tool", "acknowledge"), [(False, True), (True, True), (False, False)])
def test_codex_interrupt_waits_for_native_tool_drains_mcp_and_reuses_thread(queue_home, monkeypatch, active_tool, acknowledge):
    session_id = "4a223511-0167-4793-934b-3ff34ace1418"
    finishes_tool = threading.Event()
    handled_tool = threading.Event()
    requests = []
    interrupted = []

    def packet(method, **params):
        return {"method": method, "params": {"threadId": session_id, "turnId": "turn-1", **params}}

    tool = {"id": "tool-1", "type": "mcpToolCall", "server": "neko_app", "tool": "dispatch_subtask"}

    class Rpc:
        def __init__(self, context_path):
            self.context_path = context_path
            self.frames = asyncio.Queue()

        async def request(self, method, params, **kwargs):
            requests.append((method, params))
            if method in ("thread/start", "thread/resume"):
                return {"thread": {"id": session_id}}
            assert method == "turn/start"
            if interrupted:
                self.frames.put_nowait(packet("item/agentMessage/delta", itemId="text", delta="下一轮", phase="final_answer"))
                self.frames.put_nowait(packet("turn/completed", turn={"status": "completed"}))
                return {"turn": {"id": "turn-1"}}
            if active_tool:
                self.frames.put_nowait(packet("item/started", item=tool))
            self.frames.put_nowait(packet("item/agentMessage/delta", itemId="text", delta="半截 Codex 回复", phase="final_answer"))
            return {"turn": {"id": "turn-1"}}

        async def send_request(self, method, params):
            assert method == "turn/interrupt"
            assert not active_tool or handled_tool.is_set()
            interrupted.append(params)
            if active_tool:
                # This write is observable only in the final MCP drain.
                path = Path(json.loads(self.context_path.read_text())["events_file"])
                path.write_text(json.dumps({
                    "id": "mcp-dispatch", "name": "dispatch_subtask", "ok": True,
                    "summary": "已派发后台任务 #42",
                }) + "\n")
            if acknowledge:
                self.frames.put_nowait(packet("turn/completed", turn={"status": "interrupted"}))
            return 3

        async def next_notification(self, cancel_event):
            if self.frames.empty() and active_tool and not handled_tool.is_set():
                while not finishes_tool.is_set():
                    await asyncio.sleep(0.01)
                handled_tool.set()
                return packet("item/completed", item={**tool, "status": "completed"})
            return await self.frames.get()

    @asynccontextmanager
    async def process(argv, *_args, **kwargs):
        yield next((queue_home / ".mcp_turns").glob("ctx-*.json"))

    async def initialize(self, proc, *_args):
        return Rpc(proc)

    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(config, "router_workspace", lambda: queue_home)
    monkeypatch.setattr(web.subtasks, "routes", lambda: {"codex": ["default"]})
    monkeypatch.setattr("backend.runtime.adapters.codex.managed_process", process)
    monkeypatch.setattr(CodexAppServerAdapter, "_initialize", initialize)
    if not acknowledge:
        monkeypatch.setattr("backend.runtime.adapters.codex.SAFE_INTERRUPT_TIMEOUT", 0.05)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "请分析", provider="codex")
                mid = first["id"]
                started = await next_event(subscriber, "chat_started", mid)
                assert started["supports_safe_interrupt"]
                await next_event(subscriber, "chat_delta", mid)
                result = await interrupt(http, mid, mode="force" if active_tool else "safe_point")
                assert result["waiting_for_tool"] is active_tool
                if active_tool:
                    assert not interrupted
                    assert storage.get_settings()["codex_main_thread_id"] == session_id
                    finishes_tool.set()
                done = await next_event(subscriber, "chat_done", mid)
                assert done["stopped"]
                assert done["turn"]["reply"].startswith("半截 Codex 回复")
                assert storage.get_settings()["codex_main_thread_id"] == (session_id if acknowledge else "")
                if active_tool:
                    assert done["turn"]["tool_calls"][0]["name"] == "dispatch_subtask"
                    with storage.database() as db:
                        history = storage.context_messages(db, "系统", "请继续", None)
                    _, _, incremental, _ = cli_chat._build_mcp_payload(history, incremental=True)
                    assert "已派发后台任务 #42" in incremental
                second = await send(http, "下一轮请求", provider="codex")
                result = await next_event(subscriber, "chat_done", second["id"])
                assert result["turn"]["reply"] == "下一轮"
        finally:
            finishes_tool.set()
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())
    assert interrupted == [{"threadId": session_id, "turnId": "turn-1"}]
    assert [method for method, _ in requests] == [
        "thread/start", "turn/start", "thread/resume" if acknowledge else "thread/start", "turn/start",
    ]


@pytest.mark.parametrize("awaiting_approval", [False, True])
def test_openai_tool_boundary_preserves_completed_dispatch_and_cancels_l2(queue_home, monkeypatch, awaiting_approval):
    release = threading.Event()
    executing = threading.Event()
    model_turns = []
    next_history = []
    dispatched = []

    def round_stream(provider, model, messages, tools, *args, **kwargs):
        model_turns.append(messages[-1]["content"])
        if len(model_turns) != 1:
            next_history.extend(messages)
            yield {"round_end": {"content": "处理新请求", "tool_calls": []}}
            return
        yield {"round_end": {"content": "", "tool_calls": [
            {"id": call, "function": {"name": "dispatch_subtask", "arguments": "{}"}}
            for call in ("first", "second")
        ]}}

    def execute(name, args, turn):
        executing.set()
        if awaiting_approval:
            grant = get_approval_broker().request_and_wait_sync(name, PolicyDecision(
                "L2", "test", "example", "等待测试确认", "测试操作", fingerprint="test-write",
            ), ttl_override=3)
            assert not grant.approved and grant.status == "cancelled"
            return False, {"ok": False}, "审批已取消", None
        assert release.wait(3)
        with storage.database() as db:
            tid = db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,status,created_at)
                   VALUES(?,'后台任务','后台任务','codex','default','queued',datetime('now'))""",
                (turn["id"],),
            ).lastrowid
        dispatched.append(tid)
        return True, {"ok": True}, f"已派发后台任务 #{tid}", None

    monkeypatch.setattr(runtime_chat, "stream_round", round_stream)
    monkeypatch.setattr(web.agent, "execute_tool", execute)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "请派发后台任务", provider="deepseek")
                mid = first["id"]
                assert await asyncio.to_thread(executing.wait, 2)
                second = await send(http, "继续处理新请求", provider="deepseek")
                if awaiting_approval:
                    approval = (await next_event(subscriber, "approval_required"))["approval"]
                result = await interrupt(http, mid)
                if awaiting_approval:
                    resolved = await next_event(subscriber, "approval_resolved")
                    assert resolved["approval"]["id"] == approval["id"]
                    assert resolved["approval"]["status"] == "cancelled"
                    rejected = await http.post(f"/api/approvals/{approval['id']}/resolve", json={"decision": "once"})
                    assert rejected.status_code == 409
                else:
                    assert result["waiting_for_tool"]
                    assert not scheduler.current.cancel_token.is_cancelled
                    assert dispatched == []
                release.set()
                done = await next_event(subscriber, "chat_done", mid)
                assert done["stopped"]
                assert len(done["turn"]["tool_calls"]) == 1
                assert done["turn"]["tool_calls"][0]["id"] == "first"
                await next_event(subscriber, "chat_done", second["id"])
        finally:
            release.set()
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())
    assert len(model_turns) == 2
    if awaiting_approval:
        assert dispatched == []
    else:
        assert len(dispatched) == 1
        assert any(
            f"已派发后台任务 #{dispatched[0]}" in item["content"]
            and "请勿重复执行相同写入或派活" in item["content"] for item in next_history
        )


@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_unsupported_runtimes_finish_normally_then_batch_queue(queue_home, monkeypatch, provider):
    release = threading.Event()
    prompts = []

    def run(turn, prompt, provider, model, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            yield {"delta": "当前输出", "live": True}
            assert release.wait(3)
        yield {"finish": {"reply": "已完成", "tool_calls": []}}

    monkeypatch.setattr(web.subtasks, "routes", lambda: {provider: ["default"]})
    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "当前", provider=provider)
                mid = first["id"]
                assert not (await next_event(subscriber, "chat_started", mid))["supports_safe_interrupt"]
                second = await send(http, "补充一", provider=provider)
                third = await send(http, "补充二", provider=provider)
                result = await interrupt(http, mid, reason="steer")
                assert not result["supports_safe_interrupt"]
                assert not scheduler.current.cancel_token.is_safe_interrupt_requested
                assert not scheduler.current.cancel_token.is_cancelled
                release.set()
                assert not (await next_event(subscriber, "chat_done", mid))["stopped"]
                assert (await next_event(subscriber, "chat_started", third["id"]))["merged_ids"] == [second["id"]]
                await next_event(subscriber, "chat_done", third["id"])
        finally:
            release.set()
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())
    assert len(prompts) == 2 and "补充一" in prompts[-1] and "补充二" in prompts[-1]
