import sqlite3

import pytest

from backend.core import storage


def test_retry_bound_and_recovery(batch_a_home, monkeypatch):
    waits = []
    monkeypatch.setattr(storage.time, "sleep", waits.append)
    with storage.database() as writer, storage.database() as claimant:
        writer.execute("BEGIN IMMEDIATE")
        assert not storage.begin_scheduler_write(claimant)
        assert len(waits) == 4
        assert claimant.execute("pragma busy_timeout").fetchone()[0] == 15000
        writer.rollback()
        assert storage.begin_scheduler_write(claimant)
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            storage.begin_scheduler_write(claimant)
        assert len(waits) == 4


def test_claim_and_reminder_retry_once_after_writer_releases(batch_a_home, monkeypatch):
    from datetime import datetime

    from backend.core import events, todos
    from backend.runtime import subtasks

    monkeypatch.setattr(subtasks, "routes", lambda: {"ollama": ["model"]})
    task = subtasks.enqueue(subtasks.Dispatch(prompt="verify", target_provider="ollama"))
    now = datetime.now().replace(microsecond=0)
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('todo','','',0)").lastrowid
        db.execute("INSERT INTO tasks(source_msg_id,status,due_at) VALUES(?,'todo',?)", (mid, now.isoformat()))
    delivered = []
    monkeypatch.setattr(events, "has_domain_listeners", lambda _: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda kind, data: delivered.append(kind))
    with storage.database() as writer:
        monkeypatch.setattr(storage.time, "sleep", lambda _: writer.rollback())
        writer.execute("BEGIN IMMEDIATE")
        assert subtasks.claim()["id"] == task["id"]
        assert subtasks.claim() is None
        writer.execute("BEGIN IMMEDIATE")
        todos.dispatch_due(now)
        todos.dispatch_due(now)
    assert delivered.count("todo.due") == 1
