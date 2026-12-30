import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from backend import app as web
from backend.agent import decisions
from backend.api.chat import ChatProgress, chat_lock, recover_chat_state
from backend.core import config, events, i18n, storage
from backend.knowledge import organizer
from backend.plugins.sdk import (
    CodexProfileSpec,
    ModelDescriptor,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderHealth,
)
from backend.runtime import copilot_catalog
from backend.runtime.adapters import RuntimeFailure, RuntimeHealth, codex, copilot
from backend.runtime.codex_profiles import HostCodexProfileFactory
from backend.runtime.provider_registry import RegisteredProvider, registry
from backend.safety.broker import get_approval_broker
from backend.safety.policy import get_safety_context

PNG = b"\x89PNG\r\n\x1a\nsample"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "FAST", "vision")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(web, "selection", lambda: ("deepseek", ""))
    monkeypatch.setattr(web.subtasks, "routes", lambda: {
        "codex": ["default"], "agy": ["default"], "claude": ["default"],
    })
    monkeypatch.setattr(web.compaction, "maybe_auto_compact", lambda **_: None)
    monkeypatch.setattr(organizer, "submit", lambda _: None)
    monkeypatch.setattr(web.app.state, "chat_scheduler", None, raising=False)
    monkeypatch.setattr(web.app.state, "chat_execution", None, raising=False)
    storage.init()


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url="http://localhost")


async def send(http, content, provider="deepseek", **extra):
    res = await http.post("/api/chat/send", json={"text": content, "provider": provider, **extra})
    assert res.status_code == 200, res.text
    return res.json()


async def image(http, provider, *, text=""):
    res = await http.post(
        "/api/chat/upload", data={"provider": provider, "text": text}, files={"file": ("image.png", PNG, "image/png")}
    )
    assert res.status_code == 200, res.text
    return res.json()


def turns():
    with storage.database() as db:
        return [dict(row) for row in db.execute("SELECT * FROM messages ORDER BY id")]


async def until(check):
    async with asyncio.timeout(4):
        while not check():  # noqa: ASYNC110 - check polls committed SQLite state.
            await asyncio.sleep(0.01)


async def finished():
    await until(lambda: all(turn["steer_status"] not in ("queued", "running") for turn in turns()))
    await until(lambda: web.app.state.chat_execution is None)


def final(reply):
    return {"finish": {"reply": reply, "tool_calls": []}}


def enable_coalescing():
    web.get_chat_scheduler(web.app).coalesce = True


def test_dsh_main_chat_installs_steer_hook(home, monkeypatch):
    enable_coalescing()
    from backend.runtime.adapters import dsh_config

    hooks = []
    monkeypatch.setattr(dsh_config, "health", lambda **kwargs: RuntimeHealth(True, "ready", "ready"))
    monkeypatch.setattr(web.subtasks, "routes", lambda: {"dsh": ["deepseek-chat"]})

    def run(turn, prompt, provider, model, **kwargs):
        hooks.append(turn["_execution"].steer_hook)
        yield final("好。")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            await send(http, "你好", "dsh")
            await finished()

    asyncio.run(verify())
    assert len(hooks) == 1 and hooks[0] is not None


def register_route(monkeypatch, kind, *, runner=None, provider_vision=False, model_vision=False):
    pid = "gateway"
    descriptor = ProviderDescriptor(pid, "Gateway", capabilities=ProviderCapabilities(
        execution_kind=kind, supports_vision=provider_vision,
    ))
    # Like legacy discovery, pass supports_vision in the sixth positional slot.
    model = ModelDescriptor("sample", "Sample", (), None, None, model_vision)
    monkeypatch.setitem(registry._entries, pid, RegisteredProvider(
        "example-plugin", descriptor, None, SimpleNamespace(inner=runner) if runner else None,
        (model,), ProviderHealth(True, "ready"), model_by_id={model.id: model},
    ))
    return pid


def profile_runner(tmp_path, modalities):
    catalog = tmp_path / "source-models.json"
    catalog.write_text(json.dumps({"models": [{"slug": "sample", "input_modalities": modalities}]}))
    return HostCodexProfileFactory(tmp_path, "example-plugin").create_adapter(
        CodexProfileSpec("gateway", "Gateway", "https://example.com/v1",
                         model_catalog_path=catalog, default_model="sample")
    )


