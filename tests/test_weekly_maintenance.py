"""Exercise maintenance on disposable homes only, including legacy rows."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.core import storage, storage_maintenance
from backend.knowledge import dreaming_health, routines, wiki_engine

NOW = datetime(2026, 12, 27, 3, 30, tzinfo=UTC)  # Sunday


def message(db, age):
    return db.execute(
        "INSERT INTO messages(content,reply,created_at,archived) VALUES('hello','',?,0)",
        ((NOW - age).isoformat(),),
    ).lastrowid


def test_weekly_retains_last_copy_and_reads_disk_first(memory_trust_home):
    old = timedelta(days=2)
    with storage.database() as db:
        mid = message(db, old)
        recent = message(db, timedelta(hours=24))
        for i in range(24):  # cross a batch boundary
            storage.save_attachments(db, mid, [(f"{i}.png", "image/png", b"PNG")])
        storage.save_attachments(db, recent, [("recent.png", "image/png", b"PNG")])
        assert (
            db.execute("SELECT sum(length(data)) FROM attachments").fetchone()[0] == 0
        )
        assert (
            storage.previous_interrupted_images(db, recent)
            == [("image/png", b"PNG")] * 24
        )
        db.execute("UPDATE attachments SET data=?", (b"PNG",))
        rows = list(db.execute("SELECT * FROM attachments ORDER BY id"))
        Path(rows[0]["file_path"]).unlink()
        Path(rows[1]["file_path"]).write_bytes(b"x")
        Path(rows[2]["file_path"]).write_bytes(b"BAD")  # same size but not redundant
        Path(rows[3]["file_path"]).unlink()
        Path(rows[3]["file_path"]).symlink_to(rows[4]["file_path"])
        Path(rows[4]["file_path"]).chmod(0)
        db.execute("UPDATE attachments SET file_path=NULL WHERE id=?", (rows[5]["id"],))
        assert storage.read_attachment(rows[0]) == b"PNG"
        assert storage.read_attachment(rows[2]) == b"BAD"
    # Root can read mode 000, normal users cannot.
    readable = os.access(rows[4]["file_path"], os.R_OK)
    assert storage_maintenance.clear_redundant_attachments(NOW) == 18 + int(readable)
    with storage.database() as db:
        survivors = {
            r["id"]
            for r in db.execute("SELECT * FROM attachments WHERE length(data)>0")
        }
        expected = [0, 1, 2, 3, 5, 24] + ([] if readable else [4])
        assert survivors == {rows[i]["id"] for i in expected}
    assert storage_maintenance.clear_redundant_attachments(NOW) == 0


def test_prune_only_old_terminal_details(memory_trust_home):
    with storage.database() as db:
        mid = message(db, timedelta(days=9))
        ids = []
        for state, days in [
            ("done", 8),
            ("cancelled", 8),
            ("failed", 8),
            ("done", 7),
            ("running", 30),
        ]:
            tid = db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
                status,created_at,finished_at,result,report_path) VALUES (?,'title','prompt','p','m',?,?,?,'result','report')""",
                (mid, state, NOW.isoformat(), (NOW - timedelta(days=days)).isoformat()),
            ).lastrowid
            ids.append(tid)
            db.execute(
                "INSERT INTO subtask_steps(subtask_id,attempt,created_at,detail) VALUES(?,1,?,'step')",
                (tid, NOW.isoformat()),
            )
            db.execute("INSERT INTO subtask_context VALUES(?,'[]')", (tid,))
            db.execute(
                """INSERT INTO subtask_messages(subtask_id,turn_seq,role,source,mode,content,status,created_at)
                VALUES(?,1,'user','main_chat','queue','keep','pending',?)""",
                (tid, NOW.isoformat()),
            )
    storage_maintenance.prune_finished_subtask_details(now=NOW)
    with storage.database() as db:
        for table in ("subtask_context", "subtask_steps"):
            assert [
                r[0]
                for r in db.execute(
                    f"SELECT subtask_id FROM {table} ORDER BY subtask_id"
                )
            ] == ids[3:]
        assert (
            db.execute(
                "SELECT count(*) FROM subtasks WHERE result='result' AND report_path='report'"
            ).fetchone()[0]
            == 5
        )
        assert db.execute("SELECT count(*) FROM subtask_messages").fetchone()[0] == 5
        assert db.execute("SELECT content FROM messages").fetchone()[0] == "hello"


