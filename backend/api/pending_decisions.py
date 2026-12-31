"""The global decision queue, independent of chat pagination."""

from fastapi import APIRouter, Query

from backend.core import storage
from backend.knowledge import dreaming
from backend.safety.broker import pending_approval_item

router = APIRouter()


@router.get("/api/pending-decisions")
def pending_decisions(limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0)):
    with storage.database() as db:
        db.execute("BEGIN")
        approval_where = "status='pending' AND julianday(expires_at)>julianday('now')"
        approval_count, high_risk_count = db.execute(
            f"SELECT count(*), count(CASE WHEN risk_level IN ('L2', 'L3') THEN 1 END) FROM approvals WHERE {approval_where}"
        ).fetchone()
        decision_where = storage.PENDING_DECISION_WHERE
        decision_count = db.execute(f"SELECT count(*) FROM messages WHERE {decision_where}").fetchone()[0]
        approvals = [
            pending_approval_item(row) for row in db.execute(
                f"SELECT * FROM approvals WHERE {approval_where} ORDER BY julianday(expires_at), id LIMIT ? OFFSET ?",
                (limit, offset),
            )
        ]
        decisions = [
            storage.pending_message_item(db, row["id"]) for row in db.execute(
                f"""SELECT id FROM messages WHERE {decision_where}
                    ORDER BY CASE WHEN json_extract(decision, '$.preference_conflict') IS NOT NULL
                        OR json_extract(decision, '$.preference_confirm') = 1
                                       OR json_extract(decision, '$.circuit_break') IS NOT NULL THEN 0 ELSE 1 END,
                        id DESC LIMIT ? OFFSET ?""",
                (limit - len(approvals), max(0, offset - approval_count)),
            )
        ]
    proposal_ids = list(dreaming.pending_proposals())
    return {
        "items": approvals + decisions,
        "count": approval_count + decision_count,
        "high_risk_count": high_risk_count,
        "proposal_count": len(proposal_ids),
        "proposal_ids": proposal_ids,
    }
