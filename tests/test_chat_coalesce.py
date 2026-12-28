import asyncio
import json
from threading import Event
from types import SimpleNamespace

import pytest
from test_chat_workflow import JPEG, PNG, SSE, _client, _frames, agent_home  # noqa: F401

from backend import app as web
from backend.api.chat import ChatScheduler, QueuedMeta, _should_coalesce
from backend.core import events, storage
from backend.ops import server_ctl
from tests.test_quick_search import wiki_page


async def _idle(scheduler):
    async with asyncio.timeout(3):
        while True:
            if scheduler.task is not None and not scheduler.task.done():
                await asyncio.shield(scheduler.task)
            elif execution := getattr(scheduler.app.state, "chat_execution", None):
                settled = asyncio.Event()
                execution.worker.add_done_callback(lambda _, settled=settled: settled.set())
                await settled.wait()
            else:
                return


def _fake_reply(monkeypatch, *, prompts=None):
    calls = []

    def reply(turn, cloud, provider, *, images=()):
        calls.append((turn["id"], turn["_batch_request"], tuple(images), provider))
        if prompts is not None:
            prompts.append(turn["_batch_prompt"])
        with storage.database() as db:
            db.execute("UPDATE messages SET reply='OK' WHERE id=?", (turn["id"],))
        yield {"delta": "OK"}

    monkeypatch.setattr(web, "generate_events", reply)
    return calls


def test_batch_timeout_preserves_order_attachments_and_mentions(agent_home, monkeypatch):  # noqa: F811
    prompts = []
    calls = _fake_reply(monkeypatch, prompts=prompts)
    with storage.database() as db:
        ref_id = wiki_page(db, "coalesce-note", "合帧笔记", "引用资料的唯一正文")
    refs = [{"kind": "wiki", "id": str(ref_id)}]
    monkeypatch.setattr(web, "selection", lambda: ("auto", ""))
    monkeypatch.setattr(web.subtasks, "routes", lambda: {"codex": ["default"]})
    storage.set_settings({"chat_coalesce_window_ms": 2500})

    async def verify():
        sub = events.subscribe()
        try:
            async with _client() as client:
                a = (await client.post("/api/chat/upload", data={"provider": "codex", "text": "one", "mentions": json.dumps(refs)},
                                       files={"file": ("one.png", PNG, "image/png")})).json()
                b = (await client.post("/api/chat/upload", data={"provider": "codex", "text": "two"},
                                       files={"file": ("two.jpg", JPEG, "image/jpeg")})).json()
                c = (await client.post("/api/chat/send", json={"provider": "codex", "text": "three", "mentions": refs})).json()
                ids = [res["turn"]["id"] for res in (a, b, c)]
                assert [res["status"] for res in (a, b, c)] == ["queued"] * 3
                assert not calls
                scheduler = web.app.state.chat_scheduler
                assert scheduler.waiting_ids == ids and scheduler.timer is not None
                snapshot = (await client.get("/api/messages")).json()["chat_coalescing"]
                assert snapshot["ids"] == ids and snapshot["flush_at_ms"] > 0
                assert 0 < scheduler.timer.when() - asyncio.get_running_loop().time() <= 2.5
                seen = []
                async with asyncio.timeout(5):
                    while not seen or seen[-1]["type"] != "chat_done":
                        seen.append(await sub[1].get())
                assert [ev["id"] for ev in seen if ev["type"] == "chat_user_message"] == ids
                assert [ev["ids"] for ev in seen if ev["type"] == "chat_coalescing"] == [ids[:1], ids[:2], ids, []]
                start = next(ev for ev in seen if ev["type"] == "chat_started")
                assert start["id"] == ids[-1] and start["merged_ids"] == ids[:-1]
                await _idle(scheduler)
                assert calls == [(ids[-1], "one\n\ntwo\n\nthree", (("image/png", PNG), ("image/jpeg", JPEG)), "codex")]
                assert len(prompts) == 1 and prompts[0].startswith("one\n\ntwo\n\nthree")
                assert prompts[0].count("引用资料的唯一正文") == 1
                with storage.database() as db:
                    assert [tuple(r) for r in db.execute("SELECT steer_status,merged_into_id FROM messages ORDER BY id")] == [
                        ("merged", ids[-1]), ("merged", ids[-1]), ("done", None),
                    ]
                    assert [tuple(r) for r in db.execute("SELECT message_id,name FROM attachments ORDER BY id")] == [
                        (ids[0], "one.png"), (ids[1], "two.jpg"),
                    ]
        finally:
            events.unsubscribe(sub)

    asyncio.run(verify())


