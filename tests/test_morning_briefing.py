import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from test_semantic_routing import client, env_home  # noqa: F401
from test_topics_and_dreaming import add_turn

from backend.agent import compaction
from backend.core import delivery_gate, events, storage, todos
from backend.knowledge import dreaming, dreaming_briefing, routines
from backend.plugins.sdk import NotificationMessage

NOW = datetime(2026, 12, 19, 8, tzinfo=UTC)


def freeze_briefing(monkeypatch, instant):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(instant.isoformat())

        def astimezone(self, tz=None):
            return self

    monkeypatch.setattr(dreaming, "datetime", FixedDatetime)
    monkeypatch.setattr(dreaming_briefing, "datetime", FixedDatetime)


def test_schedule_patch_and_briefing_notifications(client, monkeypatch):  # noqa: F811
    seen = []

    def publish(kind, subject=None):
        if kind == "briefing":
            with storage.database() as db:
                seen.append(dreaming.briefing_time(db))

    monkeypatch.setattr(events, "publish", publish)
    assert (
        client.get("/api/briefing").json()["morning_briefing"]["scheduled_at"]
        == "09:00"
    )
    late = client.post("/api/schedules", json={"kind": "morning", "at": "10:00"}).json()
    early = client.post(
        "/api/schedules", json={"kind": "morning", "at": "07:30"}
    ).json()
    url = f"/api/schedules/{early['id']}"
    for body in (
        {},
        {"at": None},
        {"at": "9:00"},
        {"at": "12:60"},
        {"at": "24:00"},
        {"at": "07:30\n"},
        {"at": " 07:30"},
        {"enabled": 1},
        {"kind": "dreaming"},
    ):
        assert client.patch(url, json=body).status_code == 422
    assert client.patch(url, json={"at": "10:00"}).status_code == 409
    response = client.patch(url, json={"at": "06:45", "enabled": False})
    assert (response.json()["at"], response.json()["enabled"]) == ("06:45", 0)
    assert client.patch(url, json={"enabled": True}).status_code == 200
    assert client.delete(url).json() == {"deleted": early["id"]}
    assert client.patch(url, json={"at": "06:00"}).status_code == 404
    assert (
        client.patch(
            f"/api/schedules/{late['id']}", json={"enabled": False}
        ).status_code
        == 200
    )
    dream = next(
        row for row in client.get("/api/schedules").json() if row["kind"] == "dreaming"
    )
    assert (
        client.patch(f"/api/schedules/{dream['id']}", json={"at": "02:30"}).json()["at"]
        == "02:30"
    )
    assert seen == ["10:00", "07:30", "10:00", "06:45", "10:00", "09:00"]


def test_scheduler_publishes_at_configured_minute(env_home, monkeypatch):  # noqa: F811
    now = NOW.replace(hour=7, minute=30)
    routines.create(routines.Schedule(kind="morning", at="07:30"))
    times = iter([now - timedelta(seconds=1), now, now + timedelta(seconds=30)])
    seen = []

    class Clock(datetime):
        @classmethod
        def now(cls):
            return cls.fromisoformat(next(times).isoformat())

        def astimezone(self, tz=None):
            return self

    class StopScheduler(Exception):
        pass

    ticks = []

    async def sleep(_):
        if len(ticks) == 3:
            raise StopScheduler

    monkeypatch.setattr(routines, "datetime", Clock)
    monkeypatch.setattr(routines, "tick", lambda instant: ticks.append(instant))
    monkeypatch.setattr(routines.asyncio, "sleep", sleep)
    monkeypatch.setattr(events, "publish", lambda kind: seen.append(kind))
    with pytest.raises(StopScheduler):
        asyncio.run(routines.scheduler())
    assert seen == ["quotas", "quotas", "briefing"]
    assert len(ticks) == 3


def test_scheduler_starts_after_briefing_without_republishing(env_home, monkeypatch):  # noqa: F811
    now = NOW.replace(hour=10)
    seen = []
    monkeypatch.setattr(events, "publish", seen.append)
    routines.publish_minute(now, None)
    assert seen == ["quotas"]
    routines.publish_minute(now.replace(hour=0) + timedelta(days=1), now)
    assert seen == ["quotas", "quotas", "briefing"]


