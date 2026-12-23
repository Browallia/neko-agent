"""Durable scheduling and delivery state for main-chat continuations."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

from backend.core import media, storage
from backend.knowledge.router import SECRET

TERMINAL = {"done", "failed", "cancelled"}
DEFAULT_MAX_HOPS = 5
MAX_PLANS_PER_SOURCE = 3
MAX_PENDING_PLANS = 20
MAX_CHAIN_PLANS = 8
STOPPED_ERROR = "用户已停止当前回复。"
MISSING_TURN_ERROR = "续跑关联消息已不存在。"
TaskId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
_ACTIVE = "(status='pending' OR (status='triggered' AND completed_at IS NULL))"


@dataclass(frozen=True)
class TerminalClaimResult:
    triggered_plan_ids: tuple[int, ...] = ()
    pending_plan_ids: tuple[int, ...] = ()
    failed_plan_ids: tuple[int, ...] = ()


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
    from backend.runtime import subtasks

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """UPDATE continuation_plans SET status='cancelled',updated_at=?
               WHERE id=? AND status='pending' RETURNING *""",
            (_now(), plan_id),
        ).fetchone()
        if row:
            subtasks.release_deferred_callbacks(db, plan_task_ids(row))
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
        """SELECT * FROM subtasks
           WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (serialized,),
    ).fetchall()


def plan_task_ids(plan):
    return _decode_dependencies(plan["wait_for_subtask_ids"]) or []


def active_claims_for_subtask(db, subtask_id):
    return db.execute(
        f"""SELECT id,status FROM continuation_plans WHERE {_ACTIVE}
            AND EXISTS(SELECT 1 FROM json_each(
                           CASE WHEN json_valid(wait_for_subtask_ids) THEN wait_for_subtask_ids ELSE '[]' END)
                       WHERE type='integer' AND value=?) ORDER BY id""",
        (subtask_id,),
    ).fetchall()


def has_claimed_callback(db, subtask_id, callback_id):
    return db.execute(
        """SELECT 1 FROM continuation_plans WHERE status='triggered' AND message_id>?
           AND EXISTS(SELECT 1 FROM json_each(
               CASE WHEN json_valid(wait_for_subtask_ids) THEN wait_for_subtask_ids ELSE '[]' END
           ) WHERE type='integer' AND value=?) LIMIT 1""",
        (callback_id, subtask_id),
    ).fetchone() is not None


def _close_callback_decisions(db, ids, mid):
    from backend.runtime.subtasks import notify_callback_updated

    for row in db.execute(
        """SELECT id,callback_subtask_id,decision FROM messages WHERE callback_subtask_id IN
             (SELECT value FROM json_each(?)) AND decision IS NOT NULL AND id<?""",
        (json.dumps(ids), mid),
    ).fetchall():
        try:
            decision = json.loads(row["decision"])
        except (TypeError, ValueError):
            continue
        if not isinstance(decision, dict):
            continue
        summary = "已由自动续跑接管处理"
        resolution = decision.get("resolution")
        if decision.get("status") == "pending":
            decision.update(status="resolved", resolution={
                "mode": "dismiss", "answers": [], "summary": summary,
                "resolved_at": _now(), "reply_message_id": mid,
            })
        elif (isinstance(resolution, dict)
              and resolution.get("summary") == summary and resolution.get("reply_message_id") is None):
            resolution["reply_message_id"] = mid
        else:
            continue
        db.execute("UPDATE messages SET decision=? WHERE id=?",
                   (json.dumps(decision, ensure_ascii=False), row["id"]))
        db.notify("message", row["id"])
        notify_callback_updated(db, row["callback_subtask_id"], row["id"])


def _insert_message(db, plan, content, reply):
    domain = storage.redirect(db, plan["space_id"]) if plan["space_id"] else None
    mid = db.execute(
        """INSERT INTO messages(domain,content,reply,created_at,archived,system_record)
           VALUES(?,?,?,?,0,?)""",
        (domain, content, reply, _now(), int(not content)),
    ).lastrowid
    storage.sync_message_fts(db, mid, content, reply)
    return mid


def running_turn(db, mid):
    return db.execute(f"SELECT * FROM continuation_plans {_READY} AND message_id=?", (mid,)).fetchone()


def media_task_ids(db, plan):
    from backend.runtime.subtasks import continuation_delivery_attempts

    return continuation_delivery_attempts(db, plan_task_ids(plan)) if plan else {}