def test_flush_cancel_settings_and_legacy(agent_home, monkeypatch):  # noqa: F811
    calls = _fake_reply(monkeypatch)

    async def verify():
        async with _client() as client:
            assert (await client.get("/api/settings")).json()["chat_coalesce_window_ms"] == "0"
            for invalid in (1000, False, "2500"):
                assert (await client.put("/api/settings", json={"chat_coalesce_window_ms": invalid})).status_code == 422
            assert (await client.put("/api/settings", json={"chat_coalesce_window_ms": 4000})).status_code == 200
            a, b = [
                (await client.post("/api/chat/send", json={"text": text})).json()["turn"]["id"]
                for text in ("cancel this", "keep this")
            ]
            scheduler = web.app.state.chat_scheduler
            deadline = scheduler.timer.when()
            assert (await client.post(f"/api/chat/{a}/cancel")).json() == {"ok": True}
            assert scheduler.waiting_ids == [b] and scheduler.timer.when() == deadline
            assert (await client.post(f"/api/chat/{a}/cancel")).status_code == 404
            assert not calls
            assert (await client.post("/api/chat/flush")).json() == {"flushed": True}
            assert (await client.post("/api/chat/flush")).json() == {"flushed": False}
            await _idle(scheduler)
            with storage.database() as db:
                assert storage.fetch_turn(db, a)["reply"] == "已取消发送。"
                assert not db.execute(f"SELECT 1 FROM messages WHERE id=? AND {storage.CONTEXT_TURN_FILTER}", (a,)).fetchone()
            assert [call[1] for call in calls] == ["keep this"]
            legacy = _frames(await client.post("/api/chat/send", json={"text": "legacy"}, headers=SSE))
            assert legacy[-1]["done"] is True
            await _idle(scheduler)
            await client.post("/api/chat/send", json={"text": "queued before disabling"})
            assert scheduler.timer is not None
            await client.put("/api/settings", json={"chat_coalesce_window_ms": 0})
            assert scheduler.timer is None
            await _idle(scheduler)
            assert [call[1] for call in calls] == ["keep this", "legacy", "queued before disabling"]

    asyncio.run(verify())


@pytest.mark.parametrize("text,reply_to,decision,legacy", [
    ("x" * 120, None, None, False), ("short\n\nparagraph", None, None, False), ("```x```", None, None, False),
    ("short", 42, None, False), ("short", None, ({}, "{}"), False), ("short", None, None, True),
])
def test_bypass_control_and_structure(text, reply_to, decision, legacy):
    assert not _should_coalesce({"content": text, "reply_to": reply_to, "image_count": 0}, QueuedMeta("codex", "m", False, decision, legacy_request=legacy))
    assert _should_coalesce({"content": "x" * 119, "reply_to": None, "image_count": 0}, QueuedMeta("codex", "m", False))


def _put(scheduler, text, *, route=("codex", "m", False), images=0, reply_to=None):
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived,steer_status,reply_to) VALUES(?,'','',0,'queued',?)", (text, reply_to)).lastrowid
        for _ in range(images):
            db.execute("INSERT INTO attachments(message_id,name,mime,data) VALUES(?,'x','image/png',?)", (mid, PNG))
    scheduler.queued_meta[mid] = QueuedMeta(*route)
    return mid


