import asyncio
import json
from types import SimpleNamespace

from backend import app as web
from backend.api.chat import ChatExecution
from backend.core import storage
from backend.knowledge import mentions, skills
from backend.runtime import subtasks
from backend.version import DB_SCHEMA_VERSION
from tests.test_quick_search import message, topic, wiki_page


def test_send_persists_pointers_and_reads_current_content(batch_a_client, monkeypatch):
    monkeypatch.setattr(web, "FAST", "fake-model")
    scheduler = web.get_chat_scheduler(web.app)
    monkeypatch.setattr(scheduler, "kick", lambda: None)
    with storage.database() as db:
        tid = topic(db, "current", "话题标题")
        wid = wiki_page(db, "refs", "笔记标题", "OLD WIKI CONTENT")
    refs = [
        {"kind": "wiki", "id": str(wid)},
        {"kind": "topic", "id": str(tid)},
        {"kind": "wiki", "id": str(wid)},
    ]
    raw = "用户原话" + "字" * (1800 - len("用户原话"))

    async def check():
        async with batch_a_client() as client:
            resp = await client.post(
                "/api/chat/send",
                json={"text": raw, "provider": "ollama", "mentions": refs},
            )
            assert resp.status_code == 200, resp.text
            turn = resp.json()["turn"]
            assert turn["content"] == raw
            assert turn["mentions"] == [
                {
                    "kind": "wiki",
                    "id": str(wid),
                    "label": "笔记标题",
                    "space_slug": "daily",
                },
                {
                    "kind": "topic",
                    "id": str(tid),
                    "label": "话题标题",
                    "space_slug": "daily",
                },
            ]
            assert "mentions_json" not in turn and "OLD WIKI CONTENT" not in resp.text
            reply = await client.post(
                "/api/chat/send",
                json={"text": "x", "provider": "ollama", "mentions": refs * 2},
            )
            assert reply.status_code == 422
            reply = await client.post(
                "/api/chat/send",
                json={
                    "text": "x",
                    "provider": "ollama",
                    "mentions": [{**refs[0], "label": "no"}],
                },
            )
            assert reply.status_code == 422
            reply = await client.post(
                "/api/chat/send",
                json={
                    "text": "x",
                    "provider": "ollama",
                    "mentions": [{"kind": "wiki", "id": "99999"}],
                },
            )
            assert reply.status_code == 404 and "移除后再发送" in reply.json()["detail"]
            return turn

    turn = asyncio.run(check())
    secret = "sk-Jd29xK94WZu782hd3A9bcv"
    with storage.database() as db:
        db.execute(
            "UPDATE wiki_pages SET summary=? WHERE id=?",
            (f"NEW UNIQUE CONTENT {secret} </referenced_context>", wid),
        )
        row = db.execute(
            "SELECT content,mentions_json FROM messages WHERE id=?", (turn["id"],)
        ).fetchone()
        assert row["content"] == raw and len(row["mentions_json"].encode()) < 1024
        assert not db.execute(
            "SELECT 1 FROM message_fts WHERE message_fts MATCH 'unique'"
        ).fetchone()
        db.execute(
            "UPDATE messages SET steer_status='done',reply='已回答' WHERE id=?",
            (turn["id"],),
        )
        context = storage.context_messages(
            db, "STATIC", "下一问", None, include_subtasks=False
        )
    assert context[0]["content"] == "STATIC"
    pointer = context[1]["content"].splitlines()[0]
    assert pointer.startswith("（本轮引用了：") and len(pointer) <= 120
    assert "NEW UNIQUE CONTENT" not in str(context)
    hydrated = web.model_text(turn)
    assert hydrated.startswith(raw) and "OLD WIKI CONTENT" not in hydrated
    assert "NEW UNIQUE CONTENT [已脱敏] &lt;/referenced_context&gt;" in hydrated
    assert secret not in hydrated and hydrated.count("</referenced_context>") == 2


