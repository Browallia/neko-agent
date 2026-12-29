import threading
from datetime import UTC, datetime, timedelta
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
    now = datetime(2026, 12, 30, 3, tzinfo=UTC)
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
    routines.create(routines.Schedule(kind="morning", at="03:01"))
    try:
        routines.tick(now)
        assert started.wait(2)
        routines.tick(now + timedelta(minutes=1))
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


def test_digest_deadline_and_late_update_same_message(memory_trust_home, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from test_plugin_digest_bus import _package

    import neko_plugin_sdk as sdk
    from backend.knowledge import dreaming
    from backend.plugins import digest_bus, manager

    class Delayed(sdk.PluginBase):
        async def collect_digest(self, request):
            await ready.wait()
            return sdk.DigestItem("first", "New data")

    class Fast(sdk.PluginBase):
        async def collect_digest(self, request):
            return sdk.DigestItem("ready", "Available now")

    async def scenario():
        pkg = _package(Delayed(None))
        fast = _package(Fast(None), id="fast-source")
        bus = digest_bus.DigestAggregator({pkg.id: pkg, fast.id: fast})
        monkeypatch.setattr(
            manager,
            "_host",
            SimpleNamespace(loop=asyncio.get_running_loop(), digest_bus=bus),
        )
        sid = routines.create(routines.Schedule(kind="morning", at="09:00"))["id"]

        def section(mid, pid=pkg.id):
            with storage.database() as db:
                payload = db.execute(
                    "SELECT morning_briefing FROM messages WHERE id=?", (mid,)
                ).fetchone()[0]
                return next(
                    card
                    for s in json.loads(payload)["sections"]
                    if s["kind"] == "plugin_sections"
                    for card in s["items"]
                    if card["plugin_id"] == pid
                )

        started = monotonic()
        mid = (await asyncio.to_thread(routines.run, sid, True))["message_id"]
        assert dreaming.BRIEFING_TIMEOUT == 3.0 and monotonic() - started < 3.6
        assert section(mid)["freshness"] == "unavailable"
        assert section(mid, fast.id)["freshness"] == "fresh"
        updated = threading.Event()
        original = routines._refresh_card

        def refreshed(*args):
            original(*args)
            updated.set()

        monkeypatch.setattr(routines, "_refresh_card", refreshed)
        ready.set()
        assert await asyncio.to_thread(updated.wait, 2)
        assert section(mid)["freshness"] == "fresh"
        assert section(mid)["data_as_of"]
        monkeypatch.setattr(manager, "_host", None)
        cached = (await asyncio.to_thread(routines.run, sid, True))["message_id"]
        assert section(cached)["freshness"] == "cached"
        assert section(cached)["data_as_of"] == section(mid)["data_as_of"]

    ready = asyncio.Event()
    asyncio.run(scenario())


def test_failure_circuit_and_redacted_stage_history(memory_trust_home):
    def fail():
        raise ValueError("private message")

    with job_runs.record("dreaming", 20) as run:
        for i in range(3):
            assert run.stage(f"check-{i}", fail) is None
        run.stage("optional", lambda: pytest.fail("circuit must skip"))
    (report,) = routines.recent_runs()
    assert report["status"] == "partial" and report["error_class"] == "ValueError"
    assert "private" not in str(report)
    assert report["stages"][-1]["skipped_reason"] == "circuit"
