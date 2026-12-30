"""LLM Wiki Engine: 3-layer vault, SQLite FTS5 (CJK bigrams + English stem), [[wikilink]] graph, and local Git snapshots."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unicodedata
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from typing import Any

from backend.core import retrieval, storage
from backend.core.retrieval import tokenize as tokenize
from backend.core.storage_acl import ensure_data_directory

logger = logging.getLogger(__name__)

_WIKILINK_RE = re.compile(r"\[\[([^\[\]\|\n]+?)(?:\|([^\[\]\n]+?))?\]\]")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_GIT_LOCK = threading.Lock()
_WIKI_BM25 = "bm25(wiki_fts_v2, 10.0, 8.0, 4.0, 1.0, 3.0)"
_TITLE_TERMS = re.compile(r"[a-zA-Z][a-zA-Z0-9_+-]*|[^\W\d_a-zA-Z]+")

RELATION_LABELS: dict[str, str] = {
    "evolves": "演进自",
    "depends_on": "依赖",
    "part_of": "属于",
    "conflicts": "冲突",
    "relates": "补充",
}
_RELATION_ALIASES: dict[str, str] = {
    "evolves": "evolves",
    "evolved_from": "evolves",
    "演进自": "evolves",
    "演进": "evolves",
    "depends_on": "depends_on",
    "depends": "depends_on",
    "依赖": "depends_on",
    "part_of": "part_of",
    "属于": "part_of",
    "归属": "part_of",
    "conflicts": "conflicts",
    "conflict": "conflicts",
    "冲突": "conflicts",
    "relates": "relates",
    "supplements": "relates",
    "补充": "relates",
    "相关": "relates",
}


def normalize_relation(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return _RELATION_ALIASES.get(cleaned.lower()) or _RELATION_ALIASES.get(cleaned)


def relation_label(relation: str | None, custom_label: str | None = None) -> str | None:
    label = (custom_label or "").strip()
    if label:
        return label[:32]
    norm = normalize_relation(relation)
    if norm:
        return RELATION_LABELS[norm]
    return (relation or "").strip()[:32] or None


def extract_wikilinks(text: str) -> list[str]:
    """Return deduplicated raw [[target]] targets from Markdown/Wiki text."""
    if not text:
        return []
    targets: list[str] = []
    seen: set[str] = set()
    for match in _WIKILINK_RE.finditer(text):
        target = match.group(1).strip()
        if target and target not in seen:
            seen.add(target)
            targets.append(target)
    return targets


def ensure_schema(db: sqlite3.Connection) -> None:
    """Create FTS5 wiki index and bidirectional [[wikilink]] tables idempotently."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_fts_v2'").fetchone():
        from backend.knowledge.wiki import page_entities

        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        # Startup migration runs alongside the Wiki column upgrades.
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS wiki_fts_v2 USING fts5(
            title, entities, summary, body, discipline, tokenize='unicode61')""")
        for row in db.execute("SELECT * FROM wiki_pages"):
            page = dict(row)
            _sync_page_fts(db, dict(page, entities=page_entities(page)))
        db.execute("DROP TABLE IF EXISTS wiki_fts")
    db.execute(
        """CREATE TABLE IF NOT EXISTS wiki_links(
          source_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
          target_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
          kind TEXT NOT NULL DEFAULT 'explicit',
          relation TEXT DEFAULT NULL,
          relation_label TEXT DEFAULT NULL,
          PRIMARY KEY(source_id, target_id)
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_wiki_links_target ON wiki_links(target_id, source_id)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS wiki_broken_links(
          source_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
          target_ref TEXT NOT NULL,
          PRIMARY KEY(source_id, target_ref)
        )"""
    )
    cols = {r[1] for r in db.execute("PRAGMA table_info(wiki_links)")}
    if "relation" not in cols:
        db.execute("ALTER TABLE wiki_links ADD COLUMN relation TEXT DEFAULT NULL")
    if "relation_label" not in cols:
        db.execute("ALTER TABLE wiki_links ADD COLUMN relation_label TEXT DEFAULT NULL")


def _sync_page_fts(db: sqlite3.Connection, page: dict[str, Any]) -> None:
    values = (
        page["title"], " ".join(page["entities"]), page["summary"],
        page["conclusions"], page["discipline_rule"],
    )
    db.execute("DELETE FROM wiki_fts_v2 WHERE rowid=?", (page["id"],))
    db.execute(
        "INSERT INTO wiki_fts_v2(rowid, title, entities, summary, body, discipline) VALUES (?, ?, ?, ?, ?, ?)",
        (page["id"], *(" ".join(tokenize(value or "")) for value in values)),
    )


def _semantic_pairs(
    pages: dict[int, dict[str, Any]], linked_pairs: set[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Build a bounded, undirected cross-space graph from independent title/entity terms."""
    postings: dict[str, set[int]] = defaultdict(set)
    proper: dict[str, set[int]] = defaultdict(set)
    for pid, page in pages.items():
        title = unicodedata.normalize("NFKC", page["title"] or "")
        for word in _TITLE_TERMS.findall(title):
            if len(word) < 2:
                continue
            term = word.casefold()
            postings[term].add(pid)
            if word.isascii() and (word.isupper() or re.search(r"[_+0-9]|[a-z][A-Z]", word)):
                proper[term].add(pid)
        for entity in page["entities"]:
            term = " ".join(unicodedata.normalize("NFKC", entity).casefold().split())
            if len(term) >= 2:
                postings[term].add(pid)
                if len(term) >= 3 or term.isascii() and term.isalpha():
                    proper[term].add(pid)

    overlap: dict[tuple[int, int], list[str]] = defaultdict(list)
    for term, ids in postings.items():
        for src, dst in combinations(sorted(ids), 2):
            if pages[src]["space_slug"] != pages[dst]["space_slug"] and (src, dst) not in linked_pairs:
                overlap[src, dst].append(term)

    candidates = []
    for pair, terms in overlap.items():
        if len(terms) == 1:
            term = terms[0]
            if len(postings[term]) * 5 >= len(pages) or not proper[term].intersection(pair):
                continue
        weight = sum(1 / len(postings[term]) for term in terms)
        candidates.append((weight, pair))

    # Shared edges consume one slot at each endpoint, including incoming edges.
    degree: dict[int, int] = defaultdict(int)
    pairs = []
    for _, (src, dst) in sorted(candidates, key=lambda candidate: (-candidate[0], candidate[1])):
        if degree[src] < 5 and degree[dst] < 5:
            pairs.append((src, dst))
            degree[src] += 1
            degree[dst] += 1
    return pairs


def delete_page_fts(db: sqlite3.Connection, page_id: int) -> None:
    ensure_schema(db)
    db.execute("DELETE FROM wiki_fts_v2 WHERE rowid=?", (int(page_id),))
    export_notes_index(db)


def sync_graph_and_fts(
    db: sqlite3.Connection,
    all_pages: dict[int, dict[str, Any]],
) -> dict[int, dict[str, list[dict[str, Any]]]]:
    """Sync wiki_fts, explicit [[wikilink]] edges, semantic links, and broken links."""
    ensure_schema(db)

    by_ref: dict[str, int] = {}
    by_slug: dict[str, list[int]] = {}
    by_title: dict[str, int] = {}
    for pid, p in all_pages.items():
        ref = f"{p['space_slug']}/{p['slug']}".casefold()
        by_ref[ref] = pid
        by_slug.setdefault(str(p["slug"]).casefold(), []).append(pid)
        if p.get("title"):
            by_title[str(p["title"]).casefold()] = pid

    # Rebuild FTS cleanly for active pages and remove deleted rowids.
    existing_fts = {r[0] for r in db.execute("SELECT rowid FROM wiki_fts_v2")}
    for stale_id in existing_fts - set(all_pages.keys()):
        db.execute("DELETE FROM wiki_fts_v2 WHERE rowid=?", (stale_id,))

    # Dreaming may have annotated a legacy automatic edge or an explicit link.
    annotations = {}
    for src, dst, relation, label in db.execute(
        "SELECT source_id, target_id, relation, relation_label FROM wiki_links WHERE relation IS NOT NULL"
    ):
        if src in all_pages and dst in all_pages and src != dst and normalize_relation(relation):
            annotations[src, dst] = (relation, label)

    db.execute("DELETE FROM wiki_broken_links")

    link_rows: list[tuple[int, int, str, str | None, str | None]] = []
    seen_pairs: set[tuple[int, int]] = set()
    broken_rows: list[tuple[int, str]] = []

    for pid, p in all_pages.items():
        _sync_page_fts(db, p)
        seen_targets: set[int] = set()

        # 1. Explicit [[wikilink]] references in page body fields
        raw_text = "\n".join(
            [
                str(p.get("summary") or ""),
                str(p.get("conclusions") or ""),
                str(p.get("discipline_rule") or ""),
                str(p.get("conflict_note") or ""),
                "\n".join(
                    str(e.get("delta") or e.get("text") or "")
                    for e in (p.get("timeline") or [])
                    if isinstance(e, dict)
                ),
            ]
        )
        for target_ref in extract_wikilinks(raw_text):
            norm = target_ref.strip().removesuffix(".md").casefold()
            target_id = by_ref.get(norm)
            if target_id is None and "/" not in norm:
                candidates = by_slug.get(norm, [])
                if len(candidates) == 1:
                    target_id = candidates[0]
                elif norm in by_title:
                    target_id = by_title[norm]
            if target_id is None:
                broken_rows.append((pid, target_ref))
            elif target_id != pid and target_id not in seen_targets:
                seen_targets.add(target_id)
                seen_pairs.add((pid, target_id))
                rel, rel_lbl = annotations.get((pid, target_id), (None, None))
                link_rows.append((pid, target_id, "explicit", rel, rel_lbl))

    for (src, dst), (relation, label) in annotations.items():
        if (src, dst) not in seen_pairs:
            seen_pairs.add((src, dst))
            link_rows.append((src, dst, "relation", relation, label))

    linked_pairs = {(min(src, dst), max(src, dst)) for src, dst in seen_pairs}
    for src, dst in _semantic_pairs(all_pages, linked_pairs):
        link_rows.extend(((src, dst, "semantic", None, None), (dst, src, "semantic", None, None)))

    db.execute("DELETE FROM wiki_links")
    if link_rows:
        db.executemany(
            "INSERT OR IGNORE INTO wiki_links(source_id, target_id, kind, relation, relation_label) VALUES (?, ?, ?, ?, ?)",
            link_rows,
        )
    if broken_rows:
        db.executemany(
            "INSERT OR IGNORE INTO wiki_broken_links(source_id, target_ref) VALUES (?, ?)",
            broken_rows,
        )

    return mirror_links(db, all_pages, link_rows)


def mirror_links(db, all_pages, link_rows=None):
    if link_rows is None:
        link_rows = db.execute(
            "SELECT source_id,target_id,kind,relation,relation_label FROM wiki_links ORDER BY source_id,target_id"
        )
    outgoing_map: dict[int, list[dict[str, Any]]] = {pid: [] for pid in all_pages}
    incoming_map: dict[int, list[dict[str, Any]]] = {pid: [] for pid in all_pages}
    for src, dst, kind, rel, rel_lbl in link_rows:
        target = all_pages[dst]
        source = all_pages[src]
        out_item: dict[str, Any] = {
            "id": dst,
            "title": target["title"],
            "space_slug": target["space_slug"],
            "slug": target["slug"],
            "kind": kind,
        }
        in_item: dict[str, Any] = {
            "id": src,
            "title": source["title"],
            "space_slug": source["space_slug"],
            "slug": source["slug"],
            "kind": kind,
        }
        if rel:
            out_item["relation"] = rel
            in_item["relation"] = rel
            lbl = relation_label(rel, rel_lbl)
            if lbl:
                out_item["relation_label"] = lbl
                in_item["relation_label"] = lbl
        outgoing_map[src].append(out_item)
        incoming_map[dst].append(in_item)
    return {
        pid: {"outgoing": outgoing_map[pid], "incoming": incoming_map[pid]}
        for pid in all_pages
    }


def neighbors(db: sqlite3.Connection, page_id: int) -> dict[str, list[dict[str, Any]]]:
    """Return outgoing and incoming (backlinks) wiki pages for a given page_id."""
    ensure_schema(db)
    outgoing = [
        dict(r)
        for r in db.execute(
            """SELECT w.id, w.title, w.space_slug, w.slug, l.kind, l.relation, l.relation_label
               FROM wiki_links l JOIN wiki_pages w ON w.id = l.target_id
               WHERE l.source_id=? ORDER BY w.id""",
            (page_id,),
        )
    ]
    incoming = [
        dict(r)
        for r in db.execute(
            """SELECT w.id, w.title, w.space_slug, w.slug, l.kind, l.relation, l.relation_label
               FROM wiki_links l JOIN wiki_pages w ON w.id = l.source_id
               WHERE l.target_id=? ORDER BY w.id""",
            (page_id,),
        )
    ]
    return {"outgoing": outgoing, "incoming": incoming}


def upsert_relation_edges(
    db: sqlite3.Connection,
    relations: list[dict[str, Any]],
    *,
    max_edges: int = 20,
) -> list[dict[str, Any]]:
    """Persist high-confidence semantic relation edges into wiki_links safely."""
    ensure_schema(db)
    valid_ids = {int(r[0]) for r in db.execute("SELECT id FROM wiki_pages")}
    saved: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for item in relations:
        if len(saved) >= max_edges:
            break
        if not isinstance(item, dict):
            continue
        src = item.get("source_id")
        dst = item.get("target_id")
        if type(src) is not int or type(dst) is not int or src == dst:
            continue
        if src not in valid_ids or dst not in valid_ids or (src, dst) in seen:
            continue
        rel = normalize_relation(item.get("relation"))
        if not rel:
            continue
        lbl = relation_label(rel, item.get("relation_label") or item.get("reason") or item.get("label"))
        seen.add((src, dst))
        existing = db.execute(
            "SELECT kind,relation,relation_label FROM wiki_links WHERE source_id=? AND target_id=?",
            (src, dst),
        ).fetchone()
        if existing:
            if (existing["relation"], existing["relation_label"]) != (rel, lbl) or existing["kind"] == "semantic":
                db.execute(
                    """UPDATE wiki_links SET kind=CASE WHEN kind='semantic' THEN 'relation' ELSE kind END,
                       relation=?, relation_label=? WHERE source_id=? AND target_id=?""",
                    (rel, lbl, src, dst),
                )
        else:
            db.execute(
                "INSERT INTO wiki_links(source_id, target_id, kind, relation, relation_label) VALUES (?, ?, 'relation', ?, ?)",
                (src, dst, rel, lbl),
            )
        db.execute(
            "DELETE FROM wiki_links WHERE source_id=? AND target_id=? AND kind='semantic' AND relation IS NULL",
            (dst, src),
        )
        saved.append(
            {
                "source_id": src,
                "target_id": dst,
                "relation": rel,
                "relation_label": lbl,
            }
        )
    return saved


def build_wiki_graph(
    db: sqlite3.Connection,
    *,
    space: str | None = None,
) -> dict[str, Any]:
    """Build interactive knowledge graph payload for GET /api/wiki/graph."""
    ensure_schema(db)
    space_rows = list(
        db.execute(
            "SELECT slug, name, icon, archived FROM spaces ORDER BY sort_order, rowid"
        )
    )
    space_meta = {r["slug"]: dict(r) for r in space_rows}

    if space:
        page_rows = list(
            db.execute(
                "SELECT * FROM wiki_pages WHERE space_slug=? ORDER BY updated_at DESC, id DESC",
                (space,),
            )
        )
    else:
        page_rows = list(
            db.execute(
                "SELECT * FROM wiki_pages ORDER BY updated_at DESC, id DESC"
            )
        )

    from backend.knowledge.wiki import page_entities

    page_ids = {int(r["id"]) for r in page_rows}
    link_rows = list(
        db.execute(
            "SELECT source_id, target_id, kind, relation, relation_label FROM wiki_links ORDER BY source_id, target_id"
        )
    )

    edges: list[dict[str, Any]] = []
    seen_semantic_pairs: set[tuple[int, int]] = set()
    degree: dict[int, int] = {pid: 0 for pid in page_ids}

    for row in link_rows:
        src = int(row["source_id"])
        dst = int(row["target_id"])
        if src not in page_ids or dst not in page_ids or src == dst:
            continue
        raw_kind = str(row["kind"] or "explicit")
        rel = normalize_relation(row["relation"]) or (
            str(row["relation"]).strip() if row["relation"] else None
        )
        rel_lbl = relation_label(rel, row["relation_label"]) if rel else None

        if raw_kind == "explicit":
            kind = "wikilink"
        elif raw_kind == "relation":
            kind = "relation"
        else:
            kind = "semantic"

        # Deduplicate undirected co-occurrence semantic edges without explicit relation
        if kind == "semantic" and not rel:
            pair = (min(src, dst), max(src, dst))
            if pair in seen_semantic_pairs:
                continue
            seen_semantic_pairs.add(pair)

        edges.append(
            {
                "source": src,
                "target": dst,
                "kind": kind,
                "relation": rel,
                "relation_label": rel_lbl,
            }
        )
        degree[src] = degree.get(src, 0) + 1
        degree[dst] = degree.get(dst, 0) + 1

    space_counts: dict[str, int] = {}
    nodes: list[dict[str, Any]] = []
    for r in page_rows:
        pid = int(r["id"])
        slug_space = str(r["space_slug"] or "")
        space_counts[slug_space] = space_counts.get(slug_space, 0) + 1
        s_info = space_meta.get(slug_space, {})
        source_val = r["source"] if r["source"] in ("manual", "subtask", "turn", "offline") else "manual"
        nodes.append(
            {
                "id": pid,
                "slug": str(r["slug"] or ""),
                "title": str(r["title"] or ""),
                "summary": str(r["summary"] or ""),
                "as_of": r["as_of"] or "",
                "entities": page_entities(dict(r)),
                "space_slug": slug_space,
                "space_name": str(s_info.get("name") or slug_space),
                "source": source_val,
                "pinned": bool(r["pinned"]),
                "degree": degree.get(pid, 0),
                "updated_at": str(r["updated_at"] or ""),
                "has_conflict": bool((r["conflict_note"] or "").strip()),
            }
        )

    spaces_list: list[dict[str, Any]] = []
    for r in space_rows:
        s_slug = str(r["slug"])
        count = space_counts.get(s_slug, 0)
        if count > 0:
            spaces_list.append(
                {
                    "slug": s_slug,
                    "name": str(r["name"]),
                    "count": count,
                }
            )
    for s_slug, count in space_counts.items():
        if s_slug not in space_meta and count > 0:
            spaces_list.append({"slug": s_slug, "name": s_slug, "count": count})

    orphan_count = sum(1 for n in nodes if n["degree"] == 0)
    return {
        "nodes": nodes,
        "edges": edges,
        "spaces": spaces_list,
        "stats": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "orphan_count": orphan_count,
        },
    }


