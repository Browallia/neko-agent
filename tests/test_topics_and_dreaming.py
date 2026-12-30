# ruff: noqa: F811
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_semantic_routing import MockRuntimeAdapter, client, env_home  # noqa: F401

from backend.core import storage, todos
from backend.knowledge import dreaming, routines, topics
from backend.runtime import adapters, aux_llm


def add_turn(db, now, content, domain="daily", reply="", **fields):
    columns = dict(
        domain=domain,
        content=content,
        reply=reply,
        created_at=now.isoformat(),
        archived=1,
    )
    columns.update(fields)
    return db.execute(
        f"INSERT INTO messages({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
        tuple(columns.values()),
    ).lastrowid


def add_subtask(db, now, source, anchor, callback, result):
    return db.execute(
        """INSERT INTO subtasks(message_id,anchor_message_id,result_message_id,title,prompt,
                                 target_provider,target_model,status,created_at,finished_at,result)
           VALUES(?,?,?,'调研接入方式与核心功能','查询公开文档','codex','default','done',?,?,?)""",
        (source, anchor, callback, now.isoformat(), now.isoformat(), result),
    ).lastrowid


@pytest.mark.real_storage_init
def test_topic_migration_is_idempotent_and_filters_callback(env_home):  # noqa: F811
    now = datetime.now().astimezone()
    with storage.database() as db:
        mid = add_turn(db, now, "明确的计划", domain_locked=1)
        blank = add_turn(db, now, " ")
        tid = add_subtask(db, now, mid, None, None, "已完成。")
        callback = add_turn(db, now, "", reply="已完成。", callback_subtask_id=tid)
        db.execute(
            "UPDATE subtasks SET result_message_id=? WHERE id=?", (callback, tid)
        )
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))
        db.execute("DROP VIEW memory_entries")
        db.execute("DROP INDEX idx_messages_topic")
        db.execute("ALTER TABLE messages DROP COLUMN topic_locked")
        db.execute("ALTER TABLE messages DROP COLUMN topic_id")
        db.execute("ALTER TABLE dream_briefings DROP COLUMN highlights_json")
        db.execute("DROP TABLE space_topics")
        db.execute("""CREATE VIEW memory_entries AS
                      SELECT id,domain,created_at,archived,reply,coalesce(nullif(content,''),'附件') content
                      FROM messages""")
    storage.init()
    storage.init()
    with storage.database() as db:
        assert tuple(
            db.execute(
                "SELECT domain_locked,topic_id,topic_locked FROM messages WHERE id=?",
                (mid,),
            ).fetchone()
        ) == (1, None, 0)
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        assert (
            db.execute(
                "SELECT result_message_id FROM subtasks WHERE id=?", (tid,)
            ).fetchone()[0]
            == callback
        )
        assert (
            db.execute(
                "SELECT content FROM memory_entries WHERE id=?", (blank,)
            ).fetchone()[0]
            == ""
        )
        assert (
            db.execute(
                "SELECT 1 FROM memory_entries WHERE id=?", (callback,)
            ).fetchone()
            is None
        )
        assert "highlights_json" in [
            row["name"] for row in db.execute("PRAGMA table_info(dream_briefings)")
        ]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_dream_reclassifies_before_reporting_and_refreshes_manual_briefing(
    client, monkeypatch
):  # noqa: F811
    now = datetime.now().astimezone()
    with storage.database() as db:
        mid = add_turn(
            db,
            now,
            "帮我查下长桥 CLI 怎么接",
            domain=None,
            archived=0,
            reply="长桥 CLI 支持行情查询。",
        )
        callback = add_turn(db, now, "", reply="接入调研完成。")
        tid = add_subtask(db, now, mid, None, callback, "支持查询行情和持仓。")
        db.execute(
            "UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, callback)
        )
        db.execute("UPDATE spaces SET archived=1 WHERE slug='life'")
        add_turn(db, now, "已归档空间的记录", "life")
        sid = db.execute("SELECT id FROM schedules WHERE kind='dreaming'").fetchone()[0]

    def respond(turn):
        body = json.loads(turn.messages[-1]["content"])
        if "existing_topics" in body:
            return {
                "topics": [
                    {
                        "id": body["messages"][0]["topic_id"],
                        "title": "长桥 CLI 接入与功能调研",
                        "status": "done",
                        "message_ids": [mid],
                        "conclusion": "支持查询行情和持仓。",
                    }
                ]
            }
        if "open_topics" in body:
            return {"updates": [{
                "topic_id": body["open_topics"][0]["id"], "action": "mark_done",
                "evidence_subtask_id": tid, "evidence_quote": "支持查询行情和持仓",
                "reason": "长桥 CLI 接入调研已验证",
            }]}
        if "decisions" in body:
            return {}
        if "turns" in body and "spaces" in body:
            return {
                "assignments": [{"id": mid, "domain": "stock", "confidence": "high"}]
            }
        return {}

    adapter = MockRuntimeAdapter(respond)
    monkeypatch.setattr(aux_llm, "routes", lambda: [(adapter.name, "default")])
    monkeypatch.setattr(adapters, "get_adapter", lambda _: adapter)
    routines.run(sid, manual=True, now=now)
    day = now.date().isoformat()
    entry = next(d for d in client.get("/api/dreams").json() if d["day"] == day)
    report = entry["report"]
    assert report["version"] == 2
    assert [item["status"] for item in report["topics"]] == ["done"]
    assert report["stats"]["active_topics"] == 1
    assert "核心主题进展" in entry["memory"]
    assert entry["memory"] == dreaming.render_dream_markdown(report)
    assert not (storage.MEM / "dreams" / f"{day}.md").exists()
    assert report == json.loads((storage.MEM / "dreams" / f"{day}.json").read_text())
    assert report["brief_note"] == ""
    assert "整理并归类了 1 条未归类对话" in entry["memory"]
    assert all(
        text not in entry["memory"] for text in ("0 轮", "生活", "附件", "最近对话：")
    )
    with storage.database() as db:
        (topic,) = topics.fetch_space_topics(db, "stock")["topics"]
        topic_id = topic["id"]
        assert (topic["status"], topic["turn_count"], topic["subtask_count"]) == (
            "done",
            1,
            1,
        )
        assert tuple(
            db.execute(
                "SELECT domain,topic_id FROM messages WHERE id=?", (callback,)
            ).fetchone()
        ) == ("stock", topic_id)
    routines.run(sid, manual=True, now=now)
    with storage.database() as db:
        # Exercise the manual override without moving the clock before the fixture activity.
        card = next(
            c
            for c in dreaming.hub_cards(db, now, ready=False)
            if c["kind"] == "dreaming"
        )
        assert card["headline"] == report["headline"]
        assert card["top_topics"][0]["topic_id"] == topic_id
        assert card["stats"]["reclassified_turns"] == 0
        assert (
            db.execute("SELECT summary FROM dream_briefings").fetchone()[0]
            == ""
        )
        assert (
            db.execute("SELECT last_scheduled_day FROM schedules").fetchone()[0] is None
        )


