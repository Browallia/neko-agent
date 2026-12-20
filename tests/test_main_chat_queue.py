import asyncio
import json
import threading

import httpx
import pytest

from backend import app as web
from backend.agent import decisions
from backend.api import chat_queue
from backend.core import config, events, storage
from backend.runtime import continuations

PNG = b"\x89PNG\r\n\x1a\nqueued-image"


@pytest.fixture
def queue_home(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "TOKEN", "queue-test")
    monkeypatch.setattr(web, "FAST", "test-model")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(web, "selection", lambda: ("auto", ""))
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "ollama")
    monkeypatch.setattr(web.compaction, "maybe_auto_compact", lambda **_: None)
    monkeypatch.setattr(web.organizer, "submit", lambda _: None)
    monkeypatch.setattr(web.app.state, "main_chat", None, raising=False)
    storage.init()
    return tmp_path


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web.app), base_url="http://localhost",
        headers={"Authorization": "Bearer queue-test", "Accept": "application/json"},
    )


async def send(http, text, **extra):
    response = await http.post("/api/chat/send", json={"text": text, **extra})
    assert response.status_code == 200, response.text
    return response.json()["turn"]


async def next_event(subscriber, kind, mid=None):
    async with asyncio.timeout(3):
        while True:
            event = await subscriber[1].get()
            if event["type"] == kind and (mid is None or event["id"] == mid):
                return event


def test_busy_chat_accepts_immediately_merges_attachments_and_microbatches(queue_home, monkeypatch):
    release = threading.Event()
    calls = []

    def run(turn, prompt, provider, model, *, images):
        calls.append((turn["id"], prompt, images))
        if len(calls) == 1:
            for _ in range(1500):
                yield {"delta": "字", "live": True}
            assert release.wait(2)
        yield {"finish": {"reply": "综合答复", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "当前一轮")
                await next_event(subscriber, "chat_started", first["id"])
                delta = await next_event(subscriber, "chat_delta", first["id"])
                assert delta["delta"] == "字" * 1500
                assert subscriber[1].maxsize == 512
                ids = []
                for index, provider in enumerate(("auto", "ollama")):
                    response = await asyncio.wait_for(http.post(
                        "/api/chat/upload", files={"file": (f"{index}.png", PNG + bytes([index]))},
                        data={"text": f"补充 {index}", "provider": provider, "reply_to": first["id"]},
                    ), 0.1)
                    assert response.status_code == 200
                    turn = response.json()["turn"]
                    assert turn["queue_state"] == "queued"
                    ids.append(turn["id"])
                assert (await http.post("/api/chat/send", json={"text": "/compact"})).status_code == 409
                page = (await http.get("/api/messages?view=history")).json()
                assert len(page["messages"]) == 3
                assert page["queued_message_ids"] == ids
                assert page["partial_reply"]["text"] == "字" * 1500
                with storage.database() as db:
                    context = storage.context_messages(db, "", "测试", None, include_todos=False)
                assert all("补充" not in item["content"] for item in context)
                release.set()
                merged = await next_event(subscriber, "chat_started", ids[-1])
                assert merged["merged_ids"] == ids[:-1]
                await next_event(subscriber, "chat_done", ids[-1])
                with storage.database() as db:
                    earlier = storage.fetch_turn(db, ids[0])
                    later = storage.fetch_turn(db, ids[-1])
                    context = storage.context_messages(db, "", "下一轮", None)
                assert earlier["queue_state"] == "merged" and earlier["merged_into_id"] == later["id"]
                assert earlier["reply"] == "" and later["reply"] == "综合答复"
                assert any("补充 0" in item["content"] for item in context)
                assert len(calls) == 2
                assert "[1] 引用用户" in calls[-1][1] and "[2] 引用用户" in calls[-1][1]
                assert "补充 0" in calls[-1][1] and "补充 1" in calls[-1][1]
                assert calls[-1][2] == [("image/png", PNG + bytes([i])) for i in range(2)]
        finally:
            release.set()
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())