def search_wiki(
    db: sqlite3.Connection,
    query: str,
    *,
    space: str | None = None,
    limit: int = 12,
    expand_links: bool = False,
    semantic: bool = True,
) -> list[dict[str, Any]]:
    """Hybrid FTS5 (CJK bigram + English stem BM25) + substring fallback + optional 1-hop [[wikilink]] expansion."""
    q = (query or "").strip()
    if not q:
        rows = db.execute(
            """SELECT * FROM wiki_pages WHERE (? IS NULL OR space_slug=?)
               ORDER BY updated_at DESC, id DESC LIMIT ?""",
            (space, space, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    expr = retrieval.fts_query(q)
    matched: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    if expr:
        try:
            sql = f"""SELECT w.*, {_WIKI_BM25} AS _score
                      FROM wiki_fts_v2 JOIN wiki_pages w ON w.id = wiki_fts_v2.rowid
                      WHERE wiki_fts_v2 MATCH ?"""
            params: list[Any] = [expr]
            if space is not None:
                sql += " AND w.space_slug=?"
                params.append(space)
            sql += " ORDER BY _score, w.updated_at DESC, w.id DESC LIMIT ?"
            params.append(limit)
            for row in db.execute(sql, params):
                item = dict(row)
                item.pop("_score", None)
                matched.append(item)
                seen_ids.add(item["id"])
        except sqlite3.OperationalError:
            pass

    if semantic:
        from backend.core import embeddings

        vectors = embeddings.search(db, "wiki", q, domain=space, limit=limit)
        if vectors:
            matched = retrieval.fuse((matched, vectors), timestamp="updated_at", limit=limit)
            seen_ids = {item["id"] for item in matched}

    history = []
    if len(matched) < limit:
        like = "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        sql = """SELECT *, (title||' '||entities_json||' '||summary||' '||conclusions||' '||discipline_rule)
                          LIKE :pattern ESCAPE '!' AS _current
                 FROM wiki_pages WHERE (:space IS NULL OR space_slug=:space)
                 AND (_current OR timeline_json LIKE :pattern ESCAPE '!')
                 ORDER BY _current DESC, updated_at DESC, id DESC LIMIT :limit"""
        for row in db.execute(sql, {"space": space, "pattern": like, "limit": limit}):
            item = dict(row)
            current = item.pop("_current")
            if item["id"] not in seen_ids:
                if current:
                    matched.append(item)
                    seen_ids.add(item["id"])
                else:
                    history.append(item)
                if len(matched) >= limit:
                    break

    if expand_links and matched and len(matched) < limit:
        seed_ids = [m["id"] for m in matched[:3]]
        placeholders = ",".join("?" for _ in seed_ids)
        neighbor_rows = db.execute(
            f"""SELECT DISTINCT w.*
                FROM wiki_links l
                JOIN wiki_pages w ON (l.source_id IN ({placeholders}) AND w.id = l.target_id)
                                  OR (l.target_id IN ({placeholders}) AND w.id = l.source_id)
                WHERE (? IS NULL OR w.space_slug=?)
                ORDER BY w.updated_at DESC, w.id DESC LIMIT ?""",
            (*seed_ids, *seed_ids, space, space, limit),
        ).fetchall()
        for row in neighbor_rows:
            item = dict(row)
            if item["id"] not in seen_ids:
                item["_via_link"] = True
                matched.append(item)
                seen_ids.add(item["id"])
                if len(matched) >= limit:
                    break

    return (matched + [item for item in history if item["id"] not in seen_ids])[:limit]


def compact_index(
    db: sqlite3.Connection, *, limit: int = 12, include_rules: bool = False
) -> str:
    """Deterministic, pointer-only Wiki index (`[[space/slug|title]]`) to keep dynamic context slim.

    Discipline rules are expanded only when a page hits `_relevant_wiki_context` (unless
    `include_rules=True` is explicitly requested).
    """
    rows = db.execute(
        """SELECT space_slug, slug, title, discipline_rule
           FROM wiki_pages
           ORDER BY pinned DESC, updated_at DESC, space_slug ASC, slug ASC
           LIMIT ?""",
        (limit,),
    ).fetchall()
    if not rows:
        return "（当前 Wiki 暂无专页）"
    lines: list[str] = []
    remaining = 1200
    for r in rows:
        entry = f"- [[{r['space_slug']}/{r['slug']}|{r['title'][:80]}]]"
        if include_rules:
            rule = (r["discipline_rule"] or "").strip()
            if rule:
                entry += f" · 纪律：{rule[:60]}"
        if len(entry) + 1 > remaining:
            break
        lines.append(entry)
        remaining -= len(entry) + 1
    return "\n".join(lines)


def export_notes_index(db: sqlite3.Connection, *, limit: int = 80) -> Path:
    """Export compact pointer index to memory/notes/index.md for native CLI按需 reading."""
    notes_dir = storage.MEM / "notes"
    ensure_data_directory(notes_dir)
    index_path = notes_dir / "index.md"
    rows = db.execute(
        """SELECT space_slug, slug, title, summary, discipline_rule, updated_at
           FROM wiki_pages
           ORDER BY space_slug ASC, updated_at DESC, slug ASC
           LIMIT ?""",
        (limit,),
    ).fetchall()
    lines = [
        "# Wiki Notes Index",
        "",
        "Pointer index for on-demand reading (`memory/wiki/<space>/<slug>.md`).",
        "",
    ]
    if not rows:
        lines.append("_No wiki pages yet._")
    else:
        current_space = None
        for r in rows:
            sp = r["space_slug"] or "general"
            if sp != current_space:
                current_space = sp
                lines.append(f"## {sp}")
            summary = " ".join((r["summary"] or "").split())[:120]
            rule = " ".join((r["discipline_rule"] or "").split())[:90]
            rel = f"../wiki/{sp}/{r['slug']}.md"
            entry = f"- [{r['title']}]({rel})"
            if summary:
                entry += f" — {summary}"
            if rule:
                entry += f" | 纪律：{rule}"
            lines.append(entry)
    try:
        storage.write(index_path, "\n".join(lines) + "\n")
    except OSError:
        pass
    return index_path


_TEXT_SECTIONS = {
    "summary": "摘要",
    "conclusions": "知识主体",
    "discipline_rule": "个人纪律",
    "conflict_note": "待核对",
}
_MIRROR_DEFAULTS = {
    "schema_version": 2,
    "page_type": "knowledge",
    "entities": [],
    "sources": [],
    "as_of": "",
    "review_after": "",
    "edit_lock": "none",
    "content_hash": "",
}


def _demote_headings(markdown: str) -> str:
    """Demote headings outside code fences to leave level two for the mirror."""
    fence = ""
    lines = []
    for line in markdown.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)", line)
        if marker and not fence:
            fence = marker[1]
        elif marker and marker[1].startswith(fence) and not marker[2].strip():
            fence = ""
        elif not fence:
            line = re.sub(r"^( {0,3})(#{1,2})(?=[ \t])", r"\1##\2", line)
        lines.append(line)
    return "".join(lines)


def render_page_markdown(
    page: dict[str, Any],
    space_name: str,
    outgoing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> str:
    """Render a readable Wiki mirror with enough metadata to restore the row."""
    from backend.knowledge import wiki

    sections = {key: page.get(key) or "" for key in _TEXT_SECTIONS}
    sections["conclusions"] = _demote_headings(sections["conclusions"])
    timeline = page.get("timeline") or []
    sources = page.get("sources") or []
    meta = {
        "id": page["id"],
        "space": page["space_slug"],
        "slug": page["slug"],
        "title": page["title"],
        "source": page.get("source") or "manual",
        "pinned": int(bool(page.get("pinned"))),
        "updated_at": page.get("updated_at") or "",
        "raw_refs": page.get("raw_refs") or [],
        **{key: page.get(key, default) for key, default in _MIRROR_DEFAULTS.items()},
        "timeline": timeline,
        "relations": [link for link in outgoing if link.get("relation")],
        "section_lengths": [len(text) for text in sections.values()],
    }
    lines = [
        "---",
        *(f"{key}: {wiki.dump(value)}" for key, value in meta.items()),
        "---",
        "",
        "# " + " ".join(page["title"].splitlines()),
        " ".join(space_name.splitlines()) + " · " + meta["updated_at"],
        "",
    ]
    for key, label in _TEXT_SECTIONS.items():
        lines.extend([f"## {label}", sections[key], ""])
    lines.append("## 演进日志")
    lines.extend(
        f"- {entry.get('at', '')} · {wiki.timeline_text(entry)}"
        for entry in timeline if isinstance(entry, dict)
    )
    lines.extend(["", "## 双向关联"])
    lines.extend(f"- 出链：[[{x['space_slug']}/{x['slug']}|{x['title']}]]" for x in outgoing)
    lines.extend(f"- 反链：[[{x['space_slug']}/{x['slug']}|{x['title']}]]" for x in incoming)
    lines.extend(["", "## 原件溯源"])
    lines.extend(f"- {source['path']}" for source in sources if source.get("path"))
    return "\n".join(lines) + "\n"


def _parse_frontmatter_markdown(text: str) -> dict[str, Any] | None:
    """Read the current mirror and historical Wiki snapshots."""
    from backend.knowledge import wiki

    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end == -1:
        return None
    meta = {}
    for line in text[4:end].splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            key, value = key.strip(), value.strip()
            if value.startswith(('"', "[", "{")):
                try:
                    value = json.loads(value)
                except ValueError:
                    value = value.strip('"')
            meta[key] = value
    if not all(meta.get(key) for key in ("space", "slug", "title")):
        return None
    body = text[end + 5:]
    sections = {}
    lengths = meta.get("section_lengths")
    if isinstance(lengths, list) and len(lengths) == len(_TEXT_SECTIONS):
        cursor = body.find("## 摘要\n")
        for label, length in zip(_TEXT_SECTIONS.values(), lengths, strict=True):
            marker = f"## {label}\n"
            if cursor < 0 or not body.startswith(marker, cursor) or type(length) is not int or length < 0:
                break
            start = cursor + len(marker)
            end = start + length
            if body[end:end + 2] != "\n\n":
                break
            sections[label] = body[start:end]
            cursor = end + 2
        if len(sections) != len(_TEXT_SECTIONS) or not body.startswith("## 演进日志\n", cursor):
            sections.clear()
    if not sections:
        recognized = {*_TEXT_SECTIONS.values(), "核心结论", "观点演进", "演进日志", "双向关联", "原件溯源"}
        current = ""
        legacy = defaultdict(list)
        fence = ""
        for line in body.splitlines():
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if marker:
                run = marker[1]
                if not fence:
                    fence = run
                elif run.startswith(fence) and not line[marker.end():].strip():
                    fence = ""
            if not fence and line.startswith("## ") and line[3:].strip() in recognized:
                current = line[3:].strip()
            elif current:
                legacy[current].append(line)
        sections = {key: "\n".join(lines).strip() for key, lines in legacy.items()}

    timeline = meta.get("timeline")
    if not isinstance(timeline, list):
        timeline = []
        for line in (sections.get("演进日志") or sections.get("观点演进") or "").splitlines():
            if line.startswith("- ") and " · " in line:
                at, text = line[2:].split(" · ", 1)
                timeline.append({"at": at.strip(), "text": text.strip()})
    raw_refs = meta.get("raw_refs")
    if not isinstance(raw_refs, list) or not raw_refs:
        raw_refs = []
        for line in sections.get("原件溯源", "").splitlines():
            if line.startswith("- "):
                ref = line[2:].strip().removeprefix("../../raw/")
                if canonical := wiki.source_path(ref):
                    raw_refs.append(canonical)
    page = {key: meta.get(key, default) for key, default in _MIRROR_DEFAULTS.items()}
    version = str(page["schema_version"])
    page["schema_version"] = int(version) if version.isdigit() else 2
    sources = page["sources"] if isinstance(page["sources"], list) else []
    page["sources"] = wiki.normalize_sources(sources, raw_refs)
    page["entities"] = [entity for entity in page["entities"] if isinstance(entity, str)] if isinstance(
        page["entities"], list
    ) else []
    if page["edit_lock"] not in ("none", "manual_body"):
        page["edit_lock"] = "none"
    return {
        **page,
        "id": int(meta["id"]) if str(meta.get("id", "")).isdigit() else None,
        "space_slug": str(meta["space"]),
        "slug": str(meta["slug"]),
        "title": str(meta["title"]),
        "source": meta["source"] if meta.get("source") in wiki.WIKI_SOURCES else "manual",
        "pinned": int(str(meta.get("pinned", "0")).lower() in ("1", "true", "yes")),
        "updated_at": str(meta.get("updated_at", "")),
        "summary": sections.get("摘要", ""),
        "conclusions": sections.get("知识主体", sections.get("核心结论", "")),
        "discipline_rule": sections.get("个人纪律", ""),
        "conflict_note": sections.get("待核对", ""),
        "timeline": timeline,
        "raw_refs": raw_refs,
        "relations": meta["relations"] if isinstance(meta.get("relations"), list) else [],
    }


def extract_markdown_outline(markdown: str, *, max_headings: int = 30) -> list[dict]:
    headings = []
    fence = ""
    offset = 0
    for raw in markdown.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            run, tail = marker.groups()
            if fence and run.startswith(fence) and not tail.strip():
                fence = ""
            elif not fence and (run[0] == "~" or "`" not in tail):
                fence = run
        elif not fence and (match := re.match(r"^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$", line)):
            heading = re.sub(r"[ \t]+#+[ \t]*$", "", match[2]).strip()
            headings.append((offset, offset + len(raw), len(match[1]), heading))
        offset += len(raw)
    result = []
    for i, (offset, start, level, heading) in enumerate(headings[:max(0, max_headings)]):
        end = headings[i + 1][0] if i + 1 < len(headings) else len(markdown)
        prose = []
        fence = ""
        for line in markdown[start:end].splitlines():
            if match := re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line):
                if not fence:
                    fence = match[1]
                elif match[1].startswith(fence) and not match[2].strip():
                    fence = ""
                continue
            if fence or line.startswith(("    ", "\t")):
                continue
            if not line.strip():
                if prose:
                    break
                continue
            prose.append(line.strip())
            if sum(map(len, prose)) >= 100:
                break
        preview = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", " ".join(prose))
        preview = re.sub(r"<[^>]*>|[`*_~]", "", preview).strip(" -#>")
        result.append({"level": level, "heading": heading[:160], "char_offset": offset,
                       "section_chars": end - offset, "preview": preview[:60]})
    return result


def _snapshot_items(stdout):
    return [dict(zip(("sha", "date", "message"), parts, strict=True)) for line in stdout.splitlines()
            if len(parts := line.split("\x1f", 2)) == 3]


def _as_of_query(value):
    message = "as_of 格式需为 YYYY-MM-DD、ISO 时间或快照编号"
    if not isinstance(value, str) or not (clean := value.strip()) or len(clean) > 64:
        raise ValueError(message)
    if _SHA_RE.fullmatch(clean.lower()):
        return "sha", clean.lower()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean):
            stamp = datetime.combine(date.fromisoformat(clean), time(23, 59, 59))
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}.*", clean):
            stamp = datetime.fromisoformat(clean)
        else:
            raise ValueError(message)
    except ValueError:
        raise ValueError(message) from None
    return "date", stamp.astimezone().isoformat()


def _historical_links(text):
    links, backlinks = [], []
    footer = text.rsplit("\n## 双向关联\n", 1)[-1].split("\n## 原件溯源", 1)[0]
    if footer == text:
        return links, backlinks
    for line in footer.splitlines():
        if line.startswith(("- 出链：", "- 反链：")) and (match := _WIKILINK_RE.fullmatch(line[5:])):
            space, _, slug = match[1].partition("/")
            if space and slug:
                target = links if line.startswith("- 出链") else backlinks
                target.append({"space_slug": space, "slug": slug, "title": match[2] or slug})
    return links, backlinks


def _frontmatter_id(text, page_id):
    # Exported mirrors place the ID at the top; do not match a body line.
    header = text[:256].split("\n---", 1)[0]
    return header.startswith("---\n") and bool(re.search(rf"^id:[ \t]*{page_id}[ \t]*$", header, re.MULTILINE))


class _HistoricalPathMissing(LookupError):
    pass


def _historical_path(root, sha, page_id):
    try:
        return _find_historical_path(root, sha, page_id)
    except _HistoricalPathMissing:
        return None


@lru_cache(maxsize=256)
def _find_historical_path(root, sha, page_id):
    repo = WikiGitRepo(root)
    if not repo.available:
        raise _HistoricalPathMissing
    # Let Git search blob contents in one process; verify frontmatter before using a hit.
    hit = repo._run("grep", "-l", "-z", "-E", f"^id:[[:blank:]]*{page_id}[[:blank:]]*$", sha, "--", "*.md")
    prefix = sha + ":"
    for entry in hit.stdout.split("\0") if hit.returncode == 0 else ():
        path = entry.removeprefix(prefix)
        if entry != path and len(Path(path).parts) == 2:
            blob = repo._run("show", f"{sha}:{path}")
            if blob.returncode == 0 and _frontmatter_id(blob.stdout, page_id):
                return path
    # lru_cache must not remember a miss: Git or a blob read can fail transiently.
    raise _HistoricalPathMissing


class WikiGitRepo:
    """Isolated local Git repository inside memory/wiki for atomic snapshots and rollback."""

    def __init__(self, root: Path | None = None):
        self.root = (root or (storage.MEM / "wiki")).resolve()
        self._git = shutil.which("git") or ""

    @property
    def available(self) -> bool:
        return bool(self._git)

    def _run(self, *args: str, timeout: float = 10) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            if key in os.environ:
                env[key] = os.environ[key]
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        return subprocess.run(
            [self._git, "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
             "-c", "core.fsmonitor=false", *args],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _ensure_repo(self) -> bool:
        if not self._git:
            return False
        self.root.mkdir(parents=True, exist_ok=True)
        metadata = self.root / ".git"
        if metadata.is_symlink() or (metadata.exists() and not metadata.is_dir()):
            return False
        if not metadata.exists():
            init = self._run("init", "-q")
            if init.returncode != 0:
                return False
            self._run("config", "user.name", "Neko Wiki")
            self._run("config", "user.email", "wiki@neko.invalid")
            self._run("config", "commit.gpgsign", "false")
        return True

    def snapshot(self, message: str) -> str | None:
        if not self._git:
            return None
        with _GIT_LOCK:
            if not self._ensure_repo():
                return None
            if self._run("add", "-A").returncode:
                return None
            status = self._run("status", "--porcelain")
            if status.returncode:
                return None
            if not status.stdout.strip():
                head = self._run("rev-parse", "--short", "HEAD")
                return head.stdout.strip() if head.returncode == 0 else None
            msg = (message or "wiki snapshot").replace("\n", " ").strip()[:180]
            commit = self._run("commit", "-q", "-m", msg)
            if commit.returncode != 0:
                return None
            head = self._run("rev-parse", "--short", "HEAD")
            return head.stdout.strip() if head.returncode == 0 else None

    def compact(self):
        """Serialize pruning with all mirror publications and rollback worktrees."""
        from backend.knowledge import wiki

        root = storage.MEM / "wiki"
        with wiki.mirror_lock(), _GIT_LOCK:
            if not self.available or root.is_symlink() or (root / ".git").is_symlink() or not (root / ".git").is_dir():
                return
            count = self._run("count-objects", "-v")
            count.check_returncode()
            loose = re.search(r"^count: (\d+)$", count.stdout, re.MULTILINE)
            if loose and int(loose[1]) > 500:
                self._run("-c", "gc.autoDetach=false", "gc", "--prune=now", timeout=120).check_returncode()

    def snapshots(self, limit: int = 20) -> list[dict[str, str]]:
        if not self._git or not (self.root / ".git").exists():
            return []
        with _GIT_LOCK:
            log = self._run(
                "log",
                f"-n{max(1, min(limit, 100))}",
                "--pretty=format:%h%x1f%aI%x1f%s",
            )
            if log.returncode != 0 or not log.stdout.strip():
                return []
            items: list[dict[str, str]] = []
            for line in log.stdout.splitlines():
                parts = line.split("\x1f", 2)
                if len(parts) == 3:
                    items.append(
                        {"sha": parts[0], "date": parts[1], "message": parts[2]}
                    )
            return items

    def resolve_commit_as_of(self, as_of: str) -> dict | None:
        kind, value = _as_of_query(as_of)
        if not self._git or not (self.root / ".git").exists():
            return None
        if kind == "sha":
            verified = self._run("rev-parse", "--verify", f"{value}^{{commit}}")
            if verified.returncode:
                return None
            # Check the pinned commit, not a movable revision or an arbitrary pathspec.
            result = self._run("show", "-s", "--format=%H%x1f%aI%x1f%s", verified.stdout.strip(), "--")
        else:
            result = self._run("log", f"--before={value}", "-n1", "--format=%H%x1f%aI%x1f%s", "--")
        return next(iter(_snapshot_items(result.stdout)), None) if result.returncode == 0 else None

    def earliest_snapshot_date(self):
        if not self._git or not (self.root / ".git").exists():
            return None
        result = self._run("log", "--reverse", "--format=%aI", "--")
        return next(iter(result.stdout.splitlines()), None) if result.returncode == 0 else None

    def read_page_at_commit(self, commit_sha, *, page_id, space_slug=None, slug=None):
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha) or type(page_id) is not int or page_id <= 0:
            raise ValueError("无效的 Wiki 版本或专页编号")
        if not self._git or not (self.root / ".git").exists():
            return None

        def from_path(path):
            blob = self._run("show", f"{commit_sha}:{path}")
            if blob.returncode or not (page := _parse_frontmatter_markdown(blob.stdout)):
                return None
            if page["id"] not in (None, page_id) or path != f"{page['space_slug']}/{page['slug']}.md":
                return None
            page["id"] = page_id
            page["links"], page["backlinks"] = _historical_links(blob.stdout)
            return page

        if space_slug and slug and (page := from_path(f"{space_slug}/{slug}.md")):
            return page
        path = _historical_path(self.root, commit_sha, page_id)
        return from_path(path) if path else None

    def page_history(self, space_slug, slug, *, limit=20):
        if not self._git or not (self.root / ".git").exists():
            return []
        result = self._run("--literal-pathspecs", "log", "--follow", f"-n{max(1, min(limit, 100))}",
                           "--format=%h%x1f%aI%x1f%s", "--", f"{space_slug}/{slug}.md")
        return _snapshot_items(result.stdout) if result.returncode == 0 else []

    def stage_rollback(self, db, sha):
        """Read the complete target before touching SQLite or the live checkout."""
        from backend.knowledge import wiki_archive

        target = self._rollback_target(sha)
        scratch = storage.MEM / ".wiki-worktrees"
        if scratch.is_symlink():
            raise ValueError("Invalid Wiki worktree directory")
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="rollback-", dir=scratch) as folder, _GIT_LOCK:
            if self._run("worktree", "add", "--detach", folder, target).returncode:
                raise RuntimeError("无法校验 Wiki 回滚快照")
            try:
                return target, read_vault(db, Path(folder)), wiki_archive.read_vault_archives(Path(folder))
            finally:
                if self._run("worktree", "remove", "--force", folder).returncode:
                    logger.warning("Wiki 临时工作树注册清理失败")

    def rollback(self, sha: str) -> str:
        """Restore Wiki markdown files to a previous snapshot commit and record a restore commit."""
        clean = self._rollback_target(sha)
        with _GIT_LOCK:
            remove = self._run("rm", "-rf", "-q", "--ignore-unmatch", ".")
            checkout = self._run("checkout", clean, "--", ".")
            if remove.returncode or checkout.returncode:
                raise RuntimeError("回滚 Wiki 文件失败")
            if self._run("diff", "--cached", "--quiet").returncode:
                if self._run("commit", "-q", "-m", f"回滚 Wiki 至快照 {clean[:12]}").returncode:
                    raise RuntimeError("提交 Wiki 回滚快照失败")
            head = self._run("rev-parse", "--short", "HEAD")
            if head.returncode:
                raise RuntimeError("读取 Wiki 回滚快照失败")
            return head.stdout.strip()

    def _rollback_target(self, sha: str) -> str:
        clean = (sha or "").strip().lower()
        if not _SHA_RE.fullmatch(clean):
            raise ValueError("无效的快照版本编号")
        if not self._git or not (self.root / ".git").exists():
            raise ValueError("当前 Wiki 尚未启用本地快照仓库")
        verify = self._run("rev-parse", "--verify", f"{clean}^{{commit}}")
        if verify.returncode:
            raise ValueError("指定的 Wiki 快照不存在")
        return verify.stdout.strip()

    def prepare_rollback(self, sha: str) -> str:
        self._rollback_target(sha)
        head = self.snapshot("Wiki 回滚前")
        if not head:
            raise RuntimeError("无法创建 Wiki 回滚前的恢复快照")
        return head


def read_vault(db, root):
    from backend.knowledge import wiki

    if not root.is_dir():
        raise ValueError("missing Wiki vault")
    restored: list[dict[str, Any]] = []
    valid_spaces = set(storage.labels(db, False).keys())
    for md in sorted(root.glob("*/*.md")):
        if md.parent.name == ".git":
            continue
        if md.is_symlink() or md.parent.is_symlink():
            raise ValueError("invalid Wiki symlink")
        parsed = _parse_frontmatter_markdown(md.read_text(encoding="utf8"))
        if (
            parsed and parsed["space_slug"] in valid_spaces
            and md.relative_to(root).parts == (parsed["space_slug"], parsed["slug"] + ".md")
        ):
            # External Markdown edits may have retained an obsolete hash.
            parsed["content_hash"] = wiki.digest(parsed["conclusions"])
            restored.append(parsed)

    return restored


def restore_db_from_vault(db: sqlite3.Connection, restored=None) -> int:
    if restored is None:
        restored = read_vault(db, storage.MEM / "wiki")
    current_rows = list(db.execute(
        """SELECT w.id,w.space_slug,w.slug,h.accessed_at FROM wiki_pages w
           LEFT JOIN wiki_page_hits h ON w.id=h.page_id"""
    ))
    current = {(p["space_slug"], p["slug"]): p["id"] for p in current_rows}
    hits = {(p["space_slug"], p["slug"]): p["accessed_at"] for p in current_rows if p["accessed_at"]}
    echo_links = list(db.execute("SELECT id, wiki_page_id FROM decision_echoes WHERE wiki_page_id IS NOT NULL"))
    # Reserve explicit IDs first. Legacy pages reuse the current ID for the same space and slug when available.
    used_ids = set()
    for p in sorted(restored, key=lambda page: page["id"] is None):
        pid = p["id"] or current.get((p["space_slug"], p["slug"]))
        p["id"] = pid if pid and pid not in used_ids else None
        if p["id"] is not None:
            used_ids.add(pid)

    db.execute("DELETE FROM wiki_pages")
    for p in sorted(restored, key=lambda page: page["id"] is None):
        patch = {
            key: p[key] for key in (
                "id", "space_slug", "slug", "title", "summary", "conclusions", "discipline_rule",
                "conflict_note", "updated_at", "source", "pinned", "schema_version", "page_type",
                "as_of", "review_after", "edit_lock", "content_hash",
            )
        }
        for key in ("timeline", "raw_refs", "entities", "sources"):
            patch[key + "_json"] = json.dumps(p[key], ensure_ascii=False)
        columns = ", ".join(patch)
        marks = ", ".join("?" for _ in patch)
        p["id"] = db.execute(
            f"INSERT INTO wiki_pages({columns}) VALUES ({marks})", tuple(patch.values())
        ).lastrowid
    db.executemany("INSERT INTO wiki_page_hits VALUES(?,?)", (
        (p["id"], hits[key]) for p in restored if (key := (p["space_slug"], p["slug"])) in hits
    ))
    ids = {p["id"] for p in restored}
    remapped_ids = {
        current[key]: p["id"] for p in restored if (key := (p["space_slug"], p["slug"])) in current
    }
    for link in echo_links:
        previous = link["wiki_page_id"]
        target = remapped_ids.get(previous, previous)
        if target in ids:
            db.execute("UPDATE decision_echoes SET wiki_page_id=? WHERE id=?", (target, link["id"]))
    for p in restored:
        for link in p["relations"]:
            if not isinstance(link, dict):
                continue
            target = link.get("id")
            relation = normalize_relation(link.get("relation"))
            if type(target) is not int or target not in ids or target == p["id"] or not relation:
                continue
            kind = link.get("kind")
            label = link.get("relation_label")
            db.execute(
                """INSERT OR IGNORE INTO wiki_links(source_id,target_id,kind,relation,relation_label)
                   VALUES (?,?,?,?,?)""",
                (
                    p["id"], target, kind if kind in ("explicit", "semantic") else "relation",
                    relation, label if isinstance(label, str) else None,
                ),
            )
    return len(restored)


# --- Two-Stage Dreaming Lint Helpers ---


def structural_lint(db: sqlite3.Connection, today) -> list[dict[str, Any]]:
    """Combine structural checks for the Dreaming review."""
    ensure_schema(db)
    return [*wiki_structural_lint(db, today), *overdue_todos(db, today)]


def wiki_review_due(review_after: str | None, today: date) -> bool:
    try:
        return date.fromisoformat(review_after or "") <= today
    except ValueError:
        return False


def wiki_structural_lint(db: sqlite3.Connection, today) -> list[dict[str, Any]]:
    """Find structural issues attached to Wiki pages."""
    issues: list[dict[str, Any]] = []
    pages = list(
        db.execute(
            """SELECT id, title, summary, conclusions, conflict_note, as_of, review_after
               FROM wiki_pages ORDER BY updated_at DESC, id DESC"""
        )
    )

    for p in pages:
        if p["conflict_note"]:
            issues.append(
                {
                    "stage": "structural",
                    "code": "conflict",
                    "wiki_page_id": p["id"],
                    "text": f"{p['title']} · {p['conflict_note']}",
                }
            )
        if wiki_review_due(p["review_after"], today):
            basis = f" · 基准 {p['as_of']}" if p["as_of"] else ""
            issues.append(
                {
                    "stage": "structural",
                    "code": "stale_review",
                    "wiki_page_id": p["id"],
                    "text": f"{p['title']} · 复核已到期（{p['review_after']}）{basis}",
                }
            )
        body = (p["conclusions"] or "").strip()
        if not body or body == (p["summary"] or "").strip():
            issues.append(
                {
                    "stage": "structural",
                    "code": "empty_body",
                    "wiki_page_id": p["id"],
                    "text": f"{p['title']} · 缺少独立知识正文",
                }
            )

    # Broken [[wikilinks]]
    for row in db.execute(
        """SELECT b.source_id, b.target_ref, w.title
           FROM wiki_broken_links b JOIN wiki_pages w ON w.id = b.source_id
           ORDER BY b.source_id, b.target_ref"""
    ):
        issues.append(
            {
                "stage": "structural",
                "code": "broken_link",
                "wiki_page_id": row["source_id"],
                "text": f"{row['title']} · 存在无效双向链 [[{row['target_ref']}]]",
            }
        )

    # Orphan pages (only meaningful once vault has >= 3 pages)
    if len(pages) >= 3:
        linked_ids = {
            r[0]
            for r in db.execute(
                "SELECT source_id FROM wiki_links UNION SELECT target_id FROM wiki_links"
            )
        }
        for p in pages:
            if p["id"] not in linked_ids:
                issues.append(
                    {
                        "stage": "structural",
                        "code": "orphan_page",
                        "wiki_page_id": p["id"],
                        "text": f"{p['title']} · 孤立 Wiki 页面（暂无双向关联）",
                    }
                )

    return issues


def overdue_todos(db: sqlite3.Connection, today) -> list[dict[str, Any]]:
    cutoff = (today - timedelta(days=7)).isoformat()
    return [
        {
            "stage": "structural",
            "code": "overdue_todo",
            "text": "一周前的待办 · " + row["content"][:48],
        }
        for row in db.execute(
            """SELECT content FROM tasks JOIN messages ON source_msg_id=id
               WHERE status='todo' AND created_at<?""",
            (cutoff,),
        )
    ]


def semantic_lint(db: sqlite3.Connection, *, limit_per_page: int = 8) -> list[dict[str, Any]]:
    """Use lexical neighbors as candidates for duplicate and contradiction rules."""
    from backend.knowledge.wiki import contrary

    pages = [dict(r) for r in db.execute("SELECT * FROM wiki_pages ORDER BY space_slug, id")]
    tokens_by_id = {
        p["id"]: set(tokenize(f"{p['title']} {p['summary']} {p['conclusions']}"))
        for p in pages
    }
    findings = []
    seen = set()
    for page in pages:
        terms = tokens_by_id[page["id"]]
        if len(terms) < 3:
            continue
        query = " OR ".join(f'"{term}"' for term in sorted(terms)[:64])
        neighbors = db.execute(
            f"""SELECT w.* FROM wiki_fts_v2 JOIN wiki_pages w ON w.id=wiki_fts_v2.rowid
                WHERE wiki_fts_v2 MATCH ? AND w.id != ?
                ORDER BY {_WIKI_BM25}, w.id LIMIT ?""",
            (query, page["id"], limit_per_page),
        )
        for other in neighbors:
            pair = tuple(sorted((page["id"], other["id"])))
            if pair in seen:
                continue
            seen.add(pair)
            other_terms = tokens_by_id[other["id"]]
            overlap = len(terms & other_terms)
            similarity = overlap / len(terms | other_terms)
            if page["space_slug"] == other["space_slug"] and similarity >= 0.48:
                code = "duplicate_candidate"
                text = f"疑似重复页面：「{page['title']}」与「{other['title']}」（相似度 {int(similarity * 100)}%），建议合并归档"
            elif overlap >= 2 and contrary(
                f"{page['discipline_rule']} {page['summary']}",
                f"{other['discipline_rule']} {other['summary']}",
            ):
                code = "semantic_contradiction"
                text = f"潜在观点冲突：「{page['title']}」与「{other['title']}」存在相反纪律或结论，请核对"
            else:
                continue
            findings.append({
                "stage": "semantic", "code": code, "wiki_page_id": page["id"],
                "other_page_id": other["id"], "similarity": round(similarity, 2), "text": text,
            })
    return findings
def redirect_wikilinks(
    db: sqlite3.Connection,
    source_page: dict[str, Any],
    target_page: dict[str, Any],
    *,
    qualified_only: bool = False,
) -> int:
    """Rewrite explicit [[wikilink]] references pointing to source_page so they point to target_page."""
    from backend.knowledge import wiki

    src_ref = f"{source_page['space_slug']}/{source_page['slug']}".casefold()
    src_slug = str(source_page["slug"]).casefold()
    src_title = str(source_page.get("title") or "").casefold()
    dst_ref = f"{target_page['space_slug']}/{target_page['slug']}"
    dst_title = str(target_page.get("title") or target_page["slug"])

    def _replace(match: re.Match[str]) -> str:
        raw_target = match.group(1).strip()
        alias = match.group(2)
        norm = raw_target.removesuffix(".md").casefold()
        if norm == src_ref or (not qualified_only and norm in {src_slug, src_title}):
            label = alias.strip() if alias and alias.strip() else dst_title
            return f"[[{dst_ref}|{label}]]"
        return match.group(0)

    updated = 0
    rows = db.execute(
        """SELECT id, summary, conclusions, discipline_rule, conflict_note, timeline_json
           FROM wiki_pages WHERE id != ? AND edit_lock != 'manual_body'""",
        (int(source_page["id"]),),
    ).fetchall()
    for row in rows:
        changed = False
        fields: dict[str, str] = {}
        for col in ("summary", "conclusions", "discipline_rule", "conflict_note"):
            val = row[col] or ""
            new_val = _WIKILINK_RE.sub(_replace, val)
            if new_val != val:
                fields[col] = new_val
                changed = True
        try:
            timeline = json.loads(row["timeline_json"] or "[]")
        except (ValueError, TypeError):
            timeline = []
        tl_changed = False
        if isinstance(timeline, list):
            for entry in timeline:
                if not isinstance(entry, dict):
                    continue
                for key in ("text", "delta"):
                    if isinstance(entry.get(key), str):
                        new_text = _WIKILINK_RE.sub(_replace, entry[key])
                        if new_text != entry[key]:
                            entry[key] = new_text
                            tl_changed = True
        if tl_changed:
            fields["timeline_json"] = json.dumps(timeline, ensure_ascii=False)
            changed = True
        if changed:
            if "conclusions" in fields:
                fields["content_hash"] = wiki.digest(fields["conclusions"])
            sets = ", ".join(f"{k}=?" for k in fields)
            db.execute(f"UPDATE wiki_pages SET {sets} WHERE id=?", (*fields.values(), row["id"]))
            updated += 1
    return updated
