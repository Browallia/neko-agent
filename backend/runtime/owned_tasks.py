"""Trusted session entry points; execution stays in the shared subtask queue.

An explicit wait is itself the future outbox row. It never gets a chat message
or a main-chat continuation. Only the plugin can acknowledge its delivery id.
"""

import asyncio
import json
import logging
import re
import sqlite3
import time
from hashlib import sha256
from uuid import uuid4

from fastapi import HTTPException
from pydantic import TypeAdapter

from backend.core import storage
from backend.knowledge.router import SECRET
from backend.plugins.manifest import PLUGIN_ID
from backend.runtime import budget_guard, continuations, subtask_workspaces, subtasks

logger = logging.getLogger(__name__)
_OWNER = re.compile(PLUGIN_ID.pattern + r"/[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}")
_ID = TypeAdapter(continuations.TaskId)
_IDS = TypeAdapter(list[continuations.TaskId])
_FINAL = continuations.TERMINAL | {"paused_budget"}
_LABELS = {
    "done": "已完成", "partial": "部分完成", "blocked": "遇到阻碍",
    "waiting_auth": "等待授权", "paused_budget": budget_guard.LIMIT_NOTICE,
    "failed": "未完成", "cancelled": "已取消",
}
_POLL = 2
_LEASE = 60


def _validate_owner(owner):
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise PermissionError("无效的会话来源")


def validate_origin(owner, request_id):
    _validate_owner(owner)
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 512 or "\0" in request_id:
        raise ValueError("缺少有效的请求标识")


def _outcome(row):
    return "cancelled" if row["status"] == "cancelled" else subtasks.delivery_status(row)


def _public(row):
    item = subtasks._redact_subtask_item(dict(row))
    for key in ("native_session_id", "runner_meta", "pipeline_key"):
        item.pop(key, None)
    item["delivery_status"] = _outcome(row)
    item["execution_status"] = row["status"]
    # A successful process with a blocked closeout isn't verification evidence.
    item["status"] = item["delivery_status"]
    return item


def _fingerprint(name, args):
    return sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()


def find_dispatch(db, owner, request_id, fingerprint):
    previous = db.execute(
        "SELECT fingerprint FROM owned_calls WHERE owner=? AND request_id=?", (owner, request_id)
    ).fetchone()
    if previous and previous["fingerprint"] != fingerprint:
        raise ValueError("请求标识已用于其他操作")
    row = db.execute(
        "SELECT * FROM subtasks WHERE owner=? AND dispatch_key=? AND local_analysis=0",
        (owner, request_id),
    ).fetchone()
    if previous and not row:
        raise ValueError("原任务已删除，请重新发起请求")
    return dict(row) if row else None


def dispatch(owner, request_id, args, *, instruction=None):
    """Replay a committed dispatch even if the route or checkout is now offline."""
    validate_origin(owner, request_id)
    fingerprint = _fingerprint("dispatch_subtask", args)
    fields = dict(args)
    deps = _IDS.validate_python(fields.pop("depends_on", []))
    policy = fields.pop("on_dep_fail", "fail")
    mode = fields.pop("dependency_mode", "queue")
    body = subtasks.Dispatch.model_validate(fields)
    with storage.database() as db:
        if existing := find_dispatch(db, owner, request_id, fingerprint):
            return _public(existing)
    if body.target_provider != "auto" and subtasks.is_runner_quota_exhausted(body.target_provider):
        raise HTTPException(429, "指定执行器额度不足，未改派。")
    task = subtasks.enqueue_for_message(
        None, None, **body.model_dump(), depends_on=deps, on_dep_fail=policy, dependency_mode=mode,
        _owner=owner, _dispatch_key=request_id, _dispatch_fingerprint=fingerprint, _instruction=instruction,
    )
    return _public(task)


