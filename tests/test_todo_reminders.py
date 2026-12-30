import asyncio
import sqlite3
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import tools
from backend.api import tasks
from backend.core import events, storage, todos
from backend.knowledge import routines
from backend.runtime import app_mcp

DUE = "2026-12-19T14:00:00"


@pytest.fixture
def database_root(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    return tmp_path


@pytest.fixture
def client(database_root, init_test_db):
    init_test_db()
    app = FastAPI()
    app.include_router(tasks.router)
    return TestClient(app)


def add_message(db, text, created_at="2026-12-18T12:00:00+08:00"):
    return db.execute(
        """INSERT INTO messages(content,created_at,reply,archived)
           VALUES (?,?,'原始聊天回复',0)""",
        (text, created_at),
    ).lastrowid


def add_task(db, text, *, due_at=None, status="todo", completed_at=None):
    mid = add_message(db, text)
    db.execute(
        """INSERT INTO tasks(source_msg_id,status,due_at,completed_at) VALUES (?,?,?,?)""",
        (mid, status, due_at, completed_at),
    )
    return mid


def test_legacy_task_columns_migrate_idempotently(database_root):
    storage.init()
    with storage.database() as db:
        db.execute("DROP TABLE tasks")
        db.execute("""CREATE TABLE tasks(
            source_msg_id INTEGER PRIMARY KEY REFERENCES messages, status TEXT)""")
        mid = add_message(db, "历史待办")
        db.execute("INSERT INTO tasks VALUES (?, 'done')", (mid,))

    storage.init()
    with storage.database() as db:
        row = db.execute("SELECT * FROM tasks").fetchone()
        assert dict(row) == {
            "source_msg_id": mid,
            "status": "done",
            "due_at": None,
            "reminded_at": None,
            "completed_at": None,
            "summary": None,
        }
        db.execute("UPDATE tasks SET completed_at=?", (DUE,))
    storage.init()
    with storage.database() as db:
        assert db.execute("SELECT completed_at FROM tasks").fetchone()[0] == DUE
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_create_and_reschedule_via_api_and_mcp(client):
    assert "manage_todo" not in {tool.name for tool in app_mcp.list_mcp_tools({})}
    schema, = app_mcp._search_secondary_tools("manage_todo", set(), plugin_schemas=[])
    assert "due_at" in schema["parameters"]
    assert "resolve relative dates" in schema["description"]
    title = "拍板苹果健康同步方案"
    created = client.post("/api/tasks", json={"title": title}).json()
    assert created["due_at"] is None

    result = app_mcp.execute_mcp_call(
        "manage_todo",
        {"action": "create", "content": title, "due_at": "2026-12-19 14:00"},
        {},
    )
    mid = created["id"]
    assert result["ok"] and result["message_id"] == mid and result["due_at"] == DUE
    (listed,) = client.get("/api/tasks").json()
    assert listed["id"] == mid and listed["due_at"] == DUE
    assert listed["completed_at"] is None

    repeated = client.post("/api/tasks", json={"title": title, "due_at": DUE}).json()
    assert repeated["id"] == mid
    different = client.post(
        "/api/tasks", json={"title": title, "due_at": "2026-12-20 14:00"}
    ).json()
    assert different["id"] != mid and different["due_at"] == "2026-12-20T14:00:00"

    with storage.database() as db:
        db.execute("UPDATE tasks SET reminded_at=? WHERE source_msg_id=?", (DUE, mid))
    repeat_schedule = client.patch(f"/api/tasks/{mid}", json={"due_at": DUE}).json()
    assert repeat_schedule["due_at"] == DUE
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT reminded_at FROM tasks WHERE source_msg_id=?", (mid,)
            ).fetchone()[0]
            == DUE
        )

    result = app_mcp.execute_mcp_call(
        "manage_todo",
        {"action": "reschedule", "message_id": mid, "due_at": "2026-12-21 14:00"},
        {},
    )
    assert result["ok"] and result["due_at"] == "2026-12-21T14:00:00"
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT reminded_at FROM tasks WHERE source_msg_id=?", (mid,)
            ).fetchone()[0]
            is None
        )
    cleared = client.patch(f"/api/tasks/{mid}", json={"due_at": None}).json()
    assert cleared["due_at"] is None


