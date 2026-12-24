import sqlite3
from datetime import UTC, datetime, timedelta

from test_semantic_routing import client, env_home  # noqa: F401
from test_topics_and_dreaming import add_subtask, add_turn
from test_topics_lifecycle import seed_topic

from backend.core import storage
from backend.knowledge import dreaming, topics


def test_summary_counts_search_and_ungrouped(client, monkeypatch):  # noqa: F811
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, mid = seed_topic(db, now, "设计交接", pinned=1)
        other, other_mid = seed_topic(db, now, "另一个主题", status="done")
        db.execute("UPDATE messages SET reply='Straße 审阅' WHERE id=?", (mid,))
        todo = add_turn(db, now, "归档待办", topic_id=tid, filed=1)
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo'),(?,'done')", (todo, mid))
        task = add_subtask(db, now, other_mid, mid, None, "复核凭据。")
        add_subtask(db, now, mid, None, None, "已复核。")
        add_turn(db, now, "回传记录", topic_id=tid, callback_subtask_id=task)
        inbox = add_turn(db, now, "未归类正文", reply="查询线索")
        add_turn(db, now, "另一个空间", "work", topic_id=tid)
        add_turn(db, now, "隐藏的私有工具", tool_calls='[{"name":"update_profile"}]')
        topics.write_topic(db, "daily", {"title": "无记录的空话题"}, now.isoformat())
    path = "/api/spaces/daily/topics"
    legacy = client.get(path, params={"view": "full"}).json()
    assert legacy["topics"][0]["turns"][0]["id"] == mid
    # Summary must never invoke the legacy hydration or read Dreaming snapshots.
    def unexpected(*args, **kwargs):
        raise AssertionError("summary hit a full-detail path")
    monkeypatch.setattr(topics, "_space_rows", unexpected)
    monkeypatch.setattr(topics, "_subtasks_by_message", unexpected)
    monkeypatch.setattr(dreaming, "attach_topic_followups", unexpected)
    result = client.get(path, params={"view": "summary"}).json()
    primary, done = result["topics"]
    assert [primary["id"], done["id"]] == [tid, other]
    counts = {"turn_count": 1, "subtask_count": 2, "todo_count": 2, "open_todo_count": 1}
    assert all(primary[k] == legacy["topics"][0][k] == value for k, value in counts.items())
    assert done["subtask_count"] == 0  # the task moved to a new anchor
    assert not {"turns", "subtasks", "todos", "next_action_items"} & primary.keys()
    assert result["ungrouped_turns"] == [{"id": inbox, "created_at": now.isoformat(), "content": "未归类正文"}]
    for query in ("交接", "STRASSE", "复核凭据", "调研接入"):
        found = client.get(path, params={"view": "summary", "q": query}).json()
        assert [x["id"] for x in found["topics"]] == [tid]
    assert client.get(path, params={"view": "summary", "q": "查询线索"}).json()["ungrouped_turns"] == result["ungrouped_turns"]
    filtered = client.get(path, params={"view": "summary", "status": "done", "limit": 1}).json()
    assert [x["id"] for x in filtered["topics"]] == [other]
    assert not filtered["ungrouped_turns"]


def test_summary_no_search_does_not_read_large_columns_of_grouped_rows(env_home):  # noqa: F811
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, mid = seed_topic(db, now, "性能回归检查")
        other, _ = seed_topic(db, now, "同空间另一话题")
        for idx in range(32):
            msg = add_turn(db, now, str(idx), topic_id=other, reply="大段回复" * 9000)
            add_subtask(db, now, msg, None, None, "大段报告" * 9000)
        add_subtask(db, now, mid, None, None, "报告" * 9000)
        statements = []
        db.set_trace_callback(statements.append)
        forbidden = {"messages": {"content", "reply", "tool_calls", "quoted_text"},
                     "subtasks": {"prompt", "result", "closeout"}}
        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in forbidden.get(table, ()):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorize)
        try:
            result = topics.fetch_space_topic_summaries(db, "daily", status="active")
        finally:
            db.set_authorizer(None)
            db.set_trace_callback(None)
        assert {item["id"]: item["subtask_count"] for item in result["topics"]} == {tid: 1, other: 32}
        assert len(statements) == 1
        assert "SELECT m.*" not in statements[0] and "SELECT s.*" not in statements[0]
        plan = "\n".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statements[0]))
        assert "idx_messages_topic" in plan and "subtask_by_anchor" in plan


