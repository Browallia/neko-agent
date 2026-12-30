"""Transaction-scoped admission, durable ownership until the owner settles."""

import json
from hashlib import sha256
from pathlib import Path

from fastapi import HTTPException


def repo_key(repo, branch):
    identity = sha256(str(Path(repo).expanduser().resolve()).encode()).hexdigest()[:20]
    branch = branch.removeprefix("refs/heads/")
    if (
        not branch[:1].isalnum()
        or not branch.isascii()
        or not branch.replace("-", "").replace("_", "").isalnum()
        or len(branch) > 64
    ):
        branch = sha256(branch.encode()).hexdigest()
    return f"repo:{identity}:{branch}"


def acquire(db, owner, *keys, expires_at=None):
    """Caller holds BEGIN IMMEDIATE. Check the entire set before mutating it."""
    keys = sorted(set(filter(None, keys)))
    for key in keys:
        row = db.execute(
            """SELECT owner FROM resource_locks WHERE resource_key=?
            AND (expires_at IS NULL OR expires_at>unixepoch())""",
            (key,),
        ).fetchone()
        if row and row[0] != owner:
            return {
                "code": "RESOURCE_BUSY",
                "resource_key": key,
                "node": row[0],
                "message": "另一项相关操作正在处理，请稍后重试",
            }
    db.executemany(
        "INSERT OR REPLACE INTO resource_locks VALUES (?,?,?)",
        [(key, owner, expires_at) for key in keys],
    )
    return None


def admit(db, card, mid):
    """Serialize conflicting confirmations; the scheduler owns repository locks."""
    resource = card.get("resource_key")
    if resource and resource.startswith("repo:"):
        resource = None
    owner = f"chat:{mid}"
    plan = card.get("plan_id")
    conflict = acquire(db, owner, resource, f"plan:{plan}" if plan else None)
    if conflict:
        raise HTTPException(409, conflict)
    if not db.execute(
        "SELECT 1 FROM messages WHERE id=? AND steer_status='queued'", (mid,)
    ).fetchone():
        db.execute("DELETE FROM resource_locks WHERE owner=?", (owner,))


def supersede(db, card):
    target = card.get("supersedes")
    if not target:
        return
    rows = db.execute(
        """SELECT id,decision FROM messages WHERE CASE WHEN json_valid(decision) THEN
        coalesce(json_extract(decision,'$.proposal_id'),json_extract(decision,'$.card_id'))=? END""",
        (target,),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("被替代的提案不存在或不唯一")
    mid, raw = rows[0]
    old = json.loads(raw)
    if (
        old.get("status") != "pending"
        or not any(
            old.get(k) and old[k] == card.get(k) for k in ("plan_id", "resource_key")
        )
        or old.get("budget_pause")
        or old.get("attention_source")
    ):
        raise ValueError("只能替代同一计划或资源的待确认提案")
    old.update(
        status="superseded",
        state_version=old.get("state_version", 1) + 1,
        superseded_by=card.get("proposal_id") or card["card_id"],
    )
    db.execute(
        "UPDATE messages SET decision=? WHERE id=?",
        (json.dumps(old, ensure_ascii=False), mid),
    )
    db.notify("message", mid)
    db.notify_decision(mid)
