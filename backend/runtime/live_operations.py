"""Host-created, transactionally recorded work units, independent of model call IDs."""

import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID, uuid5

from backend.runtime import live_input
from backend.safety.secret_detector import redact_secret_fields

current = ContextVar("live_operation", default=None)


def _digest(value):
    return live_input.digest(json.dumps(value, sort_keys=True, ensure_ascii=False))


def _identity(action, args):
    fields = dict(args)
    if action == "dispatch_subtask":
        fields.pop("title", None)
        prompt = " ".join(fields["prompt"].split())
        fields["prompt"] = prompt
        mode = fields.get("task_mode", "execute")
        fields["task_mode"] = mode
        unit = [mode, fields["workdir"], prompt]
    elif action == "schedule_continuation":
        unit = sorted(set(fields["wait_for_subtask_ids"]))
    elif action in ("cancel_subtask", "send_subtask_message"):
        unit = [fields["subtask_id"], fields["expected_attempt"], fields.get("message")]
    else:
        # Successive edits of the same document have different revisions.
        # A retry of the same content in an interrupted chain reuses its receipt.
        unit = fields
    return _digest(unit), _digest(fields)


class Operation:
    def __init__(self, lead, action, args):
        self._lead = lead
        self.owner = lead.owner
        self.execution_id = lead.live.id
        self.chain = lead.live.chain
        self.action = action
        self.unit, self.fingerprint = _identity(action, args)
        self.operation_id = str(uuid5(UUID(self.chain), action + ":" + self.unit))

    def check(self, db):
        self._lead.check()
        live_input.validate(db, self.owner, self.execution_id, write=True)

    def reserve(self, db):
        self.check(db)
        prior = db.execute(
            "SELECT * FROM owned_operations WHERE owner=? AND operation_id=?", (self.owner, self.operation_id)
        ).fetchone()
        if prior:
            if prior["state"] != "done" or prior["fingerprint"] != self.fingerprint:
                live_input.conflict("已有相关操作，请核实结果或调整原任务")
            result = json.loads(prior["result"])
            if result.get("reviewed") is True:
                live_input.conflict("这次操作已由用户核对，请先查看当前状态，不要重复执行")
            return result
        if db.execute(
            "SELECT 1 FROM owned_operations WHERE owner=? AND state='pending'", (self.owner,)
        ).fetchone():
            live_input.conflict("另一个操作仍在执行，请先核实结果")
        if self.action == "dispatch_subtask":
            busy = db.execute(
                """SELECT t.id FROM owned_operations op JOIN subtasks t
                                 ON t.owner=op.owner AND t.id=op.task_id
                                 WHERE op.owner=? AND op.action=? AND op.unit=?
                                 AND t.status IN ('queued','running','waiting_approval','paused_budget') LIMIT 1""",
                (self.owner, self.action, self.unit),
            ).fetchone()
            if busy:
                live_input.conflict(f"任务 #{busy[0]} 仍在执行，请向原任务补充要求")
        db.execute(
            """INSERT INTO owned_operations(operation_id,owner,chain_id,execution_id,action,unit,
                      fingerprint,state) VALUES(?,?,?,?,?,?,?,'pending')""",
            (
                self.operation_id,
                self.owner,
                self.chain,
                self.execution_id,
                self.action,
                self.unit,
                self.fingerprint,
            ),
        )
        return None

    def complete(self, db, result, *, task_id=None):
        self.check(db)
        db.execute(
            """UPDATE owned_operations SET state='done',result=?,task_id=?
                      WHERE operation_id=? AND state='pending'""",
            (json.dumps(redact_secret_fields(result)), task_id, self.operation_id),
        )

    @contextmanager
    def commit(self):
        """Plugin must commit its local durable write and receipt inside this scope."""
        with live_input.transaction() as db:
            self.check(db)
            if not db.execute(
                """SELECT 1 FROM owned_operations WHERE operation_id=?
                                 AND execution_id=? AND state='pending'""",
                (self.operation_id, self.execution_id),
            ).fetchone():
                live_input.conflict()
            yield self.operation_id

    def _prepare(self):
        with live_input.transaction() as db:
            return self.reserve(db)

    def _record(self, result):
        # A lost response is not proof of failure. Only record a known
        # outcome here, even if cancellation has since revoked the caller.
        with live_input.transaction() as db:
            db.execute(
                """UPDATE owned_operations SET state=?,result=? WHERE operation_id=?
                          AND state IN ('pending','unknown')""",
                (
                    "done" if result is not None else "unknown",
                    json.dumps(redact_secret_fields(result)) if result is not None else None,
                    self.operation_id,
                ),
            )

    async def invoke(self, callback):
        prior = await asyncio.to_thread(self._prepare)
        if prior is not None:
            return prior
        token = current.set(self)
        result = None
        try:
            self._lead.check()
            result = await callback()
            return result
        finally:
            current.reset(token)
            await asyncio.to_thread(self._record, result)