@pytest.mark.parametrize(
    "invalid",
    [
        "2026-12-19",
        "2026-02-31 14:00",
        "2026-12-19T14:00:00+08:00",
        "2026-12-19 13:26-14:59",
        "T8211",
        "2026-12-19 24:00",
        1234,
    ],
)
def test_invalid_due_at_leaves_no_task(client, invalid):
    assert (
        client.post("/api/tasks", json={"title": "抢票", "due_at": invalid}).status_code
        == 422
    )
    mcp = app_mcp.execute_mcp_call(
        "manage_todo", {"action": "create", "content": "抢票", "due_at": invalid}, {}
    )
    assert not mcp["ok"]
    assert client.get("/api/tasks").json() == []


def test_patch_and_reschedule_require_valid_input(client):
    mid = client.post("/api/tasks", json={"title": "领取快递", "due_at": DUE}).json()[
        "id"
    ]
    assert client.patch(f"/api/tasks/{mid}").status_code == 422
    assert client.patch(f"/api/tasks/{mid}", json={}).status_code == 422
    missing = client.patch(f"/api/tasks/{mid + 1}", json={"due_at": DUE})
    assert missing.status_code == 404 and missing.json()["detail"] == "待办不存在"
    result = app_mcp.execute_mcp_call(
        "manage_todo", {"action": "reschedule", "message_id": mid}, {}
    )
    assert not result["ok"] and "请提供 due_at" in result["error"]
    assert client.get("/api/tasks").json()[0]["due_at"] == DUE


def test_completion_reopening_and_cleanup_preserve_history(client, monkeypatch):
    mid = client.post("/api/tasks", json={"title": "抢高铁票", "due_at": DUE}).json()[
        "id"
    ]
    completed = client.patch(f"/api/tasks/{mid}", json={"done": True}).json()
    completed_at = completed["completed_at"]
    today = date.today()
    assert completed["status"] == "done" and completed_at[:10] == today.isoformat()
    assert (
        client.get("/api/tasks?status=done").json()[0]["completed_at"] == completed_at
    )
    assert (
        client.patch(f"/api/tasks/{mid}", json={"done": True}).json()["completed_at"]
        == completed_at
    )

    reopened = app_mcp.execute_mcp_call(
        "manage_todo", {"action": "reopen", "message_id": mid, "due_at": ""}, {}
    )
    assert reopened["ok"]
    assert client.get("/api/tasks?status=todo").json()[0]["completed_at"] is None
    assert app_mcp.execute_mcp_call(
        "manage_todo", {"action": "complete", "message_id": mid, "due_at": ""}, {}
    )["ok"]

    assert app_mcp.execute_mcp_call(
        "toggle_todo", {"done": False, "message_id": mid}, {}
    )["ok"]
    assert client.get("/api/tasks?status=todo").json()[0]["completed_at"] is None
    assert app_mcp.execute_mcp_call(
        "toggle_todo", {"done": True, "message_id": mid}, {}
    )["ok"]
    listed = app_mcp.execute_mcp_call("list_todos", {"status": "done"}, {})
    assert listed["todos"][0]["completed_at"][:10] == today.isoformat()

    with storage.database() as db:
        legacy = add_task(db, "历史已完成", status="done")
        db.execute(
            "UPDATE messages SET created_at='2000-12-17T12:00:00+08:00' WHERE id=?",
            (legacy,),
        )
        active = add_task(db, "历史未完成")
    routines.clean_completed_todos(today)
    assert {item["id"] for item in client.get("/api/tasks").json()} == {mid, active}

    class Tomorrow(date):
        @classmethod
        def today(cls):
            return date.fromordinal(today.toordinal() + 1)

    monkeypatch.setattr(tasks, "date", Tomorrow)
    assert [item["id"] for item in client.get("/api/tasks").json()] == [active]
    with storage.database() as db:
        assert (
            db.execute("SELECT reply FROM messages WHERE id=?", (mid,)).fetchone()[0]
            == "已加入待办。"
        )
        assert (
            db.execute("SELECT reply FROM messages WHERE id=?", (legacy,)).fetchone()[0]
            == "原始聊天回复"
        )
        assert storage.fetch_turn(db, mid)["is_task"] == 0

    assert app_mcp.execute_mcp_call(
        "manage_todo", {"action": "delete", "message_id": active, "due_at": ""}, {}
    )["ok"]
    assert client.get("/api/tasks").json() == []


@pytest.mark.parametrize("status", ["done", "all"])
def test_list_todos_lazily_purges_completed(client, monkeypatch, status):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 19)

    monkeypatch.setattr(tools, "date", FixedDate)
    with storage.database() as db:
        old = add_task(
            db, "昨天已完成", status="done", completed_at="2026-12-18T18:00:00"
        )
        current = add_task(db, "今天已完成", status="done", completed_at=DUE)
        active = add_task(db, "尚未完成")

    pending = app_mcp.execute_mcp_call("list_todos", {"status": "todo"}, {})
    assert [item["id"] for item in pending["todos"]] == [active]
    with storage.database() as db:
        assert storage.fetch_turn(db, old)["is_task"] == 1

    result = app_mcp.execute_mcp_call("list_todos", {"status": status}, {})
    assert [item["id"] for item in result["todos"]] == (
        [active, current] if status == "all" else [current]
    )
    with storage.database() as db:
        assert storage.fetch_turn(db, old)["is_task"] == 0


