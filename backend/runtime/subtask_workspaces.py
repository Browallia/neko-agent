"""Bind ordinary code tasks to an isolated checkout across attempts.

Git runs outside the SQLite write lock. The private ownership record is never
part of the public task, a model response, or replaceable runner metadata.
"""

import json
import logging
from pathlib import Path

from fastapi import HTTPException

from backend.core import storage
from backend.runtime import resource_locks
from backend.runtime import task_workspace as git
from backend.runtime.adapters.base import RuntimeFailure
from backend.runtime.development import effective_workdir
from backend.runtime.step_summary import redact_sensitive

logger = logging.getLogger(__name__)


class WorkspaceFailure(RuntimeFailure):
    """Switching model cannot repair an invalid checkout."""


def delivery_guidance(task_mode: str | None, *, full_access: bool) -> str:
    """Describe checkout defaults without granting or overriding permissions."""
    if task_mode not in (None, "execute"):
        return "本轮只读核验交接工作树，不修改仓库文件、分支或共享 Git 配置。"
    if full_access:
        return ""
    return "默认在分配的工作树内修改和验证；任务明确授权其他交付步骤时，按授权和实际沙箱范围执行。"


def request(workdir, base_ref, mode, kind):
    if workdir is not None and (
        not isinstance(workdir, str) or not workdir.strip() or "\0" in workdir
    ):
        raise HTTPException(422, "请填写有效的工作目录")
    if mode != "execute":
        if base_ref is not None:
            raise HTTPException(422, "只有写入任务可以指定开发基线")
        return None
    if kind != "code" and base_ref is None:
        return None
    if workdir is None:
        workdir = effective_workdir(None)
    try:
        path = Path(workdir).expanduser()
        if not path.is_absolute():
            raise ValueError("请提供仓库根目录的绝对路径")
        return git.resolve_base(path, base_ref)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(
            422, f"无法确认开发基线。{redact_sensitive(str(exc), None)}"
        ) from exc


def shared_write_key(workdir, mode, spec):
    """Resolve an explicit shared checkout before the scheduler transaction."""
    # Omitted cwd is also used by ordinary, non-repository execute tasks. It
    # does not declare a Git destination, even if the runner's cwd is a repo.
    if workdir is None or spec or mode != "execute":
        return None
    try:
        path = Path(effective_workdir(workdir))
    except RuntimeFailure:
        return None  # The runner reports an invalid cwd without executing.
    try:
        if checkout := git.checkout_branch(path):
            return resource_locks.repo_key(*checkout)
    except (ValueError, OSError) as exc:
        raise HTTPException(422, "无法确认写入任务的 Git 工作区") from exc
    return None


def register(db, task_id, spec):
    if spec:
        db.execute(
            "INSERT INTO subtask_workspaces(subtask_id,repo,base_ref,base_sha) VALUES (?,?,?,?)",
            (task_id, *spec),
        )


