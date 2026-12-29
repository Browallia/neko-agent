"""Regression tests for todo/classification consistency, domain_locked, and clean main-chat replies."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import cli_chat, harness, preferences, tools
from backend.core import config, storage
from backend.knowledge import (
    dreaming,
    organizer,
    router,
    semantic_router,
    space_discovery,
    wiki,
)
from backend.runtime import aux_llm, subtasks
from backend.runtime.adapters.base import RuntimeEvent


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", None)
    monkeypatch.setattr(preferences, "read", lambda: "")
    monkeypatch.setattr(organizer, "submit", lambda turn: None)
    storage.init()
    return TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))


def test_message_archive_works_with_legacy_capture_data(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    version = storage.schema_version()
    with storage.database() as db:
        assert not db.execute("PRAGMA table_info(drop_receipts)").fetchall()
        # Model an already-upgraded database, whose unused receipt table is left in place.
        db.execute("""CREATE TABLE drop_receipts (
            id INTEGER PRIMARY KEY,
            message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            status TEXT NOT NULL
        )""")
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,filed,capture_source)
               VALUES('daily','旧归档记录','已保存',?,1,1,'drop')""",
            (subtasks.now(),),
        ).lastrowid
        db.execute("INSERT INTO drop_receipts VALUES(1,?,'done')", (mid,))
        receipt_schema = db.execute("PRAGMA table_info(drop_receipts)").fetchall()

    storage.init()
    storage.init()
    assert storage.schema_version() == version

    response = client.patch(f"/api/messages/{mid}", json={"filed": False})
    assert response.status_code == 200, response.text
    assert response.json()["filed"] == 0 and response.json()["content"] == "旧归档记录"
    with storage.database() as db:
        assert db.execute("PRAGMA table_info(drop_receipts)").fetchall() == receipt_schema
        assert tuple(db.execute("SELECT * FROM drop_receipts").fetchone()) == (1, mid, "done")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert not db.execute(
            f"SELECT 1 FROM messages WHERE id=? AND {storage.CONTEXT_TURN_FILTER}", (mid,)
        ).fetchone()