@pytest.mark.parametrize("first,second,count", [
    (("codex", "m", False), ("codex", "other", False), 0),
    (("codex", "m", False), ("codex", "m", True), 0),
    (("codex", "m", False), ("ollama", "m", False), 0),
    (("codex", "m", False), ("codex", "m", False), 3),
    (("ollama", "m", False), ("ollama", "m", False), 1),
])
def test_incompatible_arrival_flushes_prefix_without_stealing_tail(agent_home, first, second, count):  # noqa: F811
    calls = []
    app = SimpleNamespace(state=SimpleNamespace())

    def reply(turn, execution, inputs):
        calls.append((turn["id"], [message.id for message in inputs]))
        assert scheduler._peek(execution) == []
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None)
    storage.set_settings({"chat_coalesce_window_ms": 2500})

    async def verify():
        a = _put(scheduler, "first", route=first, images=0 if first[0] == "ollama" else count)
        scheduler.kick(a)
        assert scheduler.waiting_ids == [a]
        b = _put(scheduler, "second", route=second, images=count)
        scheduler.kick(b)
        assert scheduler.timer is None
        await _idle(scheduler)
        assert calls == [(a, [a]), (b, [b])]

    asyncio.run(verify())


@pytest.mark.parametrize("window,cap", [(2500, 6.25), (4000, 8)])
def test_continuous_arrivals_cap_out_of_order_callbacks_and_recover(agent_home, monkeypatch, window, cap):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    calls = []

    def reply(turn, execution, inputs):
        calls.extend(message.id for message in inputs)
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, lambda *_: QueuedMeta("codex", "m", False), None)
    storage.set_settings({"chat_coalesce_window_ms": window})

    async def verify():
        base = asyncio.get_running_loop().time()
        instant = base
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: instant)
        first = _put(scheduler, "first")
        scheduler.kick(first)
        a, b = _put(scheduler, "a"), _put(scheduler, "b")
        instant += 2
        scheduler.kick(b)
        timer = scheduler.timer
        instant += 1
        scheduler.kick(a)
        assert scheduler.timer is timer and scheduler.waiting_ids == [first, a, b]
        instant = base + cap - 1
        last = _put(scheduler, "last")
        scheduler.kick(last)
        assert scheduler.timer.when() == base + cap
        events.set_draining("test-coalescing", True)
        try:
            assert not scheduler.flush()
            assert scheduler.timer is None and not calls
        finally:
            events.set_draining("test-coalescing", False)
        # A new scheduler after a restart reads the original durable queue.
        app.state.chat_scheduler = recovered = ChatScheduler(app, reply, scheduler.default_meta, None)
        recovered.kick(flush=True)
        assert recovered.timer is None
        await recovered.task
        execution = getattr(app.state, "chat_execution", None)
        if execution:
            await execution.worker
        assert calls == [first, a, b, last]

    asyncio.run(verify())


def test_disabled_coalescing_keeps_normal_continuation_and_steering(agent_home):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    entered, release = Event(), Event()
    observed = []

    def reply(turn, execution, inputs):
        observed.append(([message.id for message in inputs], execution.idle_boundary_id))
        if len(observed) == 1:
            entered.set()
            if not release.wait(timeout=5):
                pytest.fail("first turn was not released")
        else:
            # A later arrival with a quote and code block may still steer when
            # disabled, just like a structured content already in the backlog.
            tail = _put(scheduler, "```tail```", reply_to=first)
            observed.append([message.id for message in scheduler._peek(execution)])
            scheduler._commit(execution, [tail])
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None)

    async def verify():
        try:
            scheduler.kick(first)
            assert await asyncio.to_thread(entered.wait, 5)
            backlog = [_put(scheduler, "前半段"), _put(scheduler, "长" * 120), _put(scheduler, "引用", reply_to=first)]
            scheduler.kick(backlog[-1])
        finally:
            release.set()
        await _idle(scheduler)
        with storage.database() as db:
            tail, = db.execute("SELECT id FROM messages WHERE content='```tail```'").fetchone()
        assert observed == [([first], None), (backlog, None), [tail]]
        assert scheduler.coalescing_snapshot() is None

    first = _put(scheduler, "running")
    asyncio.run(verify())


