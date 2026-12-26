import os
from typing import Literal

from fastapi import APIRouter, Query

from backend.core import storage
from backend.knowledge import quick_search
from backend.safety.secret_detector import redact_secrets

router = APIRouter()


@router.get("/api/search/quick")
def search_quick(
    q: str = Query("", max_length=200),
    scope: Literal["all", "messages", "topics", "wiki", "subtasks", "skills"] = "all",
    limit: int = Query(6, ge=1, le=6),
    semantic: Literal["0", "1"] = "0",
):
    q = q.replace("\x00", "").strip()
    with storage.readonly_database() as db:
        db.execute("BEGIN")
        groups = quick_search.search(
            db,
            q,
            scope,
            limit,
            semantic=semantic == "1"
            and bool(os.getenv("OLLAMA_EMBED_MODEL", "").strip()),
        )
    return {"query": redact_secrets(q), "groups": groups}