def test_timed_todo_bypasses_morning_and_dispatches_once(client):
    timed = client.post("/api/tasks", json={"title": "下午办事", "due_at": DUE}).json()[
        "id"
    ]
    untimed = client.post("/api/tasks", json={"title": "读书"}).json()["id"]
    with storage.database() as db:
        sid = db.execute(
            "INSERT INTO schedules(kind,at) VALUES ('morning','00:01')"
        ).lastrowid
        add_task(db, "昨天过期", due_at="2026-12-18T18:00:00")
        add_task(db, "已完成", due_at=DUE, status="done")
        add_task(db, "晚一点", due_at="2026-12-19T14:05:00")
    due = datetime.fromisoformat(DUE)

    # A scheduler without a matching event subscriber leaves the reminder pending.
    todos.dispatch_due(due)
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT reminded_at FROM tasks WHERE source_msg_id=?", (timed,)
            ).fetchone()[0]
            is None
        )

    async def scenario():
        received = []
        remove = events.add_listener(
            "*", lambda kind, payload: received.append((kind, payload))
        )
        try:
            await asyncio.to_thread(routines.run, sid, True, due.replace(hour=8))
            await asyncio.to_thread(
                todos.dispatch_due, due.replace(hour=13, minute=59, second=59)
            )
            assert [p["task_id"] for k, p in received if k == "todo.due"] == [untimed]
            briefing = next(p for k, p in received if k == "briefing.morning")
            assert "下午办事" in briefing["digest"]

            await asyncio.gather(
                *(asyncio.to_thread(todos.dispatch_due, due) for _ in range(4))
            )
            await asyncio.to_thread(todos.dispatch_due, due.replace(second=30))
            assert [
                p for k, p in received if k == "todo.due" and p["task_id"] != untimed
            ] == [
                {
                    "task_id": timed,
                    "content": "下午办事",
                    "summary": "下午办事",
                    "domain": "daily",
                    "day": "2026-12-19",
                    "due_at": DUE,
                    "dedup_key": f"todo:{timed}:{DUE}",
                }
            ]
        finally:
            remove()

    asyncio.run(scenario())
    with storage.database() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT source_msg_id, reminded_at FROM tasks WHERE reminded_at IS NOT NULL"
            )
        ] == [(timed, DUE)]


@pytest.mark.parametrize("commit_fails", [False, True])
def test_dispatch_due_emits_only_after_commit(client, monkeypatch, commit_fails):
    with storage.database() as db:
        mid = add_task(db, "到点提醒", due_at=DUE)
        if commit_fails:
            db.execute("""CREATE TABLE deferred_check (
                mid INTEGER REFERENCES messages(id) DEFERRABLE INITIALLY DEFERRED
            )""")

    emitted = []

    def emit(kind, payload):
        # The emitter itself must see the write from a separate connection.
        with storage.database() as db:
            timestamp = db.execute(
                "SELECT reminded_at FROM tasks WHERE source_msg_id=?", (mid,)
            ).fetchone()[0]
        emitted.append((kind, payload["task_id"], timestamp))

    monkeypatch.setattr(
        events, "has_domain_listeners", lambda event: event == "todo.due"
    )
    monkeypatch.setattr(events, "emit_domain_event", emit)
    now = datetime.fromisoformat(DUE)
    if commit_fails:
        notify_domain = storage.Connection.notify_domain

        def enqueue_then_break_commit(db, kind, payload):
            notify_domain(db, kind, payload)
            db.execute("INSERT INTO deferred_check VALUES (?)", (mid + 1,))

        monkeypatch.setattr(
            storage.Connection, "notify_domain", enqueue_then_break_commit
        )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            todos.dispatch_due(now)
        assert emitted == []
        with storage.database() as db:
            assert db.execute("SELECT reminded_at FROM tasks").fetchone()[0] is None
    else:
        todos.dispatch_due(now)
        assert emitted == [("todo.due", mid, DUE)]


