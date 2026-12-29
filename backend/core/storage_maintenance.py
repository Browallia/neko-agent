"""Low-frequency maintenance. Never remove the last copy of a user artifact."""

import os
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta

from backend.core import storage


def clear_redundant_attachments(now):
    cursor = cleared = 0
    cutoff = (now - timedelta(days=1)).isoformat()
    with storage.database() as db:
        while True:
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
                cursor = row["id"]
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
                            "attachments", "data", cursor, readonly=True
                        ) as blob:
                            if any(
                                chunk != disk.read(len(chunk))
                                for chunk in iter(lambda: blob.read(65536), b"")
                            ):
                                continue
                    verified.append((path, info, cursor))
                except (OSError, ValueError, sqlite3.OperationalError):
                    continue
            storage.check_stage_deadline()
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                db.rollback()
                continue  # Concurrent writer: retry this batch during the next sweep.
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


def prune_finished_subtask_details(retain_days=7, *, now=None):
    if retain_days < 7:
        raise ValueError("Execution details must be retained for at least seven days")
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=retain_days)).isoformat()
    with storage.database() as db:
        while True:
            storage.check_stage_deadline()
            db.execute("BEGIN IMMEDIATE")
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


def maintain(now):
    clear_redundant_attachments(now)
    prune_finished_subtask_details(now=now)
    with storage.database() as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        if db.execute("PRAGMA auto_vacuum").fetchone()[0] == 0:
            # Existing NONE databases need a one-time rebuild to acquire pointer maps.
            size = (storage.ROOT / "agent.sqlite3").stat().st_size
            if shutil.disk_usage(storage.ROOT).free > size * 3:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                db.execute("VACUUM")
        db.execute("PRAGMA incremental_vacuum(4096)").fetchall()
        db.execute("PRAGMA optimize")