def _task_card(row):
    # A resumed task may still have the previous attempt's report and closeout.
    # Only terminal executions should be classified from that material.
    status = row["status"]
    delivery = _outcome(row) if status in continuations.TERMINAL else status
    progress = None
    if status == "waiting_approval":
        progress = "等待安全确认"
    elif status == "paused_budget":
        progress = budget_guard.LIMIT_NOTICE
    elif status in ("queued", "running") and row["progress"]:
        progress = subtasks.safe_detail(row["progress"], row["workdir"])[:200]
    return {
        "id": row["id"], "owner": row["owner"], "message_id": row["message_id"],
        "title": subtasks.safe_detail(row["title"], row["workdir"])[:120],
        "status": status, "execution_status": status, "delivery_status": delivery,
        "attempt": row["attempt"], "progress": progress, "task_mode": row["task_mode"],
        "target_provider": subtasks.safe_detail(row["target_provider"]),
        "target_model": subtasks.safe_detail(row["target_model"]),
        "created_at": row["created_at"], "started_at": row["started_at"],
        "finished_at": row["finished_at"], "last_activity_at": row["last_activity_at"],
    }


def list_tasks(owner):
    """Return compact task cards. Verification requires delivery_status == 'done'."""
    _validate_owner(owner)
    with storage.database() as db:
        db.execute("BEGIN")
        tasks = [_task_card(row) for row in db.execute(
            """SELECT id,owner,message_id,title,status,attempt,progress,task_mode,target_provider,
                      target_model,created_at,started_at,finished_at,last_activity_at,workdir,
                      runner_meta,result,error,report_path
               FROM subtasks WHERE owner=? AND local_analysis=0 ORDER BY id DESC""", (owner,),
        )]
        subtask_workspaces.attach(db, tasks)
        for task in tasks:
            if workspace := task.get("workspace"):
                # File lists belong to task details.
                task["workspace"] = {k: workspace[k] for k in ("repo", "path", "branch")}
        return tasks