def test_manual_morning_readiness_and_dreaming_cutoff(client, monkeypatch):  # noqa: F811
    freeze_briefing(monkeypatch, NOW)
    job = routines.create(routines.Schedule(kind="morning", at="08:30"))
    day = NOW.date().isoformat()
    with storage.database() as db:
        assert dreaming.briefing_day_for(NOW, "08:30", db) == day
        assert dreaming.briefing_day_for(NOW, "08:31", db) == "2026-12-20"
        dreaming.queue_summary(db, day, "夜间整理完成", {}, "", [])
    before = client.get("/api/briefing").json()
    assert before["morning_briefing"]["ready"] is False
    assert not before["cards"]

    routines.run(job["id"], manual=True, now=NOW)
    client.delete(f"/api/schedules/{job['id']}")
    after = client.get("/api/briefing").json()
    assert after["morning_briefing"]["ready"] is True
    assert after["morning_briefing"]["scheduled_at"] == "09:00"
    assert after["cards"][0]["kind"] == "dreaming"
    freeze_briefing(monkeypatch, NOW + timedelta(days=1))
    assert client.get("/api/briefing").json()["morning_briefing"]["ready"] is False


def test_structured_briefing_empty_and_populated(client, monkeypatch):  # noqa: F811
    instant = NOW.replace(hour=9)
    freeze_briefing(monkeypatch, instant)
    day = instant.date().isoformat()
    empty = client.get("/api/briefing").json()
    assert empty["date"] == day and empty["cards"] == [] and "dreaming" in empty
    assert empty["morning_briefing"] == {
        "date": day,
        "scheduled_at": "09:00",
        "ready": True,
        "title": "今日早报",
        "headline": "今天暂无待跟进事项",
        "todos": [],
        "topics": [],
        "echoes": [],
        "stats": {"yesterday_turns": 0, "open_todos": 0, "active_topics": 0},
    }
    with storage.database() as db:
        db.execute("UPDATE spaces SET archived=1 WHERE slug='life'")
        for index, age in enumerate([1, 2, 3, 48, 49, 4, 5]):
            domain = "life" if index == 6 else "work"
            topic = db.execute(
                """INSERT INTO space_topics(space_slug,slug,title,summary,progress,status,
                   created_at,updated_at,last_activity_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    domain,
                    f"t-{index}",
                    f"主题 {index}",
                    "摘要",
                    "已更新进展",
                    "paused" if index == 5 else "active",
                    day,
                    day,
                    day,
                ),
            ).lastrowid
            add_turn(
                db, instant - timedelta(hours=age), "主题对话", domain, topic_id=topic
            )
            if index < 3:
                add_turn(db, instant - timedelta(hours=age), "继续推进", domain, topic_id=topic)
        overdue = add_turn(db, instant, "昨日到期")
        older = add_turn(db, instant, "前日到期")
        timed = add_turn(db, instant, "下午发布")
        untimed = add_turn(db, instant - timedelta(days=1), "继续整理")
        future = add_turn(db, instant, "明天发布")
        done = add_turn(db, instant, "已完成")
        db.executemany(
            "INSERT INTO tasks(source_msg_id,status,due_at) VALUES (?,?,?)",
            [
                (overdue, "todo", "2026-12-18 18:00:00"),
                (older, "todo", "2026-12-17 10:00:00"),
                (timed, "todo", day + " 14:00:00"),
                (untimed, "todo", None),
                (future, "todo", "2026-12-20 09:00:00"),
                (done, "done", "2026-12-18 12:00:00"),
            ],
        )
        db.execute(
            """INSERT INTO decision_echoes(decision_quote,due_date,created_at)
               VALUES ('核对发布效果',?,?)""",
            (day, day),
        )

    data = client.get("/api/briefing").json()
    assert data["date"] == day and "dreaming" in data
    assert {card["kind"] for card in data["cards"]} == {"echo", "rhythm"}
    result = data["morning_briefing"]
    assert [todo["id"] for todo in result["todos"]] == [older, overdue, timed, untimed]
    assert result["todos"][1]["due_at"] == "2026-12-18 18:00:00"
    assert result["todos"][2] == {
        "id": timed,
        "content": "下午发布",
        "summary": "下午发布",
        "due_at": day + " 14:00:00",
        "domain": "daily",
        "done": False,
    }
    assert [topic["title"] for topic in result["topics"]] == [
        "主题 0",
        "主题 1",
        "主题 2",
    ]
    assert result["topics"][0]["summary"] == "已更新进展"
    assert result["topics"][0]["space_label"]
    assert result["echoes"][0]["decision_quote"] == "核对发布效果"
    assert result["stats"] == {
        "yesterday_turns": 1,
        "open_todos": 4,
        "active_topics": 3,
    }
    assert client.patch(f"/api/tasks/{overdue}", json={"done": True}).status_code == 200
    updated = client.get("/api/briefing").json()["morning_briefing"]
    assert [todo["id"] for todo in updated["todos"]] == [older, timed, untimed]
    assert updated["stats"]["open_todos"] == 3


def test_morning_feed_manual_and_concurrent_daily_schedules(client, monkeypatch):  # noqa: F811
    first = routines.create(routines.Schedule(kind="morning", at="08:30"))
    second = routines.create(routines.Schedule(kind="morning", at="09:00"))
    now = NOW.replace(hour=9)
    emitted = []
    monkeypatch.setattr(events, "publish", lambda kind, subject=None: emitted.append((kind, subject)))

    def run(sid):
        return routines.run(sid, now=now)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(run, [first["id"], first["id"], second["id"], second["id"]]))
    messages = client.get("/api/messages").json()["messages"]
    assert len(messages) == 1
    scheduled = messages[0]
    assert scheduled["morning_briefing"] == {"layout_version": 2, "date": "2026-12-19", "sections": []}
    assert scheduled["system_record"] == 1
    assert scheduled["content"] == scheduled["reply"] == ""
    assert [mid for kind, mid in emitted if kind == "message"] == [scheduled["id"]]
    assert run(first["id"]) is None

    manual = client.post(f"/api/schedules/{first['id']}/run").json()
    assert manual["message_id"] != scheduled["id"] and "每日早报" in manual["result"]
    with storage.database() as db:
        runs = db.execute("SELECT * FROM schedules WHERE kind='morning'").fetchall()
        assert all(r["last_scheduled_day"] == "2026-12-19" for r in runs)
    history = client.get("/api/messages?view=history", params={"before": manual["message_id"]}).json()
    assert history["messages"][-1]["id"] == scheduled["id"]
    assert client.patch(f"/api/messages/{scheduled['id']}", json={"filed": True}).status_code == 422

    tomorrow = now + timedelta(days=1)
    preview = routines.run(first["id"], manual=True, now=tomorrow.replace(hour=7))
    automatic = routines.run(first["id"], now=tomorrow)
    assert preview["message_id"] != automatic["message_id"]
    assert routines.run(second["id"], now=tomorrow).get("message_id") is None


def test_morning_feed_sections_task_state_and_context(client):  # noqa: F811
    now = NOW.replace(hour=9)
    day = now.date().isoformat()
    state = dreaming.meta()
    state["pending_proposals"] = [
        {"id": "suggestion", "text": "整理发布记录"},
        {"id": "tomorrow", "briefing_day": "2026-12-20", "text": "明天处理"},
    ]
    dreaming.save(state)
    job = routines.create(routines.Schedule(kind="morning", at="09:00"))
    with storage.database() as db:
        late = add_turn(db, now, "补写发布说明", reply="已记下。")
        future = add_turn(db, now, "准备明天发布")
        db.executemany(
            "INSERT INTO tasks(source_msg_id,status,due_at) VALUES (?,'todo',?)",
            [(late, "2026-12-18 18:00:00"), (future, "2026-12-20 09:00:00")],
        )
        echo = db.execute(
            "INSERT INTO decision_echoes(decision_quote,due_date,created_at) VALUES ('检查发布效果',?,?)",
            (day, day),
        ).lastrowid
        topic = db.execute(
            """INSERT INTO space_topics(space_slug,slug,title,summary,created_at,updated_at,last_activity_at)
               VALUES ('work','release','发布','等待复核',?,?,?)""",
            (day, day, day),
        ).lastrowid
        add_turn(db, now, "准备发布", "work", topic_id=topic)
        add_turn(db, now, "复核发布", "work", topic_id=topic)
        before = storage.context_messages(db, "系统", "下一轮", None)
    baseline = compaction.context_state()

    result = routines.run(job["id"], now=now)
    path = f"/api/messages/{result['message_id']}"

    def sections():
        return {
            section["kind"]: section
            for section in client.get(path).json()["morning_briefing"]["sections"]
        }

    feed = sections()
    assert list(feed) == ["todos", "topics", "echoes", "proposals"]
    assert [(t["id"], t["due_at"]) for t in feed["todos"]["items"]] == [
        (late, "2026-12-18 18:00:00")
    ]
    assert feed["todos"]["items"][0]["done"] is False
    assert "archived" not in feed["todos"]["items"][0]
    assert feed["topics"]["items"][0]["topic_id"] == topic
    assert feed["echoes"]["items"][0]["id"] == echo
    assert feed["proposals"] == {
        "kind": "proposals", "count": 1,
        "items": [{"id": "suggestion", "kind": "preference", "text": "整理发布记录"}],
    }
    with storage.database() as db:
        assert storage.context_messages(db, "系统", "下一轮", None) == before
        assert not db.execute("SELECT 1 FROM memory_entries WHERE id=?", (result["message_id"],)).fetchone()
    after = compaction.context_state()
    for key in ("active_turns", "uncompacted_turns", "uncompacted_chars"):
        assert after[key] == baseline[key]
    compacted = compaction.compact_session(force=True, use_llm=False)
    assert compacted["compaction"]["upto_message_id"] < result["message_id"]

    assert client.patch(f"/api/tasks/{late}", json={"done": True}).status_code == 200
    assert sections()["todos"]["items"][0]["done"] is True
    assert "archived" not in sections()["todos"]["items"][0]
    assert client.patch(f"/api/tasks/{late}", json={"done": False}).status_code == 200
    assert sections()["todos"]["items"][0]["done"] is False
    with storage.database() as db:
        todos.set_status(db, late, "done")
        todos.purge_completed(db, datetime.now().date() + timedelta(days=1))
    assert sections()["todos"]["items"][0] == {
        **feed["todos"]["items"][0], "done": True, "archived": True,
    }


def test_morning_feed_cover_inputs_follow_live_actionable_totals(client, monkeypatch):  # noqa: F811
    now = NOW.replace(hour=8)
    day = now.date().isoformat()
    monkeypatch.setattr(delivery_gate, "local_now", lambda: now)
    with storage.database() as db:
        todo_ids = [add_turn(db, now, title) for title in ("补写发布说明", "检查线上日志")]
        db.executemany("INSERT INTO tasks(source_msg_id,status) VALUES (?,'todo')", [(mid,) for mid in todo_ids])
        echo_id = db.execute(
            "INSERT INTO decision_echoes(decision_quote,due_date,created_at) VALUES ('检查发布效果',?,?)",
            (day, day),
        ).lastrowid
        task_ids = [
            db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
                   VALUES (?,?,'','codex','test',?,'failed')""",
                (todo_ids[0], title, now.isoformat()),
            ).lastrowid
            for title in ("复查部署", "复查构建")
        ]
        for tid in task_ids:
            notice = delivery_gate.from_channel(NotificationMessage("Failed", ""), event="subtask.failed",
                                                data={"subtask_id": tid, "attempt": 1})
            assert delivery_gate.evaluate(db, notice, now=now.replace(hour=2)).disposition == "defer_morning"
        mid = routines._publish_morning_message(db, now, day)

    def visible_ids():
        res = client.get(f"/api/messages/{mid}")
        assert res.status_code == 200
        sections = {s["kind"]: s for s in res.json()["morning_briefing"]["sections"]}
        return (
            {i["target"]["subtask_id"] for i in sections["watch_digest"]["actionable"] if i["live_status"] == "open"},
            {i["id"] for i in sections["todos"]["items"] if not i["done"] and not i.get("archived")},
            {i["id"] for i in sections["echoes"]["items"]},
        )

    visible = visible_ids()
    assert visible == (set(task_ids), set(todo_ids), {echo_id})
    assert sum(map(len, visible)) == 5
    with storage.database() as db:
        db.executemany("UPDATE subtasks SET status='queued',attempt=2 WHERE id=?", [(tid,) for tid in task_ids])
    visible = visible_ids()
    assert visible == (set(), set(todo_ids), {echo_id})
    assert sum(map(len, visible)) == 3


