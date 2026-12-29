"""Low-frequency maintenance. Never remove the last copy of a user artifact."""

import logging
import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from backend.core import storage

logger = logging.getLogger(__name__)


@contextmanager
def _maintenance_db():
    with storage.database() as db:
        db.execute("PRAGMA busy_timeout=250")
        yield db


def clear_redundant_attachments(now):
    cursor = cleared = retries = 0
    cutoff = (now - timedelta(days=1)).isoformat()
    with _maintenance_db() as db:
        while True:
            storage.check_stage_deadline()
            # Legacy attachments share their owning message's creation timestamp.
            rows = db.execute(
                """SELECT a.id,a.file_path,length(a.data) AS size
                FROM attachments a JOIN messages m ON m.id=a.message_id
                WHERE a.id>? AND length(a.data)>0 AND a.file_path!=''
                AND julianday(m.created_at)<julianday(?) ORDER BY a.id LIMIT 20""",
                (cursor, cutoff),
            ).fetchall()
            if not rows:
                return cleared
            version = db.execute("PRAGMA data_version").fetchone()[0]
            verified = []
            for row in rows:
                aid = row["id"]
                path = storage.upload_path(row["file_path"])
                if path is None:
                    continue
                try:
                    info = path.stat()
                    if info.st_size != row["size"]:
                        continue
                    with storage.open_upload(path) as disk:
                        if not os.path.samestat(info, os.fstat(disk.fileno())):
                            continue
                        # Compare contents as well: equal lengths do not imply redundant data.
                        with db.blobopen(
                            "attachments", "data", aid, readonly=True
                        ) as blob:
                            if any(
                                chunk != disk.read(len(chunk))
                                for chunk in iter(lambda: blob.read(65536), b"")
                            ):
                                continue
                    verified.append((path, info, aid))
                except (OSError, ValueError, sqlite3.OperationalError):
                    continue
            storage.check_stage_deadline()
            if not verified:
                cursor, retries = rows[-1]["id"], 0
                continue
            if _when_unlocked(db, "BEGIN IMMEDIATE") is None:
                return cleared
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                db.rollback()
                # A racing write could have replaced a BLOB with different bytes of the
                # same size. Re-read this page, but never spin on a perpetually hot DB.
                if retries < 3:
                    retries += 1
                else:
                    cursor, retries = rows[-1]["id"], 0
                continue
            for path, info, aid in verified:
                try:
                    with storage.open_upload(path) as fh:
                        current = os.fstat(fh.fileno())
                except OSError:
                    continue
                if (
                    os.path.samestat(current, info)
                    and current.st_ctime_ns == info.st_ctime_ns
                    and current.st_mtime_ns == info.st_mtime_ns
                    and current.st_size == info.st_size
                ):
                    # Attachment bytes are immutable; guard the owning path and size too.
                    cleared += db.execute(
                        "UPDATE attachments SET data=x'' WHERE id=? AND file_path=? AND length(data)=?",
                        (aid, str(path), info.st_size),
                    ).rowcount
            db.commit()
            cursor, retries = rows[-1]["id"], 0


def prune_finished_subtask_details(retain_days=7, *, now=None):
    if retain_days < 7:
        raise ValueError("Execution details must be retained for at least seven days")
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=retain_days)).isoformat()
    with _maintenance_db() as db:
        while True:
            if _when_unlocked(db, "BEGIN IMMEDIATE") is None:
                return
            ids = db.execute(
                """SELECT id FROM subtasks WHERE status IN ('done','cancelled','failed')
                AND julianday(finished_at)<julianday(?) AND details_pruned_attempt IS NOT attempt
                LIMIT 20""",
                (cutoff,),
            ).fetchall()
            if not ids:
                break
            for table in ("subtask_steps", "subtask_context"):
                db.executemany(f"DELETE FROM {table} WHERE subtask_id=?", ids)
            db.executemany(
                "UPDATE subtasks SET details_pruned_attempt=attempt WHERE id=?", ids
            )
            db.commit()


def _when_unlocked(db, sql):
    """Routine space reclamation never outranks another SQLite client."""
    storage.check_stage_deadline()
    try:
        return db.execute(sql).fetchall()
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise
        logger.warning("Weekly SQLite maintenance deferred (busy): %s", sql)
        return None


def maintain(now, *, rebuild_allowed=None):
    clear_redundant_attachments(now)
    prune_finished_subtask_details(now=now)
    with _maintenance_db() as db:
        checkpoint = _when_unlocked(db, "PRAGMA wal_checkpoint(TRUNCATE)")
        if (
            checkpoint
            and checkpoint[0][0] == 0
            and (mode := _when_unlocked(db, "PRAGMA auto_vacuum"))
            and mode[0][0] == 0
        ):
            # Existing NONE databases need a one-time rebuild to acquire pointer maps.
            size = (storage.ROOT / "agent.sqlite3").stat().st_size
            if shutil.disk_usage(storage.ROOT).free > size * 3 and (
                not rebuild_allowed or rebuild_allowed(db)
            ):
                deadline = storage.stage_deadline.get()
                db.set_progress_handler(
                    lambda: int(deadline is not None and time.monotonic() >= deadline),
                    1000,
                )
                try:
                    if _when_unlocked(db, "PRAGMA auto_vacuum=INCREMENTAL") is not None:
                        _when_unlocked(db, "VACUUM")
                finally:
                    db.set_progress_handler(None, 0)
        _when_unlocked(db, "PRAGMA incremental_vacuum(4096)")
        _when_unlocked(db, "PRAGMA optimize")
