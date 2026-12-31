from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import tasks
from backend.core import storage, todos
from backend.knowledge import dreaming
from backend.runtime import app_mcp


@pytest.fixture
def client(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    app = FastAPI()
    app.include_router(tasks.router)
    app.include_router(dreaming.api)
    return TestClient(app)


def test_summarize_todo_prefers_explicit_and_cleans_fillers_and_context():
    # Explicit summary wins
    assert (
        todos.summarize_todo(
            "麻烦帮我看一下这个，明天需要给研发同步",
            "同步研发接口改动方案",
        )
        == "同步研发接口改动方案"
    )

    # Conversational fillers & politeness are stripped
    cleaned = todos.summarize_todo("你好，麻烦帮我记得明天下午核对发布清单谢谢！")
    assert "你好" not in cleaned
    assert "麻烦" not in cleaned
    assert "谢谢" not in cleaned
    assert "核对发布清单" in cleaned
    assert len(cleaned) <= 30

    # Vague pronouns incorporate context_hint (e.g. topic title or quoted message)
    contextual = todos.summarize_todo(
        "帮我修一下这个",
        None,
        context_hint="顶部状态条跳转错位",
    )
    assert "顶部状态条跳转错位" in contextual
    assert "修一下" in contextual

    # Very long conversational sentences condense cleanly without broken half-clauses
    long_text = (
        "对了顺便提醒我一下，明天上午开会之前要把整个季度的预算表全部核对一遍，"
        "然后把异常项目标红发给财务同事确认一下，不要忘了哈"
    )
    short = todos.summarize_todo(long_text)
    assert len(short) <= 30
    assert "顺便" not in short
    assert "预算表" in short


def test_todo_summary_api_mcp_legacy_fallback_and_morning_sections(client):
    # 1. Explicit summary via REST API
    created = client.post(
        "/api/tasks",
        json={
            "title": "麻烦帮我明天下午把苹果健康同步方案拍板一下谢谢",
            "summary": "拍板苹果健康同步方案",
            "due_at": "2026-12-20 14:00",
        },
    ).json()
    assert created["task_summary"] == "拍板苹果健康同步方案"

    # 2. Explicit summary via MCP manage_todo
    mcp_res = app_mcp.execute_mcp_call(
        "manage_todo",
        {
            "action": "create",
            "content": "顺便帮我整理一下前端回归用例，下午发布前要用",
            "summary": "整理前端回归用例",
        },
        {},
    )
    assert mcp_res["ok"] is True
    assert mcp_res["summary"] == "整理前端回归用例"

    # 3. Legacy task with NULL summary falls back gracefully using topic_title context
    with storage.database() as db:
        topic_id = db.execute(
            """INSERT INTO space_topics(space_slug,slug,title,summary,progress,status,
               created_at,updated_at,last_activity_at)
               VALUES ('work','chat-scroll','聊天滚动定位修复','','','active',
               '2026-12-20','2026-12-20','2026-12-20')"""
        ).lastrowid
        legacy_mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,filed,topic_id)
               VALUES ('work','帮我修一下这个','好的','2026-12-20T09:00:00+08:00',1,0,?)""",
            (topic_id,),
        ).lastrowid
        db.execute(
            "INSERT INTO tasks(source_msg_id,status,due_at,summary) VALUES (?,'todo',NULL,NULL)",
            (legacy_mid,),
        )

    # /api/tasks returns summaries for all rows including legacy NULL fallback
    rows = client.get("/api/tasks?status=todo").json()
    by_id = {row["id"]: row for row in rows}
    assert by_id[created["id"]]["summary"] == "拍板苹果健康同步方案"
    assert by_id[mcp_res["message_id"]]["summary"] == "整理前端回归用例"
    assert "聊天滚动定位修复" in by_id[legacy_mid]["summary"]
    assert by_id[legacy_mid]["space_name"] == "工作"

    # PATCH /api/tasks/{mid} supports updating summary
    patched = client.patch(
        f"/api/tasks/{legacy_mid}",
        json={"summary": "修复聊天滚动定位错位"},
    ).json()
    assert patched["summary"] == "修复聊天滚动定位错位"

    # MCP list_todos returns summary
    mcp_list = app_mcp.execute_mcp_call("list_todos", {"status": "todo"}, {})
    mcp_by_id = {item["id"]: item for item in mcp_list["todos"]}
    assert mcp_by_id[legacy_mid]["summary"] == "修复聊天滚动定位错位"

    # morning_sections and hydrated morning_briefing turns expose summary
    with storage.database() as db:
        sections, _ = dreaming.morning_sections(db, datetime(2026, 12, 20, 9, tzinfo=UTC))
        sec_by_id = {item["id"]: item for item in sections["todos"]}
        assert sec_by_id[created["id"]]["summary"] == "拍板苹果健康同步方案"
        assert sec_by_id[legacy_mid]["summary"] == "修复聊天滚动定位错位"

        # Legacy morning_briefing snapshot without summary field gets hydrated with summary
        snap_mid = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,filed,morning_briefing)
               VALUES ('','','2026-12-20T08:00:00+08:00',0,0,?)""",
            (
                f'{{"date":"2026-12-20","sections":[{{"kind":"todos","items":[{{"id":{legacy_mid},"content":"帮我修一下这个","due_at":null,"done":false}}]}}]}}',
            ),
        ).lastrowid
        hydrated = storage.fetch_turn(db, snap_mid)
        todo_item = hydrated["morning_briefing"]["sections"][0]["items"][0]
        assert todo_item["summary"] == "修复聊天滚动定位错位"
