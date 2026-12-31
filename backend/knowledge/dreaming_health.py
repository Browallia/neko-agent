"""Bounded, read-only checks for the standard local Neko paths."""

import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from backend.core import config, fs_security, storage

LOG_TAIL_BYTES = 256 * 1024
MAX_TMP_BYTES = 512 * 1024 * 1024
MAX_SCAN_ENTRIES = 10_000
_OLD = timedelta(hours=24)
_LOG_LEVEL = re.compile(
    rb"^(?:(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d[\d,.:+Z-]*)\s+)?"
    rb"(?:\[)?(ERROR|CRITICAL)(?:\]|:|\s)"
)


@contextmanager
def _regular(path):
    fd = fs_security.open_regular_nofollow(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Expected a regular file")
        yield stream


def _readonly_local_db(path):
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if any(fs_security.is_symlink_or_reparse(candidate) for candidate in (path, wal, shm)):
        raise OSError("SQLite path contains a symlink")
    # Missing sidecars are normal immediately after a checkpoint. This is a
    # live database: even a read-only quick_check needs SQLite's WAL locks.
    return storage.readonly_database(path.parent, timeout=0.25)


def _sqlite(path, *, deep=False):
    try:
        with _regular(path) as stream:
            size = os.fstat(stream.fileno()).st_size
    except FileNotFoundError:
        return []
    except OSError:
        return [{"code": "sqlite_unavailable"}]
    try:
        with _readonly_local_db(path) as db:
            if not deep:
                db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                free = db.execute("PRAGMA freelist_count").fetchone()[0]
                wal = path.with_name(path.name + "-wal")
                wal_bytes = wal.lstat().st_size if wal.exists() else 0
                return (
                    [{"code": "large_wal", "bytes": wal_bytes}]
                    if wal_bytes > 64 * 1024**2
                    else []
                ) + ([{"code": "free_pages", "pages": free}] if free > 4096 else [])
            deadline = time.monotonic() + 60
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            row = db.execute("PRAGMA quick_check(1)").fetchone()
    except (OSError, sqlite3.Error) as exc:
        if deep and (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            return None  # No integrity verdict; retain the previous completed check.
        return [{"code": "sqlite_unavailable", "bytes": size}]
    return (
        [] if row and row[0] == "ok" else [{"code": "sqlite_integrity", "bytes": size}]
    )


def _logs(path, now):
    try:
        with _regular(path) as stream:
            info = os.fstat(stream.fileno())
            if now.timestamp() - info.st_mtime >= _OLD.total_seconds():
                return []
            offset = max(0, info.st_size - LOG_TAIL_BYTES)
            if offset:
                stream.seek(offset - 1)
                partial = stream.read(1) != b"\n"
            else:
                partial = False
                stream.seek(0)
            lines = stream.read(LOG_TAIL_BYTES).splitlines()
    except OSError:
        return None  # Unreadable: let the caller try the legacy service log.
    counts = {"errors": 0, "critical": 0}
    threshold = now.astimezone(UTC) - _OLD
    for line in lines[partial:]:
        match = _LOG_LEVEL.match(line)
        if not match:
            continue
        if match[1]:
            try:
                stamp = datetime.fromisoformat(match[1].decode("ascii"))
            except ValueError:
                continue
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=now.tzinfo)
            if not threshold <= stamp <= now:
                continue
        counts["errors" if match[2] == b"ERROR" else "critical"] += 1
    return [{"code": "service_log_errors", **counts}] if any(counts.values()) else []


def _tmp_size(path):
    if fs_security.is_symlink_or_reparse(path) or not path.is_dir():
        return 0, False
    total, checked = 0, 0
    directories = [path]
    while directories:
        folder = directories.pop()
        if fs_security.is_symlink_or_reparse(folder):
            continue
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    checked += 1
                    if checked > MAX_SCAN_ENTRIES:
                        return total, True
                    child = folder / entry.name
                    if fs_security.is_symlink_or_reparse(child):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(child)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    if total > MAX_TMP_BYTES:
                        return total, False
        except OSError:
            continue
    return total, False


def _orphan_count(scratch, admin, now):
    if any(fs_security.is_symlink_or_reparse(p) for p in (scratch, admin, admin.parent, admin.parent.parent)):
        return 0
    count = 0
    try:
        with os.scandir(admin) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN_ENTRIES:
                    break
                if not entry.is_dir(follow_symlinks=False) or not entry.name.startswith(
                    "rollback-"
                ):
                    continue
                if (
                    now.timestamp() - entry.stat(follow_symlinks=False).st_mtime
                    < _OLD.total_seconds()
                ):
                    continue
                expected = scratch / entry.name / ".git"
                if fs_security.is_symlink_or_reparse(expected.parent) or fs_security.is_symlink_or_reparse(expected):
                    continue
                try:
                    with _regular(admin / entry.name / "gitdir") as pointer:
                        target = os.fsdecode(pointer.read(4096).strip())
                except OSError:
                    continue
                if target == str(expected) and not expected.exists():
                    count += 1
    except OSError:
        return count
    return count


def _orphan_task_worktrees(root, now):
    folder = root / "task_workspaces"
    if fs_security.is_symlink_or_reparse(folder) or not folder.is_dir():
        return 0
    try:
        with (
            _readonly_local_db(root / "agent.sqlite3") as db,
            os.scandir(folder) as entries,
        ):
            count = 0
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN_ENTRIES:
                    break
                match = re.fullmatch(r"neko-task-([1-9][0-9]{0,17})(?:-retry-[1-9][0-9]{0,18})?", entry.name)
                if (
                    not match
                    or not entry.is_dir(follow_symlinks=False)
                    or now.timestamp() - entry.stat(follow_symlinks=False).st_mtime
                    < _OLD.total_seconds()
                ):
                    continue
                dotgit = folder / entry.name / ".git"
                if fs_security.is_symlink_or_reparse(dotgit) or not dotgit.is_file():
                    continue
                tid = int(match[1])
                if not db.execute(
                    "SELECT 1 FROM subtask_workspaces WHERE subtask_id=?", (tid,)
                ).fetchone():
                    count += 1
            return count
    except (OSError, sqlite3.Error):
        return 0


def check(now=None):
    now = now or datetime.now().astimezone()
    root = config.ROOT
    log = root / "logs" / "current"
    logs = None if fs_security.is_symlink_or_reparse(log.parent) else _logs(log, now)
    if logs is None:
        logs = _logs(root / "server.log", now)
    attention = _sqlite(root / "agent.sqlite3") + (logs or [])
    if count := _orphan_task_worktrees(root, now):
        attention.append({"code": "orphan_task_worktrees", "count": count})
    scratch = storage.MEM / ".wiki-worktrees"
    if not fs_security.is_symlink_or_reparse(storage.MEM):
        count = _orphan_count(
            scratch, storage.MEM / "wiki" / ".git" / "worktrees", now.astimezone(UTC)
        )
        if count:
            attention.append({"code": "orphan_worktrees", "count": count})
    for area, path in (("tmp", root / "tmp"), ("wiki_worktrees", scratch)):
        if area == "wiki_worktrees" and fs_security.is_symlink_or_reparse(storage.MEM):
            continue
        size, scan_limited = _tmp_size(path)
        if size > MAX_TMP_BYTES:
            attention.append({"code": "large_tmp", "area": area, "bytes": size})
        elif scan_limited:
            attention.append({"code": "tmp_scan_limit", "area": area})
    return attention


def inspect_weekly(now):
    live = check(now)
    items = _sqlite(config.ROOT / "agent.sqlite3", deep=True)
    if items is None:
        return
    with storage.database() as db:
        db.execute(
            "INSERT OR REPLACE INTO settings VALUES(?,?)",
            (
                "internal:dreaming:weekly-health",
                json.dumps(
                    {"at": now.isoformat(), "issues": items, "observations": live}
                ),
            ),
        )


def diagnostics():
    issues = check()
    weekly = None
    try:
        with _readonly_local_db(config.ROOT / "agent.sqlite3") as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key='internal:dreaming:weekly-health'"
            ).fetchone()
            if row:
                weekly = json.loads(row[0])
    except (OSError, ValueError, sqlite3.Error):
        pass
    return {
        "issues": issues + (weekly["issues"] if weekly else []),
        "last_deep_check": weekly and weekly["at"],
    }