def test_manage_todo_expanded_text_syncs_origin_turn_without_duplicate_task(
    monkeypatch, tmp_path
):
    client = _make_client(monkeypatch, tmp_path)
    with storage.database() as db:
        orig_id = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES (NULL, '提醒我抢13.26的', '', ?, 0, 0)""",
            (subtasks.now(),),
        ).lastrowid

    ok, payload, _, _ = tools.execute_tool(
        "manage_todo",
        {
            "action": "create",
            "content": "今天（12.17）14:45 抢 12.31 上海南→宜兴 T8211（13:26-14:59）高铁票",
        },
        {"id": orig_id, "content": "提醒我抢13.26的", "domain": None},
    )
    assert ok is True
    todo_mid = payload["message_id"]
    assert todo_mid != orig_id

    with storage.database() as db:
        orig = db.execute("SELECT * FROM messages WHERE id=?", (orig_id,)).fetchone()
        todo_msg = db.execute("SELECT * FROM messages WHERE id=?", (todo_mid,)).fetchone()
        task_rows = db.execute("SELECT * FROM tasks ORDER BY source_msg_id").fetchall()

    assert orig["domain"] == "daily"
    assert orig["archived"] == 1
    assert orig["domain_locked"] == 0
    assert todo_msg["domain"] == "daily"
    assert todo_msg["archived"] == 1
    assert todo_msg["filed"] == 1
    assert [r["source_msg_id"] for r in task_rows] == [todo_mid]

    # Duplicate manage_todo / POST /api/tasks for the same active todo must deduplicate.
    ok2, payload2, _, _ = tools.execute_tool(
        "manage_todo",
        {
            "action": "create",
            "content": "今天（12.17）14:45 抢 12.31 上海南→宜兴 T8211（13:26-14:59）高铁票",
        },
        {"id": orig_id, "content": "提醒我抢13.26的", "domain": "daily"},
    )
    assert ok2 is True
    assert payload2["message_id"] == todo_mid

    res = client.post(
        "/api/tasks",
        json={"title": "今天（12.17）14:45 抢 12.31 上海南→宜兴 T8211（13:26-14:59）高铁票"},
    )
    assert res.status_code == 200
    assert res.json()["id"] == todo_mid

    tasks_list = client.get("/api/tasks?status=all").json()
    assert len(tasks_list) == 1
    assert tasks_list[0]["id"] == todo_mid


def test_manage_todo_respects_locked_or_different_origin_domain(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)
    with storage.database() as db:
        locked_id = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES ('work', '提醒我看下周报', '', ?, 1, 1)""",
            (subtasks.now(),),
        ).lastrowid
        other_id = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES ('stock', '顺便加个买票待办', '', ?, 1, 0)""",
            (subtasks.now(),),
        ).lastrowid

    ok1, _, _, _ = tools.execute_tool(
        "manage_todo",
        {"action": "create", "content": "周五下班前提交周报"},
        {"id": locked_id, "content": "提醒我看下周报", "domain": "work"},
    )
    ok2, _, _, _ = tools.execute_tool(
        "manage_todo",
        {"action": "create", "content": "买回程高铁票"},
        {"id": other_id, "content": "顺便加个买票待办", "domain": "stock"},
    )
    assert ok1 and ok2

    with storage.database() as db:
        assert db.execute("SELECT domain FROM messages WHERE id=?", (locked_id,)).fetchone()[0] == "work"
        assert db.execute("SELECT domain FROM messages WHERE id=?", (other_id,)).fetchone()[0] == "stock"


def test_manual_patch_domain_never_creates_or_drops_tasks(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    with storage.database() as db:
        chat_mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES (NULL, '提醒我明天抢13.26的高铁票', '好的已记下', ?, 0)""",
            (subtasks.now(),),
        ).lastrowid
        explicit_todo_mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,filed)
               VALUES ('daily', '周五发项目复盘', '已加入待办。', ?, 1, 1)""",
            (subtasks.now(),),
        ).lastrowid
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES (?, 'done')", (explicit_todo_mid,))

    # Reclassifying a chat message with task keywords into 'daily' must NOT create a task.
    res = client.patch(f"/api/messages/{chat_mid}", json={"domain": "daily"})
    assert res.status_code == 200
    assert res.json()["domain"] == "daily"
    assert res.json()["is_task"] == 0
    assert res.json()["domain_locked"] == 1

    # Reclassifying an explicit done task to 'work' and back to 'daily' preserves its status.
    res2 = client.patch(f"/api/messages/{explicit_todo_mid}", json={"domain": "work"})
    assert res2.status_code == 200
    assert res2.json()["is_task"] == 1
    assert res2.json()["task_status"] == "done"

    res3 = client.patch(f"/api/messages/{explicit_todo_mid}", json={"domain": "daily"})
    assert res3.status_code == 200
    assert res3.json()["task_status"] == "done"

    # Only toggling filed must NOT lock domain_locked.
    with storage.database() as db:
        plain_mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES (NULL, '随便聊聊', '嗯嗯', ?, 0, 0)""",
            (subtasks.now(),),
        ).lastrowid
    res4 = client.patch(f"/api/messages/{plain_mid}", json={"filed": True})
    assert res4.status_code == 200
    assert res4.json()["filed"] == 1
    assert res4.json()["domain_locked"] == 0

    with storage.database() as db:
        rows = db.execute("SELECT source_msg_id, status FROM tasks ORDER BY source_msg_id").fetchall()
    assert [(r["source_msg_id"], r["status"]) for r in rows] == [(explicit_todo_mid, "done")]


