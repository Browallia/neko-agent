"""Host notification policy. Decisions, quota reservations and feed writes share a transaction."""

import asyncio
import hashlib
import json
import logging
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from backend.core import auth_token
from backend.plugins import secrets
from backend.safety.secret_detector import redact_secrets

TIME_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
Severity = Literal["info", "normal", "warning", "urgent"]
NotifyPolicy = Literal["auto", "push_now", "feed_only", "morning_only", "silent_log"]
RANK = {"info": 0, "normal": 1, "warning": 2, "urgent": 3}
MAX_LOG_ROWS = 10_000
PRESETS = {"strict": 5, "balanced": 10, "relaxed": 20}
DEFAULT_SETTINGS = {
    "delivery_gate_enabled": "true",
    "delivery_quiet_enabled": "true",
    "delivery_quiet_start": "23:00",
    "delivery_quiet_end": "08:00",
    "delivery_daily_preset": "balanced",
    "delivery_daily_limit": "10",
    "delivery_urgent_reserve": "3",
    "delivery_dedup_hours": "24",
    "delivery_suppress_when_web_active": "true",
}


@dataclass(frozen=True)
class Candidate:
    source_kind: str
    source_id: str
    category: str
    title: str
    summary: str = ""
    severity: Severity = "normal"
    dedup_key: str = ""
    notify_policy: NotifyPolicy = "auto"
    url: str = ""
    target_space: str | None = None
    target_topic_id: int | None = None
    channel_id: str = ""
    subject_id: int | None = None
    expires_at: float | None = None
    deferrable: bool = True
    collapse_key: str = ""
    hard_bypass: bool = False  # Host-authorized, independent of the message category.


@dataclass(frozen=True)
class Decision:
    id: int
    disposition: str
    reason: str
    message_id: int | None = None


def safe_text(text, limit, *, extra=()):
    from backend.core import storage

    values = auth_token.known_secret_values(storage.ROOT) | set(filter(None, extra))
    return redact_secrets(secrets.redact(text, values), preserve_lines=True).replace(
        "\x00", ""
    )[:limit]


def in_window(at, start, end):
    return start <= at < end if start <= end else at >= start or at < end


def _normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _fingerprint(c):
    values = [
        c.source_kind,
        c.target_space,
        c.target_topic_id,
        _normalize(c.title),
        _normalize(c.summary),
    ]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _stale(db, kind, sid):
    if sid is None:
        return False
    if kind == "custom_watch":
        return not db.execute(
            "SELECT 1 FROM schedules WHERE id=? AND enabled=1", (sid,)
        ).fetchone()
    if kind == "todo":
        return not db.execute(
            "SELECT 1 FROM tasks WHERE source_msg_id=? AND status='todo'", (sid,)
        ).fetchone()
    if kind == "echo":
        return not db.execute(
            "SELECT 1 FROM decision_echoes WHERE id=? AND status='pending'", (sid,)
        ).fetchone()
    if kind == "decision":
        return not db.execute(
            """SELECT 1 FROM messages WHERE id=? AND filed=0
            AND CASE WHEN json_valid(decision) THEN json_extract(decision,'$.status')='pending' END""",
            (sid,),
        ).fetchone()
    return False


def _recent_user(db, now):
    from backend.core.storage import CONTEXT_TURN_FILTER

    row = db.execute(f"""SELECT created_at FROM messages WHERE content<>'' AND callback_subtask_id IS NULL
        AND coalesce(archived,0)=0 AND {CONTEXT_TURN_FILTER} ORDER BY id DESC LIMIT 1""").fetchone()
    try:
        return bool(
            row
            and 0 <= now.timestamp() - datetime.fromisoformat(row[0]).timestamp() < 120
        )
    except (TypeError, ValueError):
        return False


def _target_day(db, now):
    from backend.knowledge.dreaming import briefing_time

    sent = db.execute(
        "SELECT 1 FROM messages WHERE scheduled_briefing_day=?",
        (now.date().isoformat(),),
    ).fetchone()
    return (
        now.date()
        + timedelta(days=int(bool(sent) or now.strftime("%H:%M") >= briefing_time(db)))
    ).isoformat()


def validate_target(db, space, topic):
    if topic is not None:
        row = db.execute(
            "SELECT space_slug FROM space_topics WHERE id=?", (topic,)
        ).fetchone()
        if not row or (space is not None and space != row["space_slug"]):
            raise ValueError("知识空间与话题不匹配")
        space = row["space_slug"]
    if (
        space
        and not db.execute("SELECT 1 FROM spaces WHERE slug=?", (space,)).fetchone()
    ):
        raise ValueError("知识空间不存在")
    return space


