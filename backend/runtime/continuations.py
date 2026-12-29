"""Durable scheduling and delivery state for main-chat continuations."""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

from backend.agent import decisions
from backend.core import i18n, media, storage
from backend.knowledge.router import SECRET
from backend.runtime import budget_guard, closeout, dag

TERMINAL = {"done", "failed", "cancelled"}
DEFAULT_MAX_HOPS = 5
MAX_PLANS_PER_SOURCE = 3
MAX_PENDING_PLANS = 20
MAX_CHAIN_PLANS = 8
MAX_NO_PROGRESS_STREAK = 2
STOPPED_ERROR = "用户已停止当前回复。"
MISSING_TURN_ERROR = "续跑关联消息已不存在。"
CHAIN_BROKEN_ERROR = "当前续跑链已触发零进展熔断，请先通过确认卡由用户拍板后再继续"
TaskId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
_ACTIVE = "(status IN ('pending','paused_budget') OR (status='triggered' AND completed_at IS NULL))"
_BLOCKER_PRIORITY = ("human_gate", "env_sandbox", "code")
_SANDBOX_MODES = {"read-only", "workspace-write", "danger-full-access"}
_OUTCOMES = ("done", "partial", "blocked", "failed", "waiting_auth")
_TIMESTAMP = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[tT ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b")
_PATH_PREFIX = re.compile(r"(?<![\w/\\])(?:[a-zA-Z]:[\\/]|~?/)(?:[^\s/\\:'\"`<>()，。：；、]+[\\/])*")


@dataclass(frozen=True)
class TerminalClaimResult:
    triggered_plan_ids: tuple[int, ...] = ()
    pending_plan_ids: tuple[int, ...] = ()
    failed_plan_ids: tuple[int, ...] = ()
    tripped_plan_ids: tuple[int, ...] = ()


class _Instruction(BaseModel):
    normalized_action: Literal["report", "verify", "review", "replan", "wake"] | None = None
    resource_key: str | None = Field(default=None, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}(:[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}){1,3}$")
    desired_base_sha: str | None = Field(default=None, pattern=r"^([a-f0-9]{40}|[a-f0-9]{64})$")
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
    ]
    trigger_mode: Literal["all_done", "all_succeeded"] = "all_done"
    max_hops: Annotated[int, Field(strict=True, ge=1, le=DEFAULT_MAX_HOPS)] = (
        DEFAULT_MAX_HOPS
    )


class Schedule(_Instruction):
    wait_for_subtask_ids: Annotated[list[TaskId], Field(min_length=1, max_length=32)]


class EventSchedule(_Instruction):
    # Internal only. Plugin responses can supply a reference, never an instruction.
    wait_for_event: str = Field(pattern=r"^[a-z0-9_-]{1,100}:[a-f0-9]{32}$")


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _public(row):
    plan = dict(row)
    plan.pop("dependency_context")
    plan.pop("progress_snapshot")
    plan.pop("budget_checkpoint")
    plan["wait_for_subtask_ids"] = _decode_dependencies(plan["wait_for_subtask_ids"]) or []
    ref = plan.pop("wait_for_event")
    if ref:
        plan["event_source"] = ref.split(":")[0]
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


