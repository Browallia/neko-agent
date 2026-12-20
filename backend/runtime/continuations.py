"""Durable scheduling and delivery state for main-chat continuations."""

import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

from backend.core import storage
from backend.knowledge.router import SECRET

TERMINAL = {"done", "failed", "cancelled"}
DEFAULT_MAX_HOPS = 5
MAX_PLANS_PER_SOURCE = 3
MAX_PENDING_PLANS = 20
MAX_CHAIN_PLANS = 8
STOPPED_ERROR = "用户已停止当前回复。"
MISSING_TURN_ERROR = "续跑关联消息已不存在。"
TaskId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class Schedule(BaseModel):
    wait_for_subtask_ids: Annotated[list[TaskId], Field(min_length=1, max_length=32)]
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
    ]
    trigger_mode: Literal["all_done", "all_succeeded"] = "all_done"
    max_hops: Annotated[int, Field(strict=True, ge=1, le=DEFAULT_MAX_HOPS)] = (
        DEFAULT_MAX_HOPS
    )


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _public(row):
    plan = dict(row)
    plan.pop("dependency_context")
    plan["wait_for_subtask_ids"] = _decode_dependencies(plan["wait_for_subtask_ids"]) or []
    return plan


def _decode_dependencies(serialized):
    try:
        ids = json.loads(serialized)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(ids, list) or not ids:
        return None
    if any(type(tid) is not int or not 1 <= tid <= 2**63 - 1 for tid in ids):
        return None
    return ids


def schedule(source_message_id: int, body: Schedule):
    instruction = body.instruction
    if "\0" in instruction or SECRET.search(instruction):
        raise ValueError("续跑指令包含敏感信息或无效字符")
    ids = sorted(set(body.wait_for_subtask_ids))
    serialized = json.dumps(ids)
    stamp = _now()
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        source = db.execute(
            "SELECT domain FROM messages WHERE id=?", (source_message_id,)
        ).fetchone()
        if source is None:
            raise ValueError("需要在有效的主聊消息中安排续跑")
        previous = db.execute(
            """SELECT * FROM continuation_plans
               WHERE source_message_id=? AND wait_for_subtask_ids=? AND trigger_mode=? AND next_instruction=?""",
            (source_message_id, serialized, body.trigger_mode, instruction),
        ).fetchone()
        if previous:
            return _public(previous)
        parent = db.execute(
            "SELECT max_hops, hop_count, root_message_id FROM continuation_plans WHERE message_id=?",
            (source_message_id,),
        ).fetchone()
        root = parent["root_message_id"] if parent else source_message_id
        limit = min(body.max_hops, parent["max_hops"]) if parent else body.max_hops
        hops = parent["hop_count"] if parent else 0
        if hops >= limit:
            raise ValueError(f"自动续跑已达到 {limit} 跳上限，请由用户开启新的会话轮次")
        if db.execute(
            "SELECT count(*) FROM continuation_plans WHERE source_message_id=?",
            (source_message_id,),
        ).fetchone()[0] >= MAX_PLANS_PER_SOURCE:
            raise ValueError(f"当前消息的自动续跑计划已达到 {MAX_PLANS_PER_SOURCE} 个上限")
        if db.execute(
            "SELECT count(*) FROM continuation_plans WHERE root_message_id=?", (root,)
        ).fetchone()[0] >= MAX_CHAIN_PLANS:
            raise ValueError(f"这条自动续跑链的累计计划已达到 {MAX_CHAIN_PLANS} 个上限")
        if db.execute(
            "SELECT count(*) FROM continuation_plans WHERE status='pending'"
        ).fetchone()[0] >= MAX_PENDING_PLANS:
            raise ValueError(f"全局待触发的自动续跑计划已达到 {MAX_PENDING_PLANS} 个上限")
        if len(_dependencies(db, serialized)) != len(ids):
            raise ValueError("前置子任务编号不存在")
        plan = db.execute(
            """INSERT INTO continuation_plans(
                 source_message_id,root_message_id,space_id,wait_for_subtask_ids,trigger_mode,next_instruction,
                 max_hops,hop_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING *""",
            (
                source_message_id,
                root,
                source["domain"],
                serialized,
                body.trigger_mode,
                instruction,
                limit,
                hops,
                stamp,
                stamp,
            ),
        ).fetchone()
        _evaluate(db, plan)
        return _public(
            db.execute(
                "SELECT * FROM continuation_plans WHERE id=?", (plan["id"],)
            ).fetchone()
        )


def cancel(plan_id: int):
    with storage.database() as db:
        row = db.execute(
            """UPDATE continuation_plans SET status='cancelled',updated_at=?
               WHERE id=? AND status='pending' RETURNING *""",
            (_now(), plan_id),
        ).fetchone()
        if row:
            return _public(row)
        if db.execute(
            "SELECT 1 FROM continuation_plans WHERE id=?", (plan_id,)
        ).fetchone():
            raise HTTPException(409, "只有待触发的延续计划可以取消")
        raise HTTPException(404, "延续计划不存在")


def listing():
    with storage.database() as db:
        return [
            _public(row)
            for row in db.execute(
                "SELECT * FROM continuation_plans ORDER BY id DESC LIMIT 100"
            )
        ]