def _rows(db, owner, ids):
    rows = db.execute(
        """SELECT * FROM subtasks WHERE owner=? AND local_analysis=0
           AND id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (owner, json.dumps(ids)),
    ).fetchall()
    if len(rows) != len(ids):
        raise HTTPException(404, "会话任务不存在")
    return rows


def _plan(row):
    return {
        "id": row["id"], "wait_for_subtask_ids": json.loads(row["task_ids"]),
        "instruction": row["instruction"], "trigger_mode": row["trigger_mode"],
        "status": row["status"], "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _new(db, owner, ids, body=None):
    stamp = subtasks.now()
    return db.execute(
        """INSERT INTO owned_outbox(owner,delivery_id,task_ids,instruction,trigger_mode,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?) RETURNING *""",
        (owner, str(uuid4()), json.dumps(ids), body.instruction if body else None,
         body.trigger_mode if body else None, stamp, stamp),
    ).fetchone()


def _evaluate(db, plan, rows, *, downstream=()):
    # Persist partial results even before a group is ready. Only a frozen ready
    # payload can cross the plugin boundary.
    completed = [r for r in rows if r["status"] in _FINAL]
    items = [{"id": r["id"], "attempt": r["attempt"], "status": _outcome(r)} for r in completed]
    paused = any(i["status"] == "paused_budget" for i in items)
    blocked = paused or any(i["status"] in ("blocked", "waiting_auth") for i in items)
    if plan["instruction"]:
        blocked |= any(subtasks.blocker_kind(r, db=db) == "human_gate" for r in completed)
    if plan["trigger_mode"] == "all_succeeded":
        blocked |= any(i["status"] != "done" for i in items)
    kind = "blocked" if blocked else "continuation" if plan["instruction"] else "task"
    lines = []
    for row, item in zip(completed, items, strict=True):
        status = item["status"]
        text = row["error"] or (row["result"] if status != "cancelled" else "") or ""
        line = f"#{row['id']} {row['title']}（{_LABELS.get(status, status)}）"
        if text:
            line += f"：{subtasks.safe_detail(text, row['workdir'])[:600]}"
        lines.append(subtasks.safe_detail(line, row["workdir"]))
    status = "ready" if paused or len(completed) == len(rows) else "pending"
    if status == "ready":
        # Pipeline receipts travel with the first finishing downstream task.
        # A cancelled or failed downstream also releases its upstream results.
        held = db.execute(
            """UPDATE owned_outbox SET status='absorbed',updated_at=?
               WHERE owner=? AND status='held' AND EXISTS (
                 SELECT 1 FROM json_each(task_ids) WHERE value IN (SELECT value FROM json_each(?))
               ) RETURNING payload""",
            (subtasks.now(), plan["owner"], json.dumps([r["id"] for r in completed])),
        ).fetchall()
        for prior in held:
            upstream = json.loads(prior["payload"])
            lines.append(upstream["summary"])
            items.extend(upstream["items"])
        if downstream:
            status = "held"
    payload = {
        "delivery_id": plan["delivery_id"], "kind": kind,
        "summary": "\n".join(lines)[:8000], "items": items,
    }
    if status == "ready" and kind == "continuation":
        payload["instruction"] = plan["instruction"]
    return db.execute(
        """UPDATE owned_outbox SET status=?,payload=?,updated_at=?
           WHERE id=? AND status='pending' RETURNING *""",
        (status, json.dumps(payload, ensure_ascii=False), subtasks.now(), plan["id"]),
    ).fetchone()


def on_requeue(db, row):
    # Don't fold an older attempt into a later pipeline delivery. Pending
    # explicit waits follow the task across attempts and are evaluated afresh.
    db.execute(
        """UPDATE owned_outbox SET status='expired',updated_at=?
           WHERE owner=? AND status IN ('ready','held','queued') AND EXISTS (
               SELECT 1 FROM json_each(payload,'$.items')
               WHERE value->>'id'=? AND value->>'attempt'<?
           )""", (subtasks.now(), row["owner"], row["id"], row["attempt"]),
    )


def on_result(db, row):
    """Called under the completing writer's lock, never for intermediate fallback attempts."""
    owner, tid = row["owner"], row["id"]
    if owner == "main" or row["local_analysis"]:
        return
    plan = db.execute(
        """SELECT * FROM owned_outbox WHERE owner=? AND status='pending'
           AND ? IN (SELECT value FROM json_each(task_ids))""", (owner, tid),
    ).fetchone()
    if plan:
        _evaluate(db, plan, _rows(db, owner, json.loads(plan["task_ids"])))
    else:
        downstream = ()
        outcome = _outcome(row)
        if outcome in ("done", "partial"):
            downstream = subtasks._active_delivery_downstream_ids(db, row, outcome)
        _evaluate(db, _new(db, owner, downstream or [tid]), [row], downstream=downstream)


def _schedule(db, owner, args):
    body = continuations.Schedule.model_validate(args)
    if "\0" in body.instruction or SECRET.search(body.instruction):
        raise ValueError("续跑指令包含敏感信息或无效字符")
    ids = sorted(set(body.wait_for_subtask_ids))
    rows = _rows(db, owner, ids)
    active = db.execute(
        "SELECT * FROM owned_outbox WHERE owner=? AND status='pending'", (owner,),
    ).fetchall()
    for existing in active:
        if set(ids).intersection(json.loads(existing["task_ids"])):
            raise ValueError("任务已经在等待列表中")
    if len(active) >= continuations.MAX_PENDING_PLANS:
        raise ValueError("会话等待计划已达上限")
    # A fast task may finish between dispatch and scheduling. Absorb only
    # receipts that have never crossed the plugin boundary.
    for row in rows:
        if row["status"] not in _FINAL:
            continue
        prior = db.execute(
            """SELECT * FROM owned_outbox WHERE owner=? AND status NOT IN ('expired','cancelled')
               AND EXISTS (SELECT 1 FROM json_each(payload,'$.items')
                   WHERE value->>'id'=? AND value->>'attempt'=?) ORDER BY id DESC LIMIT 1""",
            (owner, row["id"], row["attempt"]),
        ).fetchone()
        if prior:
            if prior["attempts"] or prior["instruction"] or prior["status"] != "ready":
                raise ValueError("结果已经安排回传，请直接查看任务")
            db.execute("UPDATE owned_outbox SET status='expired' WHERE id=?", (prior["id"],))
    return _plan(_evaluate(db, _new(db, owner, ids, body), rows))


def _cancel_plan(db, owner, plan_id):
    row = db.execute(
        """UPDATE owned_outbox SET status='cancelled',updated_at=?
           WHERE id=? AND owner=? AND instruction IS NOT NULL AND status='pending' RETURNING *""",
        (subtasks.now(), plan_id, owner),
    ).fetchone()
    if not row:
        raise HTTPException(404, "没有找到等待中的计划")
    for task in _rows(db, owner, json.loads(row["task_ids"])):
        if task["status"] in _FINAL:
            on_result(db, task)
    return _plan(row)


def _read(owner, name, args):
    if name == "list_subtasks":
        limit = max(1, min(20, int(args.get("limit") or 8)))
        tasks = [t for t in list_tasks(owner) if not args.get("status") or t["status"] == args["status"]][:limit]
        return {"ok": True, "count": len(tasks), "subtasks": tasks}
    with storage.database() as db:
        if name == "list_continuations":
            return {"ok": True, "plans": [_plan(row) for row in db.execute(
                """SELECT * FROM owned_outbox WHERE owner=? AND instruction IS NOT NULL
                   ORDER BY id DESC LIMIT 100""", (owner,),
            )]}
        tid = _ID.validate_python(args.get("subtask_id"))
        task = _public(_rows(db, owner, [tid])[0])
    execution = subtasks.execution(tid)
    for key in ("closeout", "workspace", "blocker_kind", "sandbox"):
        task[key] = execution.get(key)
    if args.get("include_steps"):
        task["steps"] = execution["steps"][-12:]
    tail = max(0, min(8000, int(args.get("tail_live_chars", 1000))))
    task["live_buffer"] = execution["live_output"][-tail:] if tail else ""
    return {"ok": True, "subtask": task}


def invoke(owner, request_id, name, args, *, instruction=None):
    """The host binds owner and a stable *tool call* id, never model arguments."""
    validate_origin(owner, request_id)
    if not isinstance(args, dict) or args.keys() & {"owner", "owner_id", "dispatch_key", "request_id"}:
        raise ValueError("无效的任务参数")
    if name == "dispatch_subtask":
        task = dispatch(owner, request_id, args, instruction=instruction)
        return {"ok": True, "subtask_id": task["id"], **task}
    if name in ("list_subtasks", "get_subtask_result", "list_continuations"):
        return _read(owner, name, args)
    if name not in ("cancel_subtask", "retry_subtask", "send_subtask_message",
                    "schedule_continuation", "cancel_continuation"):
        raise ValueError("会话不支持此工具")
    fingerprint = _fingerprint(name, args)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT * FROM owned_calls WHERE owner=? AND request_id=?",
                           (owner, request_id)).fetchone()
        if prior:
            if fingerprint != prior["fingerprint"]:
                raise ValueError("请求标识已用于其他操作")
            if not prior["response"]:
                raise ValueError("历史请求结果已过期，请查看任务记录")
            return json.loads(prior["response"])
        if name == "schedule_continuation":
            result = {"ok": True, "plan": _schedule(db, owner, args)}
        elif name == "cancel_continuation":
            result = {"ok": True, "plan": _cancel_plan(db, owner, _ID.validate_python(args.get("plan_id")))}
        else:
            tid = _ID.validate_python(args.get("subtask_id"))
            _rows(db, owner, [tid])
            result = {"ok": True, "subtask_id": tid}
            if name == "cancel_subtask":
                row = subtasks._cancel(db, tid)
            elif name == "retry_subtask":
                retry = subtasks.RetryBody.model_validate(args)
                row = subtasks._retry(tid, **retry.model_dump(exclude_none=True), _db=db)
            else:
                body = subtasks.SubtaskMessageBody(content=args.get("message"), mode=args.get("mode", "queue"))
                sent = subtasks.send_message(tid, body.content, mode=body.mode, source="auto", _db=db)
                row = sent["subtask"]
                result.update(action=sent["action"], message_id=sent["message"]["id"])
            result.update(status=row["status"], attempt=row["attempt"])
        db.execute("INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at) VALUES(?,?,?,?,strftime('%s','now'))",
                   (owner, request_id, fingerprint, json.dumps(result)))
    if name == "cancel_subtask":
        subtasks._signal_cancel(tid, row)
    elif name == "send_subtask_message":
        subtasks._signal_message(sent["action"], row, sent["message"])
    return result