def test_briefing_proposals_reconcile_with_dreaming_after_resolution_and_expiry(client, monkeypatch):  # noqa: F811
    now = NOW.replace(hour=9)
    day = now.date().isoformat()
    freeze_briefing(monkeypatch, now)
    monkeypatch.setattr(routines, "datetime", dreaming.datetime)
    state = dreaming.meta()
    state["pending_proposals"] = [
        {"id": "rule", "space_slug": "work", "keyword": "发布", "text": "旧归类说明"},
        {"id": "pref", "text": "记录发布已完成"},
        {
            "id": "skill", "kind": "skill", "title": "发布检查",
            "text": "建议提炼发布检查", "trigger": "准备发布时",
            "expires_at": (now + timedelta(days=1)).isoformat(),
        },
    ]
    dreaming.save(state)
    report = {
        "version": 2, "day": day, "headline": "发布摘要", "topics": [], "todos": [], "insights": [],
        "stats": {"active_topics": 0, "open_todos": 0, "reclassified_turns": 0, "proposals": 3},
        "proposals": [
            {"id": p["id"], "kind": kind, "text": p["text"]}
            for p, kind in zip(state["pending_proposals"], ("route", "preference", "skill"), strict=True)
        ],
        "brief_note": "", "conflicts_text": "",
    }
    dreaming.write_report(report, "发布摘要")
    job = routines.create(routines.Schedule(kind="morning", at="09:00"))
    scheduled = routines.run(job["id"], now=now)["message_id"]
    preview = client.post(f"/api/schedules/{job['id']}/run?feed_only=true")
    assert preview.status_code == 200
    manual = preview.json()["message_id"]
    assert scheduled != manual

    def proposal_section(turn):
        return next(s for s in turn["morning_briefing"]["sections"] if s["kind"] == "proposals")

    def read(mid):
        return proposal_section(client.get(f"/api/messages/{mid}").json())

    first = read(scheduled)
    assert read(manual) == first
    assert first["count"] == 3
    assert client.get("/api/pending-decisions").json()["proposal_ids"] == [p["id"] for p in first["items"]]
    assert first["items"][0]["kind"] == "route"
    assert "发布" in first["items"][0]["text"] and "旧归类说明" not in first["items"][0]["text"]
    assert first["items"][2] == {"id": "skill", "kind": "skill", "title": "发布检查", "text": "准备发布时"}

    published = []
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))
    assert client.post("/api/proposals/rule/resolve", json={"action": "ignore"}).status_code == 200
    assert client.post("/api/proposals/pref/resolve", json={"action": "accept"}).status_code == 200
    assert published == [("briefing", None), ("briefing", None)]
    statuses = {p["id"]: p["status"] for p in client.get("/api/dreams").json()[0]["report"]["proposals"]}
    assert statuses["rule"] == "rejected" and statuses["pref"] == "accepted"
    remaining = {"kind": "proposals", "count": 1, "items": first["items"][2:]}
    assert read(scheduled) == read(manual) == remaining
    assert client.get("/api/pending-decisions").json()["proposal_ids"] == ["skill"]

    freeze_briefing(monkeypatch, now + timedelta(days=1))
    assert client.get("/api/pending-decisions").json()["proposal_count"] == 0
    history = client.get("/api/messages?view=history").json()["messages"]
    assert {turn["id"]: proposal_section(turn) for turn in history if turn["id"] in (scheduled, manual)} == {
        mid: {"kind": "proposals", "count": 0, "items": []} for mid in (scheduled, manual)
    }