def test_dispatch_due_normalizes_aware_now_at_window_boundaries(client, monkeypatch):
    with storage.database() as db:
        first = add_task(db, "补发窗口起点", due_at="2026-12-19T13:45:00")
        second = add_task(db, "当前时间到期", due_at=DUE)
        add_task(db, "窗口之前", due_at="2026-12-19T13:44:59")
        add_task(db, "尚未到期", due_at="2026-12-19T14:00:01")

    now = datetime.fromisoformat(DUE)
    other_zone = UTC if now.astimezone().utcoffset() else timezone(timedelta(hours=8))
    aware_now = now.astimezone(other_zone)
    assert aware_now.replace(tzinfo=None) != now
    emitted = []
    monkeypatch.setattr(
        events, "has_domain_listeners", lambda event: event == "todo.due"
    )
    monkeypatch.setattr(
        events, "emit_domain_event", lambda kind, data: emitted.append(data)
    )

    todos.dispatch_due(aware_now)

    assert [data["task_id"] for data in emitted] == [first, second]
    with storage.database() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT source_msg_id, reminded_at FROM tasks WHERE reminded_at IS NOT NULL "
                "ORDER BY source_msg_id"
            )
        ] == [(first, DUE), (second, DUE)]


def test_morning_then_same_day_scheduling_and_rescheduling_use_distinct_keys(
    client, monkeypatch
):
    mid = client.post("/api/tasks", json={"title": "领取快递"}).json()["id"]
    day = DUE[:10]
    moved = f"{day}T16:00:00"
    with storage.database() as db:
        (morning,) = [
            payload
            for kind, payload in routines.morning_events(db, day, "")
            if kind == "todo.due"
        ]
    assert morning["task_id"] == mid and morning["due_at"] is None
    assert morning["day"] == day and "dedup_key" not in morning

    emitted = []
    monkeypatch.setattr(
        events, "has_domain_listeners", lambda event: event == "todo.due"
    )
    monkeypatch.setattr(
        events, "emit_domain_event", lambda kind, data: emitted.append(data)
    )
    for due_at in (DUE, moved):
        assert (
            client.patch(f"/api/tasks/{mid}", json={"due_at": due_at}).status_code
            == 200
        )
        now = datetime.fromisoformat(due_at)
        todos.dispatch_due(now)
        todos.dispatch_due(now)

    assert [
        (data["task_id"], data["due_at"], data["dedup_key"]) for data in emitted
    ] == [
        (mid, DUE, f"todo:{mid}:{DUE}"),
        (mid, moved, f"todo:{mid}:{moved}"),
    ]


def test_todo_scheduler_recovers_cleans_across_midnight_and_cancels(
    monkeypatch, caplog
):
    start = datetime(2026, 12, 19, 23, 59)
    ticks = [start + timedelta(seconds=30 * i) for i in range(4)]
    clock = iter(ticks)

    class FixedClock:
        @staticmethod
        def now():
            return next(clock)

    dispatched = []
    cleaned = []

    def dispatch(now):
        dispatched.append(now)
        if len(dispatched) == 1:
            raise RuntimeError("dispatch failed")

    def clean(today):
        cleaned.append(today)
        if len(cleaned) == 1:
            raise RuntimeError("cleanup failed")

    monkeypatch.setattr(routines, "datetime", FixedClock)
    monkeypatch.setattr(todos, "dispatch_due", dispatch)
    monkeypatch.setattr(routines, "clean_completed_todos", clean)

    async def scenario():
        paused = asyncio.Event()

        async def sleep(delay):
            assert delay == todos.POLL_SECONDS
            if len(dispatched) == len(ticks):
                paused.set()
                await asyncio.Future()

        monkeypatch.setattr(routines.asyncio, "sleep", sleep)
        task = asyncio.create_task(routines.todo_scheduler())
        try:
            await asyncio.wait_for(paused.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert dispatched == ticks
    assert cleaned == [start.date(), start.date(), ticks[-1].date()]
    assert "待办提醒检查失败" in caplog.messages
    assert "已完成待办清理失败" in caplog.messages


def test_catchup_after_midnight_uses_due_date_and_bounds(client):
    with storage.database() as db:
        late = add_task(db, "有补发", due_at="2026-12-19T23:59:00")
        add_task(db, "已过补发窗口", due_at="2026-12-19T23:45:00")

    async def scenario():
        received = []
        remove = events.add_listener(
            "todo.due", lambda kind, payload: received.append(payload)
        )
        try:
            await asyncio.to_thread(
                todos.dispatch_due, datetime.fromisoformat("2026-12-20T00:02:00")
            )
            assert [(row["task_id"], row["day"]) for row in received] == [
                (late, "2026-12-19")
            ]
        finally:
            remove()

    asyncio.run(scenario())