@pytest.mark.parametrize("route,vision,with_text", [
    ("profile", True, True),
    ("profile", True, False),
    ("profile", False, True),
    ("profile", False, False),
    ("copilot", True, False),
    ("copilot", False, True),
    ("copilot", False, False),
    ("api-model", True, True),
    ("api-provider", True, True),
    ("api-none", False, True),
])
def test_idle_upload_uses_model_vision_and_only_adds_hints_on_downgrade(
    home, monkeypatch, tmp_path, route, vision, with_text,
):
    if route == "copilot":
        provider = route
        monkeypatch.setattr(web.subtasks, "routes", lambda: {"copilot": ["sample"]})
        monkeypatch.setattr(copilot_catalog, "_CACHED_META", {"sample": {"supports_vision": vision}})
    elif route == "profile":
        runner = profile_runner(tmp_path, ["text", "image"] if vision else ["text"])
        provider = register_route(monkeypatch, "codex_profile", runner=runner, provider_vision=not vision)
    else:
        provider = register_route(monkeypatch, "api", provider_vision=route == "api-provider",
                                  model_vision=route == "api-model")
    assert registry.supports_vision(provider, "sample") is vision
    if route == "api-model":
        assert not registry.supports_vision(provider, "unlisted")
    calls = []
    text = "这是什么？" if with_text else ""

    def run(turn, prompt, provider, model, *, images):
        assert turn["content"] == turn["_batch_request"] == turn["_batch_prompt"] == text
        calls.append((provider, model, prompt, images))
        yield final("已回复。")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            assert (await image(http, provider, text=text))["status"] == "started"
            await finished()

    asyncio.run(verify())
    (turn,) = turns()
    assert turn["content"] == text
    assert ("无法读取图片" in turn["reply"]) is not vision
    if vision:
        assert calls == [(provider, "sample", text, [("image/png", PNG)])]
    elif with_text:
        ((target, model, prompt, images),) = calls
        assert (target, model, images) == (provider, "sample", ())
        with storage.database() as db:
            path = db.execute("SELECT file_path FROM attachments").fetchone()[0]
        assert Path(path).read_bytes() == PNG
        assert prompt.startswith(text + "\n\n")
        assert f"［附件：image.png，路径：{path}（当前模型不支持直接看图，图片未直传）］" in prompt
        assert "获准的本机图片读取工具" in prompt
    else:
        assert calls == []


@pytest.mark.parametrize("accepted", [True, False])
def test_copilot_main_chat_steered_image_is_not_replayed_after_disconnect(home, monkeypatch, accepted):
    enable_coalescing()
    storage.set_settings({"ui_locale": "en", "reply_language": "en"})
    monkeypatch.setattr(web.subtasks, "routes", lambda: {"copilot": ["auto"]})
    active, release = threading.Event(), threading.Event()
    calls = []

    def run(turn, prompt, provider, model, **kwargs):
        calls.append(prompt)
        hook = turn["_execution"].steer_hook
        active.set()
        assert release.wait(4)
        pending, = hook.peek_pending()
        assert pending.images == [("image/png", PNG)] and pending.image_hints
        if accepted:
            hook.commit_claimed([pending.id])
            yield final("Image received.")
        else:
            hook.mark_indeterminate([pending.id])
            raise copilot.CopilotIndeterminateTurn("chat.unconfirmed_turn")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            await send(http, "Look at the next attachment.", "copilot")
            try:
                await until(active.is_set)
                assert (await image(http, "copilot"))["status"] == "queued"
            finally:
                release.set()
            await finished()

    asyncio.run(verify())
    first, second = turns()
    assert calls == ["Look at the next attachment."]
    if accepted:
        assert first["merged_into_id"] == second["id"] and second["reply"] == "Image received."
    else:
        assert not first["merged_into_id"] and second["context_kind"] == "interrupted"
        assert second["turn_outcome"] == "blocked"
        assert first["reply"] == second["reply"] == i18n.t("chat.unconfirmed_turn", "en")