@pytest.mark.real_storage_init
def test_sunday_has_four_silent_stages_and_reclaims_legacy_database(
    memory_trust_home, monkeypatch
):
    storage.init()
    with storage.database() as db:
        (weekly,) = db.execute(
            "SELECT * FROM schedules WHERE kind='weekly_maintenance'"
        )
        assert (weekly["at"], weekly["weekday"]) == ("03:30", 6)
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        db.execute("PRAGMA auto_vacuum=NONE")
        db.execute("VACUUM")
    assert routines.run(weekly["id"], now=NOW - timedelta(minutes=1)) is None
    assert routines.run(weekly["id"], now=NOW - timedelta(days=1)) is None
    monkeypatch.setattr(routines.aux_llm, "routes", lambda **kwargs: [])
    assert routines.run(weekly["id"], now=NOW)["result"] is None
    assert routines.run(weekly["id"], now=NOW + timedelta(minutes=1)) is None
    (run,) = routines.recent_runs()
    assert run["status"] == "success"
    assert [s["stage"] for s in run["stages"]] == [
        "skills",
        "preferences",
        "wiki_maintenance",
        "storage_health",
    ]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    assert dreaming_health.diagnostics()["last_deep_check"] == NOW.isoformat()


def test_diagnostics_prefer_current_and_no_quick_check_in_request(
    memory_trust_home, monkeypatch
):
    root = memory_trust_home
    (root / "logs").mkdir()
    (root / "logs/current").write_text("ERROR first\n")
    (root / "server.log").write_text("CRITICAL second\n")
    from contextlib import contextmanager

    statements = []
    original = dreaming_health._readonly_local_db

    @contextmanager
    def trace(path):
        with original(path) as db:
            db.set_trace_callback(statements.append)
            yield db

    monkeypatch.setattr(dreaming_health, "_readonly_local_db", trace)
    issues = dreaming_health.diagnostics()["issues"]
    assert issues == [{"code": "service_log_errors", "errors": 1, "critical": 0}]
    assert (
        "PRAGMA freelist_count" in statements
        and "PRAGMA quick_check(1)" not in statements
    )
    (root / "logs/current").unlink()
    assert dreaming_health.check()[0]["critical"] == 1
    dreaming_health.inspect_weekly(NOW)
    assert statements.count("PRAGMA quick_check(1)") == 1


@pytest.mark.parametrize("loose, compacted", [(500, False), (501, True)])
def test_wiki_gc_threshold_under_mirror_lock(
    memory_trust_home, monkeypatch, loose, compacted
):
    from contextlib import contextmanager
    from subprocess import CompletedProcess

    from backend.knowledge import wiki

    held = False

    @contextmanager
    def lock():
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    monkeypatch.setattr(wiki, "mirror_lock", lock)
    repo = wiki_engine.WikiGitRepo()
    (repo.root / ".git").mkdir()
    monkeypatch.setattr(repo, "_git", "git")
    commands = []

    def run(*args, timeout=10):
        assert timeout == (120 if "gc" in args else 10)
        assert held
        commands.append(args)
        return CompletedProcess(args, 0, f"count: {loose}\n", "")

    monkeypatch.setattr(repo, "_run", run)
    repo.compact()
    assert commands[0] == ("count-objects", "-v")
    assert any("gc" in cmd and "--prune=now" in cmd for cmd in commands) == compacted


def test_weekly_merges_an_older_fully_covered_page(memory_trust_home, monkeypatch):
    from backend.knowledge import wiki

    with storage.database() as db:
        pages = [
            wiki.compile_to_wiki(
                db,
                space_slug="work",
                title=title,
                content=body,
                conclusions=body,
                summary="Retention policy",
                source="turn",
            )
            for title, body in (
                ("Policy", "Keep three copies."),
                ("Policy successor", "Keep three copies.\n\nVerify restores."),
            )
        ]
        db.execute(
            "UPDATE wiki_pages SET updated_at=?",
            ((NOW - timedelta(days=10)).isoformat(),),
        )
        # Both archive and merge must be covered by the single default undo action.
        cold = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="Old note",
            content="Archived text.",
            source="turn",
        )
        db.execute(
            "UPDATE wiki_pages SET updated_at=? WHERE id=?",
            ((NOW - timedelta(days=95)).isoformat(), cold["id"]),
        )
    src, dst = (p["id"] for p in pages)
    plan = {"merges": [{"source_id": src, "target_id": dst}]}
    monkeypatch.setattr(routines.aux_llm, "routes", lambda: [("fake", "fake")])
    monkeypatch.setattr(routines.aux_llm, "complete", lambda *a, **kw: plan)
    assert not routines._curate(NOW, "recent")["merged"]
    routines._weekly_wiki(NOW)
    with storage.database() as db:
        result = routines.dreaming._latest_wiki_curation(db, routines.dreaming.meta())
        assert result["archived"] == 1
    assert result["rollback_sha"] and [m["source_id"] for m in result["merged"]] == [
        src
    ]
    with storage.database() as db:
        assert wiki.page(db, dst)["conclusions"] == pages[1]["conclusions"]
        assert not db.execute(
            "SELECT 1 FROM wiki_pages WHERE id IN (?,?)", (src, cold["id"])
        ).fetchone()
    routines.dreaming.rollback_dreaming_wiki()
    with storage.database() as db:
        assert wiki.page(db, src)["conclusions"] == pages[0]["conclusions"]
        assert wiki.page(db, cold["id"])["conclusions"] == cold["conclusions"]
        assert not db.execute("SELECT 1 FROM wiki_archives").fetchone()


