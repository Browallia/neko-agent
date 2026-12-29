"""Verify a queued session input once. No model-supplied role confers authority."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import NamedTuple

from backend.core import storage
from backend.safety.secret_detector import redact_secrets

_current = ContextVar("session_input", default=None)


@contextmanager
def incoming(package, fields, subjects, *, message_id=None):
    """Bind one inbox item during a user request, decision or main tool call."""
    entry = [package, dict(fields), tuple(subjects), message_id]
    token = _current.set(entry)
    try:
        yield
    finally:
        entry.clear()  # also expire copies inherited by async background work
        _current.reset(token)


def main_caller(package):
    entry = _current.get()
    return bool(entry and entry[0] is package and entry[3])


def _fingerprint(text):
    return sha256(text.encode()).hexdigest()


def register(package, owner, request_id, text):
    entry = _current.get()
    if not entry or entry[0] is not package:
        return False
    _, fields, subjects, mid = entry
    subject = owner.split("/", 1)[1]
    if (subjects and subject not in subjects
            or str(fields.get("request_id", request_id)).lower() != request_id
            or not any(isinstance(v, str) and redact_secrets(v.strip()) == text for k, v in fields.items()
                       if k != "request_id" and v not in subjects)):
        return False
    entry.clear()
    # Same durable idempotency journal as task calls, distinct input namespace.
    with storage.database() as db:
        return db.execute(
            """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,?,strftime('%s','now'))""",
            (owner, "input:" + request_id, _fingerprint(text), json.dumps({"main": mid})),
        ).rowcount == 1


class ClaimedInput(NamedTuple):
    instruction: str
    direct: bool


def claim(owner, request_id, text) -> ClaimedInput | None:
    """A receipt can resume only the matching tasks' original instruction."""
    if not isinstance(text, str) or not text.strip():
        return None
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        key = "input:" + request_id
        row = db.execute(
            "SELECT fingerprint,response FROM owned_calls WHERE owner=? AND request_id=?", (owner, key)
        ).fetchone()
        if row:
            if not row["response"] or row["fingerprint"] != _fingerprint(text):
                return None
            db.execute("UPDATE owned_calls SET response='' WHERE owner=? AND request_id=?", (owner, key))
            return ClaimedInput(text, direct=True)
        # The host generated the delivery id and checked task attempts before delivery.
        rows = db.execute(
            """SELECT c.response FROM owned_outbox o, json_each(o.payload,'$.items') i
               LEFT JOIN subtasks t ON t.owner=o.owner AND t.id=i.value->>'id'
                   AND t.attempt=i.value->>'attempt'
               LEFT JOIN owned_calls c ON c.owner=t.owner AND c.request_id=t.dispatch_key
               WHERE o.owner=? AND o.delivery_id=? AND o.attempts>0 AND o.status IN ('ready','queued','running')""",
            (owner, request_id),
        ).fetchall()
        scopes = {r[0] for r in rows}
        if len(scopes) != 1 or not all(scopes):
            return None
        db.execute(
            """INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,'',strftime('%s','now'))""", (owner, key, _fingerprint(text))
        )
        instruction = json.loads(scopes.pop()).get("instruction")
        return ClaimedInput(instruction, direct=False) if instruction else None


def remember_followup(owner, ref, instruction, request_id=None):
    """Commit the approved instruction and its unique receipt together."""
    if not valid_ref(ref) or not instruction or (request_id is not None and not valid_ref(request_id)):
        return False
    fingerprint = _fingerprint(instruction)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if request_id:
            request = "confirm:" + request_id
            previous = db.execute("SELECT fingerprint,response FROM owned_calls WHERE owner=? AND request_id=?",
                                  (owner, request)).fetchone()
            if previous:
                return (previous["fingerprint"] == fingerprint and previous["response"] == ref
                        and _active(db, owner, ref))
        inserted = db.execute(
            """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,?,strftime('%s','now'))""",
            (owner, "event:" + ref, fingerprint, json.dumps({"instruction": instruction})),
        ).rowcount
        if inserted and request_id:
            db.execute("""INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                          VALUES(?,?,?,?,strftime('%s','now'))""", (owner, request, fingerprint, ref))
        return bool(inserted)


def _active(db, owner, ref):
    return bool(db.execute("SELECT 1 FROM owned_calls WHERE owner=? AND request_id=? AND response<>''",
                           (owner, "event:" + ref)).fetchone())


def followup_confirmed(owner, request_id, ref):
    if not valid_ref(request_id) or not valid_ref(ref):
        return False
    with storage.database() as db:
        db.execute("BEGIN")
        return _active(db, owner, ref) and bool(db.execute(
            "SELECT 1 FROM owned_calls WHERE owner=? AND request_id=? AND response=?",
            (owner, "confirm:" + request_id, ref),
        ).fetchone())


def revoke_followup(owner, ref):
    """Tombstone even a pending ref so delayed receipts cannot re-authorize it."""
    if not valid_ref(ref):
        return False
    with storage.database() as db:
        db.execute("""INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                      VALUES(?,?,'','',strftime('%s','now'))
                      ON CONFLICT(owner,request_id) DO UPDATE SET response=''""", (owner, "event:" + ref))
    return True


def valid_ref(ref):
    return isinstance(ref, str) and len(ref) == 32 and all(c in "0123456789abcdef" for c in ref)


def claim_followup(owner, request_id, ref):
    """Reuse the owner's original instruction, never the text of an incoming event."""
    if not valid_ref(ref):
        return None
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT response FROM owned_calls WHERE owner=? AND request_id=?",
                         (owner, "event:" + ref)).fetchone()
        if not row or not row[0]:
            return None
        used = db.execute(
            """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,'',strftime('%s','now'))""",
            (owner, "input:" + request_id, _fingerprint(ref)),
        )
        if used.rowcount:
            return ClaimedInput(json.loads(row[0])["instruction"], direct=False)
    return None


def main_input(turn):
    """Classify at the live chat boundary, never from a plugin's task arguments."""
    if "_continuation_context" in turn:
        from backend.runtime import continuations

        with storage.database() as db:
            plan = continuations.running_turn(db, turn.get("id"))
            if plan and next(storage.iter_trusted_user_utterances(db, message_id=plan["root_message_id"]), None):
                return plan["root_message_id"]
        return None
    if (turn.get("_plugin_event") or turn.get("system_record") or turn.get("callback_subtask_id") is not None
            or turn.get("morning_briefing") or turn.get("capture_source")):
        return None
    return turn.get("id")
