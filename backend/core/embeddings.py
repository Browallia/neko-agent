"""Optional local semantic index for chat history and Wiki pages."""

import asyncio
import logging
import math
import os
import sqlite3
from array import array
from itertools import chain

import httpx

from backend.core import events
from backend.runtime.adapters.openai_compat import OllamaAdapter
from backend.safety.secret_detector import redact_secrets

logger = logging.getLogger(__name__)
_SOURCES = {
    "message": (
        "messages",
        "domain",
        "coalesce(content,'')||char(10)||coalesce(reply,'')",
    ),
    "wiki": (
        "wiki_pages",
        "space_slug",
        """coalesce(title,'')||char(10)||
           coalesce((SELECT group_concat(value, ', ') FROM json_each(entities_json) WHERE type='text'),'')||char(10)||
           coalesce(summary,'')||char(10)||coalesce(discipline_rule,'')""",
    ),
}


def _model() -> str:
    return os.getenv("OLLAMA_EMBED_MODEL", "").strip()


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS search_embeddings(
        kind TEXT NOT NULL, source_id INTEGER NOT NULL, model TEXT NOT NULL,
        vector BLOB, PRIMARY KEY(kind, source_id))""")
    old_trigger = db.execute(
        "SELECT sql FROM sqlite_master WHERE name='embeddings_wiki_UPDATE'"
    ).fetchone()
    if old_trigger and "entities_json" not in old_trigger[0]:
        db.execute("DROP TRIGGER embeddings_wiki_UPDATE")
        db.execute("DELETE FROM search_embeddings WHERE kind='wiki'")
    # Older guards indexed rejected text as NULL. Revisit those rows once.
    current_trigger = "embeddings_message_UPDATE_v2"
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (current_trigger,)).fetchone():
        db.execute("DROP TRIGGER IF EXISTS embeddings_message_UPDATE")
        db.execute("DELETE FROM search_embeddings WHERE vector IS NULL")
    for kind, (table, _, _) in _SOURCES.items():
        for event in ("UPDATE", "DELETE"):
            watched = event
            if event == "UPDATE":
                watched += (
                    " OF content,reply" if kind == "message"
                    else " OF title,entities_json,summary,conclusions,discipline_rule"
                )
            name = current_trigger if kind == "message" and event == "UPDATE" else f"embeddings_{kind}_{event}"
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS {name}
                AFTER {watched} ON {table} BEGIN
                DELETE FROM search_embeddings WHERE kind='{kind}' AND source_id=old.id;
            END""")


def embed(model: str, texts: list[str], *, timeout: float) -> list[array]:
    if not texts:
        return []
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        response = client.post(
            OllamaAdapter()._base_url() + "/api/embed",
            json={"model": model, "input": texts},
        )
        response.raise_for_status()
        vectors = response.json()["embeddings"]
    if len(vectors) != len(texts):
        raise ValueError("unexpected number of embeddings")
    normalized = []
    for vector in vectors:
        norm = math.sqrt(sum(value * value for value in vector))
        if not norm or not math.isfinite(norm):
            raise ValueError("invalid embedding")
        normalized.append(array("f", (value / norm for value in vector)))
    return normalized


def refresh_batch(model: str, limit: int = 24) -> int:
    from backend.core.storage import database

    pending = []
    with database() as db:
        for kind, (table, _, content) in _SOURCES.items():
            body = "coalesce(s.conclusions,'')" if kind == "wiki" else "''"
            rows = db.execute(f"""SELECT s.id, {content} AS text, {body} AS body
                FROM {table} s LEFT JOIN search_embeddings e
                    ON e.kind=? AND e.model=? AND e.source_id=s.id
                WHERE e.source_id IS NULL ORDER BY s.id DESC LIMIT ?""", (kind, model, limit))
            pending.extend((kind, row["id"], row["text"] or "", row["body"]) for row in rows)

    clean = ["\n".join((redact_secrets(text), redact_secrets(body)[:2000])).strip() for _, _, text, body in pending]
    vectors = iter(embed(model, [text[:6000] for text in clean if text and text != "[已脱敏]"], timeout=30))
    data = [
        (kind, source_id, original, body, next(vectors).tobytes() if safe and safe != "[已脱敏]" else None)
        for (kind, source_id, original, body), safe in zip(pending, clean, strict=True)
    ]
    with database() as db:
        for kind, source_id, text, body, blob in data:
            table, _, content = _SOURCES[kind]
            body_column = "coalesce(conclusions,'')" if kind == "wiki" else "''"
            db.execute(f"""INSERT OR REPLACE INTO search_embeddings
                SELECT ?,id,?,? FROM {table} WHERE id=? AND ({content})=? AND {body_column}=?""",
                (kind, model, blob, source_id, text, body),
            )
    return len(pending)


def search(db, kind: str, query: str, *, domain: str | None, limit: int) -> list[dict]:
    model = _model()
    if not model or not query:
        return []
    table, domain_col, _ = _SOURCES[kind]
    try:
        candidates = db.execute(f"""SELECT s.id, e.vector FROM search_embeddings e
            JOIN {table} s ON s.id=e.source_id
            WHERE e.kind=? AND e.model=? AND e.vector IS NOT NULL
              AND (? IS NULL OR s.{domain_col}=?)""", (kind, model, domain, domain))
        first = candidates.fetchone()
        if first is None:
            return []
        query = redact_secrets(query).strip()
        if not query or query == "[已脱敏]":
            return []
        target = embed(model, [query[:1800]], timeout=1.5)[0]
        scores = []
        for candidate in chain((first,), candidates):
            vector = array("f")
            vector.frombytes(candidate["vector"])
            if len(vector) != len(target):
                continue
            score = sum(a * b for a, b in zip(target, vector, strict=True))
            if score > 0.15:
                scores.append((score, candidate["id"]))
        ids = [i for _, i in sorted(scores, reverse=True)[:limit]]
        if not ids:
            return []
        columns = "id,domain,content,reply,created_at,archived" if kind == "message" else "*"
        slots = ",".join("?" for _ in ids)
        result = {
            row["id"]: dict(row)
            for row in db.execute(f"SELECT {columns} FROM {table} WHERE id IN ({slots})", ids)
        }
        return [result[i] for i in ids if i in result]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, sqlite3.Error):
        return []


async def worker():
    model = _model()
    if not model:
        return
    while True:
        delay = 30
        try:
            with events.activity("semantic_index", start_work=True) as admitted:
                if admitted and await asyncio.to_thread(refresh_batch, model):
                    delay = 0.1
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Semantic index refresh failed")
        await asyncio.sleep(delay)