@pytest.mark.parametrize("busy_kind", ["chat", "task"])
def test_weekly_wake_defers_without_consuming_slot(
    memory_trust_home, monkeypatch, busy_kind
):
    wake = NOW.replace(hour=12)
    with storage.database() as db:
        sid = db.execute(
            "SELECT id FROM schedules WHERE kind='weekly_maintenance'"
        ).fetchone()[0]
        if busy_kind == "task":
            db.execute(
                """INSERT INTO subtasks(title,prompt,target_provider,target_model,status,created_at)
                          VALUES ('busy','p','p','m','running',?)""",
                (wake.isoformat(),),
            )
    assert routines.run(sid, now=wake, chat_busy=lambda: busy_kind == "chat") is None
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT last_scheduled_day FROM schedules WHERE id=?", (sid,)
            ).fetchone()[0]
            is None
        )
        assert not db.execute("SELECT 1 FROM job_runs").fetchone()
        db.execute("UPDATE subtasks SET status='done'")
    monkeypatch.setattr(routines.aux_llm, "routes", lambda **kwargs: [])
    assert (
        routines.run(sid, now=wake + timedelta(seconds=30))["last_scheduled_day"]
        == wake.date().isoformat()
    )


@pytest.mark.parametrize(
    ("at", "manual", "offset"),
    [("03:30", False, 0), ("13:00", False, 1), ("13:00", True, 0)],
)
def test_weekly_skill_uses_next_briefing_slot(
    memory_trust_home, monkeypatch, at, manual, offset
):
    with storage.database() as db:
        sid = db.execute(
            "UPDATE schedules SET at=? WHERE kind='weekly_maintenance' RETURNING id",
            (at,),
        ).fetchone()[0]
        db.execute("INSERT INTO schedules(kind,at) VALUES('morning','09:00')")
    days = []
    monkeypatch.setattr(
        routines.dreaming, "discover_skills", lambda day, **kw: days.append(day)
    )
    monkeypatch.setattr(routines.aux_llm, "routes", lambda **kwargs: [])
    routines.run(sid, now=NOW.replace(hour=13), manual=manual)
    assert days == [(NOW.date() + timedelta(days=offset)).isoformat()]


@pytest.mark.parametrize(
    "contention", ["reader", "racing_writer", "existing_writer", "busy_app"]
)
def test_weekly_vacuum_defers_and_finishes_housekeeping(
    memory_trust_home, monkeypatch, contention
):
    from contextlib import contextmanager

    with storage.database() as db:
        db.execute("PRAGMA auto_vacuum=NONE")
        db.execute("VACUUM")
    original = storage.database
    statements = []
    with original() as concurrent:
        if contention == "existing_writer":
            concurrent.execute("BEGIN IMMEDIATE")
        if contention == "reader":
            concurrent.execute("BEGIN")
            concurrent.execute("SELECT count(*) FROM settings").fetchone()
            with original() as db:
                db.execute("INSERT INTO settings VALUES('race','1')")

        def trace(sql):
            statements.append(sql)
            if sql == "VACUUM" and contention == "racing_writer":
                concurrent.execute("BEGIN IMMEDIATE")

        @contextmanager
        def traced():
            with original() as db:
                db.set_trace_callback(trace)
                yield db

        monkeypatch.setattr(storage, "database", traced)
        storage_maintenance.maintain(
            NOW, rebuild_allowed=lambda db: contention != "busy_app"
        )
        assert ("VACUUM" in statements) == (contention == "racing_writer")
        assert (
            "PRAGMA incremental_vacuum(4096)" in statements
            and "PRAGMA optimize" in statements
        )
        assert concurrent.execute("PRAGMA auto_vacuum").fetchone()[0] == 0


