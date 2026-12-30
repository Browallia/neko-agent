"""Verify a queued session input once. No model-supplied role confers authority."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import NamedTuple

from backend.core import storage
from backend.safety.secret_detector import redact_secrets

_current = ContextVar("session_input", default=None)


@contextmanager
def incoming(package, fields, subjects, *, message_id=None, user_text=None, source=None, reference=None, direct=False):
    """Bind one inbox item during a user request, decision or main tool call."""
    entry = [package, dict(fields), tuple(subjects), message_id, source, reference, user_text, direct]
    token = _current.set(entry)
    try:
        yield
    finally:
        entry.clear()  # also expire copies inherited by async background work
        _current.reset(token)


def origin(package, owner, request_id=None):
    entry = _current.get()
    if entry and entry[0] is package and not entry[2] and "goal" in entry[1]:
        if entry[4] in ("create", "neko"):
            fields = {"text": entry[1]["goal"], "request_id": entry[1].get("request_id", request_id)}
            entry[2] = (owner.split("/", 1)[1],)
            return ("user" if entry[4] == "create" else "neko"), fields, entry[5]
    if not entry or entry[0] is not package or owner.split("/", 1)[1] not in entry[2] or not entry[4]:
        raise PermissionError("请通过已授权的会话入口发送消息")
    return entry[4], entry[1], entry[5]


def direct_editor(package, subject, text):
    entry = _current.get()
    return bool(entry and entry[0] is package and entry[2] == (subject,) and entry[4] == "user"
                and isinstance(entry[6], str) and entry[6].strip() == text)


def main_caller(package):
    entry = _current.get()
    return bool(entry and entry[0] is package and entry[3])


def main_reference(package, sid):
    entry = _current.get()
    if not (entry and entry[0] is package and entry[7] and entry[3]):
        return False
    with storage.database() as db:
        row = next(storage.iter_trusted_user_utterances(db, message_id=entry[3]), None)
    return bool(row and sid in references(package.generation, None, row["content"]))


def _fingerprint(text):
    return sha256(text.encode()).hexdigest()


def references(generation, subject, text):
    """Snapshot only identifiers supplied by the user. No operation is inferred."""
    if not generation or "runtime:codex_history" not in generation.permissions:
        return {}
    ids = re.findall(r"(?i)(?<![0-9a-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-z])", text)
    return {sid.lower(): generation.codex_epochs.issue(subject, sid.lower()) for sid in ids[:128]}


def register(package, owner, request_id, text):
    entry = _current.get()
    if not entry or entry[0] is not package or entry[4] in ("task", "forge", "cancel"):
        return False
    _, fields, subjects, mid = entry[:4]
    user_text = entry[6]
    subject = owner.split("/", 1)[1]
    if (subjects and subject not in subjects
            or str(fields.get("request_id", request_id)).lower() != request_id
            or not any(isinstance(v, str) and redact_secrets(v.strip()) == text for k, v in fields.items()
                       if k != "request_id" and v not in subjects)):
        return False
    entry.clear()
    source = {"main": mid}
    if (mid is None and isinstance(user_text, str) and subjects == (subject,)
            and user_text.strip() == text and package.generation):
        source["references"] = references(package.generation, subject, text)
    # Same durable idempotency journal as task calls, distinct input namespace.
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM owned_sessions WHERE owner=? AND live=1", (owner,)).fetchone():
            return False
        return db.execute(
            """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,?,strftime('%s','now'))""",
            (owner, "input:" + request_id, _fingerprint(text), json.dumps(source)),
        ).rowcount == 1


class ClaimedInput(NamedTuple):
    instruction: str
    direct: bool
    references: dict | None = None


def claim(owner, request_id, text) -> ClaimedInput | None:
    """A receipt can resume only the matching tasks' original instruction."""
    if not isinstance(text, str) or not text.strip():
        return None
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM owned_sessions WHERE owner=? AND live=1", (owner,)).fetchone():
            return None
        key = "input:" + request_id
        row = db.execute(
            "SELECT fingerprint,response FROM owned_calls WHERE owner=? AND request_id=?", (owner, key)
        ).fetchone()
        if row:
            if not row["response"] or row["fingerprint"] != _fingerprint(text):
                return None
            db.execute("UPDATE owned_calls SET response='' WHERE owner=? AND request_id=?", (owner, key))
            return ClaimedInput(text, direct=True, references=json.loads(row["response"]).get("references"))
        # The host generated the delivery id and checked task attempts before delivery.
        rows = db.execute(
            """SELECT c.response FROM owned_outbox o, json_each(o.payload,'$.items') i
               LEFT JOIN subtasks t ON t.owner=o.owner AND t.id=i.value->>'id'
                   AND t.attempt=i.value->>'attempt'
               LEFT JOIN owned_calls c ON c.owner=t.owner AND c.request_id=t.dispatch_key
               WHERE o.owner=? AND o.delivery_id=? AND o.attempts>0 AND o.status IN ('ready','queued','running')""",
            (owner, request_id),
        ).fetchall()
        instructions = []
        for row in rows:
            inst = json.loads(row[0] or "{}").get("instruction")
            if inst and inst not in instructions:
                instructions.append(inst)
        if not instructions:
            return None
        db.execute(
            """INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,'',strftime('%s','now'))""", (owner, key, _fingerprint(text))
        )
        return ClaimedInput("\n".join(instructions), direct=False)


def remember_followup(owner, ref, instruction, request_id=None, *, execution_id=None):
    """Commit the approved instruction and its unique receipt together."""
    if not valid_ref(ref) or not instruction or (request_id is not None and not valid_ref(request_id)):
        return False
    fingerprint = _fingerprint(instruction)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if execution_id:
            from backend.runtime.live_input import validate

            validate(db, owner, execution_id, write=True)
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


def revoke_followup(owner, ref, *, operation=None):
    """Tombstone even a pending ref so delayed receipts cannot re-authorize it."""
    if not valid_ref(ref):
        return False
    with storage.database() as db:
        if operation:
            db.execute("BEGIN IMMEDIATE")
            operation.check(db)
        db.execute("""INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                      VALUES(?,?,'','',strftime('%s','now'))
                      ON CONFLICT(owner,request_id) DO UPDATE SET response=''""", (owner, "event:" + ref))
        from backend.runtime.live_input import revoke_inputs

        revoke_inputs(db, owner, "forge", ref)
    return True


def valid_ref(ref):
    return isinstance(ref, str) and len(ref) == 32 and all(c in "0123456789abcdef" for c in ref)


def claim_followup(owner, request_id, ref):
    """Reuse the owner's original instruction, never the text of an incoming event."""
    if not valid_ref(ref):
        return None
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM owned_sessions WHERE owner=? AND live=1", (owner,)).fetchone():
            return None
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