def test_semantic_router_apply_domain_update_never_silently_creates_tasks(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES (NULL, '我明天要去宜兴，提醒我带伞吗', '记得带伞', ?, 0)""",
            (subtasks.now(),),
        ).lastrowid
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        updated = semantic_router.apply_domain_update(db, mid, "daily", sync_record=True)
        assert updated is True
        assert db.execute("SELECT 1 FROM tasks WHERE source_msg_id=?", (mid,)).fetchone() is None
        assert db.execute("SELECT 1 FROM daily_notes WHERE source_msg_id=?", (mid,)).fetchone() is not None


def test_space_discovery_and_apply_space_respect_domain_locked(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)
    now = datetime.now().astimezone()
    with storage.database() as db:
        m1 = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES ('work', '胶片摄影器材清单锁定在工作', 'ok', ?, 1, 1)""",
            (now.isoformat(),),
        ).lastrowid
        m2 = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES (NULL, '胶片摄影冲洗店推荐', 'ok', ?, 0, 0)""",
            (now.isoformat(),),
        ).lastrowid
        m3 = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,domain_locked)
               VALUES (NULL, '胶片摄影富士负片色彩', 'ok', ?, 0, 0)""",
            (now.isoformat(),),
        ).lastrowid
        spaces = storage.spaces(db, False)
        samples = space_discovery.recent_samples(db, spaces, now=now)
        assert m1 not in samples
        assert m2 in samples and m3 in samples

    suggestion = space_discovery.Suggestion(
        name="胶片摄影",
        reason="多次讨论胶片摄影",
        keywords=["胶片摄影"],
        slug=space_discovery.slug_for("胶片摄影"),
        matched_message_ids=[m1, m2, m3],
        count=3,
    )
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        res = wiki.apply_space(db, suggestion)
        assert m1 not in res["matched_message_ids"]
        assert db.execute("SELECT domain FROM messages WHERE id=?", (m1,)).fetchone()[0] == "work"
        assert db.execute("SELECT domain FROM messages WHERE id=?", (m2,)).fetchone()[0] == suggestion.slug


@pytest.mark.parametrize(
    ("full_name", "short_name", "model_online"),
    [("Personal Agent", "PA", True), ("Artificial Intelligence", "AI", False)],
)
def test_space_suggestions_keep_full_names_as_search_phrases(
    monkeypatch, tmp_path, full_name, short_name, model_online
):
    client = _make_client(monkeypatch, tmp_path)
    model_drafts = {
        "suggestions": [
            {"name": full_name, "keywords": ["权限模型"], "reason": "多次讨论"}
        ],
    }
    monkeypatch.setattr(
        aux_llm, "complete", lambda *args, **kwargs: model_drafts if model_online else {}
    )
    with storage.database() as db:
        for content in (f"{full_name} 权限模型", f"今天分析 {full_name}"):
            db.execute(
                "INSERT INTO messages(content, reply, created_at, archived) VALUES (?, '', ?, 0)",
                (content, subtasks.now()),
            )
    (suggestion,) = client.post("/api/spaces/suggest").json()["suggestions"]
    assert suggestion["name"] == short_name
    assert suggestion["count"] == 2
    assert full_name in suggestion["keywords"]
    response = client.post("/api/spaces/apply", json=suggestion)
    assert response.status_code == 200
    space = response.json()["space"]
    assert router.keyword_match(f"分析{full_name}配置", [space]) == space["slug"]
    assert router.keyword_match(f"分析{short_name}配置", [space]) == space["slug"]
    assert router.keyword_match("space mail personal intelligence", [space]) is None
    state = dreaming.meta()
    state["pending_proposals"].append(
        {"id": "route-test", "space_slug": space["slug"], "keyword": "编排流程"}
    )
    dreaming.save(state)
    assert client.post(
        "/api/proposals/route-test/resolve", json={"action": "accept"}
    ).status_code == 200
    with storage.database() as db:
        updated = wiki.require_space(db, space["slug"])
    assert router.space_keywords(updated) == [*suggestion["keywords"], "编排流程"]


