"""Bounded keyset sweeps for topic repair; progress lives in existing settings."""

import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from fcntl import LOCK_EX, LOCK_NB, flock

from backend.core import storage

logger = logging.getLogger(__name__)
PREFIX = "internal:topic-backfill:"
LIVE = "s.status IN ('queued','running','waiting_approval')"
RELATED = "(s.message_id=m.id OR s.anchor_message_id=m.id)"
SOURCE = f"""m.callback_subtask_id IS NULL AND m.morning_briefing IS NULL
    AND coalesce(m.steer_status, 'done') NOT IN ('queued', 'running')
    AND NOT m.system_record AND m.context_kind NOT IN ('cancelled','compaction')
    AND m.merged_into_id IS NULL AND m.topic_id IS NULL AND NOT m.topic_locked
    AND NOT EXISTS (SELECT 1 FROM subtasks s WHERE {RELATED} AND {LIVE})"""
DOMAIN = f"""{SOURCE} AND NOT m.filed AND NOT m.domain_locked AND (
    m.domain IS NULL OR trim(m.domain) IN ('','null','None') OR NOT m.archived)
    AND (m.reply!='' OR m.decision IS NOT NULL OR EXISTS (
        SELECT 1 FROM subtasks s WHERE {RELATED} AND s.status IN ('done','failed','cancelled')))"""
TOPIC = f"""{SOURCE} AND (m.archived OR m.domain_locked OR t.source_msg_id IS NOT NULL)
    AND EXISTS (SELECT 1 FROM spaces p WHERE p.slug=m.domain AND NOT p.archived)"""
WINDOW = f"""(julianday(m.created_at) BETWEEN julianday(?) AND julianday(?) OR EXISTS (
    SELECT 1 FROM subtasks s WHERE {RELATED}
      AND julianday(coalesce(s.finished_at,s.last_activity_at,s.created_at)) BETWEEN julianday(?) AND julianday(?)))"""
MERGED = """m.merged_into_id IS NOT NULL AND m.topic_id IS NULL AND NOT m.domain_locked AND NOT m.topic_locked
    AND EXISTS (SELECT 1 FROM messages host JOIN space_topics st ON st.id=host.topic_id AND st.space_slug=host.domain
                JOIN spaces p ON p.slug=host.domain AND NOT p.archived
                WHERE host.id=m.merged_into_id AND (host.archived OR host.domain_locked) AND st.status!='archived')"""
FROM = "FROM messages m LEFT JOIN tasks t ON t.source_msg_id=m.id"


def setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (PREFIX + key,)).fetchone()
    return row[0] if row else None


def save_setting(db, key, value):
    if value is None:
        db.execute("DELETE FROM settings WHERE key=?", (PREFIX + key,))
    else:
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (PREFIX + key, value))


@dataclass(frozen=True)
class Page:
    key: str
    previous: str | None
    rows: list
    next_value: str | None

    @property
    def done(self):
        return self.next_value is None

    def current(self, db):
        return setting(db, self.key) == self.previous

    def advance(self, db):
        if self.previous != self.next_value:
            save_setting(db, self.key, self.next_value)


def page(db, *, lane, days, now, size, kind, slug=None):
    key = f"{lane}:{days}:{kind}:{slug or ''}"
    previous = setting(db, key)
    if previous:
        after, through, cutoff, end = json.loads(previous)
    else:
        after, through = 0, db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
        cutoff, end = (now - timedelta(days=days)).isoformat(), now.isoformat()
    clauses = {"domain": DOMAIN, "topic": f"{TOPIC} AND m.domain=?", "merged": MERGED}[kind]
    args = (slug,) if kind == "topic" else ()
    rows = db.execute(
        f"""SELECT m.*, t.status AS todo_status {FROM}
            WHERE m.id>? AND m.id<=? AND {clauses} AND {WINDOW}
            ORDER BY m.id ASC LIMIT ?""",
        (after, through, *args, cutoff, end, cutoff, end, size + 1),
    ).fetchall()
    next_value = json.dumps([rows[size - 1]["id"], through, cutoff, end]) if len(rows) > size else None
    return Page(key, previous, rows[:size], next_value)


def counts(db, *, days, now, limit=None):
    """Structural eligibility only; no model, privacy scan, or write."""
    cutoff, end = (now - timedelta(days=days)).isoformat(), now.isoformat()
    return {
        kind: db.execute(
            f"SELECT count(*) FROM (SELECT m.id {FROM} WHERE {clauses} AND {WINDOW} LIMIT ?)",
            (cutoff, end, cutoff, end, -1 if limit is None else limit),
        ).fetchone()[0]
        for kind, clauses in (("domain", DOMAIN), ("topic", TOPIC), ("merged", MERGED))
    }


def open_cursors(db, lane, days):
    return db.execute(
        "SELECT count(*) FROM settings WHERE key GLOB ? AND key NOT GLOB '*:last-space'",
        (f"{PREFIX}{lane}:{days}:*",),
    ).fetchone()[0]


@contextmanager
def exclusive():
    """One coordinated sweep at a time, including CLI vs. scheduler processes."""
    with (storage.ROOT / ".topic-backfill.lock").open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            logger.info("主题回填跳过：已有任务运行")
            yield False
        else:
            yield True
