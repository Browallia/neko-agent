"""Durable scheduling policy for the offline Dreaming pipeline."""

import hashlib
import json
import re
import socket
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from backend.core import events, storage
from backend.knowledge import wiki
from backend.runtime import budget_guard
from backend.runtime.adapters.base import (
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
)
from backend.runtime.adapters.process import RuntimeTransportClosed
from backend.runtime.aux_llm import AuxiliaryResponseError
from backend.runtime.request_errors import RuntimeRequestRejected

RETRY_PREFIX = "dreaming_retry_state:"
WATERMARK_KEY = "dreaming_watermarks"
STATUS_KEY = "dreaming_last_outcome"
LAST_WIKI_CURATION_KEY = "internal:dreaming:wiki-archive"
WINDOW = timedelta(hours=3)
BUSY_DELAY = timedelta(minutes=10)


def get(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def put(db, key, value):
    db.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def retry_key(sid, day):
    return f"{RETRY_PREFIX}{sid}:{day}"


def window(at, now):
    hour, minute = map(int, at.split(":"))
    start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    return start, start.astimezone(UTC) + WINDOW


def due(db, job, now):
    if not job["enabled"]:
        return None
    start, end = window(job["at"], now)
    day = start.date().isoformat()
    if (job["last_scheduled_day"] or "") >= day or now >= end:
        return None
    pending = get(db, retry_key(job["id"], day))
    if pending and pending["at"] != job["at"]:
        pending = None
    if pending and now < datetime.fromisoformat(pending["next_at"]):
        return None
    return start, end, pending


def busy(db, chat_busy):
    return (
        events.is_draining()
        or events.is_quiesced()
        or events.is_shutting_down()
        or events.has_active_streams()
        or "chat_stream" in events.activity_reasons()
        or (chat_busy is not None and chat_busy())
        or db.execute(
            "SELECT 1 FROM messages WHERE steer_status IN ('queued','running') LIMIT 1"
        ).fetchone()
        is not None
        or db.execute(
            "SELECT 1 FROM subtasks WHERE status='running' LIMIT 1"
        ).fetchone()
        is not None
    )


def close(db, sid, day):
    db.execute("DELETE FROM settings WHERE key=?", (retry_key(sid, day),))
    db.execute(
        """UPDATE schedules SET last_scheduled_day=?
           WHERE id=? AND coalesce(last_scheduled_day,'') < ?""",
        (day, sid, day),
    )


def defer(db, job, slot, now, reason):
    start, end, pending = slot
    day = start.date().isoformat()
    failures = pending["failures"] if pending else 0
    if reason == "busy":
        delay = BUSY_DELAY
    else:
        delay = timedelta(minutes=min(60, 5 * 2 ** min(failures, 4)))
        failures += 1
    next_at = min(end, now.astimezone(UTC) + delay)
    put(
        db,
        retry_key(job["id"], day),
        {
            "at": job["at"],
            "until": end.isoformat(),
            "next_at": next_at.isoformat(),
            "reason": reason,
            "failures": failures,
        },
    )


def expire(db, now, *, active=(), schedule_id=None):
    rows = list(
        db.execute(
            """SELECT key,value FROM settings WHERE key GLOB 'dreaming_retry_state:*'
           AND json_extract(value,'$.until')<=?""",
            (now.astimezone(UTC).isoformat(),),
        )
    )
    for row in rows:
        _, sid, day = row["key"].split(":")
        sid = int(sid)
        if sid in active or (schedule_id is not None and sid != schedule_id):
            continue
        pending = json.loads(row["value"])
        job = db.execute(
            "SELECT at,enabled FROM schedules WHERE id=?", (sid,)
        ).fetchone()
        if job and job["enabled"] and job["at"] == pending["at"]:
            close(db, sid, day)
        else:
            db.execute("DELETE FROM settings WHERE key=?", (row["key"],))


def outcome(db, status, sid, now, *, trigger="scheduled", error=""):
    old = get(db, STATUS_KEY) or {}
    stamp = now.isoformat(timespec="seconds")
    data = {
        "last_status": status,
        "schedule_id": sid,
        "trigger": trigger,
        "finished_at": stamp,
        "error": error,
        "last_skipped_at": stamp if status == "skipped" else old.get("last_skipped_at"),
        "skip_reason": "no_new_signals" if status == "skipped" else None,
    }
    put(db, STATUS_KEY, data)
    return data


def watermarks(db, plugin_facts):
    # Scheduled briefings are generated outputs. Counting them would force a
    # fresh Dreaming run every day even on completely idle installations.
    messages = db.execute(
        "SELECT max(id),max(julianday(created_at)) FROM messages WHERE morning_briefing IS NULL"
    ).fetchone()
    done = db.execute(
        "SELECT max(julianday(finished_at)) FROM subtasks WHERE status='done'"
    ).fetchone()[0]
    facts = [
        {**source, "facts": sorted(source["facts"], key=lambda fact: fact["fact_id"])}
        for source in sorted(plugin_facts, key=lambda source: source["plugin_id"])
    ]
    canonical = json.dumps(
        facts, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return {
        "messages": list(messages),
        "subtasks": done,
        "friction_signals": db.execute(
            "SELECT max(id) FROM friction_signals"
        ).fetchone()[0],
        "preferences": [wiki.digest(storage.read_behavior()), wiki.digest(storage.read_profile()),
                        db.execute("SELECT max(updated_at) FROM memory_confirmations WHERE kind IN ('profile','behavior')").fetchone()[0]],
        "wiki": wiki.revision(db),
        "plugin_facts": hashlib.sha256(canonical.encode()).hexdigest(),
    }


def failure_reason(exc):
    """Distinguish output failures from retryable transport and terminal errors."""
    if isinstance(exc, (AuxiliaryResponseError, json.JSONDecodeError, ValidationError)):
        return "output"
    if isinstance(
        exc,
        (budget_guard.BudgetExceeded, RuntimeIndeterminateTurn, RuntimeRequestRejected),
    ):
        return "terminal"
    status = (
        exc.response.status_code
        if isinstance(exc, httpx.HTTPStatusError)
        else getattr(exc, "status_code", None)
    )
    if type(status) is int:
        return "retry" if status in (408, 429) or 500 <= status <= 599 else "terminal"
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            RuntimeIdleTimeout,
            RuntimeTransportClosed,
            socket.gaierror,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    ):
        return "retry"
    message = str(exc)[:180]
    if re.match(
        r"(?i)^(?:(?:http(?: status)?|status(?: code)?)[ :=]+)?(?:401|403)\b|^budget (?:paused|exceeded)",
        message,
    ):
        return "terminal"
    if re.match(
        r"(?i)^(?:(?:http(?: status)?|status(?: code)?)[ :=]+)?(?:408|429|5\d\d)\b|^rate[- _]limit|^too many requests|^限流",
        message,
    ):
        return "retry"
    # RuntimeFailure inherits ValueError but also covers upstream stream and
    # response failures without a status. Its base type cannot prove bad config.
    if isinstance(exc, RuntimeFailure):
        return "output"
    return "terminal" if isinstance(exc, (ValueError, HTTPException)) else None
