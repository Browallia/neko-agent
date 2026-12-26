from typing import Literal

from fastapi import APIRouter, Query

from backend.core import storage
from backend.knowledge import quick_search

router = APIRouter()


@router.get("/api/mentions/suggest")
def suggest_mentions(
    q: str = Query("", max_length=200),
    kind: Literal["all", "topic", "wiki", "skill"] = "all",
    limit: int = Query(12, ge=1, le=30),
):
    q = q.replace("\x00", "").strip()
    with storage.readonly_database() as db:
        db.execute("BEGIN")
        return {"items": quick_search.suggestions(db, q, kind, limit)}