def remember_results(owner, results):
    """Only plain, single-attempt receipts. Explicit waits and pipelines still run."""
    try:
        with storage.database() as db:
            db.executemany(
                """INSERT OR IGNORE INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                   SELECT owner,'seen:'||delivery_id,'result','1',strftime('%s','now')
                   FROM owned_outbox WHERE owner=? AND instruction IS NULL
                     AND status IN ('ready','queued','running')
                     AND payload->>'kind'='task' AND json_array_length(payload,'$.items')=1
                     AND payload->>'$.items[0].status'='done'
                     AND payload->>'$.items[0].id'=? AND payload->>'$.items[0].attempt'=?""",
                [(owner, tid, attempt) for tid, attempt in results],
            )
    except sqlite3.Error:
        logger.warning("无法记录已读取的任务结果，保留原回执")


def result_seen(owner, delivery_id):
    # A retry can supersede an old attempt after the recipient has queued it.
    with storage.database() as db:
        return db.execute(
            """SELECT 1 FROM owned_calls WHERE owner=? AND request_id=?
               AND fingerprint='result' AND response='1'
               UNION ALL SELECT 1 FROM owned_outbox WHERE owner=? AND delivery_id=?
               AND status='expired' AND instruction IS NULL AND json_array_length(payload,'$.items')=1""",
            (owner, "seen:" + delivery_id, owner, delivery_id),
        ).fetchone() is not None