def _save_delivery_items(db, plan, rows):
    from backend.runtime.subtasks import continuation_task_item

    # Keep the prompt digest and freeze the receipts owned by this turn before a later attempt changes them.
    context = {"digest": plan["dependency_context"], "deliveries": [continuation_task_item(row) for row in rows]}
    db.execute("UPDATE continuation_plans SET dependency_context=? WHERE id=?",
               (json.dumps(context, ensure_ascii=False), plan["id"]))


def delivery_items(plan):
    context = plan["dependency_context"]
    if plan["completed_at"] and context and context.startswith("{"):
        try:
            return json.loads(context).get("deliveries", [])
        except ValueError:
            pass
    return []


def _fail_pending(db, plan, error):
    from backend.runtime import subtasks

    stamp = _now()
    changed = db.execute(
        """UPDATE continuation_plans SET status='failed',error=?,updated_at=?,completed_at=?
           WHERE id=? AND status='pending'""",
        (error, stamp, stamp, plan["id"]),
    )
    if changed.rowcount:
        rows = subtasks.release_deferred_callbacks(db, plan_task_ids(plan), inline=True)
        summary = subtasks.dependency_digest(rows, include_error=True)
        _save_delivery_items(db, plan, rows)
        reply = f"自动续跑 #{plan['id']} 未执行。{error}"
        mid = _insert_message(db, plan, "", reply + (f"\n\n{summary}" if summary else ""))
        db.execute(
            "UPDATE continuation_plans SET message_id=? WHERE id=?", (mid, plan["id"])
        )
        media.move(db, media.pending_images(db, [row["id"] for row in rows]), mid)
        db.notify("chat_done", mid)


def _evaluate(db, plan):
    from backend.runtime.subtasks import (
        delivery_status,
        dependency_delivery_rows,
        dependency_digest,
    )

    ids = _decode_dependencies(plan["wait_for_subtask_ids"])
    if ids is None:
        _fail_pending(db, plan, "前置子任务编号列表损坏。")
        return "failed"
    rows = _dependencies(db, json.dumps(ids))
    if len(rows) != len(ids):
        _fail_pending(db, plan, "部分前置子任务已不存在。")
        return "failed"
    if any(row["status"] not in TERMINAL for row in rows):
        return "pending"
    # A terminal execution may still have a partial, blocked, or auth-gated delivery.
    bad = [
        f"#{row['id']}（{row['status'] if row['status'] == 'cancelled' else delivery_status(row)}）"
        for row in rows if delivery_status(row) != "done"
    ]
    if plan["trigger_mode"] == "all_succeeded" and bad:
        _fail_pending(
            db, plan, f"要求前置子任务全部成功，未成功任务为 {'、'.join(bad)}。"
        )
        return "failed"
    if plan["hop_count"] >= plan["max_hops"]:
        _fail_pending(db, plan, f"已达到 {plan['max_hops']} 跳上限。")
        return "failed"
    stamp = _now()
    db.execute(
        """UPDATE continuation_plans SET status='triggered',hop_count=hop_count+1,
             triggered_at=?,updated_at=?,dependency_context=? WHERE id=? AND status='pending'""",
        (stamp, stamp, dependency_digest(dependency_delivery_rows(db, ids), include_error=True), plan["id"]),
    )
    return "triggered"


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
    claims = {"triggered": [], "pending": [], "failed": []}
    for plan in plans:
        claims[_evaluate(db, plan)].append(plan["id"])
    return TerminalClaimResult(**{f"{status}_plan_ids": tuple(ids) for status, ids in claims.items()})