def _feed(db, c, decision_id, now, reason):
    try:
        space = validate_target(db, c.target_space, c.target_topic_id)
        topic = c.target_topic_id
    except ValueError:
        space = topic = None  # A target may have been removed while sending.
    data = {
        "source_kind": c.source_kind,
        "source_id": c.source_id,
        "title": c.title,
        "summary": c.summary,
        "url": c.url,
        "severity": c.severity,
        "gate_decision_id": decision_id,
        "reason": reason,
    }
    mid = db.execute(
        """INSERT INTO messages(domain,topic_id,content,reply,created_at,archived,system_record,delivery_event)
        VALUES (?,?,'',?,?,0,1,?)""",
        (
            space,
            topic,
            "\n\n".join(filter(None, (c.title, c.summary))),
            now.isoformat(timespec="seconds"),
            json.dumps(data, ensure_ascii=False),
        ),
    ).lastrowid
    db.notify("message", mid)
    return mid


def _defer(db, c, did, reason, now):
    stamp = now.isoformat(timespec="seconds")
    collapse = c.collapse_key or f"{c.source_kind}:{c.source_id or _fingerprint(c)}"
    db.execute(
        """INSERT INTO delivery_deferred_items(
        target_day,source_kind,source_id,collapse_key,severity,urgency_rank,title,summary,url,
        target_space,target_topic_id,reason,gate_decision_id,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(target_day,collapse_key) WHERE status='queued' DO UPDATE SET
        occurrence_count=occurrence_count+1, title=excluded.title, summary=excluded.summary,
        url=excluded.url, target_space=excluded.target_space, target_topic_id=excluded.target_topic_id,
        severity=CASE WHEN excluded.urgency_rank >= urgency_rank THEN excluded.severity ELSE severity END,
        urgency_rank=max(urgency_rank,excluded.urgency_rank), reason=excluded.reason,
        gate_decision_id=excluded.gate_decision_id, updated_at=excluded.updated_at""",
        (
            _target_day(db, now),
            c.source_kind,
            c.source_id,
            collapse,
            c.severity,
            RANK[c.severity],
            c.title,
            c.summary,
            c.url,
            c.target_space,
            c.target_topic_id,
            reason,
            did,
            stamp,
            stamp,
        ),
    )
    db.notify("briefing")


def daily_limit(settings):
    preset = settings.get("delivery_daily_preset", "balanced")
    return (
        int(settings.get("delivery_daily_limit", 10))
        if preset == "custom"
        else PRESETS.get(preset, 10)
    )


def _policy(db, c, now, web_online, digest):
    from backend.core import storage

    if c.hard_bypass:
        return "push_now", "hard_bypass", ""
    if (c.expires_at is not None and c.expires_at <= now.timestamp()) or _stale(
        db, c.source_kind, c.subject_id
    ):
        return "drop", "silence_veto:stale_or_resolved", ""
    settings = storage.get_settings(db)
    enabled = settings["delivery_gate_enabled"] == "true"
    hours = int(settings["delivery_dedup_hours"]) if enabled else 0
    if (
        hours
        and db.execute(
            """SELECT 1 FROM delivery_gate_log WHERE created_at>?
        AND disposition<>'drop' AND delivery_state<>'failed' AND
        (content_hash=? OR (dedup_key<>'' AND dedup_key=?)) LIMIT 1""",
            (now.timestamp() - hours * 3600, digest, c.dedup_key),
        ).fetchone()
    ):
        return "drop", "dedup_24h", ""
    if c.notify_policy in ("silent_log", "morning_only", "feed_only"):
        return (
            {
                "silent_log": "drop",
                "morning_only": "defer_morning",
                "feed_only": "feed_silent",
            }[c.notify_policy],
            f"policy_{c.notify_policy}",
            "",
        )
    if not enabled:
        return "push_now", "disabled", ""
    if (
        settings["delivery_quiet_enabled"] == "true"
        and c.severity != "urgent"
        and in_window(
            now.strftime("%H:%M"),
            settings["delivery_quiet_start"],
            settings["delivery_quiet_end"],
        )
    ):
        return (
            ("defer_morning", "quiet_hours", "")
            if c.deferrable
            else ("feed_silent", "quiet_hours_feed", "")
        )
    quota = db.execute(
        "SELECT used_normal,used_urgent FROM delivery_daily_quota WHERE day=?",
        (now.date().isoformat(),),
    ).fetchone()
    normal, urgent = quota or (0, 0)
    limit = daily_limit(settings)
    if normal < limit:
        bucket = "normal"
    elif c.severity == "urgent" and urgent < int(settings["delivery_urgent_reserve"]):
        bucket = "urgent"
    else:
        return (
            ("defer_morning", "daily_cap", "")
            if c.deferrable
            else ("feed_silent", "daily_cap_feed", "")
        )
    if (
        settings["delivery_suppress_when_web_active"] == "true"
        and web_online
        and c.severity in ("info", "normal")
        and c.category != "todo"
        and _recent_user(db, now)
    ):
        return "feed_silent", "user_active_in_web", ""
    return "push_now", "admitted", bucket