@pytest.mark.parametrize("provider", ["deepseek", "ollama", "gateway"])
@pytest.mark.parametrize("with_image", [False, True])
def test_tool_batch_steer_and_image_fallback(home, monkeypatch, provider, with_image):
    enable_coalescing()
    if provider == "gateway":
        register_route(monkeypatch, "api")
    tool_started = threading.Event()
    release = threading.Event()
    rounds = []

    def stream(name, model, messages, tools, *args, **kwargs):
        rounds.append(([dict(message) for message in messages], {
            tool["function"]["name"] for tool in tools or []
        }, kwargs["images"]))
        if len(rounds) == 1:
            tool = "manage_behavior"  # Available in both tool sets.
            yield {"round_end": {"content": "", "tool_calls": [
                {"id": "check", "function": {"name": tool, "arguments": "{}"}},
            ]}}
        else:
            yield {"round_end": {"content": f"答复 {len(rounds)}", "tool_calls": []}}

    def execute(*args):
        tool_started.set()
        assert release.wait(4)
        return True, {"found": "已查数据"}, "查询完成", None

    monkeypatch.setattr(web.agent.runtime_chat, "stream_round", stream)
    monkeypatch.setattr(web.agent, "execute_tool", execute)

    async def run():
        async with client() as http:
            first = await send(http, "聊聊天", provider)
            try:
                await until(tool_started.is_set)
                second = await (image(http, provider) if with_image else send(http, "顺便帮我加个明天待办", provider))
                assert second["status"] == second["turn"]["steer_status"] == "queued"
                assert turns()[1]["id"] == second["turn"]["id"]
            finally:
                release.set()
            await finished()
        one, two = turns()
        if with_image:
            assert [one["steer_status"], two["steer_status"]] == ["done", "done"]
            assert len(rounds) == (3 if provider == "ollama" else 2)
            if provider == "ollama":
                assert rounds[-1][2] == [("image/png", PNG)]
            else:
                assert "无法读取图片" in two["reply"]
        else:
            assert len(rounds) == 2
            assert [m["role"] for m in rounds[1][0][-3:]] == ["assistant", "tool", "user"]
            assert "已查数据" in rounds[1][0][-2]["content"]
            assert rounds[1][0][-1]["content"] == "顺便帮我加个明天待办"
            if provider == "deepseek":
                assert "manage_todo" not in rounds[0][1]
                assert "manage_todo" in rounds[1][1]
            assert one["id"] == first["turn"]["id"]
            assert (one["steer_status"], one["merged_into_id"], one["reply"]) == ("merged", two["id"], "")
            assert (two["steer_status"], two["reply"]) == ("done", "答复 2")

    asyncio.run(run())