def decision():
    card, _ = decisions.normalize_decision({"question": "现在继续吗？", "options": ["继续", "等等"]})
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,decision,created_at,archived) VALUES('确认','',?,datetime('now'),0)",
            (json.dumps(card),),
        ).lastrowid
    return mid, {
        "message_id": mid, "mode": "option",
        "answers": [{"question_id": "q1", "mode": "option", "option_id": "o1"}],
    }


@pytest.mark.parametrize("withdraw_decision", [False, True])
def test_withdraw_and_decision_or_provider_boundaries(queue_home, monkeypatch, withdraw_decision):
    release = threading.Event()
    calls = []
    source, payload = decision()

    def generate(turn, cloud, provider):
        calls.append((turn["content"], provider))
        if len(calls) == 1:
            assert release.wait(3)
        turn["_decision_applied"] = True
        yield {"delta": "收到"}

    monkeypatch.setattr(web, "generate_events", generate)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        try:
            async with client() as http:
                first = await send(http, "当前")
                await next_event(subscriber, "chat_started", first["id"])
                before = await send(http, "确认前")
                submitted = await send(http, "选择继续", decision_reply=payload)
                cloud = await send(http, "云端", provider="deepseek")
                last = await send(http, "确认后")
                assert (await http.post("/api/chat/send", json={
                    "text": "重复提交", "decision_reply": payload,
                })).status_code == 409
                assert (await http.delete(f"/api/chat/queue/{first['id']}")).status_code == 409
                file = (await http.post("/api/chat/upload", files={"file": ("x.png", PNG)})).json()["turn"]
                assert (await http.delete(f"/api/chat/queue/{file['id']}")).status_code == 200
                assert (await http.get(f"/api/messages/{file['id']}")).status_code == 404
                await next_event(subscriber, "chat_queue_removed", file["id"])
                if withdraw_decision:
                    assert (await http.delete(f"/api/chat/queue/{submitted['id']}")).status_code == 200
                release.set()
                await next_event(subscriber, "chat_done", last["id"])
                with storage.database() as db:
                    card = storage.fetch_turn(db, source)["decision"]
                assert card["status"] == ("pending" if withdraw_decision else "resolved")
                assert [item[0] for item in calls] == [
                    first["content"], before["content"],
                    *([] if withdraw_decision else [submitted["content"]]), cloud["content"], last["content"],
                ]
        finally:
            release.set()
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())


def test_recovery_keeps_queued_turns_and_prioritizes_them_over_continuations(queue_home, monkeypatch):
    with storage.database() as db:
        source = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,queue_state)
               VALUES('旧请求','',datetime('now'),0,'running')""",
        ).lastrowid
        dependency = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,status,created_at)
               VALUES(?,'前置','前置','codex','default','done',datetime('now'))""", (source,),
        ).lastrowid
    plan = continuations.schedule(source, continuations.Schedule(
        wait_for_subtask_ids=[dependency], instruction="继续前置工作",
    ))
    queued = web.save("重启前已入队", "ollama", (), None, "user")[0]
    storage.init()
    chat_queue.recover()
    seen = []

    def run(turn, prompt, provider, model, **kwargs):
        seen.append(turn["content"])
        yield {"finish": {"reply": "完成", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        subscriber = events.subscribe()
        scheduler = web.chat_scheduler(web.app)
        scheduler.task = asyncio.create_task(scheduler.run())
        try:
            await next_event(subscriber, "chat_done", queued["id"])
            await next_event(subscriber, "chat_done")
        finally:
            await scheduler.stop()
            events.unsubscribe(subscriber)

    asyncio.run(verify())
    assert seen[0] == "重启前已入队" and f"#{plan['id']}" in seen[1]
    with storage.database() as db:
        recovered = storage.fetch_turn(db, source)
        assert recovered["queue_state"] == "done" and "服务重启" in recovered["reply"]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