@pytest.mark.real_storage_init
def test_morning_feed_migrates_existing_schedule_without_replaying_done_run(env_home):  # noqa: F811
    before = routines.create(routines.Schedule(kind="morning", at="08:30"))
    after = routines.create(routines.Schedule(kind="morning", at="09:00"))
    with storage.database() as db:
        db.execute("DROP VIEW memory_entries")
        db.execute("DROP INDEX idx_scheduled_briefing_day")
        db.execute("ALTER TABLE messages DROP COLUMN morning_briefing")
        db.execute("ALTER TABLE messages DROP COLUMN scheduled_briefing_day")
        db.execute(
            """UPDATE schedules SET last_run=CASE id WHEN ? THEN ? ELSE ? END
               WHERE kind='morning'""",
            (
                before["id"], NOW.isoformat(),
                NOW.replace(hour=9).isoformat(),
            ),
        )
        add_turn(db, NOW, "旧版本留下的对话", reply="已记录")
    storage.init()
    storage.init()
    now = NOW.replace(hour=10)
    assert routines.run(after["id"], now=now) is None
    assert routines.run(before["id"], now=now)["message_id"]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM memory_entries").fetchone()[0] == 1


def test_message_list_tolerates_invalid_briefing_snapshots(client):  # noqa: F811
    samples = [
        ("{invalid", None),
        ("[1,2]", None),
        ("42", None),
        ('{"date":"invalid"}', None),
        ('{"date":"2026-12-19"}', {"date": "2026-12-19", "sections": []}),
        ('{"date":"2026-12-19","sections":{}}', {"date": "2026-12-19", "sections": []}),
        (
            '{"date":"2026-12-19","sections":[null,{"kind":"todos","items":"bad"},'
            '{"kind":"todos","items":[{},{"id":[]}]},{"kind":"proposals","count":2}]}',
            {"date": "2026-12-19", "sections": [
                {"kind": "todos", "items": []}, {"kind": "proposals", "count": 2},
            ]},
        ),
    ]
    with storage.database() as db:
        expected = {
            db.execute(
                """INSERT INTO messages(content,reply,created_at,archived,system_record,morning_briefing)
                   VALUES ('','',?,0,1,?)""",
                (NOW.isoformat(), raw),
            ).lastrowid: briefing
            for raw, briefing in samples
        }
    response = client.get("/api/messages")
    assert response.status_code == 200
    assert {
        turn["id"]: turn["morning_briefing"]
        for turn in response.json()["messages"] if turn["id"] in expected
    } == expected


