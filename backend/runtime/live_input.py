"""Durable inbox and fencing for opt-in project owners.

The plugin owns message bodies and its reply transaction. Control operations
are synchronous, short and always take the host writer *before* a plugin writer.
Never await a tool, process or network operation under either writer.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from uuid import UUID, uuid4

from fastapi import HTTPException

from backend.core import storage
from backend.runtime import session_input
from backend.safety.secret_detector import redact_secrets

ACTIVE = "('ready','running','returned')"
OPEN = "('prepared','queued','buffered','running')"
FOREGROUND = ("user", "decision", "neko")
digest = session_input._fingerprint


def migrated(owner):
    with storage.database() as db:
        return bool(db.execute("SELECT 1 FROM owned_sessions WHERE owner=? AND live=1", (owner,)).fetchone())


def conflict(reason="项目状态已改变，请刷新后重试"):
    raise HTTPException(409, reason)


@contextmanager
def transaction():
    try:
        with storage.database() as db:
            # Some system SQLite builds multiply the busy timeout while
            # upgrading locks. Bound the acquisition itself by monotonic time.
            db.execute("PRAGMA busy_timeout=0")
            deadline = time.monotonic() + 0.075
            while True:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if (
                        code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.003)
            yield db
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise HTTPException(503, "项目正忙，请用原请求编号重试") from exc
        raise


def _id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("请使用标准格式的请求编号")
    return value


def _text(text):
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        raise ValueError("请输入有效消息")
    value = redact_secrets(text.strip())
    if len(value.encode()) > 16384:
        raise ValueError("单条消息不能超过 16 KB")
    return value


def _input(db, owner, request):
    return db.execute(
        "SELECT * FROM owned_inputs WHERE owner=? AND request_id=?", (owner, request)
    ).fetchone()


def _current(db, owner):
    return db.execute(
        f"SELECT * FROM owned_executions WHERE owner=? AND state IN {ACTIVE}", (owner,)
    ).fetchone()


def _task(db, owner, delivery):
    row = db.execute(
        """SELECT payload FROM owned_outbox WHERE owner=? AND delivery_id=?
           AND attempts>0 AND status IN ('ready','queued','running')""",
        (owner, delivery),
    ).fetchone()
    if not row:
        conflict("任务投递已失效")
    payload = json.loads(row[0])
    items = payload["items"]
    if not items or payload["delivery_id"] != delivery:
        conflict("任务投递内容不匹配")
    scopes = []
    for item in items:
        task = db.execute(
            """SELECT t.status,c.response FROM subtasks t LEFT JOIN owned_calls c
               ON c.owner=t.owner AND c.request_id=t.dispatch_key
               WHERE t.owner=? AND t.id=? AND t.attempt=? AND t.local_analysis=0""",
            (owner, item["id"], item["attempt"]),
        ).fetchone()
        if (
            not task
            or task["status"] not in ("done", "failed", "cancelled", "paused_budget")
            or (task["status"] == "paused_budget") != (item["status"] == "paused_budget")
        ):
            conflict("任务已重新执行")
        inst = json.loads(task["response"] or "{}").get("instruction")
        if inst and inst not in scopes:
            scopes.append(inst)
    return digest(row[0]), "\n".join(scopes) if scopes else None


def _followup(db, owner, ref):
    if ref is None:
        return None
    if not session_input.valid_ref(ref):
        conflict("关注编号无效")
    row = db.execute(
        "SELECT response FROM owned_calls WHERE owner=? AND request_id=?", (owner, "event:" + ref)
    ).fetchone()
    if not row or not row[0]:
        conflict("关注授权已撤销")
    return json.loads(row[0])["instruction"]


def _verify(db, row):
    owner, source = row["owner"], row["source"]
    auth = json.loads(row["authority"])
    if source == "task":
        payload, instruction = _task(db, owner, row["request_id"])
        if payload != auth["payload"] or instruction != row["instruction"]:
            conflict("任务交办已改变")
    elif source == "forge":
        if _followup(db, owner, auth["ref"]) != row["instruction"]:
            conflict("关注范围已改变")
    elif source == "neko":
        original = next(storage.iter_trusted_user_utterances(db, message_id=auth["ref"]), None)
        if not original or _text(original["content"]) != row["instruction"]:
            conflict("原交办已失效")


def validate(db, owner, execution_id, *, write=False):
    from backend.runtime.live_runner import accepting

    run = _current(db, owner)
    if not run or run["execution_id"] != execution_id:
        conflict("本次执行已失效")
    state = db.execute("SELECT * FROM owned_sessions WHERE owner=?", (owner,)).fetchone()
    if state["epoch"] != run["epoch"] or state["paused"]:
        conflict()
    if write and (
        not accepting(execution_id)
        or run["read_only"]
        or run["state"] != "running"
        or state["processed"] < state["latest"]
        or db.execute("SELECT 1 FROM owned_operations WHERE owner=? AND state='unknown'", (owner,)).fetchone()
    ):
        conflict("请先处理最新要求")
    _verify(db, _input(db, owner, run["request_id"]))
    return run


def approval_current(db, session_key):
    if not session_key.startswith("lead:live:"):
        return True
    _, _, owner, execution = session_key.split(":", 3)
    try:
        validate(db, owner, execution, write=True)
    except HTTPException:
        return False
    return True


def _retire(db, run, state="interrupted", *, reason=None):
    from backend.runtime.live_runner import interrupt
    from backend.safety.broker import get_approval_broker

    owner, execution = run["owner"], run["execution_id"]
    cleanup = "draining" if run["state"] == "running" else None
    db.execute(
        "UPDATE owned_executions SET state=?,cleanup=? WHERE execution_id=?", (state, cleanup, execution)
    )
    db.execute(
        "UPDATE owned_inputs SET state=?,reason=? WHERE owner=? AND execution_id=? AND state='running'",
        ("queued" if state == "interrupted" else state, reason, owner, execution),
    )
    get_approval_broker().revoke_execution(db, f"lead:live:{owner}:{execution}", clear_session=state != "done")
    if cleanup or run["state"] == "ready":
        db.after_commit(lambda: interrupt(execution))


def revoke_inputs(db, owner, source, ref):
    rows = db.execute(
        f"""SELECT request_id,execution_id FROM owned_inputs
                          WHERE owner=? AND source=? AND state IN {OPEN} AND authority->>'ref'=?""",
        (owner, source, ref),
    ).fetchall()
    for row in rows:
        run = _current(db, owner)
        if run and run["execution_id"] == row["execution_id"]:
            _retire(db, run, "revoked", reason="授权已失效")
        db.execute(
            "UPDATE owned_inputs SET state='revoked',reason='授权已失效' WHERE owner=? AND request_id=?",
            (owner, row["request_id"]),
        )


def _receipt(row):
    return {
        k: row[k] for k in ("request_id", "source", "state", "seq", "message_id", "execution_id", "reason")
    }


def _batch(db, owner):
    rows = db.execute(
        """SELECT * FROM owned_inputs WHERE owner=? AND state='queued'
           ORDER BY CASE source WHEN 'user' THEN 0 WHEN 'decision' THEN 1 WHEN 'neko' THEN 2 ELSE 3 END,seq
           LIMIT 9""",
        (owner,),
    ).fetchall()
    batch, size = [], 0
    for row in rows:
        if batch and (row["source"] != "user" or batch[0]["source"] != "user"):
            break
        size += row["bytes"]
        if len(batch) == 8 or size > 16384:
            return batch, True
        batch.append(row)
    return batch, False


def _recover_operations(db, owner, execution):
    # Task effects and receipts normally commit together. A matching dispatch
    # key, owner and argument fingerprint also prove a pre-existing dispatch.
    db.execute(
        """UPDATE owned_operations SET state='unknown'
           WHERE owner=? AND execution_id=? AND state='pending'""", (owner, execution),
    )
    db.execute(
        """UPDATE owned_operations AS op SET state='done',task_id=t.id,
                  result=json_object('subtask_id',t.id)
           FROM subtasks t JOIN owned_calls c ON c.owner=t.owner AND c.request_id=t.dispatch_key
           WHERE op.owner=? AND op.execution_id=? AND op.state='unknown'
             AND op.action='dispatch_subtask' AND t.local_analysis=0 AND t.owner=op.owner
             AND t.dispatch_key=op.operation_id AND c.fingerprint=op.fingerprint""",
        (owner, execution),
    )


def _blocked(db, owner):
    return bool(
        db.execute(
            "SELECT 1 FROM owned_executions WHERE owner=? AND cleanup IS NOT NULL LIMIT 1", (owner,)
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM owned_operations WHERE owner=? AND state IN ('pending','unknown') LIMIT 1",
            (owner,),
        ).fetchone()
    )


class LiveSession:
    """Only a trusted plugin can acknowledge its own durable local commits."""

    def __init__(self, access, subject):
        self._access = access
        self._subject = subject

    @property
    def owner(self):
        if self._access.caller_owner():
            raise PermissionError("当前不能控制项目会话")
        return self._access.owner(self._subject)

    def prepare(self, request_id, text, *, event_keys=None, followup_id=None):
        """Reserve one lower-case UUID in its verified ingress context.

        A decision retry may return the original request_id. Use it for
        storage and confirm. For Forge, "overlap" means no reservation:
        verify existing local receipts, then reserve just the unseen keys.
        """
        owner, request_id, text = self.owner, _id(request_id), _text(text)
        legacy = self._access.generation.owner_locks.get(owner)
        if legacy is not None and legacy.locked():
            conflict("请等待旧版会话结束后再启用即时输入")
        source, fields, ref = session_input.origin(self._access.generation.package, owner, request_id)
        if source != "forge" and (event_keys is not None or followup_id is not None):
            raise PermissionError("只有关注事件可以携带关注授权")
        if source in FOREGROUND:
            keys = {
                "decision": ("choice",),
                "neko": ("message", "text", "content", "instruction"),
                "user": ("message", "text", "content"),
            }[source]
            if (
                str(fields.get("request_id", request_id)).lower() != request_id
                or source == "user"
                and ("request_id" not in fields or sum(k in fields for k in keys) != 1)
                or source == "neko"
                and fields.get("project_id", self._subject) != self._subject
                or not any(isinstance(fields.get(k), str) and _text(fields[k]) == text for k in keys)
            ):
                raise PermissionError("消息内容与原请求不一致")
        elif source == "task":
            if request_id != ref:
                raise PermissionError("任务投递编号不一致")
        elif source == "forge":
            if (
                not isinstance(event_keys, list)
                or not event_keys
                or len(event_keys) > 256
                or any(not isinstance(k, str) or not k or len(k) > 512 for k in event_keys)
                or len(set(event_keys)) != len(event_keys)
                or not isinstance(ref.get("delivery_id"), str)
                or not ref["delivery_id"]
                or ref.get("followup_id") != followup_id
                or not isinstance(ref.get("event_keys"), list)
                or not all(key in ref["event_keys"] for key in event_keys)
            ):
                raise PermissionError("关注事件与原投递不一致")
            delivery_id = ref["delivery_id"]
            ref = followup_id
        else:
            raise PermissionError("无法核实消息来源")
        auth = {"ref": ref}
        if source == "forge":
            auth.update(delivery_id=delivery_id, event_keys=event_keys)
        with transaction() as db:
            prior = _input(db, owner, request_id)
            if not prior and source == "decision":
                prior = db.execute(
                    """SELECT * FROM owned_inputs WHERE owner=? AND source='decision'
                                      AND authority=?""",
                    (owner, json.dumps(auth)),
                ).fetchone()
            if prior:
                previous = json.loads(prior["authority"])
                if (
                    prior["source"] != source
                    or prior["fingerprint"] != digest(text)
                    or any(previous.get(k) != v for k, v in auth.items())
                ):
                    conflict("请求编号已用于其他消息")
                return _receipt(prior)
            db.execute(
                """INSERT INTO owned_sessions(owner) VALUES(?)
                          ON CONFLICT(owner) DO UPDATE SET live=1""",
                (owner,),
            )
            if db.execute("SELECT paused FROM owned_sessions WHERE owner=?", (owner,)).fetchone()[0]:
                conflict("项目已暂停")
            instruction = text
            generation = self._access.generation
            if source == "user" and session_input.direct_editor(generation.package, self._subject, text):
                auth["references"] = session_input.references(generation, self._subject, text)
            if source == "neko":
                original = next(storage.iter_trusted_user_utterances(db, message_id=ref), None)
                if not original:
                    raise PermissionError("缺少可信的主会话交办")
                instruction = _text(original["content"])
            elif source == "task":
                auth["payload"], instruction = _task(db, owner, request_id)
            elif source == "forge":
                instruction = _followup(db, owner, followup_id)
                seen = db.execute(
                    """SELECT event_key,request_id FROM owned_event_keys WHERE owner=?
                                     AND event_key IN (SELECT value FROM json_each(?))""",
                    (owner, json.dumps(event_keys)),
                ).fetchall()
                if seen:
                    return {
                        "state": "overlap",
                        "existing": dict(seen),
                        "unseen": [k for k in event_keys if k not in dict(seen)],
                    }
                db.executemany(
                    "INSERT INTO owned_event_keys VALUES(?,?,?)",
                    [(owner, key, request_id) for key in event_keys],
                )
            chain = None
            if source == "user":
                chain = db.execute(
                    f"""SELECT chain_id FROM owned_inputs WHERE owner=? AND source='user'
                                       AND state IN {OPEN} LIMIT 1""",
                    (owner,),
                ).fetchone()
            if not db.execute(
                """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                                 VALUES(?,?,?,'',unixepoch())""",
                (owner, "input:" + request_id, digest(text)),
            ).rowcount:
                conflict("该请求已由其他协议处理")
            db.execute(
                """INSERT INTO owned_inputs(owner,request_id,source,fingerprint,bytes,authority,
                          instruction,chain_id,state) VALUES(?,?,?,?,?,?,?,?,'prepared')""",
                (
                    owner,
                    request_id,
                    source,
                    digest(text),
                    len(text.encode()),
                    json.dumps(auth),
                    instruction,
                    chain[0] if chain else uuid4().hex,
                ),
            )
            run = _current(db, owner)
            if run and (
                source == "user"
                or source == "decision"
                and run["source"] == "neko"
                or source in FOREGROUND
                and run["source"] not in FOREGROUND
            ):
                _retire(db, run)
            return _receipt(_input(db, owner, request_id))

    def confirm(self, request_id, *, seq, message_id):
        """Pass the positive per-project sequence and stable message ID after commit."""
        owner = self.owner
        if (
            type(seq) is not int
            or not 0 < seq < 2**63
            or not isinstance(message_id, (str, int))
            or not str(message_id)
        ):
            raise ValueError("缺少已保存消息的序号和编号")
        with transaction() as db:
            row = _input(db, owner, _id(request_id))
            if not row:
                conflict("请先核实消息来源")
            if row["state"] != "prepared":
                if row["seq"] != seq or row["message_id"] != str(message_id):
                    conflict("消息回执不匹配")
                return _receipt(row)
            _verify(db, row)
            if not db.execute(
                """UPDATE OR IGNORE owned_inputs SET seq=?,message_id=?,state='queued'
                                 WHERE owner=? AND request_id=?""",
                (seq, str(message_id), owner, request_id),
            ).rowcount:
                conflict("消息序号或编号重复")
            if row["source"] == "user":
                db.execute("UPDATE owned_sessions SET latest=max(latest,?) WHERE owner=?", (seq, owner))
            return _receipt(_input(db, owner, request_id))

    def reject(self, request_id):
        """Only after the plugin has established its local insert did not commit."""
        owner = self.owner
        with transaction() as db:
            if not db.execute(
                """DELETE FROM owned_inputs WHERE owner=? AND request_id=? AND state='prepared'""",
                (owner, _id(request_id)),
            ).rowcount:
                conflict("该消息不能撤回")
            db.execute("DELETE FROM owned_event_keys WHERE owner=? AND request_id=?", (owner, request_id))
            db.execute(
                "DELETE FROM owned_calls WHERE owner=? AND request_id=?", (owner, "input:" + request_id)
            )

    def receipt(self, request_id):
        with storage.database() as db:
            row = _input(db, self.owner, _id(request_id))
            return _receipt(row) if row else None

    def status(self):
        owner = self.owner
        with storage.database() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM owned_sessions WHERE owner=?", (owner,)).fetchone()
            run = _current(db, owner)
            return dict(
                epoch=row["epoch"] if row else 0,
                paused=bool(row and row["paused"]),
                latest=row["latest"] if row else 0,
                processed=row["processed"] if row else 0,
                current=dict(run) if run else None,
                restricted=_blocked(db, owner),
                cleanup=[
                    dict(r)
                    for r in db.execute(
                        "SELECT execution_id,cleanup FROM owned_executions WHERE owner=? AND cleanup IS NOT NULL",
                        (owner,),
                    )
                ],
                pending=[
                    _receipt(r)
                    for r in db.execute(
                        "SELECT * FROM owned_inputs WHERE owner=? AND state='prepared' LIMIT 64", (owner,)
                    )
                ],
                uncertain=[
                    dict(r)
                    for r in db.execute(
                        """SELECT op.operation_id,op.action,op.execution_id,op.state,i.message_id
                               FROM owned_operations op
                               LEFT JOIN owned_executions e ON e.owner=op.owner AND e.execution_id=op.execution_id
                               LEFT JOIN owned_inputs i ON i.owner=op.owner AND i.request_id=e.request_id
                               WHERE op.owner=? AND op.state IN ('unknown','pending') LIMIT 64""",
                        (owner,),
                    )
                ],
            )

    def next_batch(self):
        with storage.database() as db:
            return [_receipt(r) for r in _batch(db, self.owner)[0]]

    def start(self, inputs):
        """Match next_batch in order with [{request_id, text}], then repeat while more.

        At most eight records and 16 KiB per verification. The final ticket
        includes previously buffered IDs. A restricted ticket is preview-only:
        release it without committing a reply or binding a native session.
        """
        owner = self.owner
        with transaction() as db:
            state = db.execute("SELECT * FROM owned_sessions WHERE owner=?", (owner,)).fetchone()
            if not state or not state["live"] or state["paused"] or _current(db, owner):
                conflict()
            rows, more = _batch(db, owner)
            if db.execute(
                """SELECT 1 FROM owned_inputs WHERE owner=? AND state='prepared'
                             AND (source='user' OR (source IN ('decision','neko') AND ?!='user'))""",
                (owner, rows[0]["source"] if rows else ""),
            ).fetchone():
                conflict("有新消息正在等待保存确认")
            if not rows or not isinstance(inputs, list) or len(inputs) != len(rows):
                conflict("请重新读取待处理的消息")
            for row, item in zip(rows, inputs, strict=True):
                if (
                    not isinstance(item, dict)
                    or row["request_id"] != item.get("request_id")
                    or row["fingerprint"] != digest(_text(item.get("text")))
                ):
                    conflict("消息编号或内容已改变")
                _verify(db, row)
            last = rows[-1]
            if last["source"] == "user":
                db.execute(
                    "UPDATE owned_sessions SET processed=max(processed,?) WHERE owner=?", (last["seq"], owner)
                )
                db.executemany(
                    "UPDATE owned_inputs SET state='buffered' WHERE owner=? AND request_id=?",
                    [(owner, r["request_id"]) for r in rows],
                )
                if more:
                    return {"more": True}
                rows = db.execute(
                    "SELECT * FROM owned_inputs WHERE owner=? AND state='buffered' ORDER BY seq", (owner,)
                ).fetchall()
                last = rows[-1]
            execution = str(uuid4())
            restricted = _blocked(db, owner)
            read_only = restricted or not last["instruction"]
            epoch = state["epoch"] + 1
            db.execute("UPDATE owned_sessions SET epoch=? WHERE owner=?", (epoch, owner))
            db.execute(
                """INSERT INTO owned_executions(execution_id,owner,epoch,request_id,source,chain_id,state,read_only,provisional)
                          VALUES(?,?,?,?,?,?,'ready',?,?)""",
                (
                    execution,
                    owner,
                    epoch,
                    last["request_id"],
                    last["source"],
                    last["chain_id"],
                    int(read_only),
                    int(restricted),
                ),
            )
            db.executemany(
                "UPDATE owned_inputs SET state='running',execution_id=? WHERE owner=? AND request_id=?",
                [(execution, owner, r["request_id"]) for r in rows],
            )
            return dict(
                more=False,
                execution_id=execution,
                epoch=epoch,
                source=last["source"],
                request_id=last["request_id"],
                request_ids=[r["request_id"] for r in rows],
                read_only=bool(read_only),
                restricted=restricted,
                stop_requested=False,
            )

    @contextmanager
    def finish(self, execution_id):
        """Commit plugin reply + local receipt inside this guard, or raise to roll back."""
        owner = self.owner
        with transaction() as db:
            run = validate(db, owner, execution_id)
            if run["state"] != "returned" or run["provisional"] or _blocked(db, owner):
                conflict("请先核实上次执行结果，暂时只能显示进展")
            yield {"bind_thread": not run["read_only"]}
            _retire(db, run, "done")

    def fail(self, execution_id):
        """Seal a known failure only if the same attempt still owns the messages."""
        with transaction() as db:
            run = _current(db, self.owner)
            if not run or run["execution_id"] != execution_id:
                return False
            _retire(db, run, "stopped", reason="本次未能完成，请核对后重试")
            return True

    def release(self, execution_id):
        """Leave all inputs queued after an error, preview or pre-execution deferral."""
        owner = self.owner
        with transaction() as db:
            run = _current(db, owner)
            if not run or run["execution_id"] != execution_id:
                conflict()
            _retire(db, run)

    def stop(self, execution_id, message_id):
        owner = self.owner
        with transaction() as db:
            run = _current(db, owner)
            if (
                not run
                or run["execution_id"] != execution_id
                or not db.execute(
                    "SELECT 1 FROM owned_inputs WHERE owner=? AND execution_id=? AND message_id=? AND state='running'",
                    (owner, execution_id, str(message_id)),
                ).fetchone()
            ):
                conflict("该回复已结束")
            _retire(db, run, "stopped", reason="用户已停止本次回复")

    def cancel_task(self, request_id, subtask_id, expected_attempt):
        """Explicit, authenticated stop from the project's task card."""
        from backend.runtime import owned_tasks

        owner = self.owner
        source, fields, target = session_input.origin(self._access.generation.package, owner)
        if (
            source != "cancel"
            or fields.get("request_id") != _id(request_id)
            or type(subtask_id) is not int
            or subtask_id != target
            or type(expected_attempt) is not int
            or expected_attempt != fields.get("expected_attempt")
        ):
            raise PermissionError("取消请求与项目任务不匹配")
        args = {"subtask_id": subtask_id, "expected_attempt": expected_attempt}
        return owned_tasks.invoke(owner, "stop:" + request_id, "cancel_subtask", args, control=True)

    def _clear_grants(self, db, owner):
        from backend.safety.policy import get_policy_engine

        db.after_commit(lambda: get_policy_engine().clear_session(f"lead:{owner}"))

    def end_session(self):
        """End the active turn and its grants while the plugin holds its own inbox."""
        owner = self.owner
        with transaction() as db:
            if run := _current(db, owner):
                _retire(db, run, "stopped", reason="项目已暂停")
            else:
                self._clear_grants(db, owner)
            # A later resume must not select a pre-pause native predecessor.
            db.execute("UPDATE owned_sessions SET epoch=epoch+1 WHERE owner=?", (owner,))

    def pause(self):
        owner = self.owner
        with transaction() as db:
            db.execute("INSERT OR IGNORE INTO owned_sessions(owner) VALUES(?)", (owner,))
            if run := _current(db, owner):
                _retire(db, run)
            else:
                self._clear_grants(db, owner)
            db.execute(
                """UPDATE owned_sessions SET live=1,paused=1,processed=latest,stop_seq=latest WHERE owner=?""",
                (owner,),
            )
            db.execute(
                f"""UPDATE owned_inputs SET state='stopped',reason='项目已暂停'
                           WHERE owner=? AND state IN {OPEN}""",
                (owner,),
            )
            db.execute(
                """UPDATE owned_outbox SET status='cancelled' WHERE owner=?
                          AND status IN ('ready','queued','running','pending','held')""",
                (owner,),
            )

            # Later results of tasks already dispatched may still be reported,
            # but must not start a new autonomous assignment after resume.
            db.execute(
                """UPDATE owned_calls SET response='' WHERE owner=? AND
                          (request_id GLOB 'event:*' OR request_id IN
                           (SELECT dispatch_key FROM subtasks WHERE owner=?))""",
                (owner, owner),
            )

    def retire(self):
        """Drain before downgrade. Never hand unconfirmed work to the old protocol."""
        owner = self.owner
        with transaction() as db:
            if (
                _current(db, owner)
                or _blocked(db, owner)
                or db.execute(
                    f"SELECT 1 FROM owned_inputs WHERE owner=? AND state IN {OPEN}", (owner,)
                ).fetchone()
                or db.execute("SELECT 1 FROM owned_sessions WHERE owner=? AND paused", (owner,)).fetchone()
            ):
                conflict("请先核实未完成的消息和操作")
            self._clear_grants(db, owner)
            db.execute("UPDATE owned_sessions SET live=0 WHERE owner=?", (owner,))

    def resume(self):
        with transaction() as db:
            db.execute("UPDATE owned_sessions SET paused=0 WHERE owner=?", (self.owner,))

    def recover(self, execution_id, *, committed=False):
        """On startup, compare the plugin's durable reply receipt before retrying."""
        from backend.runtime.live_runner import tracked

        owner = self.owner
        with transaction() as db:
            if tracked(execution_id):
                conflict("本次执行仍在退出")
            run = db.execute(
                "SELECT * FROM owned_executions WHERE owner=? AND execution_id=?", (owner, execution_id)
            ).fetchone()
            if not run:
                conflict()
            if committed:
                if run["state"] == "done":
                    return
                if run["state"] not in ("returned", "interrupted") or run["provisional"]:
                    conflict("没有可确认的执行结果")
                if db.execute(
                    """SELECT 1 FROM owned_inputs WHERE owner=? AND execution_id=?
                                 AND state IN ('queued','running')""",
                    (owner, execution_id),
                ).fetchone():
                    _retire(db, run, "done")
                    db.execute(
                        """UPDATE owned_inputs SET state='done' WHERE owner=? AND execution_id=?
                                  AND state='queued'""",
                        (owner, execution_id),
                    )
                else:
                    conflict()
            elif run["state"] in ("ready", "running", "returned"):
                _retire(db, run)
            db.execute(
                """UPDATE owned_executions SET cleanup='isolated'
                          WHERE execution_id=? AND cleanup='draining'""",
                (execution_id,),
            )
            _recover_operations(db, owner, execution_id)

    def reconcile(self, execution_id, *, exited=False, receipts=None):
        """Trusted recovery only. Supply durable plugin receipts, never guesses."""
        from backend.runtime.live_runner import tracked

        owner = self.owner
        with transaction() as db:
            if tracked(execution_id):
                conflict("本次执行仍未退出")
            if exited is True:
                db.execute(
                    """UPDATE owned_executions SET cleanup=NULL WHERE owner=? AND execution_id=?
                              AND cleanup IS NOT NULL""",
                    (owner, execution_id),
                )
                _recover_operations(db, owner, execution_id)
            if receipts and db.execute(
                """SELECT 1 FROM owned_executions WHERE owner=? AND execution_id=?
                   AND (state IN ('ready','running') OR cleanup IS NOT NULL)""",
                (owner, execution_id),
            ).fetchone():
                conflict("请等待原操作退出后再核对")
            for key, result in (receipts or {}).items():
                if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                    raise ValueError("操作结果无效")
                if not db.execute(
                    """UPDATE owned_operations SET state='done',result=? WHERE owner=?
                                     AND execution_id=? AND operation_id=? AND state IN ('pending','unknown')""",
                    (json.dumps(result), owner, execution_id, key),
                ).rowcount:
                    conflict("操作回执不匹配")
