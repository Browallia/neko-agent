import threading
from datetime import datetime
from time import monotonic, sleep

import pytest

from backend.core import storage
from backend.knowledge import job_runs, routines, topics


def test_recovery_and_safe_errors(memory_trust_home):
    with storage.database() as db:
        db.execute("INSERT INTO job_runs(job_kind,status) VALUES('dreaming','running')")
        db.execute("INSERT INTO job_stage_runs VALUES(1,'lint','running',0,NULL)")
    job_runs.recover()
    job_runs.recover()
    with pytest.raises(RuntimeError), job_runs.record("morning", 1):
        raise RuntimeError("private input")
    with storage.database() as db:
        assert (
            db.execute("SELECT status FROM job_stage_runs").fetchone()[0]
            == "interrupted"
        )
        old, new = db.execute("SELECT * FROM job_runs ORDER BY id")
        assert old["status"] == "interrupted" and old["finished_at"]
        assert new["error_class"] == "RuntimeError" and "private" not in str(dict(new))


def test_dream_timeout_independent_of_morning(memory_trust_home, monkeypatch):
    now = datetime.now().astimezone().replace(hour=10)
    started, release, morning = threading.Event(), threading.Event(), threading.Event()
    original = routines._publish_morning_message

    def slow(*args, **kwargs):
        started.set()
        release.wait(5)
        return {"reclassified": []}

    def publish(*args, **kwargs):
        mid = original(*args, **kwargs)
        morning.set()
        return mid

    monkeypatch.setattr(topics, "backfill_topics", slow)
    monkeypatch.setattr(routines, "_publish_morning_message", publish)
    monkeypatch.setattr(routines, "_incremental_topics", lambda now: None)
    monkeypatch.setattr(job_runs, "STAGE_TIMEOUT", 0.2)
    with storage.database() as db:
        db.execute("DELETE FROM schedules")
    routines.create(routines.Schedule(kind="dreaming", at="03:00"))
    routines.create(routines.Schedule(kind="morning", at="09:30"))
    try:
        routines.tick(now.replace(hour=8))
        assert started.wait(2)
        routines.tick(now)
        assert morning.wait(2)
        deadline = monotonic() + 2
        while routines._workers and monotonic() < deadline:
            sleep(0.01)
        with storage.database() as db:
            assert (
                db.execute(
                    "SELECT status FROM job_stage_runs WHERE stage='topics'"
                ).fetchone()[0]
                == "timeout"
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM messages WHERE morning_briefing IS NOT NULL"
                ).fetchone()[0]
                == 1
            )
    finally:
        release.set()