@pytest.mark.parametrize("mode", [
    "queued_text", "queued_image", "queued_plugin_image", "accepted", "plugin", "plugin_image", "image",
    "rejected", "timeout", "final",
])
def test_native_codex_steer_and_fallback(home, monkeypatch, tmp_path, mode):
    queued = mode.startswith("queued_")
    with_image = mode.endswith("image")
    if not queued:
        enable_coalescing()
    if "plugin" in mode:
        runtime = profile_runner(tmp_path, ["text", "image"])
        provider = register_route(monkeypatch, "codex_profile", runner=runtime)
    else:
        runtime = codex.CodexAppServerAdapter()
        provider = "codex"
    active = threading.Event()
    finishing = threading.Event()
    methods = []
    threads = []

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield object()

    class Rpc:
        def __init__(self):
            self.phase = 0
            self.number = len(threads) + 1
            threads.append(self)

        async def request(self, method, params, **kwargs):
            methods.append((method, params))
            if method in ("thread/start", "thread/resume"):
                return {"thread": {"id": "e212012d-c0be-475c-993c-527a847f5e09"}}
            if method == "turn/start":
                return {"turn": {"id": "t1"}}
            assert method == "turn/steer"
            assert not queued, "default chat must never steer a running turn"
            if mode == "rejected":
                finishing.set()
                raise RuntimeFailure("turn/steer failed: no active turn to steer")
            if mode == "timeout":
                finishing.set()
                raise TimeoutError
            finishing.set()
            return {"turnId": "t1"}

        async def next_notification(self, cancel):
            if self.number == 1 and self.phase == 0:
                self.phase += 1
                if mode == "final":
                    return self.delta("前半", "final_answer", "answer")
                return self.delta("前序说明", "commentary", "aside")
            if self.number == 1:
                active.set()
                while not finishing.is_set():  # noqa: ASYNC110 - mock RPC and test run on different loops.
                    await asyncio.sleep(0.01)
                if queued and self.phase == 1:
                    self.phase = 2
                    return self.delta("前半", "final_answer", "answer")
            if self.phase < 3:
                self.phase = 3
                return self.delta("最终答复", "final_answer", "answer")
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

        @staticmethod
        def delta(text, phase, item):
            return {"method": "item/agentMessage/delta", "params": {
                "itemId": item, "delta": text, "phase": phase,
            }}

    async def initialize(*args):
        return Rpc(), False

    monkeypatch.setattr(config, "CODEX_BIN", "codex-fake")
    monkeypatch.setattr(runtime, "is_configured", lambda: True)
    monkeypatch.setattr(runtime, "_initialize", initialize)
    monkeypatch.setattr(codex, "managed_process", process)
    monkeypatch.setattr(web.agent.runtime_chat.cli_chat, "get_adapter", lambda _: runtime)

    async def run():
        subscriber = events.subscribe()
        try:
            async with client() as http:
                first = await send(http, "原始请求", provider)
                await until(active.is_set)
                pending = await (
                    image(http, provider) if with_image
                    else send(http, "追加要求", provider)
                )
                assert pending["status"] == pending["turn"]["steer_status"] == "queued"
                if queued:
                    snapshot = (await http.get("/api/messages")).json()
                    assert snapshot["generating_message_id"] == first["turn"]["id"]
                    assert [item["steer_status"] for item in snapshot["messages"]] == ["running", "queued"]
                    assert web.app.state.chat_execution.steer_hook is None
                if queued or mode == "final":
                    finishing.set()
                await finished()
            steer = [params for method, params in methods if method == "turn/steer"]
            one, two = turns()
            if queued:
                assert not steer
                assert [one["merged_into_id"], two["merged_into_id"]] == [None, None]
                assert (one["steer_status"], one["reply"]) == ("done", "前半最终答复")
                assert len(threads) == 2
                starts = [params for method, params in methods if method == "turn/start"]
                assert len(starts) == 2 and starts[0]["threadId"] == starts[1]["threadId"]
                assert [method for method, _ in methods if method.startswith("thread/")] == [
                    "thread/start", "thread/resume",
                ]
                assert not any(item["type"] == "image" for item in starts[0]["input"])
                if with_image:
                    assert [item["url"] for item in starts[1]["input"] if item["type"] == "image"] == [
                        "data:image/png;base64,iVBORw0KGgpzYW1wbGU="
                    ]
                    assert pending["turn"]["attachments"][0]["name"] == "image.png"
                else:
                    assert any("追加要求" in item.get("text", "") for item in starts[1]["input"])
                # The scheduler clears chat_execution before the event loop delivers chat_done.
                frames = []
                queue = subscriber[1]
                async with asyncio.timeout(4):
                    while True:
                        frame = await queue.get()
                        frames.append(frame)
                        if frame["type"] == "chat_done" and frame["id"] == two["id"]:
                            break
                frames.extend(queue.get_nowait() for _ in range(queue.qsize()))
                assert not any(frame["type"] == "chat_steered" for frame in frames)
                assert [(frame["type"], frame["id"]) for frame in frames
                        if frame["type"] in ("chat_started", "chat_done")] == [
                    ("chat_started", one["id"]), ("chat_done", one["id"]),
                    ("chat_started", two["id"]), ("chat_done", two["id"]),
                ]
            elif mode in ("accepted", "image", "plugin", "plugin_image"):
                expected = [{"type": "text", "text": "追加要求", "text_elements": []}]
                if with_image:
                    expected[0]["text"] = ""
                    expected.append({"type": "image", "url": "data:image/png;base64,iVBORw0KGgpzYW1wbGU="})
                assert steer == [{
                    "threadId": "e212012d-c0be-475c-993c-527a847f5e09", "expectedTurnId": "t1", "input": expected,
                }]
                assert one["steer_status"] == "merged"
                assert one["merged_into_id"] == two["id"]
                assert len(threads) == 1
                notifications = []
                while not subscriber[1].empty():
                    notifications.append(subscriber[1].get_nowait())
                event = next(event for event in notifications if event["type"] == "chat_steered")
                assert (event["from_id"], event["to_id"]) == (first["turn"]["id"], pending["turn"]["id"])
            else:
                assert len(steer) == int(mode != "final")
                assert len(threads) == 2
                assert one["steer_status"] == "done"
                assert one["reply"] == ("前半最终答复" if mode == "final" else "最终答复")
            assert two["steer_status"] == "done"
            assert two["reply"] == "最终答复"
        finally:
            finishing.set()
            events.unsubscribe(subscriber)

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_fifo_and_concurrent_admission(home, monkeypatch, provider):
    running = threading.Event()
    release = threading.Event()
    prompts = []

    def run(turn, prompt, provider, model, **kwargs):
        prompts.append((provider, prompt))
        if len(prompts) == 1:
            running.set()
            assert release.wait(4)
        yield final("已处理：" + prompt)

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            await send(http, "一", provider)
            try:
                await until(running.is_set)
                queued = [await send(http, text, provider) for text in ("二", "三")]
                assert all(item["status"] == "queued" for item in queued)
                more = [asyncio.create_task(send(http, f"并发{i}", provider)) for i in range(5)]
            finally:
                release.set()
            await asyncio.gather(*more)
            await finished()
            assert prompts == [(provider, turn["content"]) for turn in turns()]
            assert len(prompts) == 8
            for turn in turns():
                assert turn["steer_status"] == "done"
                assert turn["merged_into_id"] is None
                assert turn["reply"] == "已处理：" + turn["content"]

    asyncio.run(verify())


