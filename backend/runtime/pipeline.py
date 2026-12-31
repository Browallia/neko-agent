"""Carry checkout and native session lineage across explicit worker/wake edges."""

import json
import re
from pathlib import Path

# Batch traversal keeps drawer hydration independent of chain depth. A budget
# key or shared directory alone is not proof of a handoff.
_CHAIN = """WITH RECURSIVE chain(root,id) AS (
    SELECT value,value FROM json_each(?)
    UNION
    SELECT c.root,d.value FROM chain c JOIN subtasks s ON s.id=c.id
    JOIN json_each(CASE WHEN json_valid(s.depends_on_json) THEN s.depends_on_json END) d
    WHERE s.owner='main' AND s.local_analysis=0 AND d.type='integer' AND d.value<s.id
    UNION
    SELECT c.root,d.value FROM chain c JOIN subtasks s ON s.id=c.id
    JOIN continuation_plans p ON p.message_id=s.message_id
    JOIN json_each(p.wait_for_subtask_ids) d
    WHERE s.owner='main' AND s.local_analysis=0 AND d.type='integer' AND d.value<s.id
) """


def prior_in_plan(db, message_id):
    """Sequential dispatches in one wake may have no explicit depends_on edge.

    Freeze the previous delivery at dispatch, never link parallel queued siblings.
    """
    row = db.execute(
        """SELECT s.id FROM continuation_plans p JOIN subtasks s
           ON s.plan_id=p.id AND s.message_id=p.message_id
           WHERE p.message_id=? AND s.owner='main' AND s.local_analysis=0 AND s.status='done'
           ORDER BY s.finished_at DESC,s.id DESC LIMIT 1""",
        (message_id,),
    ).fetchone()
    return [row[0]] if row else []


def requested_workspace(db, message_id, dependencies):
    """Pin an omitted repo before enqueue, including code → queued review → code."""
    ids = list(dependencies)
    ids.extend(
        row[0]
        for row in db.execute(
            """SELECT d.value FROM continuation_plans p JOIN json_each(p.wait_for_subtask_ids) d
           WHERE p.message_id=? AND d.type='integer'""",
            (message_id,),
        )
    )
    if not ids:
        return None
    specs = db.execute(
        _CHAIN
        + """
        SELECT DISTINCT w.repo,w.base_ref,w.base_sha FROM chain c
        JOIN subtasks s ON s.id=c.id JOIN subtask_workspaces w ON w.subtask_id=s.id
        WHERE s.owner='main' AND s.local_analysis=0 LIMIT 2""",
        (json.dumps(ids),),
    ).fetchall()
    return tuple(specs[0]) if len(specs) == 1 else None


def ancestors(db, task):
    return db.execute(
        _CHAIN
        + """
        SELECT s.id,s.task_mode,s.target_provider,s.target_model,s.native_session_id,
               CASE WHEN json_valid(s.runner_meta) THEN coalesce(json_extract(s.runner_meta,'$.resolved_model'),
                   json_extract(s.runner_meta,'$.model')) END AS resolved_model,
               s.workdir,s.workspace_owner_id,w.repo,w.base_ref,w.base_sha,w.binding
        FROM chain c JOIN subtasks s ON c.id=s.id
        LEFT JOIN subtask_workspaces w ON w.subtask_id=s.id
        WHERE s.id<>c.root AND s.owner='main' AND s.local_analysis=0 AND s.status='done'
        ORDER BY s.finished_at DESC,s.id DESC""",
        (json.dumps([task["id"]]),),
    ).fetchall()


def hydrate(db, turns):
    """Add upstream context without changing frozen receipts or callback suppression."""
    from backend.runtime.subtasks import continuation_task_item

    roots = {}
    for turn in turns:
        ids = [
            item["id"]
            for item in (turn.get("continuation_meta") or {}).get("subtasks", [])
        ]
        if tid := turn.get("callback_subtask_id"):
            ids.append(tid)
        for tid in ids:
            roots.setdefault(tid, []).append(turn)
    if not roots:
        return
    rows = db.execute(
        _CHAIN
        + """
        SELECT c.root,s.* FROM chain c JOIN subtasks s ON s.id=c.id
        WHERE s.owner='main' AND s.local_analysis=0 AND (c.root<>c.id OR EXISTS
        (SELECT 1 FROM chain a WHERE a.root=c.id AND a.id<>c.id)) ORDER BY s.id""",
        (json.dumps(list(roots)),),
    )
    items = {}
    for row in rows:
        tid = row["id"]
        if tid not in items:
            items[tid] = continuation_task_item(row)
        for turn in roots[row["root"]]:
            turn.setdefault("pipeline_nodes", {})[tid] = items[tid]