def schedule(source_message_id: int, body: Schedule | EventSchedule):
    from backend.runtime.subtasks import blocker_kind

    instruction = body.instruction
    if "\0" in instruction or SECRET.search(instruction):
        raise ValueError("续跑指令包含敏感信息或无效字符")
    event = body.wait_for_event if isinstance(body, EventSchedule) else None
    ids = [] if event else sorted(set(body.wait_for_subtask_ids))
    serialized = json.dumps(ids)
    stamp = _now()
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        source = db.execute(
            "SELECT domain FROM messages WHERE id=?", (source_message_id,)
        ).fetchone()
        if source is None:
            raise ValueError("需要在有效的主聊消息中安排续跑")
        parent = db.execute(
            """SELECT root_plan_id,id,max_hops,hop_count,root_message_id,progress_snapshot
               FROM continuation_plans WHERE message_id=?""",
            (source_message_id,),
        ).fetchone()
        root = parent["root_message_id"] if parent else source_message_id
        if db.execute(
            """SELECT 1 FROM continuation_plans WHERE root_message_id=?
               AND status='failed' AND halt_reason IS NOT NULL LIMIT 1""",
            (root,),
        ).fetchone():
            raise ValueError(CHAIN_BROKEN_ERROR)
        rows = _dependencies(db, serialized)
        snapshot = _read_snapshot(parent["progress_snapshot"]) if parent else None
        if snapshot and "human_gate" in snapshot["blocker_kinds"] and any(
            snapshot["wait_attempts"].get(str(row["id"])) == row["attempt"]
            and blocker_kind(row, db=db) == "human_gate" for row in rows
        ):
            raise ValueError("前置子任务仍在等待人工处理，请用 present_options 请用户确认后再继续")
        scope = root if body.normalized_action or body.resource_key else source_message_id
        chain, resource, base = dag.chain_key(scope, body, rows, event)
        if prior := db.execute("SELECT * FROM continuation_plans WHERE chain_key=?", (chain,)).fetchone():
            return _public(prior)
        previous = db.execute(
            """SELECT * FROM continuation_plans
               WHERE source_message_id=? AND wait_for_subtask_ids=? AND trigger_mode=? AND next_instruction=? AND chain_key IS NULL""",
            (source_message_id, serialized, body.trigger_mode, instruction),
        ).fetchone()
        if previous:
            if previous["wait_for_event"] != event:
                raise ValueError("同一轮中请为不同事件分别说明要继续做的事")
            return _public(previous)
        if event and db.execute("SELECT 1 FROM continuation_plans WHERE wait_for_event=?", (event,)).fetchone():
            raise ValueError("该事件已经安排过续跑")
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
        if len(rows) != len(ids):
            raise ValueError("前置子任务编号不存在")
        plan = db.execute(
            """INSERT INTO continuation_plans(
                 source_message_id,root_message_id,space_id,wait_for_subtask_ids,trigger_mode,next_instruction,
                 max_hops,hop_count,created_at,updated_at,wait_for_event
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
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
                event,
            ),
        ).fetchone()
        pid = plan["id"]
        root_pid = (parent["root_plan_id"] or parent["id"]) if parent else pid
        db.execute("""UPDATE continuation_plans SET chain_key=?, root_plan_id=?, resource_key=?,
                   desired_base_sha=? WHERE id=?""", (chain, root_pid, resource, base, pid))
        dag.edges(db, pid, f"wake:{pid}", ids, body.trigger_mode)
        for tid in ids:
            db.execute("UPDATE subtasks SET plan_id=? WHERE id=? AND (plan_id IS NULL OR plan_id<0)", (pid, tid))
            db.execute("UPDATE plan_edges SET plan_id=? WHERE plan_id=?", (pid, -tid))
        budget_guard.join_continuation(db, root, rows)
        storage.invalidate_continuation_status(db, plan)
        _evaluate(db, plan["id"])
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
            """UPDATE continuation_plans SET status='cancelled',cancelled_at=?1,updated_at=?1
               WHERE id=? AND (status='pending' OR (wait_for_event IS NOT NULL
                   AND message_id IS NULL AND status IN ('triggered','paused_budget'))) RETURNING *""",
            (_now(), plan_id),
        ).fetchone()
        if row is None:
            if db.execute(
                "SELECT 1 FROM continuation_plans WHERE id=?", (plan_id,)
            ).fetchone():
                raise HTTPException(409, "只有待触发的延续计划可以取消")
            raise HTTPException(404, "延续计划不存在")
        storage.invalidate_continuation_status(db, row)
        subtasks.release_deferred_callbacks(db, plan_task_ids(row))
    return _public(row)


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
           WHERE owner='main' AND local_analysis=0
             AND id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (serialized,),
    ).fetchall()


def _hash_items(items):
    return sha256("\0".join(sorted(items)).encode()).hexdigest()[:12]


_EMPTY_ARTIFACTS_HASH = _hash_items(())


def _cause_text(data, row):
    answer = data.get("answer") or row["result"] or ""
    return str(data.get("risk") or row["error"] or str(answer).partition("\n")[0][:400])


def _normalize_cause(text):
    text = _TIMESTAMP.sub("<time>", text)
    text = _PATH_PREFIX.sub("", text)
    # Task IDs are anchors, not part of the failure. Replace standalone numbers
    # in locations/ports without conflating identifiers such as E123 and E456.
    text = re.sub(r"#\d+", "", text)
    text = re.sub(r"(?<![a-zA-Z_0-9])\d+(?![a-zA-Z_0-9])", "#", text)
    return " ".join(text.casefold().split())


def _read_snapshot(raw):
    try:
        snapshot = json.loads(raw) if raw else None
    except (ValueError, TypeError, RecursionError):
        return None
    if isinstance(snapshot, dict) and all(isinstance(snapshot.get(key), kind) for key, kind in (
        ("wait_task_ids", list), ("wait_attempts", dict), ("blocker_kinds", list),
        ("cause_fingerprints", list), ("sandboxes", list), ("edited_files_hash", str),
        ("artifacts_hash", str), ("verified_passed", int),
    )) and all(isinstance(item, str) for item in snapshot["cause_fingerprints"]):
        return snapshot
    return None


def build_progress_snapshot(db, rows):
    """Record only stable, bounded evidence from the terminal attempts being evaluated."""
    from backend.runtime import subtasks

    attempts = {str(row["id"]): row["attempt"] for row in sorted(rows, key=lambda row: row["id"])}
    outcomes = dict.fromkeys(_OUTCOMES, 0)
    blockers, causes, sandboxes, files, artifacts = set(), set(), set(), set(), set()
    passed = failed = 0
    for row in rows:
        meta = subtasks._json_object(row["runner_meta"])
        data = meta.get("closeout")
        data = data if isinstance(data, dict) else {}
        outcome = subtasks.delivery_status(row, data=data, meta=meta)
        if outcome == "partial" and subtasks.is_async_wrapup_delivery(row, data=data, meta=meta, db=db):
            outcome = "done"
        outcomes[outcome] += 1
        sandbox = subtasks.task_sandbox(row, meta=meta)
        sandbox = sandbox if isinstance(sandbox, str) and sandbox in _SANDBOX_MODES else ""
        if sandbox:
            sandboxes.add(sandbox)
        if outcome != "done":
            kind = subtasks.blocker_kind(row, data=data, db=db)
            if kind in _BLOCKER_PRIORITY:
                blockers.add(kind)
            mode = sandbox if kind == "env_sandbox" else ""
            fingerprint = _hash_items((_normalize_cause(_cause_text(data, row)),))
            causes.add(f"{kind or outcome}:{mode}:{fingerprint}")
        items = data.get("artifacts")
        if isinstance(items, str):
            items = re.split(r"[；;\n]+|、|,(?=\s)", items)
        if isinstance(items, list):
            artifacts.update(item.strip() for item in items if isinstance(item, str) and item.strip() != "[已隐藏]" and item.strip())
        if row["report_path"]:
            artifacts.add(row["report_path"])
        passed += closeout.verification_passed(data, sandbox=sandbox, task_mode=row["task_mode"])
        failed += closeout.verification_failed(data, sandbox=sandbox, task_mode=row["task_mode"])

    for step in db.execute(
        """SELECT kind,title,detail,files_json FROM subtask_steps AS step
           JOIN json_each(?) AS wait ON step.subtask_id=CAST(wait.key AS INTEGER)
                                     AND step.attempt=wait.value
           WHERE kind='file_edit' AND status='done' ORDER BY step.id DESC LIMIT 200""",
        (json.dumps(attempts),),
    ):
        try:
            paths = subtasks._step_files(step)
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(paths, list):
            files.update(path for path in paths if isinstance(path, str) and path and "[已隐藏" not in path)
    touched = sorted(files)[:200]
    return {
        "wait_task_ids": list(map(int, attempts)), "wait_attempts": attempts, "outcomes": outcomes,
        "blocker_kinds": sorted(blockers), "cause_fingerprints": sorted(causes),
        "sandboxes": sorted(sandboxes), "edited_files_count": len(touched),
        "edited_files_hash": _hash_items(touched) if touched else "",
        "artifacts_hash": _hash_items(artifacts), "verified_passed": passed, "verified_failed": failed,
    }


def _dominant_blocker(snapshot):
    return next((kind for kind in _BLOCKER_PRIORITY if kind in snapshot["blocker_kinds"]), None)


def evaluate_progress(curr, prev):
    """Only positive evidence resets the streak; changed task IDs alone never count."""
    if curr["outcomes"]["done"] == len(curr["wait_task_ids"]):
        return True
    if prev is None:
        return False
    kind = _dominant_blocker(curr)
    if (
        set(curr["cause_fingerprints"]).intersection(prev["cause_fingerprints"])
        or ("env_sandbox" in curr["blocker_kinds"] and "env_sandbox" in prev["blocker_kinds"]
            and curr["sandboxes"] == prev["sandboxes"])
        or (kind == "human_gate" and "human_gate" in prev["blocker_kinds"])
        or (curr["wait_task_ids"] == prev["wait_task_ids"] and curr["wait_attempts"] == prev["wait_attempts"])
    ):
        return False
    new_edits = bool(curr["edited_files_hash"] and curr["edited_files_hash"] != prev["edited_files_hash"])
    new_checks = curr["verified_passed"] > prev["verified_passed"]
    new_artifacts = curr["artifacts_hash"] not in ("", _EMPTY_ARTIFACTS_HASH, prev["artifacts_hash"])
    return (
        curr["outcomes"]["done"] > 0 and kind != "human_gate" and (new_edits or new_checks or new_artifacts)
        or kind == "code" and (new_edits or new_checks)
    )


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
        """SELECT 1 FROM continuation_plans AS plan
           WHERE (plan.status='triggered' AND plan.message_id>? OR EXISTS (
               SELECT 1 FROM continuation_plans AS breaker WHERE breaker.root_message_id=plan.root_message_id
               AND breaker.status='failed' AND breaker.halt_reason IS NOT NULL AND breaker.message_id>?
           )) AND EXISTS(SELECT 1 FROM json_each(
               CASE WHEN json_valid(plan.wait_for_subtask_ids) THEN plan.wait_for_subtask_ids ELSE '[]' END
           ) WHERE type='integer' AND value=?) LIMIT 1""",
        (callback_id, callback_id, subtask_id),
    ).fetchone() is not None


def _close_callback_decisions(db, ids, mid, *, circuit_break=False):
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
        summary = "已收束至熔断确认卡" if circuit_break else "已由自动续跑接管处理"
        resolution = decision.get("resolution")
        if decision.get("status") == "pending":
            decision.update(status="resolved", resolution={
                "mode": "dismiss", "answers": [], "summary": summary,
                "resolved_at": _now(), "reply_message_id": mid,
            })
        elif (not circuit_break and isinstance(resolution, dict)
              and resolution.get("summary") == summary and resolution.get("reply_message_id") is None):
            resolution["reply_message_id"] = mid
        else:
            continue
        decision["state_version"] = int(decision.get("state_version", 1)) + 1
        changed = db.execute("UPDATE messages SET decision=? WHERE id=? AND decision=?",
                             (json.dumps(decision, ensure_ascii=False), row["id"], row["decision"]))
        if changed.rowcount == 1:
            db.notify("message", row["id"])
            db.notify_decision(row["id"])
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


def _delivery_context(plan, rows):
    from backend.runtime.subtasks import continuation_task_item

    # Keep the prompt digest and freeze the receipts owned by this turn before a later attempt changes them.
    return json.dumps({
        "digest": plan["dependency_context"], "deliveries": [continuation_task_item(row) for row in rows],
    }, ensure_ascii=False)


def _save_delivery_items(db, plan, rows):
    db.execute("UPDATE continuation_plans SET dependency_context=? WHERE id=?",
               (_delivery_context(plan, rows), plan["id"]))


def delivery_items(plan):
    context = plan["dependency_context"]
    if plan["completed_at"] and context and context.startswith("{"):
        try:
            parsed = json.loads(context)
        except (ValueError, RecursionError):
            return []
        items = parsed.get("deliveries") if isinstance(parsed, dict) else None
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict) and type(item.get("id")) is int]
    return []


_BREAKER_OPTIONS = {
    "env_sandbox": ("切换执行模式或调整验证边界后继续", "按当前已有成果收尾汇总"),
    "human_gate": ("我已完成授权/前置操作，恢复继续", "跳过受阻项并汇总已完成部分"),
    None: ("改派更强模型或切换排查思路重试", "仅汇报当前排查结果并暂停自动续跑"),
}


def _blocking_steps(db, snapshot):
    from backend.runtime.subtasks import safe_detail

    steps = db.execute(
        """SELECT step.subtask_id,step.title,step.detail,task.workdir
           FROM subtask_steps AS step JOIN subtasks AS task ON task.id=step.subtask_id
           JOIN json_each(?) AS wait ON step.subtask_id=CAST(wait.key AS INTEGER) AND step.attempt=wait.value
           WHERE step.status='failed' ORDER BY step.id DESC LIMIT 5""",
        (json.dumps(snapshot["wait_attempts"]),),
    )
    lines = [
        f"- #{step['subtask_id']}：{safe_detail(step['title'] or step['detail'], step['workdir'])[:160]}"
        for step in steps
    ]
    return "\n".join(["### 关键失败步骤", *lines]) if lines else ""


def _trip_circuit_breaker(db, plan, rows, snapshot, progress, *, terminal_task_id=None):
    from backend.runtime import subtasks

    kind = _dominant_blocker(snapshot)
    reason = {"human_gate": "repeated_human_gate", "env_sandbox": "repeated_env_sandbox"}.get(
        kind, "zero_progress_circuit_break",
    )
    streak, serialized = progress
    error = f"自动续跑已熔断：连续 {streak} 跳没有可确认的进展（主导阻塞：{kind or '未分类'}）。"
    stamp = _now()
    changed = db.execute(
        """UPDATE continuation_plans SET status='failed',halt_reason=?,no_progress_streak=?,
                 progress_snapshot=?,error=?,updated_at=?,completed_at=? WHERE id=? AND status='pending'""",
        (reason, streak, serialized, error, stamp, stamp, plan["id"]),
    )
    if changed.rowcount != 1:
        return False

    storage.invalidate_continuation_status(db, plan)
    root = plan["root_message_id"]
    chain = db.execute(
        "SELECT * FROM continuation_plans WHERE root_message_id=? ORDER BY id", (root,),
    ).fetchall()
    ids = set(plan_task_ids(plan))
    chain_ids = set(ids)
    for other in chain:
        other_ids = plan_task_ids(other)
        chain_ids.update(other_ids)
        chain_ids.update(item["id"] for item in delivery_items(other))
        if other["status"] == "pending":
            cancelled = db.execute(
                """UPDATE continuation_plans SET status='cancelled',halt_reason='chain_circuit_broken',
                          updated_at=?,completed_at=? WHERE id=? AND status='pending'""",
                (stamp, stamp, other["id"]),
            )
            if cancelled.rowcount == 1:
                storage.invalidate_continuation_status(db, other)
                ids.update(other_ids)

    # Include pipeline ancestors before releasing their claims, and include the
    # terminal task now: finish() hasn't recorded a deferred callback for it yet.
    linked = subtasks.dependency_delivery_rows(db, sorted(ids))
    released = subtasks.release_deferred_callbacks(db, [row["id"] for row in linked], inline=True)
    deliveries = {row["id"]: row for row in (*rows, *released)}
    receipts = [deliveries[tid] for tid in sorted(deliveries)]
    summary = subtasks.dependency_digest(receipts, include_error=True)
    reply = "\n\n".join(filter(None, (
        error + " 请确认接下来的处理方式。", summary, _blocking_steps(db, snapshot),
    )))
    resume, wrap = _BREAKER_OPTIONS.get(kind, _BREAKER_OPTIONS[None])
    card, _ = decisions.normalize_decision({
        "title": "自动续跑已熔断", "question": "接下来如何处理这条续跑链？",
        "allow_delegate": False, "allow_custom": True,
        "options": [
            {"id": "resume", "label": resume, "recommended": True},
            {"id": "wrap", "label": wrap},
            {"id": "stop", "label": "终止本条续跑链", "action": "dismiss"},
        ],
    })
    card["circuit_break"] = {"plan_id": plan["id"], "root_message_id": root, "blocker_kind": kind, "streak": streak}
    domain = storage.redirect(db, plan["space_id"]) if plan["space_id"] else None
    mid = db.execute(
        """INSERT INTO messages(domain,content,reply,decision,created_at,archived,system_record,context_kind)
           VALUES(?,'',?,?,?,0,0,'system_notice')""",
        (domain, reply, json.dumps(card, ensure_ascii=False), stamp),
    ).lastrowid
    storage.sync_message_fts(db, mid, "", reply)
    linked_card = db.execute(
        """UPDATE continuation_plans SET message_id=?,dependency_context=?
           WHERE id=? AND status='failed' AND halt_reason=? AND message_id IS NULL""",
        (mid, _delivery_context(plan, receipts), plan["id"], reason),
    )
    if linked_card.rowcount != 1:
        raise RuntimeError("Failed to link the continuation circuit breaker decision")
    media_ids = {row["id"] for row in released}
    if terminal_task_id is not None:
        media_ids.add(terminal_task_id)
    media.move(db, media.pending_images(db, sorted(media_ids)), mid)
    _close_callback_decisions(db, sorted(chain_ids.union(deliveries)), mid, circuit_break=True)
    db.notify("chat_done", mid)
    db.notify_decision(mid)
    db.notify_domain("decision.required", {"message_id": mid, "title": card["title"], "summary": error})
    return True


def _fail_pending(db, plan, error, *, progress=(0, None)):
    from backend.runtime import subtasks

    stamp = _now()
    changed = db.execute(
        """UPDATE continuation_plans SET status='failed',error=?,updated_at=?,completed_at=?,
                  no_progress_streak=?,progress_snapshot=? WHERE id=? AND status='pending'""",
        (error, stamp, stamp, *progress, plan["id"]),
    )
    if changed.rowcount:
        storage.invalidate_continuation_status(db, plan)
        rows = subtasks.release_deferred_callbacks(db, plan_task_ids(plan), inline=True)
        summary = subtasks.dependency_digest(rows, include_error=True)
        _save_delivery_items(db, plan, rows)
        reply = f"自动续跑 #{plan['id']} 未执行。{error}"
        mid = _insert_message(db, plan, "", reply + (f"\n\n{summary}" if summary else ""))
        db.execute(
            "UPDATE continuation_plans SET message_id=? WHERE id=? AND status='failed'", (mid, plan["id"])
        )
        media.move(db, media.pending_images(db, [row["id"] for row in rows]), mid)
        db.notify("chat_done", mid)
    return "failed" if changed.rowcount == 1 else None


def _budget_route():
    from backend.agent import preferences
    from backend.api.settings import _selection
    from backend.runtime import adapters

    provider, override = _selection(preferences.parse(preferences.read(), preserve_main=True))
    provider = adapters.resolve_auto_provider() if provider == "auto" else provider

    from backend.core import config

    settings = storage.get_settings()
    default = (os.getenv("OLLAMA_FAST_MODEL") or os.getenv("OLLAMA_STRONG_MODEL")
               if provider == "ollama" else config.DEEPSEEK_MODEL if provider == "deepseek" else "")
    return provider, override or settings.get(f"provider_model:{provider}") or settings.get(f"{provider}_model") or default or "default"


def _evaluate(db, plan_id, *, terminal_task_id=None):
    from backend.runtime.subtasks import (
        delivery_status,
        dependency_delivery_rows,
        dependency_digest,
        is_async_wrapup_delivery,
    )

    # An earlier evaluation in this transaction may have cancelled this plan.
    plan = db.execute("SELECT * FROM continuation_plans WHERE id=? AND status='pending'", (plan_id,)).fetchone()
    if plan is None or plan["wait_for_event"]:
        return None
    ids = plan_task_ids(plan)
    if not ids:
        return _fail_pending(db, plan, "前置子任务编号列表损坏。")
    if plan["chain_key"]:
        edges = db.execute("SELECT upstream_node_id,policy FROM plan_edges WHERE plan_id=? AND downstream_node_id=?",
                           (plan_id, f"wake:{plan_id}")).fetchall()
        if {(f"task:{tid}", plan["trigger_mode"]) for tid in ids} != set(map(tuple, edges)):
            return _fail_pending(db, plan, "前置依赖不一致。")
    rows = _dependencies(db, plan["wait_for_subtask_ids"])
    if len(rows) != len(ids):
        return _fail_pending(db, plan, "部分前置子任务已不存在。")
    if any(row["recovery_mode"] == "unknown" for row in rows):
        return _fail_pending(db, plan, "前置执行结果未知，待人工核验。")
    if any(row["status"] not in TERMINAL for row in rows):
        return "pending"
    snapshot = build_progress_snapshot(db, rows)
    # Only the plan that produced this source message is the preceding hop.
    # Plans sharing the root can belong to different branches.
    parent = db.execute(
        """SELECT progress_snapshot,no_progress_streak FROM continuation_plans
           WHERE message_id=?""",
        (plan["source_message_id"],),
    ).fetchone()
    prev = _read_snapshot(parent["progress_snapshot"]) if parent else None
    streak = 0 if evaluate_progress(snapshot, prev) else (parent["no_progress_streak"] if prev else 0) + 1
    progress = (streak, json.dumps(snapshot, sort_keys=True, separators=(",", ":")))
    if streak >= MAX_NO_PROGRESS_STREAK:
        return "tripped" if _trip_circuit_breaker(
            db, plan, rows, snapshot, progress, terminal_task_id=terminal_task_id,
        ) else None
    # A terminal execution may still have a partial, blocked, or auth-gated delivery.
    bad = []
    for row in rows:
        outcome = delivery_status(row)
        if outcome != "done" and not (outcome == "partial" and is_async_wrapup_delivery(row, db=db)):
            label = "cancelled" if row["status"] == "cancelled" else outcome
            bad.append(f"#{row['id']}（{label}）")
    if plan["trigger_mode"] == "all_succeeded" and bad:
        return _fail_pending(
            db, plan, f"要求前置子任务全部成功，未成功任务为 {'、'.join(bad)}。", progress=progress,
        )
    if plan["hop_count"] >= plan["max_hops"]:
        return _fail_pending(db, plan, f"已达到 {plan['max_hops']} 跳上限。", progress=progress)
    context = dependency_digest(dependency_delivery_rows(db, ids), include_error=True)
    provider, model = _budget_route()
    pipeline = budget_guard.join_continuation(db, plan["root_message_id"], rows)
    hit = budget_guard.check(db, budget_guard.classify_billing_tier(provider, model), pipeline=pipeline)
    if hit:
        budget_guard.pause_plan(db, plan, hit, context=context, progress=progress)
        return "pending"
    stamp = _now()
    changed = db.execute(
        """UPDATE continuation_plans SET status='triggered',hop_count=hop_count+1,
             triggered_at=?,updated_at=?,dependency_context=?,no_progress_streak=?,progress_snapshot=?
             WHERE id=? AND status='pending'""",
        (stamp, stamp, context, *progress, plan_id),
    )
    if changed.rowcount == 1:
        storage.invalidate_continuation_status(db, plan)
        return "triggered"
    return None


def on_terminal(db, subtask_id):
    """Evaluate using the final task state in the same write transaction."""
    plans = db.execute(
        """SELECT id FROM continuation_plans AS plan WHERE status='pending'
           AND EXISTS(
               SELECT 1 FROM json_each(
                   CASE WHEN json_valid(plan.wait_for_subtask_ids)
                        THEN plan.wait_for_subtask_ids ELSE '[]' END
               ) WHERE value=?
           ) ORDER BY id""",
        (subtask_id,),
    ).fetchall()
    claims = {"triggered": [], "pending": [], "failed": [], "tripped": []}
    for plan in plans:
        status = _evaluate(db, plan["id"], terminal_task_id=subtask_id)
        if status:
            claims[status].append(plan["id"])
    return TerminalClaimResult(**{f"{status}_plan_ids": tuple(ids) for status, ids in claims.items()})


def recover():
    from backend.runtime import subtasks

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for plan in db.execute(
            "SELECT id FROM continuation_plans WHERE status='pending' ORDER BY id"
        ).fetchall():
            _evaluate(db, plan["id"])
        for plan in db.execute(f"SELECT * FROM continuation_plans {_READY} AND message_id IS NOT NULL").fetchall():
            mid = plan["message_id"]
            turn = storage.fetch_turn(db, mid)
            if turn is None:
                _settle_missing_turn(db, plan, mid)
            elif turn["reply"] or turn["decision"]:
                settle_delivery(db, plan["id"], mid)
            elif plan["resource_key"] and not plan["budget_checkpoint"]:
                settle_delivery(db, plan["id"], mid, "变更结果未知，请核验后再继续。")
            elif plan["wait_for_event"] and not plan["budget_checkpoint"]:
                settle_delivery(db, plan["id"], mid, "事件处理被中断，请核对已完成的操作。")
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


def next_turn(*, source_enabled=None):
    """Called under the main-chat lock. Reuse any turn created before a restart."""
    from backend.runtime import subtasks

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for plan in db.execute(
            f"""SELECT * FROM continuation_plans {_READY}
                ORDER BY message_id IS NULL, message_id, id"""
        ).fetchall():
            mid = plan["message_id"]
            turn = None
            if mid is not None:
                turn = storage.fetch_turn(db, mid)
                if turn is None:
                    _settle_missing_turn(db, plan, mid)
                    continue
                if turn["reply"] or turn["decision"]:
                    settle_delivery(db, plan["id"], mid)
                    continue
            event = plan["wait_for_event"]
            if event and source_enabled and not source_enabled(event.split(":")[0]):
                _settle(db, plan["id"], "事件来源已停用")
                continue
            provider, model = _budget_route()
            pipeline = budget_guard.canonical_pipeline(db, f"chain:{plan['root_message_id']}")
            tier = budget_guard.classify_billing_tier(provider, model)
            hit = budget_guard.check(db, tier, pipeline=pipeline)
            if hit:
                budget_guard.pause_plan(db, plan, hit)
                continue
            if dag.claim_node(db, f"wake:{plan['id']}", plan["resource_key"], f"plan:{plan['id']}") != "running":
                continue
            if mid is None:
                content = f"【自动续跑 #{plan['id']}】\n{plan['next_instruction']}"
                mid = _insert_message(db, plan, content, "")
                db.execute(
                    "UPDATE continuation_plans SET message_id=?,updated_at=? WHERE id=?",
                    (mid, _now(), plan["id"]),
                )
                turn = storage.fetch_turn(db, mid)
            execution = f"continuation:{plan['id']}"
            budget_guard.record(db, "continuation", provider, tier, pipeline=pipeline, execution=execution, runs=1)
            turn["_budget_pipeline"] = pipeline
            turn["_budget_execution"] = execution
            turn["_budget_plan"] = plan["id"]
            if plan["desired_base_sha"]:
                turn["_wake_base"] = {key: plan[key] for key in
                                      ("desired_base_sha", "resource_key", "wait_for_subtask_ids")}
            if plan["budget_checkpoint"]:
                turn["_budget_checkpoint"] = json.loads(plan["budget_checkpoint"])
            if event:
                turn["_continuation_context"] = json.loads(plan["dependency_context"])
                storage.mark_turn_tainted(mid, "plugin:" + event.split(":")[0], db=db)
                return plan["id"], turn
            attempts = subtasks.continuation_delivery_attempts(db, plan_task_ids(plan))
            images = media.continuation_images(db, attempts)
            turn["_continuation_context"] = (
                {"digest": plan["dependency_context"], "images": images}
                if images else plan["dependency_context"]
            )
            turn["_continuation_delivery_attempts"] = attempts
            snapshot = _read_snapshot(plan["progress_snapshot"])
            turn["_continuation_blocker_kind"] = _dominant_blocker(snapshot) if snapshot else None
            return plan["id"], turn
    return None


def _settle(db, plan_id, error=None, *, stopped=False):
    stamp = _now()
    if stopped:
        status, error = "cancelled", STOPPED_ERROR
    else:
        status = "failed" if error else "triggered"
    plan = db.execute(
        """UPDATE continuation_plans SET status=?,error=?,completed_at=?,updated_at=?,budget_checkpoint=NULL
           WHERE id=? AND status='triggered' AND completed_at IS NULL
           RETURNING source_message_id,message_id""",
        (status, error, stamp, stamp, plan_id),
    ).fetchone()
    if plan:
        storage.invalidate_continuation_status(db, plan)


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
        error = error or i18n.ui_text(db, "chat.no_reply")
    _settle(db, plan_id, error, stopped=stopped)
    if plan["wait_for_event"]:
        if error and not reply:
            db.execute("UPDATE messages SET reply=? WHERE id=?", (error, mid))
            storage.sync_message_fts(db, mid)
        return
    ids = plan_task_ids(plan)
    if error or stopped:
        rows = subtasks.release_deferred_callbacks(db, ids, inline=True)
        summary = subtasks.dependency_digest(rows, include_error=True)
        notice = i18n.ui_text(db, "chat.stopped") if stopped else i18n.ui_text(db, "chat.continuation_failed", error=error)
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
