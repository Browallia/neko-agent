"""Track external inputs across worker attempts without trusting runner output metadata."""

import asyncio
import json
from contextlib import aclosing

from backend.agent import taint_policy
from backend.core import storage
from backend.runtime.web_routing import prepare_turn, stream_with_web

_FIELDS = ("taint_checked", "taint_sources")


def _parent_is_tainted(db, parents):
    # Steered child messages can have their own sources, while the active turn
    # records most sources on the merged reply anchor. Check both.
    ids = {mid for mid in parents if type(mid) is int and mid > 0}
    return bool(storage.turn_taint_sources(db, *ids, *(storage.reply_anchor(db, mid) for mid in ids)))


def seed(db, owner, mode, *parents):
    meta = {"taint_checked": False, "taint_sources": []}
    if owner != "main":
        taint_policy.record_subtask_taint(meta, "task:external_owner")
    if mode == "research":
        taint_policy.record_subtask_taint(meta, "task:research")
    if _parent_is_tainted(db, parents):
        taint_policy.record_subtask_taint(meta, "task:parent_context")
    return meta


def retained(row):
    meta = taint_policy.subtask_meta(row)
    return {key: meta[key] for key in _FIELDS if key in meta}


def begin(db, task):
    meta = taint_policy.subtask_meta(task)
    sources = meta.get("taint_sources")
    inherited = sources if isinstance(sources, list) else ["task:unknown_history"]
    initial = seed(db, task["owner"], task["task_mode"], task["message_id"], task.get("anchor_message_id"))
    for source in inherited:
        taint_policy.record_subtask_taint(initial, source)
    if task["attempt"] > 1 and meta.get("taint_checked") is not True and task.get("native_session_id"):
        taint_policy.record_subtask_taint(initial, "task:unknown_history")
    try:
        dependencies = json.loads(task.get("depends_on_json") or "[]")
    except (ValueError, TypeError):
        dependencies = None
    # A legacy malformed dependency list does not prevent recovery, but it
    # cannot establish that the recovered result has a clean provenance chain.
    valid = isinstance(dependencies, list) and all(
        type(tid) is int and 0 < tid <= 2**63 - 1 for tid in dependencies
    )
    if not valid or any(taint_policy.subtask_is_externally_tainted(row) for row in db.execute(
        """SELECT owner,task_mode,runner_meta FROM subtasks WHERE id=? OR id IN (
               SELECT value FROM json_each(?))""",
        (task.get("resume_from_subtask_id"), json.dumps(dependencies)),
    )):
        taint_policy.record_subtask_taint(initial, "task:upstream_context")
    meta.update(initial)
    db.execute("UPDATE subtasks SET runner_meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), task["id"]))


def record(task, source):
    """Persist immediately; a pause, cancelled attempt or process restart may reuse its context."""
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT runner_meta FROM subtasks WHERE id=? AND attempt=?
                           AND status IN ('running','waiting_approval')""", (task["id"], task["attempt"])).fetchone()
        if row:
            meta = taint_policy.subtask_meta(row)
            if source not in meta.get("taint_sources", []):
                taint_policy.record_subtask_taint(meta, source)
                db.execute("UPDATE subtasks SET runner_meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), task["id"]))


def record_parent(db, meta, *parents):
    if _parent_is_tainted(db, parents):
        if "taint_sources" not in meta:
            taint_policy.record_subtask_taint(meta, "task:unknown_history")
        taint_policy.record_subtask_taint(meta, "task:parent_context")


def complete(meta, *, observed):
    meta["taint_checked"] = observed and isinstance(meta.get("taint_sources"), list)


async def note(task, source):
    if source and task.get("_track_provenance"):
        await asyncio.to_thread(record, task, source)


async def stream(task, adapter, turn, settings, cancel, *, run=None, prepare=prepare_turn):
    async def observed(request, stop):
        if taint_policy.opaque_native_web(adapter, request.web_backend):
            await note(task, taint_policy.OPAQUE_WEB)
        external_mcp = getattr(adapter, "external_mcp_configured", None)
        if task.get("_track_provenance") and external_mcp and not request.auxiliary and external_mcp(request.workdir):
            await note(task, "native:external_mcp_available")
        async with aclosing((run or adapter.stream)(request, stop)) as events:
            async for event in events:
                if event.kind == "step" and isinstance(event.value, dict):
                    await note(task, taint_policy.native_step_source(
                        event.value, event.meta, command_may_network=event.meta.get("command_may_network", True),
                    ))
                yield event

    async with aclosing(stream_with_web(adapter, turn, settings, cancel, prepare=prepare, run=observed)) as events:
        async for event in events:
            yield event
