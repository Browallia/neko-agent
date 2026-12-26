import asyncio
import json
from contextlib import contextmanager

import pytest

from backend.core import embeddings, storage
from backend.knowledge import skills, wiki_engine

STAMP = "2026-05-01T00:00:00+00:00"


def message(
    db, content, *, reply="", filed=0, system_record=0, briefing=None, tool_calls=None
):
    mid = db.execute(
        """INSERT INTO messages(content,reply,created_at,archived,filed,system_record,morning_briefing,tool_calls)
           VALUES(?,?,?,0,?,?,?,?)""",
        (content, reply, STAMP, filed, system_record, briefing, tool_calls),
    ).lastrowid
    storage.sync_message_fts(db, mid)
    return mid


def wiki_page(db, slug, title, summary, *, pinned=0, updated=STAMP):
    pid = db.execute(
        """INSERT INTO wiki_pages(space_slug,slug,title,summary,updated_at,pinned)
           VALUES('daily',?,?,?,?,?)""",
        (slug, title, summary, updated, pinned),
    ).lastrowid
    wiki_engine._sync_page_fts(
        db,
        {
            **dict(
                db.execute("SELECT * FROM wiki_pages WHERE id=?", (pid,)).fetchone()
            ),
            "entities": [],
        },
    )
    return pid


def topic(db, slug, title, *, space="daily", status="active", pinned=0):
    return db.execute(
        """INSERT INTO space_topics(space_slug,slug,title,status,pinned,created_at,updated_at,last_activity_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (space, slug, title, status, pinned, STAMP, STAMP, STAMP),
    ).lastrowid


def test_groups_archive_metadata_and_safe_snippets(batch_a_client, monkeypatch):
    def unexpected(*args, **kw):
        raise AssertionError("lexical search must not use embeddings")

    monkeypatch.setattr(embeddings, "search", unexpected)
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "Configured-but-unused")
    with storage.database() as db:
        visible = message(db, "旧记录", reply="<mark>部署流程</mark>", filed=1)
        message(db, "部署流程系统记录", system_record=1)
        message(db, "部署流程晨报", briefing="{}")
        message(
            db, "部署流程个人资料", tool_calls=json.dumps([{"name": "update_profile"}])
        )
        message(db, "部署流程机密 sk-Jd29xK94WZu782hd3A9bcv")
        tid = topic(db, "deploy", "部署流程")
        topic(db, "archive", "部署流程结束", status="archived")
        db.execute(
            "INSERT INTO spaces(slug,name,archived,created_at) VALUES('archive','归档',1,?)",
            (STAMP,),
        )
        topic(db, "gone", "部署流程不显示", space="archive")
        wid = wiki_page(db, "deploy", "部署流程", "部署流程步骤")
        sid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,progress,workdir)
               VALUES(?, '例行任务','PRIVATE PROMPT','codex','default',?,'部署流程正在进行 /private/workdir','/private/workdir')""",
            (visible, STAMP),
        ).lastrowid
    skills.save_skill(
        "deploy", "部署流程技能", "部署流程", "manual", "not searchable body"
    )

    async def check():
        async with batch_a_client() as client:
            response = await client.get("/api/search/quick", params={"q": "部署流程"})
            assert response.status_code == 200, response.text
            groups = response.json()["groups"]
            assert set(groups) == {"messages", "topics", "wiki", "subtasks", "skills"}
            assert [r["id"] for r in groups["messages"]] == [str(visible)]
            hit = groups["messages"][0]
            assert hit["filed"] is True and hit["snippet"] == "<mark>部署流程</mark>"
            assert [hit["snippet"][a:b] for a, b in hit["highlights"]] == ["部署流程"]
            assert [r["id"] for r in groups["topics"]] == [str(tid)]
            assert groups["wiki"][0]["id"] == str(wid)
            assert groups["subtasks"][0]["id"] == str(sid)
            assert groups["skills"][0]["id"] == "deploy"
            assert (
                "PRIVATE PROMPT" not in response.text
                and "/private/workdir" not in response.text
            )
            preview = await client.get(f"/api/messages/{visible}")
            assert (
                preview.json()["filed"] == 1 and preview.json()["content"] == "旧记录"
            )
            suggestions = (
                await client.get("/api/mentions/suggest", params={"q": "部署流程"})
            ).json()["items"]
            assert [item["kind"] for item in suggestions] == ["topic", "wiki", "skill"]
            assert all(
                "content" not in item and "snippet" not in item for item in suggestions
            )

    asyncio.run(check())