def local_now():
    return datetime.now().astimezone()


def evaluate(db, c: Candidate, *, now=None, web_online=False) -> Decision:
    """Call under BEGIN IMMEDIATE. Caller owns the commit and any post-commit send."""
    now = now or local_now()
    digest = _fingerprint(c)
    disposition, reason, bucket = _policy(db, c, now, web_online, digest)
    day = now.date().isoformat() if bucket else ""
    if bucket:
        db.execute(
            """INSERT INTO delivery_daily_quota VALUES (?,?,?,?) ON CONFLICT(day) DO UPDATE SET
            used_normal=used_normal+excluded.used_normal, used_urgent=used_urgent+excluded.used_urgent,
            updated_at=excluded.updated_at""",
            (day, int(bucket == "normal"), int(bucket == "urgent"), now.isoformat()),
        )
    did = db.execute(
        """INSERT INTO delivery_gate_log(source_kind,source_id,category,severity,dedup_key,
        content_hash,title,summary,disposition,reason,channel_id,quota_bucket,quota_day,delivery_state,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            c.source_kind,
            c.source_id,
            c.category,
            c.severity,
            c.dedup_key,
            digest,
            c.title,
            c.summary,
            disposition,
            reason,
            c.channel_id,
            bucket,
            day,
            "pending" if disposition == "push_now" else "",
            now.timestamp(),
        ),
    ).lastrowid
    db.execute(
        "DELETE FROM delivery_gate_log WHERE id<=? AND delivery_state<>'pending'",
        (did - MAX_LOG_ROWS,),
    )
    mid = None
    if disposition == "feed_silent":
        mid = _feed(db, c, did, now, reason)
        db.execute("UPDATE delivery_gate_log SET message_id=? WHERE id=?", (mid, did))
    elif disposition == "defer_morning":
        _defer(db, c, did, reason, now)
    return Decision(did, disposition, reason, mid)


def admit(c, **kwargs):
    from backend.core import storage

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        return evaluate(db, c, **kwargs)


def _refund(db, day, bucket, now):
    if bucket:
        column = "used_urgent" if bucket == "urgent" else "used_normal"
        db.execute(
            f"UPDATE delivery_daily_quota SET {column}=max(0,{column}-1),updated_at=? WHERE day=?",
            (now.isoformat(), day),
        )


def settle(decision, sent, *, fallback=None):
    from backend.core import storage

    now = local_now()
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """UPDATE delivery_gate_log SET delivery_state=?
            WHERE id=? AND delivery_state='pending' RETURNING quota_day,quota_bucket""",
            ("sent" if sent else "failed", decision.id),
        ).fetchone()
        if row is None or sent:
            return decision
        _refund(db, row["quota_day"], row["quota_bucket"], now)
        if fallback is None:
            return decision
        reason = "push_unavailable"
        mid = _feed(db, fallback, decision.id, now, reason)
        db.execute(
            """UPDATE delivery_gate_log SET disposition='feed_silent',reason=?,message_id=?,delivery_state=''
            WHERE id=?""",
            (reason, mid, decision.id),
        )
        run = db.execute(
            """UPDATE watch_runs SET outcome='changed_feed',disposition='feed_silent',message_id=?
            WHERE gate_decision_id=? RETURNING id,schedule_id,finished_at""",
            (mid, decision.id),
        ).fetchone()
        if run:
            db.execute(
                """UPDATE schedules SET result='changed_feed' WHERE id=? AND last_run=? AND result='changed_pushed'
                  AND (SELECT max(id) FROM watch_runs WHERE schedule_id=schedules.id)=?""",
                (run["schedule_id"], run["finished_at"], run["id"]),
            )
        return replace(
            decision, disposition="feed_silent", reason=reason, message_id=mid
        )


def channel_message(message, decision):
    return replace(
        message,
        bypass_quiet_hours=(
            message.bypass_quiet_hours
            or message.severity == "urgent"
            or decision.reason == "hard_bypass"
        ),
    )


def from_channel(message, *, event=None, data=None, channel_id=""):
    data = data or {}
    kind, sid = "plugin", None
    if event:
        kind = event.split(".")[0]
        if kind not in ("approval", "todo", "echo", "subtask", "dreaming", "decision"):
            kind = "plugin"
        sid = data.get(
            {
                "todo": "task_id",
                "echo": "echo_id",
                "subtask": "subtask_id",
                "decision": "message_id",
                "approval": "approval_id",
            }.get(kind, "")
        )
    # Plugin categories still route channels, but reserved categories cannot
    # grant host policy exceptions. Only the host can emit approval.required.
    category = kind if kind != "plugin" else message.category
    if kind == "plugin" and category in ("approval", "manual", "todo"):
        category = "plugin"
    return Candidate(
        kind,
        str(sid) if sid is not None else "",
        category,
        safe_text(message.title, 120),
        safe_text(message.body, 4000),
        message.severity if message.severity in RANK else "normal",
        safe_text(message.dedup_key, 256),
        url=safe_text(message.url, 2048),
        subject_id=sid,
        channel_id=channel_id,
        hard_bypass=event == "approval.required",
    )


def watch_digest(db, day, *, now):
    cutoff = (now.date() - timedelta(days=7)).isoformat()
    rows = db.execute(
        """SELECT id,source_kind,source_id,title,summary,url,severity,target_space,
        target_topic_id,occurrence_count FROM delivery_deferred_items
        WHERE status='queued' AND target_day BETWEEN ? AND ? ORDER BY urgency_rank DESC,updated_at DESC,id DESC""",
        (cutoff, day),
    )
    live, stale, items = [], [], []
    for row in rows:
        if _stale(db, row["source_kind"], row["source_id"] or None):
            stale.append(row["id"])
        else:
            live.append(row["id"])
            if len(items) < 8:
                items.append({**dict(row), "summary": row["summary"][:500]})
    section = (
        {
            "kind": "watch_digest",
            "title": "昨夜汇总与盯梢变化",
            "items": items,
            "overflow_count": len(live) - len(items),
        }
        if items
        else None
    )
    return section, live, stale


def consume_digest(db, day, mid, now, live, stale):
    for status, ids in (("delivered", live), ("dismissed", stale)):
        if ids:
            db.execute(
                """UPDATE delivery_deferred_items SET status=?,delivered_message_id=?,delivered_at=?,updated_at=?
                WHERE status='queued' AND target_day<=? AND id IN (SELECT value FROM json_each(?))""",
                (
                    status,
                    mid if status == "delivered" else None,
                    now.isoformat(),
                    now.isoformat(),
                    day,
                    json.dumps(ids),
                ),
            )


def prune(db, now):
    db.execute(
        """DELETE FROM delivery_gate_log WHERE delivery_state<>'pending' AND
        (created_at<? OR id IN (SELECT id FROM delivery_gate_log ORDER BY id DESC LIMIT -1 OFFSET ?))""",
        (now.timestamp() - 7 * 86400, MAX_LOG_ROWS),
    )
    db.execute(
        "UPDATE delivery_deferred_items SET status='expired' WHERE status='queued' AND target_day<?",
        ((now.date() - timedelta(days=7)).isoformat(),),
    )
    cutoff = (now.date() - timedelta(days=30)).isoformat()
    db.execute(
        "DELETE FROM delivery_deferred_items WHERE status<>'queued' AND substr(updated_at,1,10)<?",
        (cutoff,),
    )
    db.execute("DELETE FROM delivery_daily_quota WHERE day<?", (cutoff,))


def recover():
    from backend.core import storage

    # Run before loading plugins. We cannot know whether the last process died
    # before or after sending, so don't replay an ambiguous push.
    now = local_now()
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """UPDATE delivery_gate_log SET delivery_state='interrupted'
               WHERE delivery_state='pending' RETURNING quota_day,quota_bucket"""
        ).fetchall()
        for r in rows:
            _refund(db, r["quota_day"], r["quota_bucket"], now)


async def deliver_candidate(c, decision):
    """Send an already committed host decision. A missing channel leaves a feed receipt."""
    from backend.plugins import manager
    from backend.plugins.sdk import NotificationMessage

    if decision.disposition != "push_now":
        return decision
    sent = False
    try:
        if host := manager.host():
            send = host.notify_user(
                NotificationMessage(
                    c.title,
                    c.summary,
                    severity=c.severity,
                    category=c.category,
                    url=c.url,
                    dedup_key=f"host-gate:{decision.id}",
                ),
                prepared=decision,
            )
            loop = getattr(host, "loop", None)
            results = (
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(send, loop))
                if loop and loop.is_running() and loop is not asyncio.get_running_loop()
                else await send
            )
            sent = any(r.ok and not r.skipped_reason for r in results)
    except Exception:
        logging.getLogger(__name__).warning("宿主通知发送失败（门禁 #%s）", decision.id)
    finally:
        settled = await asyncio.to_thread(settle, decision, sent, fallback=c)
    return settled