def test_fallback_grouping_and_topic_api(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    now = datetime.now().astimezone()
    with storage.database() as db:
        mid = add_turn(
            db, now - timedelta(minutes=20), "宜兴元旦出行与高铁票", domain_locked=1
        )
        follow = add_turn(db, now - timedelta(minutes=19), "继续啊 又断了")
        remind = add_turn(db, now - timedelta(minutes=18), "提醒我抢13.26的")
        todo = add_turn(db, now - timedelta(minutes=18), "14:45 抢宜兴高铁票", filed=1)
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (todo,))
        anchor = add_turn(
            db, now - timedelta(minutes=16), "宜兴元旦景点安排", reply_to=mid
        )
        callback = add_turn(db, now, "", "stock")
        tid = add_subtask(
            db,
            now,
            mid,
            anchor,
            callback,
            "> **结论**：宜兴景点已安排。\n\n密码: Abc9xK2mP7q",
        )
        db.execute(
            "UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, callback)
        )
        separate = add_turn(db, now, "备份相册")
        noise = add_turn(db, now - timedelta(hours=3), "Neko 现在有哪些能力？")
        excluded = add_turn(db, now, "我的密码: Abc9xK2mP7q", "daily")
        another = add_turn(db, now, "股票动态梳理", "stock")
    result = topics.backfill_topics(now)
    assert result["spaces"]["daily"]["assigned"] == 6
    assert topics.backfill_topics(now)["spaces"]["daily"]["assigned"] == 0
    data = client.get("/api/spaces/daily/topics?q=宜兴").json()
    (group,) = data["topics"]
    target = group["id"]
    assert {row["id"] for row in group["turns"]} == {mid, follow, remind, anchor}
    assert group["todos"][0]["message_id"] == todo
    assert group["subtasks"][0]["id"] == tid
    assert "宜兴景点已安排。" in group["subtasks"][0]["conclusion"]
    assert "Abc9xK2mP7q" not in str(data)
    with storage.database() as db:
        assert (
            db.execute("SELECT domain FROM messages WHERE id=?", (mid,)).fetchone()[0]
            == "daily"
        )
        assert all(
            row[0] is None
            for row in db.execute(
                "SELECT topic_id FROM messages WHERE id IN (?,?)", (noise, excluded)
            )
        )
        separate_id = db.execute(
            "SELECT topic_id FROM messages WHERE id=?", (separate,)
        ).fetchone()[0]
        stock_id = db.execute(
            "SELECT topic_id FROM messages WHERE id=?", (another,)
        ).fetchone()[0]
        sid = db.execute("SELECT id FROM schedules WHERE kind='dreaming'").fetchone()[0]
    assert (
        client.post(
            f"/api/topics/{target}/merge", json={"target_topic_id": stock_id}
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/topics/{separate_id}/merge", json={"target_topic_id": target}
        ).status_code
        == 200
    )
    rename = client.patch(
        f"/api/topics/{target}", json={"title": "宜兴行程与票务", "pinned": True}
    )
    assert rename.json()["locked"] and rename.json()["pinned"]
    assert (
        client.patch(f"/api/messages/{mid}", json={"topic_id": stock_id}).status_code
        == 422
    )
    assert client.patch(f"/api/messages/{follow}", json={"topic_id": 0}).json()[
        "topic_locked"
    ]
    moved = client.patch(f"/api/messages/{mid}", json={"domain": "work"}).json()
    assert moved["topic_id"] is None and moved["domain_locked"]
    assert (
        client.patch(
            f"/api/messages/{mid}", json={"domain": "stock", "topic_id": stock_id}
        ).json()["topic_id"]
        == stock_id
    )
    routines.run(sid, manual=True, now=now)
    old = storage.MEM / "dreams" / "2020-01-01.md"
    old.write_text("# 旧报告", encoding="utf8")
    old.with_suffix(".json").write_text("{bad", encoding="utf8")
    entries = client.get("/api/dreams").json()
    assert next(e for e in entries if e["day"] == old.stem)["report"] is None
    assert all(
        text not in entries[0]["memory"]
        for text in ("> **", "Abc9xK2mP7q", "0 轮", "陪着你")
    )
    briefing = client.get("/api/briefing").json()
    assert {"headline", "top_topics", "stats"} <= next(
        c for c in briefing["cards"] if c["kind"] == "dreaming"
    ).keys()