@pytest.mark.parametrize("window", [2500, 4000])
def test_ollama_image_starts_immediately_and_runs_alone(agent_home, window):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    calls = []

    def reply(turn, execution, inputs):
        calls.append([(message.id, message.images) for message in inputs])
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None)
    storage.set_settings({"chat_coalesce_window_ms": window})

    async def verify():
        photo = _put(scheduler, "看图", route=("ollama", "vision", False), images=1)
        scheduler.kick(photo)
        assert scheduler.coalescing_snapshot() is None and scheduler.task is not None
        text = _put(scheduler, "后一句", route=("ollama", "vision", False))
        scheduler.kick(text)
        await _idle(scheduler)
        assert calls == [[(photo, [("image/png", PNG)])], [(text, [])]]

    asyncio.run(verify())


def test_cancelling_only_waiting_message_clears_snapshot_without_generation(agent_home, monkeypatch):  # noqa: F811
    calls = _fake_reply(monkeypatch)
    storage.set_settings({"chat_coalesce_window_ms": 2500})

    async def verify():
        subscription = events.subscribe()
        try:
            async with _client() as client:
                mid = (await client.post("/api/chat/send", json={"text": "取消这条"})).json()["turn"]["id"]
                scheduler = web.app.state.chat_scheduler
                handle = scheduler.timer
                assert handle is not None
                assert (await client.post(f"/api/chat/{mid}/cancel")).json() == {"ok": True}
                assert handle.cancelled() and scheduler.task is None and not calls
                assert (await client.get("/api/messages")).json().get("chat_coalescing") is None
                assert (await client.post("/api/chat/flush")).json() == {"flushed": False}
                seen = []
                async with asyncio.timeout(2):
                    while not seen or seen[-1]["type"] != "chat_done":
                        seen.append(await subscription[1].get())
                assert [ev["ids"] for ev in seen if ev["type"] == "chat_coalescing"] == [[mid], []]
        finally:
            events.unsubscribe(subscription)

    asyncio.run(verify())


def test_drain_controller_clears_wait_without_consuming_durable_messages(agent_home):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    scheduler = app.state.chat_scheduler = ChatScheduler(app, None, None, None)
    storage.set_settings({"chat_coalesce_window_ms": 4000})

    async def verify():
        mid = _put(scheduler, "等待中的消息")
        scheduler.kick(mid)
        timer = scheduler.timer
        assert timer is not None
        server_ctl.clear_chat_wait(app)
        assert timer.cancelled() and scheduler.coalescing_snapshot() is None and scheduler.task is None
        with storage.database() as db:
            assert db.execute("SELECT steer_status FROM messages WHERE id=?", (mid,)).fetchone()[0] == "queued"

    asyncio.run(verify())


def test_lost_sliding_timer_still_flushes(agent_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr("backend.api.chat.CHAT_WAIT_TTL", 0.05)
    storage.set_settings({"chat_coalesce_window_ms": 4000})
    app = SimpleNamespace(state=SimpleNamespace())
    seen = []
    called = Event()

    def reply(turn, execution, inputs):
        seen.append(turn["id"])
        called.set()
        yield {"delta": "OK"}

    async def verify():
        scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None)
        mid = _put(scheduler, "短消息")
        scheduler.kick(mid)
        scheduler.timer.cancel()
        assert await asyncio.to_thread(called.wait, 2)
        await _idle(scheduler)
        assert seen == [mid] and scheduler.wait_expiry is None

    asyncio.run(verify())
