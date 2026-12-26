"""Bounded lexical queries shared by quick search and mention suggestions."""

import re
import sqlite3
from itertools import chain

from backend.core import retrieval
from backend.knowledge import skills, topics, wiki_engine
from backend.runtime import subtasks
from backend.safety.secret_detector import redact_secrets

GROUPS = ("messages", "topics", "wiki", "subtasks", "skills")
RECOMMENDED = {"topics": 4, "wiki": 4, "subtasks": 3}
MESSAGE_FILTER = "m.system_record=0 AND m.morning_briefing IS NULL"


def plain(value, limit):
    return " ".join(redact_secrets(value or "").split())[:limit]


def _item(kind, id_, title, fields, q, **meta):
    # Highlight the final, redacted plain text; offsets are Unicode code points.
    needle = re.compile(re.escape(q), re.IGNORECASE) if q else None
    candidates = [" ".join(redact_secrets(value).split()) for value in fields if value]
    snippet = next((text for text in candidates if needle and needle.search(text)), "")
    if not snippet:
        snippet = next(iter(candidates), "")
    elif (match := needle.search(snippet)) and match.end() > 220:
        snippet = "…" + snippet[max(0, match.start() - 22) :]
    snippet = snippet[:220]
    return {
        "kind": kind,
        "id": str(id_),
        "label": plain(title, 100),
        "snippet": snippet,
        "highlights": [[m.start(), m.end()] for m in needle.finditer(snippet)]
        if needle
        else [],
        **meta,
    }


def topic_rows(db, q, limit, *, active_only=False):
    return db.execute(
        """SELECT t.*, s.name AS space_name FROM space_topics t JOIN spaces s ON s.slug=t.space_slug
           WHERE s.archived=0 AND t.status!='archived' AND (NOT :active OR t.status='active')
           AND (:q='' OR instr(lower(t.title),lower(:q)) OR instr(lower(t.summary),lower(:q))
                      OR instr(lower(t.progress),lower(:q)) OR instr(lower(t.conclusion),lower(:q)))
           ORDER BY t.pinned DESC, t.last_activity_at DESC, t.id DESC LIMIT :limit""",
        {"q": q, "limit": limit, "active": int(active_only)},
    )


def wiki_rows(db, q, limit, *, semantic=False):
    if q:
        return wiki_engine.search_wiki(
            db, q, limit=limit, expand_links=False, semantic=semantic
        )
    return db.execute(
        "SELECT * FROM wiki_pages ORDER BY pinned DESC,updated_at DESC,id DESC LIMIT ?",
        (limit,),
    )


def skill_rows(db, q, limit):
    q = q.casefold()
    return [
        s
        for s in skills.list_skills(include_plugins=True, db=db)
        if s["enabled"]
        and any(q in s[key].casefold() for key in ("title", "slug", "trigger"))
    ][:limit]


def _safe_messages(rows):
    return [dict(row) for row in rows if topics.safe_turn(row)]


def _match_messages(db, sql, params):
    try:
        return _safe_messages(db.execute(sql, params))
    except sqlite3.OperationalError:
        # A rejected MATCH must not prevent other indexes or groups from responding.
        return []


def _messages(db, q, limit, *, semantic):
    columns = "m.id,m.domain,m.content,m.reply,m.created_at,m.filed,m.quoted_text,m.tool_calls"
    pools = []
    expr = retrieval.fts_query(q)
    if expr:
        pools.append(
            _match_messages(
                db,
                f"""SELECT {columns}
            FROM message_fts JOIN messages m ON m.id=message_fts.rowid
            WHERE message_fts MATCH ? AND {MESSAGE_FILTER}
            ORDER BY bm25(message_fts,2.0,1.0),m.id DESC LIMIT ?""",
                (expr, limit * 4),
            )
        )
    if len(q) >= 3:
        pools.append(
            _match_messages(
                db,
                f"""SELECT {columns}
            FROM search JOIN messages m ON m.id=search.rowid
            WHERE search MATCH ? AND {MESSAGE_FILTER}
            ORDER BY m.id DESC LIMIT ?""",
                ('"' + q.replace('"', '""') + '"', limit * 4),
            )
        )
    # Trigram MATCH needs three characters. Bound single-character/symbol fallback
    # to recent rows rather than scanning the full conversation on every keystroke.
    if not any(pools) and (len(q) <= 2 or not expr):
        pools.append(
            _safe_messages(
                db.execute(
                    f"""SELECT {columns} FROM
            (SELECT * FROM messages ORDER BY id DESC LIMIT 1000) m WHERE {MESSAGE_FILTER}
            AND (instr(lower(m.content),lower(?)) OR instr(lower(m.reply),lower(?)))
            ORDER BY m.id DESC LIMIT ?""",
                    (q, q, limit * 4),
                )
            )
        )
    if semantic:
        from backend.core import embeddings

        vector_ids = [
            item["id"]
            for item in embeddings.search(
                db, "message", q, domain=None, limit=limit * 4
            )
        ]
        if vector_ids:
            slots = ",".join("?" for _ in vector_ids)
            by_id = {
                row["id"]: row
                for row in _safe_messages(
                    db.execute(
                        f"SELECT {columns} FROM messages m WHERE {MESSAGE_FILTER} AND m.id IN ({slots})",
                        vector_ids,
                    )
                )
            }
            pools.append([by_id[mid] for mid in vector_ids if mid in by_id])
    return [
        _item(
            "message",
            r["id"],
            r["content"] or "聊天记录",
            (r["content"], r["reply"]),
            q,
            space_slug=r["domain"],
            created_at=r["created_at"],
            filed=bool(r["filed"]),
        )
        for r in retrieval.fuse(pools, timestamp="created_at", limit=limit)
    ]