def test_space_name_limit_only_applies_to_new_suggestions(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    name = "Unabridged Custom Space"
    proposal = {"name": name, "reason": "常见主题", "keywords": ["自定义主题"]}
    with pytest.raises(ValueError, match="at most 6"):
        space_discovery.Draft.model_validate(proposal)
    for raw_name, name_expected in (("Python", "Python"), ("Investment / Stock", "股票")):
        assert (
            space_discovery.Draft.model_validate(dict(proposal, name=raw_name)).name
            == name_expected
        )
    with storage.database() as db:
        ids = [
            db.execute(
                "INSERT INTO messages(content, reply, created_at, archived) VALUES (?, '', ?, 0)",
                (f"自定义主题{suffix}", subtasks.now()),
            ).lastrowid
            for suffix in ("甲", "乙")
        ]
    accepted = client.post(
        "/api/spaces/apply",
        json=dict(
            proposal, slug=space_discovery.slug_for(name), matched_message_ids=ids, count=2
        ),
    )
    assert accepted.status_code == 200
    assert accepted.json()["space"]["name"] == name
    response = client.post("/api/spaces", json={"name": "我的另一个自定义空间名称"})
    assert response.status_code == 200
    slug = response.json()["slug"]
    edited = client.patch(f"/api/spaces/{slug}", json={"name": "Modified Long Space Name"})
    assert edited.json()["name"] == "Modified Long Space Name"


def test_harness_prompt_purity_and_delegation_principles(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES (NULL, '宜兴元旦有啥好玩的', '', ?, 0)""",
            (subtasks.now(),),
        ).lastrowid
        env = harness.assemble_prompt(
            db,
            domain=None,
            turn={"id": mid, "content": "宜兴元旦有啥好玩的", "domain": None},
            text_for_model="宜兴元旦有啥好玩的",
        )
    full = env.full_system_prompt
    assert "Never expose drafts, self-talk, or process narration" in full
    assert "Routine replies need no `assign_space`" in full
    assert "status or one read-only command" in full
    assert "immediately call `dispatch_subtask` for any code edit" in full
    assert "Acknowledge in one sentence and stop." in full


def test_cli_chat_handles_late_phase_update_to_drop_commentary(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)

    class LatePhaseAdapter:
        name = "codex"

        def is_configured(self):
            return True

        async def stream(self, turn, cancel_event=None):
            # First message streams without phase, then item/completed reports phase=commentary.
            yield RuntimeEvent("delta", "我先查一下实时信息…", {"message_id": "m1"})
            yield RuntimeEvent("delta", "", {"message_id": "m1", "phase": "commentary"})
            yield RuntimeEvent("delta", "宜兴冬天很适合去窑湖小镇和竹海。", {"message_id": "m2", "phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: LatePhaseAdapter())
    events = list(
        cli_chat.stream(
            "codex",
            "test-model",
            [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "宜兴有啥好玩的"},
            ],
            [],
        )
    )
    deltas = [e["delta"] for e in events if "delta" in e]
    assert deltas == ["宜兴冬天很适合去窑湖小镇和竹海。"]


def test_aux_llm_uses_low_effort_for_codex_and_relaxed_timeout(monkeypatch, tmp_path):
    from backend.runtime import adapters, aux_llm, codex_catalog

    _make_client(monkeypatch, tmp_path)
    captured = {}

    class CaptureCodexAdapter:
        name = "codex"
        supports_auxiliary_cli = True

        async def stream(self, turn, cancel_event=None):
            captured["effort"] = turn.effort
            captured["timeout"] = turn.timeout
            captured["auxiliary"] = turn.auxiliary
            yield RuntimeEvent("delta", '{"ok": true}')
            yield RuntimeEvent("done")

    monkeypatch.setattr(aux_llm, "internal_routes", lambda: [("codex", "gpt-5.4")])
    monkeypatch.setattr(codex_catalog, "supports", lambda p, m, e: p == "codex" and e == "low")
    monkeypatch.setattr(adapters, "get_adapter", lambda p: CaptureCodexAdapter())

    res = aux_llm.complete([{"role": "user", "content": "hi"}], structured=True, internal=True)
    assert res == {"ok": True}
    assert captured["effort"] == "low"
    assert captured["timeout"] >= 35
    assert captured["auxiliary"] is True


def test_space_discovery_and_dreaming_reject_generic_filler_proposals(monkeypatch, tmp_path):
    _make_client(monkeypatch, tmp_path)
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: {})
    now = datetime.now().astimezone()
    with storage.database() as db:
        for text in [
            "可以帮我看一下这个现在怎么处理吗",
            "这个现在可以继续优化一下吗",
            "现在可以再确认一下这个情况吗",
        ]:
            db.execute(
                """INSERT INTO messages(domain,content,reply,created_at,archived,filed,domain_locked)
                   VALUES (NULL, ?, 'ok', ?, 0, 0, 0)""",
                (text, now.isoformat()),
            )
    # Offline fallback must NOT propose function/filler words like '可以'/'现在'/'这个'.
    assert space_discovery.suggest(minimum=2, now=now) == []

    # dreaming.keyword & learn must filter out truncated generic action phrases.
    assert dreaming.keyword("帮我调研一下现在有哪些工具") == ""
    assert dreaming.keyword("可以帮我看一下吗") == ""
    assert dreaming.keyword("今天帮我整理京都行程和酒店") == "京都"
    assert dreaming.keyword("长桥港美股接口调研") == "长桥港美股接"
