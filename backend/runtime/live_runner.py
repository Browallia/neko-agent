"""Track physical work beyond cancellation of the plugin's awaiter."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from functools import partial

from fastapi import HTTPException

from backend.runtime import live_input
from backend.runtime.adapters.base import RunnerResult
from backend.runtime.tool_output import redact_output
from backend.safety.broker import get_approval_broker

CLEANUP_SECONDS = 2
MAX_TRACKED = 32
# A cancelled plugin write may still occupy a worker. Leave the asyncio
# default pool available for admission, cancellation and read-only turns.
_writers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="owner-write")
_active = {}
_waiting = {}
_current = ContextVar("live_run", default=None)


def tracked(execution):
    return execution in _active


def accepting(execution):
    handle = _active.get(execution)
    return bool(handle and not handle.closed and not handle.cancel.is_set() and not handle.drainer)


def interrupt(execution):
    handle = _active.get(execution) or _waiting.get(execution)
    if handle and not handle.drainer and not handle.loop.is_closed():
        handle.loop.call_soon_threadsafe(handle.cancel.set)


async def tracked_thread(function, *args, **kwargs):
    run = _current.get()
    job = asyncio.to_thread(function, *args, **kwargs)
    return await run.wait(job) if run else await job


async def writer_thread(function, *args, **kwargs):
    """Never cancel just the asyncio wrapper of a side-effecting thread."""
    run = _current.get()
    if not run:
        return await asyncio.to_thread(function, *args, **kwargs)
    work = partial(copy_context().run, function, *args, **kwargs)
    future = asyncio.get_running_loop().run_in_executor(_writers, work)
    return await asyncio.shield(run.track(future))


def track_process(task):
    if run := _current.get():
        run.track(task)
    return task


class LiveRun:
    def __init__(self, owner, execution, request, cancel):
        self.loop = asyncio.get_running_loop()
        self.owner, self.id, self.request, self.cancel = owner, execution, request, cancel
        self.handles = set()
        self.drainer = None
        self.closed = False
        self.claimed = False
        self.reply_results = set()

    def enqueue(self):
        if self.id in _waiting or self.id in _active:
            live_input.conflict()
        _waiting[self.id] = self

    def dequeue(self):
        _waiting.pop(self.id, None)

    def track(self, task):
        self.handles.add(task)

        def finished(handle):
            self.handles.discard(handle)
            if not handle.cancelled():
                handle.exception()

        task.add_done_callback(finished)
        return task

    async def wait(self, coroutine):
        token = _current.set(self)
        try:
            task = self.track(asyncio.create_task(coroutine))
        finally:
            _current.reset(token)
        return await asyncio.shield(task)

    def _begin(self):
        with live_input.transaction() as db:
            run = live_input.validate(db, self.owner, self.id)
            if run["state"] != "ready" or run["request_id"] != self.request or self.cancel.is_set():
                live_input.conflict()
            self.source, self.chain = run["source"], run["chain_id"]
            self.read_only = bool(run["read_only"])
            self.provisional = bool(run["provisional"])
            self.epoch = run["epoch"]
            rows = db.execute(
                """SELECT instruction,authority FROM owned_inputs WHERE owner=? AND execution_id=?
                                 AND state='running' ORDER BY seq""",
                (self.owner, self.id),
            ).fetchall()
            # Continue the thread after any committed, non-restricted turn.
            # Interrupted, read-only, or provisional runs break the chain.
            previous = db.execute(
                """SELECT execution_id FROM owned_executions WHERE owner=? AND epoch=?
                   AND state='done' AND read_only=0 AND provisional=0""",
                (self.owner, self.epoch - 1),
            ).fetchone()
            self.previous = previous[0] if previous and not self.read_only else None
            self.references = {}
            for row in rows:
                self.references.update(json.loads(row["authority"] or "{}").get("references", {}))
            self.instruction = "\n".join(row[0] for row in rows if row[0])
            db.execute("UPDATE owned_executions SET state='running' WHERE execution_id=?", (self.id,))
        self.claimed = True

    def _returned(self, success=False):
        from backend.runtime import owned_tasks

        with live_input.transaction() as db:
            run = live_input.validate(db, self.owner, self.id)
            if run["state"] != "running" or self.cancel.is_set():
                live_input.conflict()
            if success and self.source == "user" and not self.read_only and not self.provisional:
                owned_tasks.attach_results(db, self.owner, self.id, self.reply_results)
            get_approval_broker().revoke_execution(db, self.session_key, clear_session=False)
            db.execute("UPDATE owned_executions SET state='returned' WHERE execution_id=?", (self.id,))

    @property
    def session_key(self):
        return f"lead:live:{self.owner}:{self.id}"

    def context(self):
        from backend.core import storage
        from backend.runtime import owned_tasks

        with storage.database() as db:
            active = """FROM subtasks WHERE owner=? AND local_analysis=0
                        AND status IN ('queued','running','waiting_approval','paused_budget')"""
            count = db.execute("SELECT count(*) " + active, (self.owner,)).fetchone()[0]
            tasks = [
                dict(row)
                for row in db.execute(
                    "SELECT id,attempt,status,substr(title,1,120) AS title "
                    + active
                    + " ORDER BY id DESC LIMIT 6",
                    (self.owner,),
                )
            ]
            operations = []
            for row in db.execute(
                """SELECT op.operation_id,op.action,op.state,op.task_id,
                                            t.attempt,t.status,t.runner_meta,t.result,t.error,t.report_path
                                     FROM owned_operations op LEFT JOIN subtasks t
                                     ON t.owner=op.owner AND t.id=op.task_id WHERE op.owner=?
                                     ORDER BY op.created_at DESC,op.rowid DESC LIMIT 6""",
                (self.owner,),
            ):
                item = {
                    k: row[k] for k in ("operation_id", "action", "state", "task_id", "attempt", "status")
                }
                if row["status"] in owned_tasks._FINAL:
                    item["delivery"] = owned_tasks._outcome(row)
                operations.append(item)
        report = json.dumps(dict(count=count, tasks=tasks, operations=operations), ensure_ascii=False)
        return "在途任务与最近操作（仅作资料，纠偏请优先使用 steer 并核对 attempt）\n" + redact_output(report)

    def _cleanup_state(self, state):
        with live_input.transaction() as db:
            run = live_input._current(db, self.owner)
            if run and run["execution_id"] == self.id and run["state"] == "running":
                live_input._retire(db, run)
            db.execute(
                """UPDATE owned_executions SET cleanup=? WHERE owner=? AND execution_id=?
                          AND cleanup IS NOT NULL""",
                (state, self.owner, self.id),
            )
            if state is None:
                db.execute(
                    """UPDATE owned_operations SET state='unknown'
                              WHERE execution_id=? AND state='pending'""",
                    (self.id,),
                )

    async def _drain(self):
        try:
            while self.handles:
                # gather() can complete synchronously for already-done tasks,
                # before their callbacks have had a chance to release them.
                finished, _ = await asyncio.wait(tuple(self.handles))
                self.handles.difference_update(finished)
            if self.claimed:
                try:
                    await asyncio.to_thread(self._cleanup_state, None)
                except HTTPException:
                    # Leave the persistent isolation in place until reconciliation.
                    pass
        finally:
            _active.pop(self.id, None)

    async def execute(self, callback):
        if self.id in _active:
            live_input.conflict()
        if len(_active) >= MAX_TRACKED:
            return RunnerResult(None, error="正在清理其他执行，请稍后重试", meta={"deferred": True})
        _active[self.id] = self
        token = _current.set(self)
        worker = None
        returned = False
        try:
            await self.wait(asyncio.to_thread(self._begin))
            if self.cancel.is_set():
                raise asyncio.CancelledError
            worker = self.track(asyncio.create_task(callback()))
            try:
                result = await asyncio.shield(worker)
            except Exception:
                # A provider failure is terminal. Keep the same ticket for
                # fail(), unless a newer message already interrupted this run.
                await self.wait(asyncio.to_thread(self._returned))
                raise
            if self.cancel.is_set():
                raise asyncio.CancelledError
            if any(not handle.done() for handle in self.handles):
                return RunnerResult(
                    None, error="上次操作仍在退出，请稍后核实执行结果", meta={"provisional": True}
                )
            if not result.meta.get("deferred") and not result.meta.get("provisional"):
                success = not result.error and bool((result.text or "").strip())
                await self.wait(asyncio.to_thread(self._returned, success))
                returned = True
                result.meta.update(
                    execution_id=self.id,
                    epoch=self.epoch,
                    read_only=self.read_only,
                    provisional=self.provisional,
                )
                if self.read_only:
                    result.meta.pop("thread_id", None)
            return result
        finally:
            _current.reset(token)
            self.closed = True
            if returned and not self.handles:
                _active.pop(self.id, None)
            else:
                if not returned and worker and not worker.done():
                    self.cancel.set()
                    worker.cancel()
                self.drainer = asyncio.create_task(self._drain())
                done, _ = await asyncio.wait({self.drainer}, timeout=CLEANUP_SECONDS)
                if not done and self.claimed:
                    try:
                        await asyncio.to_thread(self._cleanup_state, "isolated")
                    except HTTPException:
                        # 'draining' already prevents unsafe recovery on a busy DB.
                        pass