def test_feed_only_morning_publish_preserves_schedule_and_skips_push(client, monkeypatch):  # noqa: F811
    job = routines.create(routines.Schedule(kind="morning", at="09:00"))
    dream = routines.create(routines.Schedule(kind="dreaming", at="04:00"))
    published = []
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)

    def unexpected_domain_event(*args):
        pytest.fail(f"feed-only run emitted a domain event: {args[0]}")

    monkeypatch.setattr(events, "emit_domain_event", unexpected_domain_event)
    assert client.post(f"/api/schedules/{dream['id']}/run?feed_only=true").status_code == 422
    response = client.post(f"/api/schedules/{job['id']}/run?feed_only=true")
    assert response.status_code == 200
    message_id = response.json()["message_id"]
    assert published == [("message", message_id)]
    turn = client.get(f"/api/messages/{message_id}").json()
    assert turn["morning_briefing"] == {"layout_version": 2, "date": turn["created_at"][:10], "sections": []}
    assert turn["scheduled_briefing_day"] is None
    assert turn["system_record"] == 1 and turn["filed"] == 0
    with storage.database() as db:
        assert dict(db.execute("SELECT * FROM schedules WHERE id=?", (job["id"],)).fetchone()) == dict(job)
        assert not db.execute(
            "SELECT 1 FROM settings WHERE key=?", (storage.MORNING_MANUAL_DAY_KEY,)
        ).fetchone()


@pytest.mark.parametrize('bad', ['truncated','list','missing','malformed_topic','symlink'])
def test_corrupt_report_pointer_does_not_break_briefing(client, monkeypatch, bad):  # noqa: F811
    import json

    freeze_briefing(monkeypatch, NOW)
    day = NOW.date().isoformat()
    path = storage.MEM / 'dreams' / f'{day}.json'
    valid = dict(day=day, headline='not safe to display', topics=[], stats=dict(active_topics=0, open_todos=0))
    with storage.database() as db:
        dreaming.queue_summary(db, day, '', {'report_day':day}, [], [])
    if bad == 'symlink':
        other = storage.ROOT / 'other.json'
        other.write_text(json.dumps(valid))
        path.symlink_to(other)
    else:
        path.write_text({'truncated':'{', 'list':'[]', 'missing':json.dumps({'day':day}),
            'malformed_topic':json.dumps({**valid, 'topics':[{}]})}[bad])
    assert client.get('/api/briefing').status_code == 200
    with storage.database() as db:
        assert all(card['kind'] != 'dreaming' for card in dreaming.hub_cards(db, NOW, ready=True))
        assert dreaming.morning_message(db, NOW)['date'] == day
        dreaming.save_daily_briefing_snapshot(db, NOW)