def test_empty_recommendations_and_literal_queries(batch_a_client):
    with storage.database() as db:
        for n in range(8):
            topic(db, f"t-{n}", f"话题 {n}")
        pinned = topic(db, "pin", "置顶", pinned=1)
        for n in range(5):
            wiki_page(db, f"note-{n}", "普通笔记", "", updated="2026-07-01")
        note = wiki_page(db, "pin", "置顶笔记", "", pinned=1)
        mid = message(db, '词语串 "特殊标记"')
        for n in range(5):
            db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
                   VALUES(?,?,'收尾','codex','default',?,?)""",
                (mid, f"任务 {n}", STAMP, "running" if n == 0 else "done"),
            )

    async def check():
        async with batch_a_client() as client:
            groups = (await client.get("/api/search/quick")).json()["groups"]
            assert {key: len(value) for key, value in groups.items()} == {
                "messages": 0,
                "topics": 4,
                "wiki": 4,
                "subtasks": 3,
                "skills": 0,
            }
            assert groups["topics"][0]["id"] == str(pinned)
            assert groups["wiki"][0]["id"] == str(note)
            assert groups["subtasks"][0]["status"] == "running"
            found = await client.get(
                "/api/search/quick", params={"q": '"特殊标记"', "scope": "messages"}
            )
            assert [hit["id"] for hit in found.json()["groups"]["messages"]] == [
                str(mid)
            ]
            assert (
                await client.get("/api/search/quick", params={"scope": "invalid"})
            ).status_code == 422
            empty = await client.get(
                "/api/search/quick", params={"q": '%_"', "scope": "wiki"}
            )
            assert empty.json()["groups"] == {"wiki": []}

    asyncio.run(check())


def test_semantic_is_explicit(batch_a_client, monkeypatch):
    calls = []

    def search(db, kind, *args, **kwargs):
        calls.append(kind)
        return []

    monkeypatch.setattr(embeddings, "search", search)
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "optional-vector-model")

    async def check():
        async with batch_a_client() as client:
            assert (
                await client.get("/api/search/quick", params={"q": "部署"})
            ).status_code == 200
            assert not calls
            assert (
                await client.get(
                    "/api/search/quick", params={"q": "部署", "semantic": "1"}
                )
            ).status_code == 200
            assert calls == ["message", "wiki"]

    asyncio.run(check())


def test_short_literal_and_nul_queries_on_paired_device(batch_a_client, monkeypatch):
    from backend import app as web

    service = web.app.state.devices
    token = service.redeem(service.issue()["code"], "phone", "ios")["token"]
    authenticate = service.authenticate
    touches = []

    def observe(token, *, touch=True):
        touches.append(touch)
        return authenticate(token, touch=touch)

    monkeypatch.setattr(service, "authenticate", observe)
    with storage.database() as db:
        mid = message(db, "处理 abcdef 进度")
        tid = topic(db, "deploy", "部署计划")

    async def check():
        async with batch_a_client(
            token, peer="192.0.2.30", host="home.example.com"
        ) as client:
            for q, clean in [("b", "b"), ("bc", "bc"), ("bc%00d", "bcd")]:
                response = await client.get(f"/api/search/quick?scope=messages&q={q}")
                assert response.status_code == 200, response.text
                payload = response.json()
                assert payload["query"] == clean
                [hit] = payload["groups"]["messages"]
                assert hit["id"] == str(mid)
                assert [hit["snippet"][a:b] for a, b in hit["highlights"]] == [clean]
            empty = await client.get("/api/search/quick?scope=messages&q=%00")
            assert empty.status_code == 200
            assert empty.json() == {"query": "", "groups": {"messages": []}}
            suggestions = await client.get(
                "/api/mentions/suggest", params={"q": "部\x00署计划", "kind": "topic"}
            )
            assert suggestions.status_code == 200
            assert [item["id"] for item in suggestions.json()["items"]] == [str(tid)]

    asyncio.run(check())
    assert touches == [False] * 5


@pytest.mark.parametrize(
    "broken", [{"message_fts"}, {"search"}, {"message_fts", "search"}]
)
def test_quick_search_isolates_match_errors(batch_a_client, monkeypatch, broken):
    with storage.database() as db:
        mid = message(db, "deploy")
        tid = topic(db, "deploy", "部署 deploy")
    readonly = storage.readonly_database
    rejected = set()

    @contextmanager
    def malformed_match():
        with readonly() as db:

            class Connection:
                def execute(self, sql, params=()):
                    for index in broken:
                        if f"WHERE {index} MATCH ?" in sql:
                            rejected.add(index)
                            return db.execute(sql, ('"unterminated', params[1]))
                    return db.execute(sql, params)

            yield Connection()

    monkeypatch.setattr(storage, "readonly_database", malformed_match)

    async def check():
        async with batch_a_client() as client:
            response = await client.get("/api/search/quick?q=deploy")
            assert response.status_code == 200, response.text
            groups = response.json()["groups"]
            assert [hit["id"] for hit in groups["messages"]] == (
                [] if len(broken) == 2 else [str(mid)]
            )
            assert [hit["id"] for hit in groups["topics"]] == [str(tid)]

    asyncio.run(check())
    assert rejected == broken
