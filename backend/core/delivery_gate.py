"""Host notification policy. Decisions, quota reservations and feed writes share a transaction."""

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from backend.core import auth_token, i18n
from backend.plugins import secrets
from backend.safety.secret_detector import redact_secrets

TIME_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
Severity = Literal["info", "normal", "warning", "urgent"]
NotifyPolicy = Literal["auto", "push_now", "feed_only", "morning_only", "silent_log"]
RANK = {"info": 0, "normal": 1, "warning": 2, "urgent": 3}
MAX_LOG_ROWS = 10_000
PRESETS = {"strict": 5, "balanced": 30, "relaxed": 60}
DEFAULT_SETTINGS = {
    "delivery_gate_enabled": "true",
    "delivery_quiet_enabled": "true",
    "delivery_quiet_start": "23:00",
    "delivery_quiet_end": "08:00",
    "delivery_daily_preset": "balanced",
    "delivery_daily_limit": str(PRESETS["balanced"]),
    "delivery_urgent_reserve": "9",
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
    subject_id: int | str | None = None
    expires_at: float | None = None
    deferrable: bool = True
    collapse_key: str = ""
    hard_bypass: bool = False  # Host-authorized, independent of the message category.
    event_type: str = ""
    subject_attempt: int | None = None
    root_subtask_id: int | None = None
    meta: dict = field(default_factory=dict)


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
    if c.source_kind == "subtask" and c.subject_attempt is not None:
        values.extend((c.source_id, c.subject_attempt, c.event_type))
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


_BRIEFING_SOURCES = ("subtask", "approval", "decision", "todo", "echo", "custom_watch")
_SUBTASK_ALERT_STATES = {"failed", "waiting_approval", "paused_budget"}
_SUBTASK_ALERT_EVENTS = {"subtask.failed", "subtask.stalled"}


def _integer_id(value):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
        value = int(value)
    return value if type(value) is int and 0 < value < 2**63 else None


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _decision_id(item):
    meta = _object(item.get("meta"))
    target = _object(item.get("target"))
    return _integer_id(meta.get("decision_message_id")) or (
        _integer_id(target.get("message_id")) if target.get("kind") == "message" else None
    )


def _briefing_state(db, items, now):
    """Read current source state for a batch of digest items using stable identifiers."""
    from backend.core.storage import PENDING_DECISION_WHERE

    ids = {kind: set() for kind in _BRIEFING_SOURCES}
    for item in items:
        kind, sid = item.get("source_kind"), item.get("source_id")
        if kind in ids and sid:
            ids[kind].add(str(sid))
        if mid := _decision_id(item):
            ids["decision"].add(str(mid))
    queries = {
        "approval": """SELECT id FROM approvals WHERE id IN (SELECT value FROM json_each(?))
                       AND status='pending' AND julianday(expires_at)>julianday(?)""",
        "decision": f"""SELECT id, decision IS NOT NULL AS has_decision,
                               ({PENDING_DECISION_WHERE}) AS pending
                        FROM messages WHERE id IN (SELECT value FROM json_each(?))""",
        "todo": """SELECT source_msg_id AS id FROM tasks WHERE source_msg_id IN (SELECT value FROM json_each(?))
                   AND status='todo'""",
        "echo": """SELECT id FROM decision_echoes WHERE id IN (SELECT value FROM json_each(?))
                   AND status='pending'""",
        "custom_watch": """SELECT id FROM schedules WHERE id IN (SELECT value FROM json_each(?))
                           AND enabled=1""",
        "subtask": f"""SELECT s.id,s.status,s.attempt,s.runner_meta,
                             m.id AS callback_id, m.decision IS NOT NULL AS has_decision,
                             ({PENDING_DECISION_WHERE}) AS pending
                      FROM subtasks s LEFT JOIN messages m ON m.id=coalesce(
                          s.result_message_id,
                          (SELECT id FROM messages WHERE callback_subtask_id=s.id ORDER BY id DESC LIMIT 1))
                      WHERE s.id IN (SELECT value FROM json_each(?))""",
    }
    state = {}
    for kind, source_ids in ids.items():
        if not source_ids:
            continue
        # JSON arrays keep the SQLite bind count fixed even when hydrating many messages.
        params = (json.dumps(list(source_ids)),)
        if kind == "approval":
            params += (now.isoformat(),)
        state[kind] = {str(row["id"]): row for row in db.execute(queries[kind], params)}
    return state


def _item_stale(item, state, *, admit=False):
    kind, sid = item["source_kind"], item.get("source_id")
    if not sid or kind not in _BRIEFING_SOURCES:
        return False
    row = state.get(kind, {}).get(str(sid))
    if kind == "decision":
        return row is None or not row["pending"]
    if kind != "subtask":
        return row is None
    if row is None or row["status"] == "cancelled":
        return True
    meta, event = _object(item.get("meta")), item.get("event_type", "")
    attempt = item.get("subject_attempt")
    if attempt is not None and attempt != row["attempt"]:
        return True
    runner_meta = _object(row["runner_meta"])
    if runner_meta.get("dependency_abort") or meta.get("is_cascade_abort"):
        return True
    decision_id = _decision_id(item)
    decision = state.get("decision", {}).get(str(decision_id)) if decision_id else row
    pending = bool(decision and decision["pending"])
    awaiting_card = (
        admit and (decision_id or row["callback_id"]) and decision is not None
        and not decision["has_decision"] and item.get("item_kind") != "decision"
    )
    if event == "subtask.completed":
        # The callback commits before subtask_review attaches its decision card.
        return row["status"] != "done" or (
            bool(meta.get("needs_attention")) and not (pending or awaiting_card)
        )
    if not event and item.get("item_kind") == "decision":
        return not pending or row["status"] not in (_SUBTASK_ALERT_STATES | {"done"})
    if event == "subtask.stalled":
        return row["status"] != "running" or (item.get("item_kind") == "decision" and not pending)
    if event == "subtask.failed":
        if decision_id and (item.get("item_kind") == "decision" or (decision and decision["has_decision"])) and not pending:
            return True
        # A root may have stopped its dependents after a partial callback.
        return row["status"] not in _SUBTASK_ALERT_STATES and not (
            (meta.get("affected_subtask_ids") or item.get("affected_count"))
            and row["status"] == "done" and (pending or awaiting_card)
        )
    return row["status"] not in _SUBTASK_ALERT_STATES and not (row["status"] == "done" and pending)


def _stale(db, kind, sid, *, event_type="", subject_attempt=None, meta=None, now=None, admit=False):
    item = dict(source_kind=kind, source_id=sid, event_type=event_type,
                subject_attempt=subject_attempt, meta=meta or {})
    return _item_stale(item, _briefing_state(db, [item], now or local_now()), admit=admit)


def clean_briefing_title(title):
    # Clean known delivery prefixes for display only. Bucket selection uses the event fields.
    title = re.sub(
        r"^(?:\s*[\[【](?:需确认|待确认|任务失败|任务完成|任务停滞|待审批|"
        r"needs review|task failed|task completed|task stalled|approval required)[\]】]\s*)+",
        "", title, flags=re.IGNORECASE,
    ).strip()
    title = re.sub(r"(?:\s*[（(][^()（）]*(?:gpt|claude|gemini|codex|deepseek|qwen|sonnet|opus|haiku|dsh)[^()（）]*[）)])+$",
                   "", title, flags=re.IGNORECASE)
    return " ".join(re.sub(r"(?<![A-Za-z0-9_])#\d+(?![A-Za-z0-9_])", "", title).split())


def _plain_summary(value):
    value = re.sub(r"(?<![A-Za-z0-9_])#\d+(?![A-Za-z0-9_])", "", value)
    return " ".join(value.split())[:500]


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
    day = _target_day(db, now)
    collapse = c.collapse_key or f"{c.source_kind}:{c.source_id or _fingerprint(c)}"
    meta = {
        **c.meta,
        "clean_title": clean_briefing_title(c.meta.get("clean_title", c.title)),
        "plain_summary": _plain_summary(c.meta.get("plain_summary", c.summary)),
    }
    existing = db.execute(
        """SELECT id,subject_attempt,meta_json FROM delivery_deferred_items
           WHERE target_day=? AND collapse_key=? AND status='queued'""",
        (day, collapse),
    ).fetchone() if c.root_subtask_id else None
    if c.meta.get("affected_subtask_ids") and not meta["clean_title"]:
        root = db.execute("SELECT title FROM subtasks WHERE id=?", (c.root_subtask_id,)).fetchone()
        if root:
            meta["clean_title"] = clean_briefing_title(safe_text(root["title"], 120))
    if existing:
        old_attempt = existing["subject_attempt"]
        if old_attempt is not None and (c.subject_attempt is None or c.subject_attempt < old_attempt):
            return
        if old_attempt == c.subject_attempt:
            old_meta = _object(existing["meta_json"])
            affected_ids = sorted(set(old_meta.get("affected_subtask_ids", ())) | set(meta.get("affected_subtask_ids", ())))
            if c.meta.get("affected_subtask_ids"):
                if affected_ids == old_meta.get("affected_subtask_ids"):
                    return
                meta = {**meta, **old_meta}
            meta.update(affected_subtask_ids=affected_ids, affected_count=len(affected_ids))
        else:
            db.execute("UPDATE delivery_deferred_items SET status='dismissed',updated_at=? WHERE id=?",
                       (stamp, existing["id"]))
    db.execute(
        """INSERT INTO delivery_deferred_items(
        target_day,source_kind,source_id,collapse_key,severity,urgency_rank,title,summary,url,
        target_space,target_topic_id,reason,gate_decision_id,created_at,updated_at,
        event_type,subject_attempt,root_subtask_id,meta_json)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(target_day,collapse_key) WHERE status='queued' DO UPDATE SET
        occurrence_count=occurrence_count+1, title=excluded.title, summary=excluded.summary,
        url=coalesce(nullif(excluded.url,''),url),
        target_space=coalesce(excluded.target_space,target_space),
        target_topic_id=coalesce(excluded.target_topic_id,target_topic_id),
        severity=CASE WHEN excluded.urgency_rank >= urgency_rank THEN excluded.severity ELSE severity END,
        urgency_rank=max(urgency_rank,excluded.urgency_rank), reason=excluded.reason,
        gate_decision_id=excluded.gate_decision_id, updated_at=excluded.updated_at,
        event_type=excluded.event_type,subject_attempt=excluded.subject_attempt,
        root_subtask_id=excluded.root_subtask_id,meta_json=excluded.meta_json""",
        (day, c.source_kind, c.source_id, collapse, c.severity, RANK[c.severity],
         meta["clean_title"], meta["plain_summary"], c.url, c.target_space, c.target_topic_id,
         reason, did, stamp, stamp, c.event_type or "plugin.notify", c.subject_attempt,
         c.root_subtask_id, json.dumps(meta, ensure_ascii=False)),
    )
    db.notify("briefing")


def daily_limit(settings):
    preset = settings.get("delivery_daily_preset", "balanced")
    return (
        int(settings.get("delivery_daily_limit", PRESETS["balanced"]))
        if preset == "custom"
        else PRESETS.get(preset, PRESETS["balanced"])
    )


def _policy(db, c, now, web_online, digest):
    from backend.core import storage

    if c.hard_bypass:
        return "push_now", "hard_bypass", ""
    if (c.expires_at is not None and c.expires_at <= now.timestamp()) or _stale(
        db, c.source_kind, c.subject_id, event_type=c.event_type,
        subject_attempt=c.subject_attempt, meta=c.meta, now=now, admit=True,
    ):
        return "drop", "silence_veto:stale_or_resolved", ""
    if c.meta.get("affected_subtask_ids"):
        return "defer_morning", "dependency_chain", ""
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


def _has_main_completion_callback(db, c):
    if (
        c.source_kind != "subtask" or c.event_type != "subtask.completed"
        or c.target_space is not None or c.target_topic_id is not None
        or not (sid := _integer_id(c.subject_id))
    ):
        return False
    # A result pointer alone isn't enough: it must point to this task's
    # committed callback in the main chat, not an inline or space result.
    return db.execute(
        """SELECT 1 FROM subtasks s JOIN messages m
           ON m.id=s.result_message_id AND m.callback_subtask_id=s.id
           WHERE s.id=? AND s.owner='main' AND m.domain IS NULL AND m.topic_id IS NULL""",
        (sid,),
    ).fetchone() is not None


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
    if disposition == "feed_silent" and not _has_main_completion_callback(db, c):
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
    title = safe_text(message.title, 120)
    summary = safe_text(message.body, 4000)
    meta = {}
    attempt = root = None
    collapse = ""
    if kind == "subtask" and _integer_id(sid):
        attempt = _integer_id(data.get("attempt"))
        meta = {
            "clean_title": safe_text(data.get("title") or title, 120),
            "plain_summary": safe_text(
                data.get("attention_reason") or data.get("error") or data.get("summary") or "", 500,
            ),
            "needs_attention": data.get("needs_attention") is True,
            "provider": safe_text(data.get("provider") or "", 80),
        }
        if mid := _integer_id(data.get("decision_message_id")):
            meta["decision_message_id"] = mid
        if event in _SUBTASK_ALERT_EVENTS:
            root = _integer_id(sid)
            if data.get("is_cascade_abort") is True and (root_id := _integer_id(data.get("root_subtask_id"))):
                abort = _object(data.get("dependency_abort"))
                root = root_id
                attempt = _integer_id(abort.get("root_attempt"))
                meta = {
                    "clean_title": safe_text(abort.get("root_title") or "", 120),
                    "plain_summary": safe_text(abort.get("root_reason") or "", 500),
                    "affected_subtask_ids": [int(sid)],
                    "affected_count": 1,
                }
            collapse = f"subtask_chain:{root}" if event == "subtask.failed" else f"subtask:{sid}:stalled"
    elif kind == "approval" and data.get("summary"):
        meta["plain_summary"] = safe_text(data["summary"], 500)
    return Candidate(
        kind,
        str(root or sid) if sid is not None else "",
        category,
        title,
        summary,
        message.severity if message.severity in RANK else "normal",
        safe_text(message.dedup_key, 256),
        url="" if meta.get("affected_subtask_ids") else safe_text(message.url, 2048),
        subject_id=root or sid,
        channel_id=channel_id,
        hard_bypass=event == "approval.required",
        event_type=event or "plugin.notify",
        subject_attempt=attempt,
        root_subtask_id=root,
        collapse_key=collapse,
        meta=meta,
    )


def _actionable(item, state):
    kind, event = item["source_kind"], item["event_type"]
    sid = item["source_id"]
    meta = item["meta"]
    mid = _integer_id(meta.get("decision_message_id"))
    if kind == "subtask":
        if event == "subtask.stalled":
            return "subtask_failed", {"kind": "subtask", "subtask_id": _integer_id(sid)}
        if event == "subtask.completed" and not meta.get("needs_attention"):
            return None
        row = state.get("subtask", {}).get(str(sid))
        decision = state.get("decision", {}).get(str(mid)) if mid else row
        if decision and decision["pending"]:
            mid = mid or row["callback_id"]
            return "decision", {"kind": "message", "message_id": mid, "subtask_id": _integer_id(sid)}
        if event != "subtask.completed":
            return "subtask_failed", {"kind": "subtask", "subtask_id": _integer_id(sid)}
    if kind == "approval":
        return "approval", {"kind": "approval", "approval_id": sid}
    if kind == "decision":
        return "decision", {"kind": "message", "message_id": _integer_id(sid)}
    if kind in ("todo", "echo"):
        return kind, {"kind": kind, "id": _integer_id(sid)}
    return None


def watch_digest(db, day, *, now):
    cutoff = (now.date() - timedelta(days=7)).isoformat()
    rows = db.execute(
        """SELECT id,source_kind,source_id,title,summary,url,severity,target_space,target_topic_id,
                  occurrence_count,event_type,subject_attempt,root_subtask_id,meta_json
           FROM delivery_deferred_items WHERE status='queued' AND target_day BETWEEN ? AND ?
           ORDER BY urgency_rank DESC,updated_at DESC,id DESC""",
        (cutoff, day),
    )
    items = [dict(row) for row in rows]
    for item in items:
        item["meta"] = _object(item.pop("meta_json"))
    state = _briefing_state(db, items, now)
    live, stale, actionable, watches, overnight = [], [], [], [], []
    completed = recovered = 0
    actions_by_subtask = {}
    for item in items:
        kind, sid, event, meta = (item[key] for key in ("source_kind", "source_id", "event_type", "meta"))
        if _item_stale(item, state):
            stale.append(item["id"])
            row = state.get("subtask", {}).get(str(sid)) if kind == "subtask" else None
            if row and row["status"] == "done":
                completed += int(event == "subtask.completed" and row["attempt"] == item["subject_attempt"])
                recovered += int(event in _SUBTASK_ALERT_EVENTS and row["attempt"] != item["subject_attempt"])
            continue
        live.append(item["id"])
        item["title"] = meta.get("clean_title") or clean_briefing_title(item["title"]) or i18n.ui_text(db, "morning.digest")
        item["summary"] = meta.get("plain_summary", _plain_summary(item["summary"]))
        affected = set(meta.get("affected_subtask_ids", ()))
        if action := _actionable(item, state):
            item["item_kind"], item["target"] = action
            item["live_status"] = "open"
            item["affected_count"] = len(affected)
            if kind == "subtask":
                if sid in actions_by_subtask:
                    existing, ids = actions_by_subtask[sid]
                    ids.update(affected)
                    existing["affected_count"] = len(ids)
                    continue
                actions_by_subtask[sid] = (item, affected)
            item["meta"] = {key: meta[key] for key in ("needs_attention", "decision_message_id") if key in meta}
            if item["target"]["kind"] == "message":
                item["meta"]["decision_message_id"] = item["target"]["message_id"]
            actionable.append(item)
        elif kind == "custom_watch" and event != "watch.paused":
            item.pop("meta")
            watches.append(item)
        else:
            item.pop("meta")
            completed += int(event == "subtask.completed" or kind == "local_trigger")
            overnight.append(item)
    section = None
    if live or completed or recovered or any(item["source_kind"] in ("subtask", "decision", "approval", "todo", "echo") for item in items):
        section = {
            "kind": "watch_digest",
            "schema_version": 2,
            "actionable": actionable[:8],
            "watches": watches[:8],
            "overnight": {
                "completed_count": completed, "recovered_count": recovered,
                "dismissed_stale_count": len(stale), "items": overnight[:5],
                "overflow_count": max(0, len(overnight) - 5),
            },
            "overflow_count": max(0, len(actionable) - 8) + max(0, len(watches) - 8),
        }
    return section, live, stale


def reconcile_briefing_digests(db, sections):
    """Annotate v2 snapshots in memory, leaving the original message JSON intact."""
    def valid_items(value, limit):
        return [
            item for item in value if isinstance(item, dict)
            and all(isinstance(item.get(key), str) for key in ("source_kind", "title"))
        ][:limit] if isinstance(value, list) else []

    actionable = []
    for section in sections:
        section["actionable"] = valid_items(section.get("actionable"), 8)
        section["watches"] = valid_items(section.get("watches"), 8)
        overnight = _object(section.get("overnight"))
        overnight["items"] = valid_items(overnight.get("items"), 5)
        section["overnight"] = overnight
        for item in section["actionable"]:
            if item.get("live_status") != "resolved":
                actionable.append(item)
    state = _briefing_state(db, actionable, local_now())
    for item in actionable:
        item["live_status"] = "resolved" if _item_stale(item, state) else "open"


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
