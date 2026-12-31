"""Read prerequisite outcomes consistently at admission and at scheduler claim."""

import json

from fastapi import HTTPException

from backend.core import i18n

ACTIVE = ("queued", "running", "waiting_approval", "paused_budget")


def parse(raw: str | None) -> list[int]:
    if raw:
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                return [int(x) for x in items if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
        except (ValueError, TypeError):
            pass
    return []


def outcomes(db, ids, owner):
    from backend.runtime.subtasks import delivery_status, is_async_wrapup_delivery

    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = {row["id"]: row for row in db.execute(
        f"SELECT * FROM subtasks WHERE owner=? AND local_analysis=0 AND id IN ({placeholders})",
        (owner, *(tid if 0 < tid < 2**63 else None for tid in ids)),
    )}
    result = {}
    for tid in ids:
        row = rows.get(tid)
        state = ("cancelled" if row["status"] == "cancelled" else delivery_status(row)) if row else "missing"
        if state == "partial" and is_async_wrapup_delivery(row, db=db):
            state = "done"
        result[tid] = (state, row)
    return result


def validate(db, ids, owner, policy):
    """Require existing prerequisites and return only the ones still in flight."""
    waiting = []
    for tid, (state, _) in outcomes(db, ids, owner).items():
        if state == "missing":
            raise HTTPException(400, i18n.ui_text(db, "subtask.dependency_not_found", id=tid))
        if state in ACTIVE:
            waiting.append(tid)
        elif state != "done" and policy != "continue":
            raise HTTPException(409, i18n.ui_text(db, "subtask.dependency_rejected", id=tid, state=state))
    return waiting