def _claim(plugin_id=None):
    """Only compete for the write lock when the owner's queue has due work."""
    pattern = f"{plugin_id}/*" if plugin_id else "*"
    due = "status IN ('ready','queued','running') AND next_at<=? AND owner GLOB ?"
    with storage.database() as db:
        now = time.time()
        if not db.execute(f"SELECT 1 FROM owned_outbox WHERE {due} LIMIT 1", (now, pattern)).fetchone():
            return None
        db.execute("BEGIN IMMEDIATE")
        while True:
            row = db.execute(
                f"""UPDATE owned_outbox SET attempts=attempts+1,next_at=?
                   WHERE id=(SELECT id FROM owned_outbox
                             WHERE {due}
                             ORDER BY next_at,id LIMIT 1) RETURNING *""", (now + _LEASE, now, pattern),
            ).fetchone()
            if not row:
                return None
            payload = json.loads(row["payload"])
            stale = db.execute(
                """SELECT 1 FROM json_each(?,'$.items') item LEFT JOIN subtasks task
                   ON task.id=item.value->>'id' AND task.attempt=item.value->>'attempt'
                      AND task.owner=? AND task.local_analysis=0
                      AND (item.value->>'status'!='paused_budget' OR task.status='paused_budget')
                   WHERE task.id IS NULL LIMIT 1""", (row["payload"], row["owner"]),
            ).fetchone()
            if not stale and _OWNER.fullmatch(row["owner"]):
                return dict(row), payload
            db.execute("UPDATE owned_outbox SET status='expired',updated_at=? WHERE id=?",
                       (subtasks.now(), row["id"]))


def _ack(row, receipt):
    status = receipt.get("status") if isinstance(receipt, dict) else None
    if status in ("queued", "running", "done", "failed", "archived") and receipt.get("accepted") is True:
        delay = _POLL
    else:
        status = row["status"]
        delay = min(60, 2 ** min(6, row["attempts"] - 1))
    with storage.database() as db:
        db.execute(
            """UPDATE owned_outbox SET status=?,updated_at=?,next_at=?
               WHERE id=? AND attempts=? AND status=? AND next_at=? AND next_at>?""",
            (status, subtasks.now(), time.time() + delay, row["id"], row["attempts"], row["status"],
             row["next_at"], time.time()),
        )


async def pump(deliver, plugin_id):
    """Poll accepted work by the same id until the recipient reports a final state."""
    while True:
        try:
            claim = await asyncio.to_thread(_claim, plugin_id)
            if not claim:
                await asyncio.sleep(_POLL)
                continue
            row, payload = claim
            try:
                receipt = await asyncio.wait_for(deliver(row["owner"], payload), timeout=_LEASE / 2)
            except Exception as exc:
                logger.warning("会话回传未确认，将重试 (%s)", type(exc).__name__)
                receipt = None
            await asyncio.to_thread(_ack, row, receipt)
        except sqlite3.Error as exc:
            logger.warning("读取会话回传队列失败 (%s)", type(exc).__name__)
            await asyncio.sleep(1)