def test_fifo_provider_and_decision_isolation(home, monkeypatch):
    running = threading.Event()
    release = threading.Event()
    attempts = []
    card, _ = decisions.normalize_decision({"question": "继续吗？", "options": ["继续", "暂停"]})
    with storage.database() as db:
        card_id = db.execute(
            "INSERT INTO messages(content,reply,decision,created_at,archived) VALUES('','选择',?,datetime('now'),0)",
            (json.dumps(card),),
        ).lastrowid

    def run(turn, prompt, provider, model, **kwargs):
        execution = turn["_execution"]
        attempts.append((provider, prompt))
        if len(attempts) == 1:
            running.set()
            assert release.wait(4)
        assert execution.steer_hook is None
        yield final("好。")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        decision = {"message_id": card_id, "mode": "option", "answers": [
            {"question_id": "q1", "mode": "option", "option_id": "o1"},
        ]}
        async with client() as http:
            await send(http, "开始")
            try:
                await until(running.is_set)
                await send(http, "换模型", "claude")
                await send(http, "继续", decision_reply=decision)
                duplicate = await http.post("/api/chat/send", json={"text": "继续", "decision_reply": decision})
                assert duplicate.status_code == 409
                await send(http, "再聊")
            finally:
                release.set()
            await finished()
        assert attempts == [("deepseek", "开始"), ("claude", "换模型"), ("deepseek", "继续"), ("deepseek", "再聊")]
        assert len(turns()) == 5

    asyncio.run(verify())


def test_continuation_holds_queue_and_user_goes_first(home, monkeypatch):
    active = threading.Event()
    release = threading.Event()
    seen = []

    def run(turn, prompt, provider, model, **kwargs):
        if "_continuation_context" in turn:
            seen.append("continuation")
            assert "_execution" not in turn
            active.set()
            assert release.wait(4)
        else:
            seen.append(prompt)
        yield final("完成。")

    monkeypatch.setattr(web.agent, "run_turn", run)
    monkeypatch.setattr(web.continuations, "finish_delivery", lambda plan, mid, error, **_: turns()[0])

    async def verify():
        with storage.database() as db:
            mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('续跑','',datetime('now'),0)").lastrowid
            continuation = storage.fetch_turn(db, mid)
            continuation["_continuation_context"] = {}
        lock = chat_lock(web.app)
        await lock.acquire()
        web.start_continuation_chat(web.app, lock, 1, continuation)
        try:
            await until(active.is_set)
            async with client() as http:
                queued = await send(http, "用户优先")
                assert queued["status"] == "queued"
        finally:
            release.set()
        await finished()
        assert seen == ["continuation", "用户优先"]

    asyncio.run(verify())


