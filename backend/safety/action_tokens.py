"""Transactional single-use approvals. Only a hash of the bearer nonce is stored."""

import hashlib
import json
import secrets
import time
from datetime import datetime


def digest(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def pending(db, row, decision):
    scope = "worker" if row["scope_type"] == "subtask" else "main"
    if row["session_key"].startswith("lead:") or row["tool_name"].startswith("plugin__"):
        scope = "plugin"
    db.execute(
        """INSERT INTO action_tokens(token_id,action,canonical_resource,scope,attempt,payload_sha256,expiry)
           VALUES(?,?,?,?,?,?,?)""",
        (
            row["id"],
            row["tool_name"],
            decision.canonical_resource or digest(decision.impact_scope),
            scope,
            row["subtask_attempt"],
            decision.payload_sha256 or decision.fingerprint,
            datetime.fromisoformat(row["expires_at"]).timestamp(),
        ),
    )


def _proof(row, nonce, expiry):
    # The bearer secret never crosses the API. A changed claim invalidates the proof
    # even on compatibility paths that supply only an action fingerprint.
    return digest(
        [
            nonce,
            expiry,
            *[
                row[k]
                for k in (
                    "token_id",
                    "action",
                    "canonical_resource",
                    "scope",
                    "attempt",
                    "payload_sha256",
                    "max_uses",
                )
            ],
        ]
    )


def activate(db, token_id):
    nonce = secrets.token_urlsafe(32)
    row = db.execute(
        "SELECT * FROM action_tokens WHERE token_id=?", (token_id,)
    ).fetchone()
    if not row:
        raise ValueError("Missing action")
    expiry = min(row["expiry"], time.time() + 120)
    if not db.execute(
        """UPDATE action_tokens SET state='active',nonce=?,expiry=?
           WHERE token_id=? AND state='pending' AND expiry>?""",
        (_proof(row, nonce, expiry), expiry, token_id, time.time()),
    ).rowcount:
        raise ValueError("Invalid or expired action")
    return f"{token_id}.{nonce}"


def consume(
    db,
    token,
    fingerprint,
    now,
    *,
    action=None,
    resource=None,
    scope=None,
    attempt=None,
    payload=None,
    session_key=None,
):
    if not isinstance(token, str) or len(token) > 128:
        return False
    key, _, nonce = token.partition(".")
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        """SELECT t.*,a.session_key FROM action_tokens t JOIN approvals a ON a.id=t.token_id
           WHERE t.token_id=? AND t.state='active' AND t.expiry>?
           AND a.status='approved' AND a.consumed_at IS NULL AND a.fingerprint=?
           AND a.tool_name=t.action AND t.attempt IS a.subtask_attempt
           AND (a.scope_type='main_chat' OR (a.session_key GLOB 'lead:*' AND a.subtask_id IS NULL
                AND t.scope='plugin' AND t.attempt IS NULL) OR EXISTS (
              SELECT 1 FROM subtasks WHERE id=a.subtask_id AND attempt=t.attempt
              AND status IN ('running','waiting_approval')))""",
        (key, time.time(), fingerprint),
    ).fetchone()
    if not row or not secrets.compare_digest(
        row["nonce"], _proof(row, nonce, row["expiry"])
    ):
        return False
    if row["session_key"].startswith("lead:live:"):
        from backend.runtime.live_input import approval_current

        if session_key != row["session_key"] or payload is None or not approval_current(db, session_key):
            return False
    elif session_key is not None and session_key != row["session_key"]:
        return False
    try:
        payload_hash = digest(payload) if payload is not None else None
    except (TypeError, ValueError):
        return False
    expected = dict(
        action=action,
        canonical_resource=resource,
        scope=scope,
        attempt=attempt,
        payload_sha256=payload_hash,
    )
    if any(value is not None and row[k] != value for k, value in expected.items()):
        return False
    db.execute("UPDATE action_tokens SET state='in_flight' WHERE token_id=?", (key,))
    db.execute("UPDATE approvals SET consumed_at=? WHERE id=?", (now, key))
    db.execute(
        "UPDATE action_tokens SET state='used',nonce=NULL WHERE token_id=?", (key,)
    )
    return True