def _dependencies(db, serialized):
    return db.execute(
        """SELECT id,title,status,result,error,report_path,runner_meta FROM subtasks
           WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (serialized,),
    ).fetchall()


def _insert_message(db, plan, content, reply):
    domain = storage.redirect(db, plan["space_id"]) if plan["space_id"] else None
    mid = db.execute(
        """INSERT INTO messages(domain,content,reply,created_at,archived,system_record)
           VALUES(?,?,?,?,0,?)""",
        (domain, content, reply, _now(), int(not content)),
    ).lastrowid
    storage.sync_message_fts(db, mid, content, reply)
    return mid


def _fail_pending(db, plan, error):
    stamp = _now()
    changed = db.execute(
        """UPDATE continuation_plans SET status='failed',error=?,updated_at=?,completed_at=?
           WHERE id=? AND status='pending'""",
        (error, stamp, stamp, plan["id"]),
    )
    if changed.rowcount:
        mid = _insert_message(db, plan, "", f"自动续跑 #{plan['id']} 未执行。{error}")
        db.execute(
            "UPDATE continuation_plans SET message_id=? WHERE id=?", (mid, plan["id"])
        )
        db.notify("chat_done", mid)


def _evaluate(db, plan):
    from backend.runtime.subtasks import dependency_digest

    ids = _decode_dependencies(plan["wait_for_subtask_ids"])
    if ids is None:
        _fail_pending(db, plan, "前置子任务编号列表损坏。")
        return
    rows = _dependencies(db, json.dumps(ids))
    if len(rows) != len(ids):
        _fail_pending(db, plan, "部分前置子任务已不存在。")
        return
    if any(row["status"] not in TERMINAL for row in rows):
        return
    bad = [
        f"#{row['id']}（{row['status']}）" for row in rows if row["status"] != "done"
    ]
    if plan["trigger_mode"] == "all_succeeded" and bad:
        _fail_pending(
            db, plan, f"要求前置子任务全部成功，未成功任务为 {'、'.join(bad)}。"
        )
        return
    if plan["hop_count"] >= plan["max_hops"]:
        _fail_pending(db, plan, f"已达到 {plan['max_hops']} 跳上限。")
        return
    stamp = _now()
    db.execute(
        """UPDATE continuation_plans SET status='triggered',hop_count=hop_count+1,
             triggered_at=?,updated_at=?,dependency_context=? WHERE id=? AND status='pending'""",
        (stamp, stamp, dependency_digest(rows, include_error=True), plan["id"]),
    )


def on_terminal(db, subtask_id):
    """Evaluate using the final task state in the same write transaction."""
    plans = db.execute(
        """SELECT * FROM continuation_plans AS plan WHERE status='pending'
           AND EXISTS(
               SELECT 1 FROM json_each(
                   CASE WHEN json_valid(plan.wait_for_subtask_ids)
                        THEN plan.wait_for_subtask_ids ELSE '[]' END
               ) WHERE value=?
           )""",
        (subtask_id,),
    ).fetchall()
    for plan in plans:
        _evaluate(db, plan)


def recover():
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for plan in db.execute(
            "SELECT * FROM continuation_plans WHERE status='pending'"
        ).fetchall():
            _evaluate(db, plan)


_READY = "WHERE status='triggered' AND completed_at IS NULL"


def has_ready():
    with storage.database() as db:
        return (
            db.execute(f"SELECT 1 FROM continuation_plans {_READY} LIMIT 1").fetchone()
            is not None
        )


def next_turn(*, main_chat=False):
    """Reuse any previously allocated turn, giving queued users priority in main chat."""
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if main_chat and db.execute("SELECT 1 FROM messages WHERE queue_state='queued' LIMIT 1").fetchone():
            return None
        for plan in db.execute(
            f"""SELECT * FROM continuation_plans {_READY}
                ORDER BY message_id IS NULL, message_id, id"""
        ).fetchall():
            mid = plan["message_id"]
            if mid is None:
                content = f"【自动续跑 #{plan['id']}】\n{plan['next_instruction']}"
                mid = _insert_message(db, plan, content, "")
                db.execute(
                    "UPDATE continuation_plans SET message_id=?,updated_at=? WHERE id=?",
                    (mid, _now(), plan["id"]),
                )
            turn = storage.fetch_turn(db, mid)
            if turn is None:
                _settle_missing_turn(db, plan["id"], mid)
                continue
            if turn["reply"] or turn["decision"]:
                _settle(db, plan["id"])
                continue
            if main_chat:
                db.execute("UPDATE messages SET queue_state='running' WHERE id=?", (mid,))
                turn["queue_state"] = "running"
            turn["_continuation_context"] = plan["dependency_context"]
            return plan["id"], turn
    return None


def _settle(db, plan_id, error=None, *, stopped=False):
    stamp = _now()
    if stopped:
        status, error = "cancelled", STOPPED_ERROR
    else:
        status = "failed" if error else "triggered"
    db.execute(
        """UPDATE continuation_plans SET status=?,error=?,completed_at=?,updated_at=?
           WHERE id=? AND status='triggered' AND completed_at IS NULL""",
        (status, error, stamp, stamp, plan_id),
    )


def _settle_missing_turn(db, plan_id, mid, *, stopped=False):
    # SQLite can reuse the deleted message ID when the next turn is inserted.
    db.execute("DELETE FROM search WHERE rowid=?", (mid,))
    db.execute("UPDATE continuation_plans SET message_id=NULL WHERE id=?", (plan_id,))
    _settle(db, plan_id, MISSING_TURN_ERROR, stopped=stopped)


def finish_delivery(plan_id, mid, error=None, *, stopped=False):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        turn = storage.fetch_turn(db, mid)
        if turn is None:
            _settle_missing_turn(db, plan_id, mid, stopped=stopped)
            return None
        if not turn["reply"] and not turn["decision"]:
            if stopped:
                reply = "已停止回复。"
            else:
                error = error or "主 Agent 未生成回复。"
                reply = f"自动续跑未完成。{error}"
            db.execute(
                "UPDATE messages SET reply=? WHERE id=?",
                (reply, mid),
            )
            storage.sync_message_fts(db, mid)
        _settle(db, plan_id, error, stopped=stopped)
        return storage.fetch_turn(db, mid)
