"""User-facing milestones and a compact trace, backed by retained subtask steps."""

import re
from datetime import datetime

from backend.core.storage import database
from backend.runtime.step_summary import _compact_one_line, redact_sensitive

KIND = "milestone"
_MILESTONE_PHASES = {"commentary", "intermediate"}
_RETAINED_MILESTONES = 40
_TRACE_KINDS = {"command", "file_read", "file_edit", "search", "web", "mcp", "patch"}


def milestone_text(phase, text, workdir=None):
    if not isinstance(phase, str) or phase not in _MILESTONE_PHASES or not isinstance(text, str):
        return ""
    clean = redact_sensitive(text, workdir)
    clean = re.sub(r"```[\s\S]*?(?:```|\Z)", "", clean).strip()
    if re.match(r'^(?:\{|\[\s*[\[{"])', clean) or clean == "[已隐藏]":
        return ""
    return clean


def record(tid, attempt, text, *, stamp):
    with database() as db:
        task = db.execute(
            "SELECT workdir FROM subtasks WHERE id=? AND attempt=? AND status IN ('running','waiting_approval')",
            (tid, attempt),
        ).fetchone()
        if not task or not (clean := milestone_text("commentary", text, task["workdir"])):
            return
        first, _, rest = clean.partition("\n")
        # Keep a short heading and an optional body without repeating the heading.
        heading, *body = re.split(r"(?<=[。！？!?])|(?<=\.)\s+", first, maxsplit=1)
        heading = heading.strip().strip("#*` ")
        detail = _compact_one_line(" ".join([*body, rest]), 360)
        summary = _compact_one_line(heading)
        if not summary:
            return
        inserted = db.execute(
            """INSERT INTO subtask_steps(subtask_id,attempt,created_at,updated_at,kind,status,title,detail)
               SELECT id,attempt,?,?,?,'done',?,? FROM subtasks
               WHERE id=? AND attempt=? AND status IN ('running','waiting_approval')
               AND NOT EXISTS (
                   SELECT 1 FROM (SELECT title,detail FROM subtask_steps WHERE subtask_id=?
                   AND attempt=? AND kind=? ORDER BY id DESC LIMIT 1) WHERE title=? AND detail=?
               )""",
            (stamp, stamp, KIND, summary, detail, tid, attempt, tid, attempt, KIND, summary, detail),
        )
        if not inserted.rowcount:
            return
        db.execute(
            """DELETE FROM subtask_steps WHERE subtask_id=? AND kind=? AND id IN (
                   SELECT id FROM subtask_steps WHERE subtask_id=? AND kind=? ORDER BY id DESC LIMIT -1 OFFSET ?
               )""",
            (tid, KIND, tid, KIND, _RETAINED_MILESTONES),
        )
        db.notify("subtask_progress", tid)


def _elapsed(start, end):
    try:
        return max(0, round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000))
    except (ValueError, TypeError):
        return None


def projection(steps, attempt, started_at):
    milestones, trace, operations = [], [], []
    for step in steps:
        if step["attempt"] != attempt:
            continue
        kind = step["kind"]
        if kind == KIND and step["title"]:
            milestone = {
                "id": step["seq"], "summary": step["title"], "detail": step["detail"] or "",
                "elapsed_ms": _elapsed(started_at, step["created_at"]),
                "created_at": step["created_at"],
            }
            milestones.append(milestone)
            if operations:
                trace.append({"id": operations[0]["id"], "summary": milestone["summary"], "operations": operations})
                operations = []
        elif kind in _TRACE_KINDS and (title := step["title"] or step["detail"]):
            operations.append({
                "id": step["seq"], "kind": kind, "label": _compact_one_line(title),
                "failed": step["step_status"] == "failed", "running": step["step_status"] == "running",
                "duration_ms": step["duration_ms"],
            })
    if operations:
        trace.append({"id": operations[0]["id"], "summary": None, "operations": operations})
    return {
        "latest_milestone": milestones[-1]["summary"] if milestones else None,
        "milestones": milestones,
        "execution_trace": trace,
    }
