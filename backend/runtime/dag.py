"""Common task/wake node identities and transactional callback outbox."""

import json
import re
from hashlib import sha256
from pathlib import Path

from backend.agent import decisions
from backend.runtime import resource_locks, task_workspace
from backend.runtime.closeout import ANALYSIS_TASK_MODES

BASE_CHANGED = "基线变化，是否重新规划？"


def chain_key(root, body, rows, event):
    # Structured action wins; legacy free text retains distinct numbered plans.
    action = body.normalized_action or ("wake" if body.resource_key else None)
    if not action:
        action = re.sub(
            r"[\s，。！、,.!]|请|继续|然后|完成后", "", body.instruction.casefold()
        )
        for pattern, canonical in [
            (r"汇总|总结|汇报|报告|summary|summari[sz]e", "report"),
            (r"核查|核验|验证|检查|verify", "verify"),
        ]:
            action = re.sub(pattern, canonical, action)
    # Legacy managed worktrees can still carry their source branch's lock label.
    resources = {r["resource_key"] for r in rows if r["resource_key"] and not r["base_sha"]}
    key = body.resource_key or (next(iter(resources)) if len(resources) == 1 else None)
    bases = {r["base_sha"] for r in rows if r["base_sha"]}
    base = body.desired_base_sha or (next(iter(bases)) if len(bases) == 1 else None)
    scope = event or (
        None
        if body.normalized_action or body.resource_key
        else [(r["id"], r["attempt"]) for r in rows]
    )
    digest = sha256(
        json.dumps([root, action, key, base, scope, body.trigger_mode]).encode()
    ).hexdigest()
    return digest, key, base


def edges(db, plan_id, downstream, ids, policy):
    db.executemany(
        "INSERT OR IGNORE INTO plan_edges VALUES (?,?,?,?)",
        [(plan_id, f"task:{tid}", downstream, policy) for tid in ids],
    )


def bind_task(db, row, workspace, ids=(), *, shared_key=None):
    tid = row["id"]
    plan = db.execute(
        "SELECT id FROM continuation_plans WHERE message_id=?", (row["message_id"],)
    ).fetchone()
    # Standalone task roots use a disjoint namespace until joined to a wake node.
    pid = plan[0] if plan else -tid
    node = f"task:{tid}"
    db.execute(
        "UPDATE subtasks SET plan_id=?,node_key=?,resource_key=?,base_sha=? WHERE id=?",
        (pid, node, shared_key, workspace[2] if workspace else None, tid),
    )
    edges(
        db,
        pid,
        node,
        ids,
        "all_done" if row["on_dep_fail"] == "continue" else "all_succeeded",
    )


def claim_task(db, task, source):
    key = None
    if task["task_mode"] not in ANALYSIS_TASK_MODES:
        if workspace := source or (task if task["base_sha"] else None):
            # Multiple downstream writers can share a checkout. Lock only
            # that checkout, never its pinned source branch.
            key = f"worktree:{workspace['workspace_owner_id'] or workspace['id']}"
        else:
            key = task["resource_key"]
    return claim_node(db, f"task:{task['id']}", key)


def claim_node(db, owner, *resources):
    """Apply the same readiness fence to worker and main-chat nodes.

    Legacy JSON still supplies failure handling and delivery semantics; v5
    edges also catch dependencies retried after the plan became ready.
    """
    waiting = db.execute(
        """SELECT 1 FROM plan_edges e JOIN subtasks t
        ON t.id=CAST(substr(e.upstream_node_id,6) AS INTEGER)
        WHERE e.downstream_node_id=? AND t.status IN
        ('running','queued','waiting_approval','paused_budget') LIMIT 1""",
        (owner,),
    ).fetchone()
    if waiting:
        return "waiting_deps"
    if resource_locks.acquire(db, owner, *resources):
        return "waiting_resource"
    return "running"


def recovery_mode(row):
    from backend.runtime.adapters.base import READ_ONLY_TASK_MODES

    if row["native_session_id"]:
        return "resume"
    if (
        row["recovery_mode"] == "claimed"
        or row["local_analysis"]
        or row["task_mode"] in READ_ONLY_TASK_MODES
        or row["task_mode"] == "research"
    ):
        return "safe_replay"
    return "unknown"


def current_base(task):
    from backend.core import storage

    if not task.get("base_sha"):
        return True
    with storage.database() as db:
        spec = db.execute(
            "SELECT repo,base_ref,base_sha FROM subtask_workspaces WHERE subtask_id=?",
            (task["id"],),
        ).fetchone()
    if spec is None:
        # activate() owns the missing-binding error, before any runner starts.
        return None
    try:
        return bool(
            spec["base_sha"] == task["base_sha"]
            and task_workspace.resolve_base(Path(spec["repo"]), spec["base_ref"])
            == tuple(spec)
        )
    except (OSError, ValueError, RuntimeError):
        return False


def wake_base_drift(plan):
    """Observe bound prerequisite refs, independent of the plan's lock label."""
    from backend.core import storage
    from backend.safety.secret_detector import redact_secrets

    with storage.database() as db:
        specs = db.execute(
            """SELECT w.repo,w.base_ref,w.base_sha,MIN(w.subtask_id) AS task_id
               FROM subtask_workspaces w JOIN subtasks t ON t.id=w.subtask_id
               WHERE t.base_sha IS NOT NULL AND t.id IN (SELECT value FROM json_each(?))
               GROUP BY w.repo,w.base_ref,w.base_sha ORDER BY task_id""",
            (plan["wait_for_subtask_ids"],),
        ).fetchall()
    drift = []
    desired = plan["desired_base_sha"]
    for spec in specs:
        try:
            _, _, current = task_workspace.resolve_base(Path(spec["repo"]), spec["base_ref"])
        except (OSError, ValueError, RuntimeError):
            current = None  # A deleted or unreadable ref is not a wake failure.
        if current != spec["base_sha"] or (desired and current != desired):
            item = {"subtask_id": spec["task_id"], "base_ref": redact_secrets(spec["base_ref"]),
                    "old_sha": spec["base_sha"], "current_sha": current}
            if desired and desired != spec["base_sha"]:
                item["desired_sha"] = desired
            drift.append(item)
    return drift


def replan_card(key):
    return decisions.normalize_decision(
        {
            "intent": "replan",
            "question": BASE_CHANGED,
            **({"resource_key": key} if key else {}),
            "options": [
                {"label": "重新规划", "action_id": "replan"},
                {"label": "取消", "action_id": "cancel"},
            ],
        }
    )[0]


def reserve_callback(db, row, stamp):
    key = f"callback:{row['id']}:{row['attempt']}"
    db.execute(
        """INSERT INTO delivery_outbox(task_id,attempt,terminal_revision,kind,dedupe_key,created_at)
        VALUES(?,?,1,'callback',?,?) ON CONFLICT(dedupe_key) DO NOTHING""",
        (row["id"], row["attempt"], key, stamp),
    )
    return db.execute(
        "SELECT id,message_id FROM delivery_outbox WHERE dedupe_key=?", (key,)
    ).fetchone()
