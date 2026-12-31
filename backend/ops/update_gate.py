"""Boot and request gates shared between an update worker and server_runner."""

import time
from pathlib import Path

from backend.ops import server_runtime as runtime

TRANSACTION = "update_transaction.json"


def transaction(path):
    try:
        return runtime.read_json(path / TRANSACTION)
    except FileNotFoundError:
        return {}


def wait_to_boot(path, root):
    deadline = time.monotonic() + 120
    while transaction(path).get("boot_blocked"):
        if time.monotonic() >= deadline:
            raise RuntimeError("update cutover requires recovery; run updater status")
        time.sleep(0.2)
    state = transaction(path)
    if state.get("withhold") and state.get("deploy_mode") == "release_slot":
        active = Path(state["root"]).parent.parent / "current"
        if active.resolve() != root.resolve():
            raise RuntimeError("restart was launched from a stale Release slot")


def withheld(path):
    return bool(transaction(path).get("withhold"))


# Preserve the controller's wire statuses for older clients and helpers.
PHASES = {
    "scheduled": "CHANGE_PENDING",
    "restart_pending": "CHANGE_PENDING",
    "draining": "CHECKPOINT_WAIT",
    "stopping": "SWITCHING",
    "starting": "SWITCHING",
    "verifying": "VERIFYING",
    "verified": "VERIFIED",
    "rolling_back": "ROLLING_BACK",
    "rolled_back": "FAILED",
    "failed": "FAILED",
    "cancelled": "IDLE",
    "deferred_busy": "IDLE",
}


def change_lock(path, identity, *, seconds=0, repo=None, worker=None, proposal=None, pending=False):
    """Shared with the DAG. restart.lock remains authoritative across DB restores."""
    import sqlite3
    from contextlib import closing

    from backend.runtime import resource_locks

    database = path.parent / "agent.sqlite3"
    if not database.is_file():
        if worker is not None:
            raise ValueError("worker restart requires user approval")
        return
    with (
        closing(
            sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=1)
        ) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='resource_locks'"
        ).fetchone():
            if worker is not None:
                raise ValueError("worker restart requires user approval")
            return
        owner = "change:" + identity
        if not seconds:
            db.execute("DELETE FROM resource_locks WHERE owner=?", (owner,))
            return
        if worker is not None:
            # A model-supplied intent or option label is never a grant.
            if not db.execute(
                """UPDATE approved_changes SET expires_at=0 WHERE proposal_id=? AND task_id=?
                AND expires_at>unixepoch() RETURNING proposal_id""",
                (proposal, worker),
            ).fetchone():
                raise ValueError("worker restart requires user approval")
        # restart.lock serializes helpers while the confirming chat finishes.
        # Never take its lock away: the final checkpoint must acquire both keys.
        if pending and db.execute("""SELECT 1 FROM resource_locks WHERE resource_key='deploy:neko-agent'
                                    AND owner GLOB 'chat:*'""").fetchone():
            return
        keys = ["deploy:neko-agent"]
        if repo:
            keys.append(resource_locks.repo_key(Path(repo).resolve(), "main"))
        if resource_locks.acquire(
            db, owner, *keys, expires_at=int(time.time() + seconds)
        ):
            raise ValueError("another change owns the deployment resource")


def pause_at_checkpoint(path, restart_id):
    """Hold new claims only. Never interrupt an in-flight write or block chat."""
    import os

    fd = runtime.lock_file(path / "restart-control.lock")
    try:
        state = runtime.read_json(path / "restart_status.json")
        if state.get("id") != restart_id or state["status"] not in (
            "scheduled",
            "restart_pending",
        ):
            raise ValueError("restart is not waiting")
        runtime.write_json(
            path / "checkpoint.json", {"id": restart_id, "until": time.time() + 60}
        )
    finally:
        os.close(fd)


def paused(path):
    try:
        marker = runtime.read_json(path / "checkpoint.json")
        state = runtime.read_json(path / "restart_status.json")
        return (
            marker["until"] > time.time()
            and state["id"] == marker["id"]
            and state["status"] in ("scheduled", "restart_pending", "draining")
            and not (path / f"cancel-restart-{state['id']}").exists()
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