def test_sentence_cleaner_uses_complete_lines_and_conclusions():
    assert (
        topics.strip_markdown_plain("> **结论**：已锁定车次。\n- 已设提醒。", 12)
        == "结论：已锁定车次。"
    )
    assert (
        topics.strip_markdown_plain(
            "这里是一大段无法在当前长度内显示的文字\n已完成核对。", 8
        )
        == "已完成核对。"
    )


def test_model_clustering_accepts_only_eligible_unlocked_same_space_turns(
    env_home, monkeypatch
):  # noqa: F811
    now = datetime.now().astimezone()
    with storage.database() as db:
        root = add_turn(db, now, "宜兴元旦行程与高铁票", domain_locked=1)
        follow = add_turn(db, now, "继续啊")
        reminder = add_turn(db, now, "提醒我抢13.26的")
        todo = add_turn(db, now, "14:45 抢高铁票", topic_parent=reminder, filed=1)
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (todo,))
        other_space = add_turn(db, now, "工作安排", "work", domain_locked=1)
        private = add_turn(
            db, now, "私人资料", tool_calls='[{"name":"update_profile"}]'
        )
        locked = add_turn(db, now, "已手动移出主题", topic_locked=1)

    def respond(turn):
        payload = json.loads(turn.messages[-1]["content"])
        assert {row["id"] for row in payload["messages"]} == {
            root,
            follow,
            reminder,
            todo,
        }
        return {
            "topics": [
                {
                    "id": None,
                    "title": "宜兴元旦出行与高铁票",
                    "summary": "锁定宜兴高铁票并设置提醒。",
                    "message_ids": [
                        root,
                        follow,
                        reminder,
                        todo,
                        other_space,
                        private,
                        locked,
                    ],
                }
            ]
        }

    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    stats = topics.cluster_space_topics(
        "daily", now=now, adapter=MockRuntimeAdapter(respond)
    )
    assert stats == {"assigned": 4, "topics": 1}
    with storage.database() as db:
        result = topics.fetch_space_topics(db, "daily")
        (group,) = result["topics"]
        assert group["title"] == "宜兴元旦出行与高铁票"
        assert group["turn_count"] == 3 and group["open_todo_count"] == 1
        for mid in (other_space, private, locked):
            assert (
                db.execute(
                    "SELECT topic_id FROM messages WHERE id=?", (mid,)
                ).fetchone()[0]
                is None
            )