def activate(task, on_ready):
    """Create only on first use, revalidate on every subsequent attempt."""
    tid, attempt = task["id"], task["attempt"]
    with storage.database() as db:
        spec = db.execute(
            "SELECT * FROM subtask_workspaces WHERE subtask_id=?", (tid,)
        ).fetchone()
    if not spec:
        # Old records remain readable. An explicit code write must never
        # resume in the source checkout when its isolation record is missing.
        if (task.get("task_mode") or "execute") == "execute" and task.get("task_kind") == "code":
            raise WorkspaceFailure("缺少原代码任务的独立工作区记录。请核对原有修改后重新派发。")
        return None
    recovered = False
    try:
        if spec["binding"] is None:
            # Close the claim -> executor gap without holding a SQLite write lock.
            from backend.runtime import dag

            if not dag.current_base(task):
                raise WorkspaceFailure(dag.BASE_CHANGED)
            binding = git.prepare(spec["repo"], tid, spec["base_sha"])
        else:
            binding = json.loads(spec["binding"])
        owner = task.get("workspace_owner_id") or tid
        if owner != tid:
            with storage.database() as db:
                original = db.execute("""SELECT w.binding FROM subtask_workspaces w JOIN subtasks s
                    ON s.id=w.subtask_id WHERE s.id=? AND s.owner=?""",
                    (owner, task["owner"])).fetchone()
            if not original or original[0] != spec["binding"]:
                raise ValueError("原工作树归属已变化")
        if not isinstance(binding, dict) or (
            binding.get("task_id"),
            binding.get("repo"),
            binding.get("base_sha"),
        ) != (owner, spec["repo"], spec["base_sha"]):
            raise ValueError("工作树与原任务不匹配")
        try:
            path = git.validate(binding)
        except git.WorkspaceMissing:
            if spec["binding"] is None:
                raise
            # Keep old refs and Git registrations intact: the checkout may have
            # been moved. Start fresh at the pinned commit, never in the source.
            binding = git.prepare(spec["repo"], tid, spec["base_sha"], replacement_attempt=attempt)
            path = git.validate(binding)
            recovered = True
    except (ValueError, OSError) as exc:
        detail = redact_sensitive(str(exc), None)
        raise WorkspaceFailure(f"无法使用此任务的工作树，已停止执行。{detail}") from exc

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        # Retain a newly allocated checkout even if the user cancelled during
        # Git preparation. Do not rebind an attempt that has been superseded.
        if recovered:
            reset = db.execute(
                """UPDATE subtasks SET workspace_owner_id=NULL, native_session_id=NULL,
                   resume_from_subtask_id=NULL, workdir=? WHERE id=? AND attempt=?""",
                (path, tid, attempt),
            )
            if reset.rowcount != 1:
                raise WorkspaceFailure("任务已停止或已重新派发")
        if spec["binding"] is None or recovered:
            saved = db.execute(
                """UPDATE subtask_workspaces SET binding=? WHERE subtask_id=? AND binding IS ?
                   AND repo=? AND base_sha=?""",
                (json.dumps(binding), tid, spec["binding"], spec["repo"], spec["base_sha"]),
            )
            if saved.rowcount != 1:
                raise WorkspaceFailure("任务的工作树归属已变化，请检查后重试")
        running = db.execute(
            """UPDATE subtasks SET workdir=? WHERE id=? AND attempt=? AND status='running' RETURNING id""",
            (path, tid, attempt),
        ).fetchone()
        if running:
            if recovered:
                task.update(workspace_owner_id=None, native_session_id=None, resume_from_subtask_id=None,
                            require_session=False, _budget_checkpoint=None, _workspace_rebuilt=True)
            db.execute(
                "UPDATE subtask_workspaces SET snapshot=NULL WHERE subtask_id=?", (tid,)
            )
            on_ready(db, task)
    if not running:
        raise WorkspaceFailure("任务已停止或已重新派发")
    task["workdir"] = path
    if recovered:
        logger.info("Rebuilt missing worktree for task %s, attempt %s", tid, attempt)
    return binding


def capture(binding: dict) -> dict | None:
    """Observe the checkout without changing the runner's outcome."""
    try:
        return git.snapshot(binding)
    except (ValueError, OSError) as exc:
        # Do not log Git output, paths or other potentially sensitive details.
        logger.info("Skipped worktree snapshot for owner task %s (%s)",
                    binding.get("task_id"), type(exc).__name__)
        return None


def attach(db, items):
    ids = [item["id"] for item in items]
    rows = db.execute(
        """SELECT * FROM subtask_workspaces WHERE binding IS NOT NULL
           AND subtask_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )
    by_id = {r["subtask_id"]: r for r in rows}
    for item in items:
        row = by_id.get(item["id"])
        if not row:
            continue
        try:
            binding = json.loads(row["binding"])
        except ValueError:
            continue
        if not isinstance(binding, dict) or not all(
            isinstance(binding.get(k), str) for k in ("repo", "path", "branch")
        ):
            continue
        view = {
            key: redact_sensitive(binding[key], None)
            for key in ("repo", "path", "branch")
        }
        view.update(
            base_ref=redact_sensitive(row["base_ref"], None), base_sha=row["base_sha"]
        )
        if row["snapshot"] and row["snapshot_attempt"] == item["attempt"]:
            snapshot = json.loads(row["snapshot"])
            view.update(
                head_sha=snapshot["head_sha"],
                dirty=snapshot["dirty"],
                changed_file_count=snapshot["changed_file_count"],
                changed_files=[
                    redact_sensitive(f, None) for f in snapshot["changed_files"]
                ],
            )
        item["workspace"] = view
