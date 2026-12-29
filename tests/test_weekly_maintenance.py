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
    monkeypatch.setattr(routines.aux_llm, "routes", lambda: [])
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

    def run(*args):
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
    src, dst = (p["id"] for p in pages)
    plan = {"merges": [{"source_id": src, "target_id": dst}]}
    monkeypatch.setattr(routines.aux_llm, "routes", lambda: [("fake", "fake")])
    monkeypatch.setattr(routines.aux_llm, "complete", lambda *a, **kw: plan)
    assert not routines._curate(NOW, "recent")["merged"]
    result = routines._curate(NOW, "weekly")
    assert result["rollback_sha"] and [m["source_id"] for m in result["merged"]] == [
        src
    ]
    with storage.database() as db:
        assert wiki.page(db, dst)["conclusions"] == pages[1]["conclusions"]
