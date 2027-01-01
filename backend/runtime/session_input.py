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
def incoming(package, fields, subjects, *, message_id=None, interactive="", direct=False):
    """Bind one inbox item during a user request, decision or main tool call."""
    entry = [package, dict(fields), tuple(subjects), message_id, interactive, direct]
    token = _current.set(entry)
    try:
        yield
    finally:
        entry.clear()  # also expire copies inherited by async background work
        _current.reset(token)


def main_caller(package):
    entry = _current.get()
    return bool(entry and entry[0] is package and entry[3])


def picker(package):
    entry = _current.get()
    return bool(entry and entry[0] is package and entry[4] == "picker")


def main_reference(package, sid):
    entry = _current.get()
    if not (entry and entry[0] is package and entry[5] and entry[3]):
        return False
    with storage.database() as db:
        row = next(storage.iter_trusted_user_utterances(db, message_id=entry[3]), None)
    return bool(row and sid in references(package.generation, None, row["content"]))


def references(generation, subject, text):
    """Snapshot only identifiers supplied by the user. No operation is inferred."""
    if not generation or "runtime:codex_history" not in generation.permissions:
        return {}
    ids = re.findall(r"(?i)(?<![0-9a-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-z])", text)
    return {sid.lower(): generation.codex_epochs.issue(subject, sid.lower()) for sid in ids[:128]}


def _fingerprint(text):
    return sha256(text.encode()).hexdigest()


def register(package, owner, request_id, text):
    entry = _current.get()
    if not entry or entry[0] is not package:
        return False
    _, fields, subjects, mid, interactive, _ = entry
    if interactive == "picker":
        return False
    subject = owner.split("/", 1)[1]
    if (subjects and subject not in subjects
            or str(fields.get("request_id", request_id)).lower() != request_id
            or not any(isinstance(v, str) and redact_secrets(v.strip()) == text for k, v in fields.items()
                       if k != "request_id" and v not in subjects)):
        return False
    # Only the host workbench bridge can bind the editor, not tool arguments.
    editor = (interactive == "editor" and mid is None and subjects == (subject,)
              and fields.get("request_id") == request_id and isinstance(fields.get("text"), str)
              and redact_secrets(fields["text"].strip()) == text)
    source = {"main": mid, "editor": editor}
    if editor:
        source["references"] = references(package.generation, subject, text)
    entry.clear()
    # Same durable idempotency journal as task calls, distinct input namespace.
    with storage.database() as db:
        return db.execute(
            """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
               VALUES(?,?,?,?,strftime('%s','now'))""",
            (owner, "input:" + request_id, _fingerprint(text), json.dumps(source)),
        ).rowcount == 1


class ClaimedInput(NamedTuple):
    instruction: str
    direct: bool
    editor: bool = False
    references: dict | None = None


@contextmanager
def _writer(db):
    if db is not None:
        yield db
    else:
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def claim_batch(owner, request_id, text, batch, *, db):
    if (not isinstance(batch, (tuple, list)) or len(batch) < 2
            or not all(isinstance(x, (tuple, list)) and len(x) == 2
                       and all(isinstance(v, str) and v.strip() for v in x) for x in batch)
            or tuple(batch[-1]) != (request_id, text)):
        return None
    return claim(owner, request_id, text, batch=batch, db=db)


def claim(owner, request_id, text, *, batch=None, db=None) -> ClaimedInput | None:
    """Verify order and all fingerprints before spending any part of a submission."""
    if not isinstance(text, str) or not text.strip():
        return None
    with _writer(db) as db:
        keys, refs = [], {}
        editor, previous = True, 0
        for rid, value in batch or [(request_id, text)]:
            key = "input:" + rid
            row = db.execute("SELECT rowid,fingerprint,response FROM owned_calls WHERE owner=? AND request_id=?",
                             (owner, key)).fetchone()
            if not row and batch is None:
                break
            if not row or row["rowid"] <= previous or not row["response"] or row["fingerprint"] != _fingerprint(value):
                return None
            previous = row["rowid"]
            source = json.loads(row["response"])
            editor = editor and source.get("editor") is True
            refs.update(source.get("references", {}))
            keys.append((owner, key))
        else:
            db.executemany("UPDATE owned_calls SET response='' WHERE owner=? AND request_id=?", keys)
            return ClaimedInput("\n".join(v for _, v in batch) if batch else text, True, editor, refs if editor else None)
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


def claim_followup(owner, request_id, ref, *, db=None):
    """Reuse the owner's original instruction, never the text of an incoming event."""
    if not valid_ref(ref):
        return None
    with _writer(db) as db:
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
