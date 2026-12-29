"""Single scheduler owner; stage deadlines never hold a SQLite writer open."""

import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import Lock, Thread

from backend.core import storage

_current = ContextVar("routine_run", default=None)
_active = set()
_lock = Lock()
STAGE_TIMEOUT = 120


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS job_runs(
        id INTEGER PRIMARY KEY, job_kind TEXT NOT NULL, schedule_id INTEGER,
        status TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT, summary TEXT, error_class TEXT, lease_until TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS job_stage_runs(
        run_id INTEGER NOT NULL REFERENCES job_runs(id), stage TEXT NOT NULL,
        status TEXT NOT NULL, duration_ms INTEGER, skipped_reason TEXT,
        PRIMARY KEY(run_id,stage))""")


def recover():
    with storage.database() as db:
        ensure_schema(db)
        db.execute(
            "UPDATE job_stage_runs SET status='interrupted' WHERE status='running'"
        )
        db.execute("""UPDATE job_runs SET status='interrupted', finished_at=CURRENT_TIMESTAMP,
                      lease_until=NULL WHERE status='running'""")


def error_class(exc):
    for cls in (TimeoutError, OSError, ValueError, RuntimeError):
        if isinstance(exc, cls):
            return cls.__name__
    return "JobError"


@contextmanager
def record(kind, sid):
    with storage.database() as db:
        ensure_schema(db)
        rid = db.execute(
            """INSERT INTO job_runs(job_kind,schedule_id,status,lease_until)
            VALUES(?,?,'running',datetime('now','+5 minutes'))""",
            (kind, sid),
        ).lastrowid
    run = Run(rid)
    token = _current.set(run)
    status = "failed"
    try:
        yield run
        status = (
            "skipped" if run.skip_reason else
            "partial" if run.failures or run.skipped else "success"
        )
    except BaseException as exc:
        run.error = error_class(exc)
        raise
    finally:
        _current.reset(token)
        with storage.database() as db:
            if status == "failed":
                db.execute(
                    "UPDATE job_stage_runs SET status='failed' WHERE run_id=? AND status='running'",
                    (rid,),
                )
            db.execute(
                """UPDATE job_runs SET status=?,finished_at=CURRENT_TIMESTAMP,
                summary=?,error_class=?,lease_until=NULL WHERE id=? AND status='running' """,
                (
                    status,
                    run.skip_reason or f"failed_stages={run.failures};skipped={run.skipped}",
                    run.error,
                    rid,
                ),
            )


class Run:
    def __init__(self, rid=None):
        self.id = rid
        self.failures = 0
        self.skipped = 0
        self.skip_reason = None
        self.error = None

    def log(self, name, status, started, reason=None):
        if not self.id:
            return
        with storage.database() as db:
            db.execute(
                "UPDATE job_runs SET lease_until=datetime('now','+5 minutes') WHERE id=?",
                (self.id,),
            )
            db.execute(
                """INSERT OR REPLACE INTO job_stage_runs VALUES(?,?,?,?,?)""",
                (
                    self.id,
                    name,
                    status,
                    int((time.monotonic() - started) * 1000),
                    reason,
                ),
            )

    @contextmanager
    def publication(self, name="publish"):
        """Cooperative deadline: never abandon a writer or retry after a commit."""
        started = time.monotonic()
        self.log(name, "running", started)
        token = storage.stage_deadline.set(started + STAGE_TIMEOUT)
        status = "success"
        try:
            yield
        except BaseException as exc:
            self.failures += 1
            status = "timeout" if isinstance(exc, TimeoutError) else "failed"
            raise
        finally:
            storage.stage_deadline.reset(token)
            self.log(name, status, started)

    def stage(
        self, name, fn, default=None, *, budget=None, timeout=None, required=False, fail_if=None
    ):
        started = time.monotonic()
        key = (storage.ROOT, name)
        reason = (
            "budget"
            if budget and budget.paused
            else "circuit"
            if not required and self.failures >= 3
            else None
        )
        with _lock:
            if key in _active:
                reason = "still_running"
            if not reason:
                _active.add(key)
        if reason:
            self.skipped += 1
            self.log(name, "skipped", started, reason)
            if required:
                raise TimeoutError
            return default
        future = Future()
        context = copy_context()
        seconds = timeout or STAGE_TIMEOUT

        def work():
            try:
                storage.stage_deadline.set(started + seconds)
                result = fn()
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)
            finally:
                with _lock:
                    _active.discard(key)

        try:
            self.log(name, "running", started)
            Thread(
                target=context.run, args=(work,), daemon=True, name="routine-" + name
            ).start()
        except BaseException:
            with _lock:
                _active.discard(key)
            raise
        try:
            result = future.result(timeout=seconds)
        except Exception as exc:
            self.failures += 1
            self.error = error_class(exc)
            self.log(
                name, "timeout" if isinstance(exc, TimeoutError) else "failed", started
            )
            if required or (fail_if and fail_if(exc)):
                raise
            return default
        if budget and budget.paused:
            self.skipped += 1
            self.log(name, "partial", started, "budget")
        else:
            self.log(name, "success", started)
        return result


def current():
    return _current.get() or Run()