def test_detail_timeline_anchors_and_chat_metadata(client):  # noqa: F811
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, anchor = seed_topic(db, now, "已联动的主题", status="paused")
        older = add_turn(db, now - timedelta(days=1), "旧记录", topic_id=tid)
        other, other_mid = seed_topic(db, now, "另一个话题")
        task = add_subtask(db, now, other_mid, anchor, None, "回归完成。")
        result_mid = add_turn(db, now, "回传记录", topic_id=tid, callback_subtask_id=task)
        db.execute("UPDATE subtasks SET result_message_id=? WHERE id=?", (result_mid, task))
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (older,))
        ungrouped = add_turn(db, now, "未归类")
    detail = client.get(f"/api/topics/{tid}").json()
    assert detail["id"] == tid and detail["status"] == "paused"
    assert detail["next_action_items"] == []
    assert [r["id"] for r in detail["turns"]] == [anchor, older]
    assert detail["turns"][0]["subtask_ids"] == [task]
    assert detail["turns"][1]["subtask_ids"] == []
    assert [r["id"] for r in detail["subtasks"]] == [task]
    assert detail["subtasks"][0]["result_message_id"] == result_mid
    assert detail["todos"][0]["message_id"] == older
    assert client.get(f"/api/topics/{other + 100}").status_code == 404
    message = client.get(f"/api/messages/{anchor}").json()
    assert (message["topic_title"], message["topic_status"]) == (detail["title"], detail["status"])
    history = {r["id"]: r for r in client.get("/api/messages?view=history").json()["messages"]}
    assert history[anchor]["topic_title"] == detail["title"]
    assert history[anchor]["topic_status"] == "paused"
    assert history[ungrouped]["topic_title"] is None and history[ungrouped]["topic_status"] is None


def test_manual_topic_assignment_rejects_subtask_callbacks(client):  # noqa: F811
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, anchor = seed_topic(db, now, "回归验证")
        task = add_subtask(db, now, anchor, anchor, None, "回归完成。")
        callback = add_turn(db, now, "", reply="回归完成。", callback_subtask_id=task)
        db.execute("UPDATE subtasks SET result_message_id=? WHERE id=?", (callback, task))
        regular = add_turn(db, now, "补充验证记录")

    for target in (tid, 0):
        response = client.patch(f"/api/messages/{callback}", json={"topic_id": target, "filed": True})
        assert response.status_code == 422
        assert response.json()["detail"] == "子任务回传消息不能手动修改所属话题"
    with storage.database() as db:
        row = db.execute("SELECT topic_id, topic_locked, filed FROM messages WHERE id=?", (callback,)).fetchone()
        assert tuple(row) == (None, 0, 0)
    assert client.patch(f"/api/messages/{callback}", json={"filed": True}).status_code == 200

    response = client.patch(f"/api/messages/{regular}", json={"topic_id": tid})
    assert response.status_code == 200
    assert response.json()["topic_id"] == tid and response.json()["topic_locked"]
    detail = client.get(f"/api/topics/{tid}").json()
    assert {turn["id"] for turn in detail["turns"]} == {anchor, regular}
    assert detail["subtasks"][0]["result_message_id"] == callback
    summary = client.get("/api/spaces/daily/topics?view=summary").json()
    assert summary["topics"][0]["turn_count"] == 2
    assert summary["ungrouped_turns"] == []