def test_dream_report_filters_current_and_historical_topics(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    now = datetime.now().astimezone()
    cutoff = now - timedelta(hours=24)
    with storage.database() as db:

        def linked(title, when, status="active", **fields):
            topic = topics.write_topic(
                db,
                "daily",
                dict(title=title, status=status, **fields),
                when.isoformat(),
            )
            mid = add_turn(db, when, title, topic_id=topic)
            if title in ("近期主题", "恰好一天"):
                add_turn(db, when, "补充证据", topic_id=topic)
            return topic, mid

        recent, _ = linked("近期主题", now - timedelta(hours=1))
        boundary, _ = linked("恰好一天", cutoff)
        stale, old_message = linked("过期主题", cutoff - timedelta(seconds=1))
        db.execute(
            "INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (old_message,)
        )
        db.execute(
            "UPDATE space_topics SET updated_at=? WHERE id=?", (now.isoformat(), stale)
        )
        completed, _ = linked("已完成主题", now, "done")
        paused, _ = linked("暂停主题", now, "paused")
        closed, _ = linked("已收尾主题", now - timedelta(days=6), progress="任务已完成")
        pending, pending_mid = linked("仍有待办的主题", now, progress="任务已完成")
        db.execute(
            "INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (pending_mid,)
        )
        refreshed, anchor = linked("子任务刚有进展", cutoff - timedelta(days=3))
        task = add_subtask(db, now - timedelta(minutes=5), anchor, None, None, "")
        db.execute(
            "UPDATE subtasks SET status='running', last_activity_at=finished_at, finished_at=NULL WHERE id=?",
            (task,),
        )
        topics.close_finished_topics(db, now.isoformat())
        report = dreaming.build_dream_report(
            db,
            now,
            review_data={"pending_proposals": []},
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
    generated = {item["topic_id"]: item for item in report["topics"]}
    assert generated.keys() == {recent, boundary, refreshed, pending}
    assert report["stats"]["active_topics"] == 4
    assert {todo["message_id"] for todo in report["todos"]} == {
        pending_mid,
    }

    def item(topic_id, **overrides):
        return {**generated[recent], "topic_id": topic_id, **overrides}

    report.pop("daily_delta")  # Exercise the legacy active-topic reader below.
    report["topics"] = [
        item(recent, last_activity_at=None),
        item(stale, last_activity_at=(now - timedelta(days=3)).isoformat()),
        item(completed),
        item(paused),
        item(closed),
        item(refreshed, last_activity_at=(now - timedelta(days=3)).isoformat()),
        item(pending, status="done"),
    ]
    report["headline"] = "旧标题指向已完成的主题"
    dreaming.write_report(report, "# 原始报告")
    folder = storage.MEM / "dreams"
    original = (folder / f"{report['day']}.json").read_bytes()
    legacy = folder / "2020-01-01.md"
    legacy.write_text(
        "# 旧报告\n\n## 核心主题进展\n### 无法验证状态的卡片\n\n## 待办\n- 保留待办\n"
    )
    older_day = (now.date() - timedelta(days=5)).isoformat()
    (folder / f"{older_day}.md").write_text("# 历史报告")
    (folder / f"{older_day}.json").write_text(json.dumps({**report, "day": older_day}))
    response = client.get("/api/dreams")
    assert response.status_code == 200
    fresh, older, markdown = response.json()
    assert [t["topic_id"] for t in fresh["report"]["topics"]] == [recent]
    assert fresh["report"]["topics"][0]["last_activity_at"]
    assert fresh["report"]["stats"]["active_topics"] == 1
    assert "旧标题" not in fresh["memory"]
    assert older["report"]["topics"] == []
    assert older["report"]["stats"]["active_topics"] == 0
    assert "核心主题进展" not in older["memory"]
    assert markdown["report"] is None and "保留待办" in markdown["memory"]
    assert "核心主题进展" not in markdown["memory"]
    assert "核心主题进展" in legacy.read_text()
    assert (folder / f"{report['day']}.json").read_bytes() == original
    space = {
        item["id"]: item
        for item in client.get("/api/spaces/daily/topics").json()["topics"]
    }
    assert space[closed]["status"] == "paused"
    assert space[stale]["status"] == "active"
    assert space[stale]["turns"][0]["id"] == old_message


def test_dream_report_reconciles_tasks_without_rewriting_snapshot(client):  # noqa: F811
    now = datetime.now().astimezone()
    yesterday = now - timedelta(days=1)
    created_at = yesterday.isoformat()
    with storage.database() as db:
        pending, completed, purged = [
            add_turn(db, yesterday, content) for content in ("仍待处理", "今日完成", "昨日完成")
        ]
        db.executemany(
            "INSERT INTO tasks(source_msg_id,status,completed_at) VALUES(?,?,?)",
            [(pending, "todo", None), (completed, "done", now.isoformat()),
             (purged, "done", created_at)],
        )
        todos.purge_completed(db, now.date())
        assert storage.task_statuses(db, [pending, completed, purged]) == {
            pending: "todo", completed: "done",
        }

    entries = [dict(
        message_id=mid, content=content, status="todo", created_at=created_at,
        space_slug="daily", space_name="日常", topic_id=None, topic_title="",
    ) for mid, content in [(pending, "仍待处理"), (completed, "今日完成"), (purged, "昨日完成")]]
    day = yesterday.date().isoformat()
    report = dict(
        version=2, day=day, headline="3 项待办待跟进",
        stats=dict(active_topics=0, open_todos=3, reclassified_turns=0, proposals=0),
        topics=[], todos=entries, insights=[], proposals=[], brief_note="", conflicts_text="",
    )
    dreaming.write_report(report, dreaming.render_dream_markdown(report))
    originals = {
        path: path.read_bytes()
        for path in (storage.MEM / "dreams").glob(f"{day}.*")
    }
    response = client.get("/api/dreams")
    assert response.status_code == 200
    (entry,) = response.json()
    assert entry["report"]["todos"] == [
        entries[0], {**entries[1], "status": "done"},
        {**entries[2], "status": "done", "archived": True},
    ]
    assert entry["report"]["stats"]["open_todos"] == 1
    assert "- [x] 昨日完成（日常） · 已归档" in entry["memory"]
    assert len(originals) == 1
    assert {path: path.read_bytes() for path in originals} == originals


def test_dream_clustering_does_not_reopen_done_topics_with_only_old_evidence(
    env_home, monkeypatch
):
    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    now = datetime.now().astimezone()
    with storage.database() as db:
        old = now - timedelta(hours=49)
        topic_id = topics.write_topic(
            db,
            "daily",
            {"title": "已完成的接入工作", "status": "done"},
            old.isoformat(),
        )
        mid = add_turn(db, old, "完成接入工作", topic_id=topic_id)

    def respond(turn):
        return {"topics": [{"id": topic_id, "status": "active", "message_ids": [mid]}]}

    topics.cluster_space_topics(
        "daily",
        now=now,
        adapter=MockRuntimeAdapter(respond),
        status_window=dreaming.TOPIC_ACTIVITY_WINDOW,
    )
    with storage.database() as db:
        topic = db.execute(
            "SELECT * FROM space_topics WHERE id=?", (topic_id,)
        ).fetchone()
        assert topic["status"] == "done"
        assert topic["last_activity_at"] == old.isoformat()


@pytest.mark.parametrize(
    ("suggested", "stored"),
    [("done", "active"), ("paused", "active"), ("active", "active"), (None, "active")],
)
def test_dream_clustering_leaves_state_transitions_to_reconciliation_and_decay(
    env_home, monkeypatch, suggested, stored
):
    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    now = datetime.now().astimezone()
    old = now - timedelta(hours=49)
    with storage.database() as db:
        mid = add_turn(db, old, "核对历史接入方案")

    def respond(turn):
        return {
            "topics": [
                {
                    "id": None,
                    "title": "历史接入方案核对",
                    "status": suggested,
                    "message_ids": [mid],
                }
            ]
        }

    assert topics.cluster_space_topics(
        "daily",
        now=now,
        adapter=MockRuntimeAdapter(respond),
        status_window=dreaming.TOPIC_ACTIVITY_WINDOW,
    ) == {"assigned": 1, "topics": 1}
    with storage.database() as db:
        row = db.execute(
            "SELECT t.status, t.last_activity_at FROM messages m "
            "JOIN space_topics t ON t.id=m.topic_id WHERE m.id=?",
            (mid,),
        ).fetchone()
        assert tuple(row) == (stored, old.isoformat())


@pytest.mark.parametrize("use_last_activity", [True, False])
def test_dream_clustering_reopens_topic_with_recent_running_subtask(
    env_home, monkeypatch, use_last_activity
):
    monkeypatch.setattr(aux_llm, "routes", lambda **kwargs: [])
    now = datetime(2026, 12, 19, 4, tzinfo=UTC)
    recent = now - timedelta(minutes=5)
    old = now - timedelta(days=15)
    with storage.database() as db:
        topic_id = topics.write_topic(
            db, "daily", {"title": "接入方案调研", "status": "done"}, old.isoformat()
        )
        anchor = add_turn(db, old, "调研接入方案", topic_id=topic_id)
        task_id = add_subtask(
            db, old if use_last_activity else recent, anchor, anchor, None, ""
        )
        db.execute(
            "UPDATE subtasks SET status='running', finished_at=NULL, last_activity_at=? WHERE id=?",
            (recent.isoformat() if use_last_activity else None, task_id),
        )

    def respond(turn):
        return {
            "topics": [{"id": topic_id, "status": "active", "message_ids": [anchor]}]
        }

    topics.cluster_space_topics(
        "daily",
        now=now,
        adapter=MockRuntimeAdapter(respond),
        status_window=dreaming.TOPIC_ACTIVITY_WINDOW,
    )
    with storage.database() as db:
        topic = db.execute(
            "SELECT status FROM space_topics WHERE id=?", (topic_id,)
        ).fetchone()
        assert topic["status"] == "active"
        assert dreaming._active_report_topics(db, now) == {(topic_id, "daily"): recent}


@pytest.mark.parametrize("offset", ["+08:00", "-07:00"])
def test_legacy_dream_report_day_ends_in_report_timezone(offset):
    midnight = datetime.fromisoformat(f"2026-12-19T00:00:00{offset}")
    now = midnight + timedelta(hours=48)
    card = {"topic_id": 1, "space_slug": "daily", "status": "active"}
    report = {"day": "2026-12-18", "topics": [card], "stats": {"open_todos": 0}}
    active = {(1, "daily"): now.astimezone(UTC)}

    expired = dreaming.filter_report_topics(report, active, now)
    assert expired["topics"] == []
    overlapping_now = now - timedelta(seconds=1)
    active[(1, "daily")] = overlapping_now.astimezone(UTC)
    overlapping = dreaming.filter_report_topics(report, active, overlapping_now)
    assert overlapping["topics"] == [
        {**card, "last_activity_at": overlapping_now.astimezone(UTC).isoformat()}
    ]
