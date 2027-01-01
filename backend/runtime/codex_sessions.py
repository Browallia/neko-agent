"""Local native thread metadata, requested explicitly by a workbench user."""

import sqlite3
from contextlib import closing
from uuid import UUID

from backend.safety.secret_detector import redact_secrets


def choices(home, query, workdirs, offset, preview):
    path = home / "state_5.sqlite"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError
    filters = ["archived=0"]
    args = []
    if preview:
        filters.append("id=?")
        args.append(str(UUID(preview)))
    else:
        if query := query.strip().lower()[:160]:
            filters.append("(instr(lower(title),?) OR instr(lower(cwd),?))")
            args += [query, query]
        if workdirs:
            filters.append("cwd IN (" + ",".join("?" for _ in workdirs) + ")")
            args.extend(workdirs)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        if "agent_role" in cols:
            filters.append("agent_role IS NULL")
        if "source" in cols:
            filters.append("source NOT LIKE '%subagent%'")
        rows = db.execute(
            "SELECT id,title,cwd,updated_at FROM threads WHERE " + " AND ".join(filters)
            + " ORDER BY updated_at DESC,id DESC LIMIT 21 OFFSET ?", (*args, max(0, offset)),
        ).fetchall()
    items = []
    for sid, title, cwd, updated in rows[:20]:
        try:
            if str(UUID(sid)) != sid:
                continue
        except (ValueError, TypeError):
            continue
        items.append(dict(id=sid, title=redact_secrets(title or "")[:140],
                          workdir=redact_secrets(cwd or "")[:500], updated_at=updated))
    return {"items": items, "next_offset": offset + 20 if len(rows) > 20 else None}
