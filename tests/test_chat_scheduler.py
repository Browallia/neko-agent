import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from test_chat_workflow import PNG, _client, agent_home  # noqa: F401

from backend import app as web
from backend.api.chat import ChatScheduler, QueuedMeta
from backend.core import storage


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


@pytest.mark.real_storage_init
@pytest.mark.parametrize("saved", ["4000", "invalid"])
def test_retired_setting_does_not_delay_chat(agent_home, monkeypatch, saved):  # noqa: F811
    key = "chat_coalesce_window_ms"
    with storage.database() as db:
        db.execute("INSERT INTO settings(key, value) VALUES (?, ?)", (key, saved))
    storage.init()
    assert key not in storage.get_settings()
    calls = []

    def reply(turn, cloud, provider):
        calls.append(turn["id"])
        yield {"delta": "OK"}

    monkeypatch.setattr(web, "generate_events", reply)

    async def verify():
        async with _client() as client:
            settings = await client.get("/api/settings")
            assert settings.status_code == 200 and key not in settings.json()
            updated = await client.put("/api/settings", json={key: 2500, "ui_locale": "en"})
            assert updated.status_code == 200 and key not in updated.json()
            assert updated.json()["ui_locale"] == "en"
            assert (await client.patch("/api/settings", json={"unknown_setting": 1})).status_code == 422
            response = await client.post("/api/chat/send", json={"text": "hello"})
            assert response.json()["status"] == "started"
            scheduler = web.get_chat_scheduler(web.app)
            assert scheduler.task is not None
            await _idle(scheduler)
            assert calls == [response.json()["turn"]["id"]]

    asyncio.run(verify())


def _put(scheduler, text, *, route=("codex", "m", False), images=0, reply_to=None):
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived,steer_status,reply_to) VALUES(?,'','',0,'queued',?)", (text, reply_to)).lastrowid
        for _ in range(images):
            db.execute("INSERT INTO attachments(message_id,name,mime,data) VALUES(?,'x','image/png',?)", (mid, PNG))
    scheduler.queued_meta[mid] = QueuedMeta(*route)
    return mid


@pytest.mark.parametrize("model", ["deepseek-chat", "text-only"])
def test_coalescing_does_not_steer_images_into_text_only_codex(agent_home, model):  # noqa: F811
    home = web.config.resolve_codex_home()
    home.mkdir()
    (home / "models_cache.json").write_text(
        '{"models":[{"slug":"text-only","input_modalities":["text"]}]}'
    )
    app = SimpleNamespace(state=SimpleNamespace())
    scheduler = ChatScheduler(app, None, None, None, coalesce=True)
    pending = _put(scheduler, "看图", route=("codex", model, False), images=1)
    meta = scheduler.queued_meta[pending]
    execution = scheduler.execution(0, 0, meta)
    with storage.database() as db:
        assert scheduler._prefix(db, execution) == []
        assert scheduler._prefix(db) == [(pending, meta)]


@pytest.mark.parametrize("first,second,count", [
    (("codex", "m", False), ("codex", "other", False), 0),
    (("codex", "m", False), ("codex", "m", True), 0),
    (("codex", "m", False), ("ollama", "m", False), 0),
    (("codex", "m", False), ("codex", "m", False), 3),
    (("ollama", "m", False), ("ollama", "m", False), 1),
])
def test_incompatible_queued_messages_run_separately(agent_home, first, second, count):  # noqa: F811
    calls = []
    app = SimpleNamespace(state=SimpleNamespace())

    def reply(turn, execution, inputs):
        calls.append((turn["id"], [message.id for message in inputs]))
        assert scheduler._peek(execution) == []
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None, coalesce=True)

    async def verify():
        a = _put(scheduler, "first", route=first, images=0 if first[0] == "ollama" else count)
        scheduler.kick()
        b = _put(scheduler, "second", route=second, images=count)
        scheduler.kick()
        await _idle(scheduler)
        assert calls == [(a, [a]), (b, [b])]

    asyncio.run(verify())


def test_queue_continuation_and_live_steering(agent_home):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    entered, release = Event(), Event()
    observed = []

    def reply(turn, execution, inputs):
        observed.append([message.id for message in inputs])
        if len(observed) == 1:
            entered.set()
            if not release.wait(timeout=5):
                pytest.fail("first turn was not released")
        else:
            tail = _put(scheduler, "```tail```", reply_to=first)
            observed.append([message.id for message in scheduler._peek(execution)])
            scheduler._commit(execution, [tail])
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None, coalesce=True)

    async def verify():
        try:
            scheduler.kick()
            assert await asyncio.to_thread(entered.wait, 5)
            backlog = [_put(scheduler, "前半段"), _put(scheduler, "长" * 120), _put(scheduler, "引用", reply_to=first)]
            scheduler.kick()
        finally:
            release.set()
        await _idle(scheduler)
        with storage.database() as db:
            tail, = db.execute("SELECT id FROM messages WHERE content='```tail```'").fetchone()
        assert observed == [[first], backlog, [tail]]

    first = _put(scheduler, "running")
    asyncio.run(verify())


def test_ollama_image_starts_immediately_and_runs_alone(agent_home):  # noqa: F811
    app = SimpleNamespace(state=SimpleNamespace())
    calls = []

    def reply(turn, execution, inputs):
        calls.append([(message.id, message.images) for message in inputs])
        yield {"delta": "OK"}

    scheduler = app.state.chat_scheduler = ChatScheduler(app, reply, None, None)

    async def verify():
        photo = _put(scheduler, "看图", route=("ollama", "vision", False), images=1)
        scheduler.kick()
        assert scheduler.task is not None
        text = _put(scheduler, "后一句", route=("ollama", "vision", False))
        scheduler.kick()
        await _idle(scheduler)
        assert calls == [[(photo, [("image/png", PNG)])], [(text, [])]]

    asyncio.run(verify())