def test_approval_wait_blocks_claim_and_migrates_associations(home, monkeypatch):
    enable_coalescing()
    active = threading.Event()
    release = threading.Event()
    checked = threading.Event()
    waiting = threading.Event()
    waiting.set()
    monkeypatch.setattr(get_approval_broker(), "is_waiting_for_message", lambda _: waiting.is_set())

    def run(turn, prompt, provider, model, **kwargs):
        execution = turn["_execution"]
        with storage.database() as db:
            mid = turn["id"]
            db.execute(
                """INSERT INTO approvals(id,scope_type,message_id,adapter,risk_level,category,tool_name,
                   action_summary,command_preview,rule_id,fingerprint,session_key,status,created_at,expires_at)
                   VALUES('approval','main_chat',?,'codex','L2','test','test','test','','test','f','main',
                   'approved',datetime('now'),datetime('now'))""",
                (mid,),
            )
            db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at)
                   VALUES(?,'task','task','codex','default',datetime('now'))""",
                (mid,),
            )
        storage.append_message_ui_card(mid, {"plugin_id": "plugin", "view_id": "view"})
        active.set()
        assert release.wait(4)
        assert execution.steer_hook.peek_pending() == []
        waiting.clear()
        claimed = execution.steer_hook.claim()
        assert len(claimed) == 1
        assert get_safety_context().message_id == claimed[0].id
        checked.set()
        yield final("合并。")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            await send(http, "检查")
            try:
                await until(active.is_set)
                pending = await send(http, "等审批后继续")
                assert pending["status"] == "queued"
            finally:
                release.set()
            await finished()
        assert checked.is_set()
        target = pending["turn"]["id"]
        with storage.database() as db:
            assert db.execute("SELECT message_id FROM approvals").fetchone()[0] == target
            assert db.execute("SELECT anchor_message_id FROM subtasks").fetchone()[0] == target
        assert turns()[0]["ui_cards"] is None
        assert json.loads(turns()[1]["ui_cards"])[0]["view_id"] == "view"

    asyncio.run(verify())


def test_chat_progress_deduplicates_status_and_preserves_done_under_pressure():
    async def verify():
        subscriber = events.subscribe()
        try:
            queue = subscriber[1]
            assert queue.maxsize == 256
            live = ChatProgress(1)
            for _ in range(300):
                live.set_status("核对中")
            await asyncio.sleep(0)
            assert queue.qsize() == 1 and queue.get_nowait()["type"] == "chat_status"
            assert live.snapshot() == {"generating_message_id": 1, "generating_status": "核对中"}
            live.reset(2)
            assert live.snapshot() == {"generating_message_id": 2, "generating_status": ""}
            for _ in range(240):
                events.publish("message", 1)
            for _ in range(300):
                events.publish("chat_status", 1)
            events.publish("chat_done", 1)
            await asyncio.sleep(0)
            types = [queue.get_nowait()["type"] for _ in range(queue.qsize())]
            assert types == ["message"] * 240 + ["chat_done"]
        finally:
            events.unsubscribe(subscriber)

    asyncio.run(verify())


def test_live_snapshot_restart_and_context_roles(home, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def run(turn, prompt, provider, model, **kwargs):
        if prompt == "流式":
            yield {"status": "核对中"}
            yield {"delta": "可恢复的前缀", "live": True}
            started.set()
            assert release.wait(4)
        yield final("已完成。")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with client() as http:
            subscriber = events.subscribe()
            try:
                first = await send(http, "流式")
                try:
                    await until(started.is_set)
                    snapshot = (await http.get("/api/messages")).json()
                    assert snapshot["generating_message_id"] == first["turn"]["id"]
                    assert snapshot["generating_status"] == "核对中"
                    assert snapshot["messages"][-1]["reply"] == ""
                    assert "generating_reply" not in snapshot
                finally:
                    release.set()
                await finished()
                await asyncio.sleep(0)
                queue = subscriber[1]
                frames = [queue.get_nowait() for _ in range(queue.qsize())]
                assert not any(frame["type"] == "chat_delta" for frame in frames)
                assert next(frame["turn"]["reply"] for frame in frames if frame["type"] == "chat_done") == "已完成。"
            finally:
                events.unsubscribe(subscriber)
        with storage.database() as db:
            db.executemany(
                "INSERT INTO messages(content,reply,created_at,steer_status,archived) VALUES(?,'',datetime('now'),?,0)",
                [("中断", "running"), ("待恢复", "queued")],
            )
        recover_chat_state()
        web.get_chat_scheduler(web.app).kick()
        await finished()
        assert [turn["reply"] for turn in turns()][-2:] == ["服务重启，回复已中断。", "已完成。"]

    asyncio.run(verify())

    with storage.database() as db:
        db.execute("DELETE FROM search")
        db.execute("DELETE FROM messages")
        db.executemany(
            "INSERT INTO messages(content,reply,created_at,steer_status,archived) VALUES(?,?,datetime('now'),?,0)",
            [("U1", "", "merged"), ("U2", "A2", "done"), ("排队", "", "queued")],
        )
        context = storage.context_messages(db, "提示", "U3", None)
    assert [(item["role"], item["content"]) for item in context[1:]] == [
        ("user", "U1\n\nU2"), ("assistant", "A2"), ("user", "U3"),
    ]