def _canonical(path):
    if path is None:
        return None
    try:
        return str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def effective_model(provider, model):
    """Unknown defaults must never match solely because they share an alias."""
    if model != "default":
        return model
    from backend.core import config
    from backend.runtime import codex_catalog, dsh_catalog
    from backend.runtime.provider_registry import registry

    if provider == "codex":
        model = codex_catalog.resolve_default(model)
    elif provider == "claude":
        model = config.CLAUDE_DEFAULT_MODEL
    elif provider == "dsh":
        model = dsh_catalog.choices()[0]
    elif provider == "agy":
        model = config.AGY_DEFAULT_MODEL
    elif descriptor := registry.get_descriptor(provider):
        model = descriptor.default_model
    return model if model and model != "default" else None


def checkout(db, task, history):
    if task["workspace_owner_id"]:
        return None
    spec = db.execute(
        "SELECT * FROM subtask_workspaces WHERE subtask_id=?", (task["id"],)
    ).fetchone()
    if spec and spec["binding"]:
        return None
    workdir = _canonical(task["workdir"])
    matches = {}
    for row in history:
        if not row["binding"]:
            continue
        if workdir not in (None, row["repo"], row["workdir"]):
            continue
        if task["task_mode"] == "execute" and not spec and task["resource_key"] and workdir == row["repo"]:
            # An explicit shared-checkout write must not be redirected to a
            # dependency's private checkout.
            continue
        if (
            spec
            and spec["repo"] != row["workdir"]
            and any(spec[key] != row[key] for key in ("repo", "base_ref", "base_sha"))
        ):
            continue
        matches.setdefault(row["workspace_owner_id"] or row["id"], row)
    # Fan-in across different checkouts must not silently pick a winner.
    return next(iter(matches.values())) if len(matches) == 1 else None


def inherit(db, task, source):
    db.execute(
        """INSERT INTO subtask_workspaces(subtask_id,repo,base_ref,base_sha,binding)
                  VALUES(?,?,?,?,?) ON CONFLICT(subtask_id) DO UPDATE SET
                  repo=excluded.repo,base_ref=excluded.base_ref,base_sha=excluded.base_sha,
                  binding=excluded.binding WHERE binding IS NULL""",
        (
            task["id"],
            source["repo"],
            source["base_ref"],
            source["base_sha"],
            source["binding"],
        ),
    )
    return db.execute(
        """UPDATE subtasks SET workspace_owner_id=?,resource_key=NULL,base_sha=?,workdir=?
                         WHERE id=? RETURNING *""",
        (
            source["workspace_owner_id"] or source["id"],
            source["base_sha"],
            source["workdir"],
            task["id"],
        ),
    ).fetchone()


def resume(db, task, history):
    if task["fresh_session"] or task["native_session_id"] or not task["target_model"]:
        return
    model = effective_model(task["target_provider"], task["target_model"])
    # NULL records a request to use the default, not the cwd used by that run.
    # Do not resolve historical NULL against today's configuration to match an
    # explicit path; default-to-default is the existing continuation contract.
    workdir = _canonical(task["workdir"])
    if not model or workdir is False:
        return
    for row in history:
        prior = (
            row["resolved_model"]
            if row["target_model"] == "default"
            else row["target_model"]
        )
        if prior != model or _canonical(row["workdir"]) != workdir:
            continue
        if any(
            row[key] != task[key]
            for key in (
                "target_provider",
                "task_mode",
                "base_sha",
            )
        ):
            continue
        if (
            row["binding"]
            and (row["workspace_owner_id"] or row["id"]) != task["workspace_owner_id"]
        ):
            continue
        sid = row["native_session_id"]
        if not isinstance(sid, str) or not re.fullmatch(
            r"[\w][\w.:-]{0,511}", sid, re.ASCII
        ):
            continue
        # Never fork a live session or reuse it after it moved to another branch.
        if db.execute(
            """SELECT 1 FROM subtasks WHERE target_provider=? AND native_session_id=?
                        AND (status IN ('running','waiting_approval','queued','paused_budget') OR id>?)""",
            (row["target_provider"], sid, row["id"]),
        ).fetchone():
            return
        db.execute(
            "UPDATE subtasks SET resume_from_subtask_id=?,native_session_id=? WHERE id=?",
            (row["id"], sid, task["id"]),
        )
        return