def _tasks(db, q, limit):
    rows = db.execute(
        """SELECT id,title,status,progress,error,workdir,created_at FROM subtasks
           WHERE :q='' OR instr(lower(title),lower(:q)) OR instr(lower(progress),lower(:q))
                       OR instr(lower(error),lower(:q))
           ORDER BY CASE WHEN :q='' AND status IN ('queued','running') THEN 0 ELSE 1 END,
                    coalesce(last_activity_at,created_at) DESC,id DESC LIMIT :limit""",
        {"q": q, "limit": limit},
    )
    for row in rows:
        item = subtasks._redact_subtask_item(dict(row))
        yield _item(
            "subtask",
            item["id"],
            item["title"],
            (item["progress"], item["error"], item["title"]),
            q,
            status=item["status"],
            created_at=item["created_at"],
        )


def search(db, q, scope, limit, *, semantic=False):
    result = {}
    for group in GROUPS if scope == "all" else (scope,):
        size = limit if q else min(limit, RECOMMENDED.get(group, 0))
        items = []
        if size and group == "messages":
            items = _messages(db, q, size, semantic=semantic)
        elif size and group == "topics":
            items = [
                _item(
                    "topic",
                    r["id"],
                    r["title"],
                    (r["summary"], r["progress"], r["conclusion"], r["title"]),
                    q,
                    space_slug=r["space_slug"],
                    status=r["status"],
                    updated_at=r["last_activity_at"],
                )
                for r in topic_rows(db, q, size, active_only=not q)
            ]
        elif size and group == "wiki":
            items = [
                _item(
                    "wiki",
                    r["id"],
                    r["title"],
                    (r["summary"], r["conclusions"], r["discipline_rule"], r["title"]),
                    q,
                    space_slug=r["space_slug"],
                    updated_at=r["updated_at"],
                )
                for r in wiki_rows(db, q, size, semantic=semantic)
            ]
        elif size and group == "subtasks":
            items = list(_tasks(db, q, size))
        elif size and group == "skills":
            items = [
                _item(
                    "skill",
                    s["slug"],
                    s["title"],
                    (s["trigger"], s["title"], s["slug"]),
                    q,
                )
                for s in skill_rows(db, q, size)
            ]
        result[group] = items
    return result


def suggestions(db, q, kind, limit):
    labels = {"active": "进行中", "paused": "已暂停", "done": "已完成"}
    groups = {}
    if kind in ("all", "topic"):
        groups["topic"] = [
            {
                "kind": "topic",
                "id": str(r["id"]),
                "label": plain(r["title"], 80),
                "subtitle": f"{plain(r['space_name'], 60)} · {labels[r['status']]}",
                "space_slug": r["space_slug"],
            }
            for r in topic_rows(db, q, limit)
        ]
    if kind in ("all", "wiki"):
        groups["wiki"] = [
            {
                "kind": "wiki",
                "id": str(r["id"]),
                "label": plain(r["title"], 80),
                "subtitle": "工程笔记",
                "space_slug": r["space_slug"],
            }
            for r in wiki_rows(db, q, limit if q else min(6, limit))
        ]
    if kind in ("all", "skill"):
        groups["skill"] = [
            {
                "kind": "skill",
                "id": s["slug"],
                "label": plain(s["title"], 80),
                "subtitle": f"技能 · {plain(s['trigger'], 80)}",
            }
            for s in skill_rows(db, q, limit)
        ]
    # Interleave so one large source cannot crowd out the other types.
    return list(
        chain.from_iterable(
            (items[index] for items in groups.values() if index < len(items))
            for index in range(limit)
        )
    )[:limit]