def recover():
    from backend.runtime import subtasks

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for plan in db.execute(
            "SELECT * FROM continuation_plans WHERE status='pending'"
        ).fetchall():
            _evaluate(db, plan)
        for plan in db.execute(f"SELECT * FROM continuation_plans {_READY} AND message_id IS NOT NULL").fetchall():
            mid = plan["message_id"]
            turn = storage.fetch_turn(db, mid)
            if turn is None:
                _settle_missing_turn(db, plan, mid)
            elif turn["reply"] or turn["decision"]:
                settle_delivery(db, plan["id"], mid)
        for plan in db.execute(
            """SELECT DISTINCT plan.id,plan.message_id,plan.wait_for_subtask_ids
               FROM messages AS callback
               JOIN continuation_plans AS plan ON plan.message_id>callback.id
               JOIN messages AS delivery ON delivery.id=plan.message_id
               JOIN json_each(CASE WHEN json_valid(plan.wait_for_subtask_ids)
                                   THEN plan.wait_for_subtask_ids ELSE '[]' END) AS dependency
                    ON dependency.type='integer' AND dependency.value=callback.callback_subtask_id
               WHERE plan.status='triggered' AND plan.completed_at IS NOT NULL
                 AND (trim(delivery.reply)<>'' OR delivery.decision IS NOT NULL)
                 AND json_extract(CASE WHEN json_valid(callback.decision)
                                       THEN callback.decision END, '$.status')='pending'
               ORDER BY plan.message_id"""
        ).fetchall():
            _close_callback_decisions(db, plan_task_ids(plan), plan["message_id"])
        subtasks.recover_deferred_callbacks(db)


_READY = "WHERE status='triggered' AND completed_at IS NULL"


def has_ready():
    with storage.database() as db:
        return (
            db.execute(f"SELECT 1 FROM continuation_plans {_READY} LIMIT 1").fetchone()
            is not None
        )


def next_turn():
    """Called under the main-chat lock. Reuse any turn created before a restart."""
    from backend.runtime import subtasks

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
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
                _settle_missing_turn(db, plan, mid)
                continue
            if turn["reply"] or turn["decision"]:
                settle_delivery(db, plan["id"], mid)
                continue
            attempts = subtasks.continuation_delivery_attempts(db, plan_task_ids(plan))
            images = media.continuation_images(db, attempts)
            turn["_continuation_context"] = (
                {"digest": plan["dependency_context"], "images": images}
                if images else plan["dependency_context"]
            )
            turn["_continuation_delivery_attempts"] = attempts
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


def _settle_missing_turn(db, plan, mid, *, stopped=False):
    from backend.runtime import subtasks

    # SQLite can reuse the deleted message ID when the next turn is inserted.
    db.execute("DELETE FROM search WHERE rowid=?", (mid,))
    db.execute("UPDATE continuation_plans SET message_id=NULL WHERE id=?", (plan["id"],))
    _settle(db, plan["id"], MISSING_TURN_ERROR, stopped=stopped)
    subtasks.release_deferred_callbacks(db, plan_task_ids(plan))


def settle_delivery(db, plan_id, mid, error=None, *, stopped=False, attempts=None):
    from backend.runtime import subtasks

    plan = db.execute(
        f"SELECT * FROM continuation_plans {_READY} AND id=? AND message_id=?", (plan_id, mid),
    ).fetchone()
    if plan is None:
        return
    turn = db.execute("SELECT reply,decision FROM messages WHERE id=?", (mid,)).fetchone()
    if turn is None:
        _settle_missing_turn(db, plan, mid, stopped=stopped)
        return
    reply = turn["reply"] or ""
    if not reply.strip() and not turn["decision"] and not stopped:
        error = error or "主 Agent 未生成回复。"
    _settle(db, plan_id, error, stopped=stopped)
    ids = plan_task_ids(plan)
    if error or stopped:
        rows = subtasks.release_deferred_callbacks(db, ids, inline=True)
        summary = subtasks.dependency_digest(rows, include_error=True)
        notice = "已停止回复。" if stopped else f"自动续跑未完成。{error}"
        updated_reply = "\n\n".join(filter(None, (reply.strip() or notice, summary)))
        if updated_reply != reply:
            db.execute("UPDATE messages SET reply=? WHERE id=?", (updated_reply, mid))
            storage.sync_message_fts(db, mid)
    else:
        rows = subtasks.complete_continuation_delivery(db, ids, attempts)
    media.move(db, media.pending_images(db, [row["id"] for row in rows]), mid)
    _save_delivery_items(db, plan, rows)
    if turn["decision"] or not (error or stopped):
        _close_callback_decisions(db, sorted(set(ids).union(row["id"] for row in rows)), mid)


def finish_delivery(plan_id, mid, error=None, *, stopped=False):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        settle_delivery(db, plan_id, mid, error, stopped=stopped)
        if db.execute(
            "SELECT 1 FROM continuation_plans WHERE id=? AND message_id=?", (plan_id, mid),
        ).fetchone():
            return storage.fetch_turn(db, mid)
    return None