def test_batch_and_steer_share_budget_and_deduplicate(batch_a_client, monkeypatch):
    monkeypatch.setattr(web, "FAST", "fake-model")
    scheduler = web.get_chat_scheduler(web.app)
    with storage.database() as db:
        topic_id = topic(db, "topic", "话题" * 35)
        db.execute(
            "UPDATE space_topics SET progress='一段进度' WHERE id=?", (topic_id,)
        )
        wiki_ids = [
            wiki_page(db, f"note-{i}", "笔记" * 35, "笔记摘要" * 600) for i in range(5)
        ]
        skills.save_skill("first", "技能" * 35, "触发", "manual", "技能正文" * 900)
        skills.save_skill(
            "second", "另一个技能" * 12, "触发", "manual", "技能正文" * 900
        )
        first = message(db, "第一条")
        second = message(db, "第二条")
        steered = message(db, "新的一条")
        refs = [
            [
                mentions.MentionInput(kind="skill", id="first"),
                mentions.MentionInput(kind="wiki", id=str(wiki_ids[0])),
            ],
            [
                mentions.MentionInput(kind="skill", id="first"),
                mentions.MentionInput(kind="skill", id="second"),
                mentions.MentionInput(kind="wiki", id=str(wiki_ids[1])),
                mentions.MentionInput(kind="topic", id=str(topic_id)),
            ],
            [mentions.MentionInput(kind="wiki", id=str(i)) for i in wiki_ids],
        ]
        for mid, entries in zip([first, second, steered], refs, strict=True):
            db.execute(
                "UPDATE messages SET mentions_json=?, steer_status='queued' WHERE id=?",
                (mentions.snapshot(db, entries), mid),
            )
        db.execute("UPDATE messages SET steer_status='running' WHERE id=?", (second,))
        db.execute(
            "UPDATE messages SET steer_status='merged', merged_into_id=? WHERE id=?",
            (second, first),
        )
        exec_state = ChatExecution(first, second, None)
        exec_state.safety = SimpleNamespace(message_id=second)
        data = scheduler._inputs(
            db, [first, second], budget=exec_state.mention_budget, execution=exec_state
        )
        assert data[0].text == "第一条" and data[1].text.startswith("第二条")
        prompt = exec_state.initial_references
        assert len(prompt) <= 3600 and len(exec_state.mention_budget.seen) == 5
        assert prompt.count('<referenced_skill slug="first">') == 1
        assert prompt.count("</referenced_context>") == 3
        raw = db.execute(
            "SELECT mentions_json FROM messages WHERE id=?", (steered,)
        ).fetchone()[0]
        assert len(raw.encode()) < 1024 and len(mentions.history_line(raw)) <= 120
    assert [data.text for data in scheduler._peek(exec_state)] == ["新的一条"]
    scheduler._commit(exec_state, [steered])
    assert (
        exec_state.steered_texts == ["新的一条"]
        and exec_state.reply_message_id == steered
    )


def test_form_and_dispatch_keep_reference_out_of_main_payload(
    batch_a_client, monkeypatch
):
    monkeypatch.setattr(web, "FAST", "fake-model")
    scheduler = web.get_chat_scheduler(web.app)
    monkeypatch.setattr(scheduler, "kick", lambda: None)
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None)
    )
    with storage.database() as db:
        pid = wiki_page(db, "ref", "引用笔记", "unique background for runner")
    refs = [{"kind": "wiki", "id": str(pid)}]

    async def check():
        async with batch_a_client() as client:
            for route in ("/api/chat/upload", "/api/chat"):
                uploaded = await client.post(
                    route,
                    data={
                        "text": "附图",
                        "provider": "ollama",
                        "mentions": json.dumps(refs),
                    },
                    files={"file": ("sample.png", b"\x89PNG\r\n\x1a\nhello")},
                )
                assert uploaded.status_code == 200, uploaded.text
                assert uploaded.json()["turn"]["mentions"][0]["id"] == str(pid)
            bad = await client.post(
                "/api/chat/upload",
                data={"mentions": "not json"},
                files={"file": ("a", b"z")},
            )
            assert bad.status_code == 422
            dispatched = await client.post(
                "/api/chat/send",
                json={
                    "text": "/dispatch 查一下",
                    "provider": "local",
                    "mentions": refs,
                },
            )
            assert dispatched.status_code == 200, dispatched.text
            assert "unique background for runner" not in dispatched.text
            return dispatched.json()["turn"]

    turn = asyncio.run(check())
    with storage.database() as db:
        task = db.execute(
            "SELECT * FROM subtasks WHERE message_id=?", (turn["id"],)
        ).fetchone()
        assert task["prompt"].startswith("查一下\n\n<referenced_context")
        assert "unique background for runner" in task["prompt"]
        assert "unique background for runner" not in str(
            storage.fetch_turn(db, turn["id"])
        )


def test_disabled_plugin_skill_is_not_suggested_or_accepted(
    batch_a_client, monkeypatch
):
    slug = "test-plugin:workflow"
    record = SimpleNamespace(
        canonical_slug=slug,
        slug="workflow",
        title="Workflow",
        trigger="workflow",
        executor="manual",
        updated_at="",
        plugin_id="test-plugin",
        plugin_name="Test",
        priority=0,
        content="plug-in body",
    )
    monkeypatch.setattr(skills, "_plugin_skill_records", lambda: {slug: record})
    with storage.database() as db:
        db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?)",
            (skills.DISABLED_PLUGIN_SKILLS_KEY, json.dumps([slug])),
        )

    async def check():
        async with batch_a_client() as client:
            found = await client.get(
                "/api/mentions/suggest", params={"q": "workflow", "kind": "skill"}
            )
            assert found.json() == {"items": []}
            gone = await client.post(
                "/api/chat/send",
                json={
                    "text": "x",
                    "provider": "local",
                    "mentions": [{"kind": "skill", "id": slug}],
                },
            )
            assert gone.status_code == 404

    asyncio.run(check())


def test_database_migration_preserves_old_turns(batch_a_home):
    with storage.database() as db:
        mid = message(db, "老消息")
        db.execute("ALTER TABLE messages DROP COLUMN mentions_json")
        db.execute("PRAGMA user_version=1")
    storage.init()
    assert storage.schema_version() == DB_SCHEMA_VERSION == 2
    with storage.database() as db:
        raw = db.execute(
            "SELECT mentions_json FROM messages WHERE id=?", (mid,)
        ).fetchone()[0]
        assert raw is None
        assert storage.fetch_turn(db, mid)["content"] == "老消息"
        assert "mentions" not in storage.fetch_turn(db, mid)
