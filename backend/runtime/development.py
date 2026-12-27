"""Host-only developer environment for explicitly enrolled local directories."""

import json
import os
from pathlib import Path

from backend.core import i18n, storage
from backend.runtime.adapters.base import RuntimeFailure


def _identity(workdir):
    if not os.getenv("NEKO_SUBTASK_DEV_ROOTS") or not workdir or not Path(workdir).is_absolute():
        return None
    try:
        path = Path(workdir).resolve(strict=True)
        if not path.is_dir() or path in (Path(path.anchor), Path.home().resolve()):
            return None
        for entry in os.getenv("NEKO_SUBTASK_DEV_ROOTS", "").split(os.pathsep):
            # Exact roots, never grant the entire subtree or follow a replaced symlink.
            if entry == str(path) and entry == entry.strip():
                stat = path.stat()
                return [str(path), stat.st_dev, stat.st_ino]
    except (OSError, RuntimeError, ValueError):
        return None


def bind(db, row):
    """Bind once, before any retry, takeover, or executor selection change."""
    if row["task_kind"] != "code" or row["task_mode"] != "execute":
        return
    root = _identity(row["workdir"])
    if not root:
        return
    direct = db.execute(
        """SELECT 1 FROM messages m WHERE id=? AND system_record=0 AND callback_subtask_id IS NULL
           AND morning_briefing IS NULL AND coalesce(capture_source,'')=''
           AND context_kind IN ('chat','subtask_receipt')
           AND NOT EXISTS (SELECT 1 FROM continuation_plans WHERE message_id=m.id)""",
        (row["message_id"],),
    ).fetchone()
    db.execute("UPDATE subtasks SET retry_context=? WHERE id=?",
               (json.dumps({"development_root": root, "direct": bool(direct)}), row["id"]))


def prepare(task, context):
    """Recheck the original grant, independently of the current execution checkout."""
    root = context.get("development_root")
    if root is None:
        if _identity(task.get("workdir")):
            task["_restricted"] = True
        return
    if (isinstance(root, list) and len(root) == 3 and isinstance(root[0], str)
            and task.get("task_kind") == "code" and task.get("task_mode") == "execute"
            and root == _identity(root[0])
            and (task.get("_isolated_checkout") is True or root == _identity(task.get("workdir")))):
        # _isolated_checkout may only be set by a host that verified task ownership.
        # Never point an isolated worker back at its source directory.
        if not task.get("_isolated_checkout"):
            task["workdir"] = root[0]
        if context.get("direct") is True:
            task["_development"] = True
        else:
            task["_restricted"] = True
        return
    with storage.database() as db:
        raise RuntimeFailure(i18n.ui_text(db, "subtask.directory_changed"))


def environment(env: dict[str, str], enabled: bool) -> dict[str, str]:
    """Only extend the adapter's already-filtered environment. No login shell."""
    if not enabled:
        return env
    paths = [p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]
    for entry in os.getenv("NEKO_SUBTASK_PATH", "").split(os.pathsep):
        if os.path.isabs(entry) and os.path.isdir(entry):
            paths.append(entry)
    for name in ("JAVA_HOME", "GOROOT", "CARGO_HOME", "VOLTA_HOME"):
        value = os.getenv(name, "")
        if os.path.isabs(value) and os.path.isdir(os.path.join(value, "bin")):
            paths.append(os.path.join(value, "bin"))
    for path in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if os.path.isdir(path):
            paths.append(path)
    return {**env, "PATH": os.pathsep.join(dict.fromkeys(paths)), "GIT_TERMINAL_PROMPT": "0"}