def test_weekly_rebuild_interruptible_on_stage_deadline(memory_trust_home, monkeypatch):
    import sqlite3
    import time
    from types import SimpleNamespace

    with storage.database() as db:
        db.execute("PRAGMA auto_vacuum=NONE")
        db.execute("VACUUM")
        db.executemany(
            "INSERT INTO settings(key,value) VALUES(?,?)",
            ((f"k{i}", "data") for i in range(4000)),
        )
    deadline = time.monotonic() + 60
    token = storage.stage_deadline.set(deadline)
    try:
        # Only the VACUUM's VM callback sees expiry; other deadline checks use the real clock.
        monkeypatch.setattr(
            storage_maintenance, "time", SimpleNamespace(monotonic=lambda: deadline + 1)
        )
        with pytest.raises(sqlite3.OperationalError) as exc:
            storage_maintenance.maintain(NOW)
        assert exc.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    finally:
        storage.stage_deadline.reset(token)
    with storage.database() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT count(*) FROM settings WHERE key GLOB 'k[0-9]*'"
            ).fetchone()[0]
            == 4000
        )


def test_deep_check_pins_wal_snapshot_during_concurrent_commit(
    memory_trust_home, monkeypatch
):
    from contextlib import contextmanager

    original = storage.readonly_database
    modes = []

    @contextmanager
    def instrument(*args, **kwargs):
        modes.append(kwargs.get("immutable", False))
        with original(*args, **kwargs) as db:

            def interleave(sql):
                if sql == "PRAGMA quick_check(1)":
                    with storage.database() as writer:
                        writer.execute(
                            "INSERT INTO settings VALUES('during-deep-check','ok')"
                        )

            db.execute("BEGIN")
            db.execute("SELECT count(*) FROM settings").fetchone()
            db.set_trace_callback(interleave)
            yield db

    with storage.database() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert not (memory_trust_home / "agent.sqlite3-wal").exists()
    monkeypatch.setattr(storage, "readonly_database", instrument)
    dreaming_health.inspect_weekly(NOW)
    assert modes and not any(modes)
    assert dreaming_health.diagnostics()["issues"] == []
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT value FROM settings WHERE key='during-deep-check'"
            ).fetchone()[0]
            == "ok"
        )


@pytest.mark.parametrize("change", ["unrelated", "same_size_blob", "always_busy"])
def test_attachment_batch_reverified_after_commit(
    memory_trust_home, monkeypatch, change
):
    from contextlib import contextmanager

    with storage.database() as db:
        mid = message(db, timedelta(days=2))
        storage.save_attachments(
            db, mid, [("a.bin", "application/octet-stream", b"one")]
        )
        db.execute("UPDATE attachments SET data=?", (b"one",))
    original = storage.open_upload
    checks = []

    @contextmanager
    def interleave(path):
        with original(path) as fh:
            yield fh
        if change == "always_busy" or not checks:
            with storage.database() as writer:
                if change == "same_size_blob":
                    writer.execute("UPDATE attachments SET data=?", (b"two",))
                else:
                    writer.execute(
                        "INSERT OR REPLACE INTO settings VALUES('heartbeat',?)",
                        (str(len(checks)),),
                    )
            checks.append(path)

    monkeypatch.setattr(storage, "open_upload", interleave)
    assert storage_maintenance.clear_redundant_attachments(NOW) == (
        change == "unrelated"
    )
    assert len(checks) == (4 if change == "always_busy" else 1)
    with storage.database() as db:
        assert (
            db.execute("SELECT data FROM attachments").fetchone()[0]
            == {"unrelated": b"", "same_size_blob": b"two", "always_busy": b"one"}[
                change
            ]
        )


def test_busy_integrity_check_retains_last_completed_verdict(memory_trust_home):
    dreaming_health.inspect_weekly(NOW)
    with storage.database() as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        dreaming_health.inspect_weekly(NOW + timedelta(days=7))
        writer.rollback()
    assert dreaming_health.diagnostics() == {
        "issues": [],
        "last_deep_check": NOW.isoformat(),
    }
