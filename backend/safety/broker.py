"""In-flight approval broker: dual async/sync waiters, one-time action tokens, audit log, and crash recovery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from backend.core import config, decision_state, events, fs_security
from backend.core.storage import database, reply_anchor
from backend.safety import action_tokens
from backend.safety.policy import (
    PolicyDecision,
    PolicyEngine,
    SafetyContext,
    get_policy_engine,
    get_safety_context,
    redact_preview,
)

logger = logging.getLogger(__name__)

DecisionScope = Literal["once", "session", "rule", "deny"]


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _expires_iso(ttl_sec: float) -> str:
    return (datetime.now().astimezone() + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ApprovalGrant:
    approved: bool
    status: Literal["approved", "denied", "expired", "cancelled", "short_circuited"]
    approval_id: str | None = None
    decision_scope: str | None = None
    reason: str = ""
    token: str | None = None


class _Waiter:
    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        future: asyncio.Future[ApprovalGrant] | None = None,
        sync_event: threading.Event | None = None,
        emit_event: Callable[[dict[str, Any]], None] | None = None,
        message_id: int | None = None,
    ) -> None:
        self.loop = loop
        self.future = future
        self.sync_event = sync_event
        self.emit_event = emit_event
        self.message_id = message_id
        self.result: ApprovalGrant | None = None

    def set_result(self, grant: ApprovalGrant) -> None:
        self.result = grant
        if self.sync_event is not None:
            self.sync_event.set()
        if self.loop is not None and self.future is not None:
            def _finish() -> None:
                if self.future is not None and not self.future.done():
                    self.future.set_result(grant)

            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(_finish)


def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item.pop("idempotency_key", None)
    for key in ("impact_scope", "suggested_rule"):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            try:
                item[key] = json.loads(raw)
            except json.JSONDecodeError:
                item[key] = None
        elif not isinstance(raw, dict):
            item[key] = None
    return item


def pending_approval_item(row):
    approval = _row_to_dict(row)
    return {
        **decision_state.approval_state(approval),
        "kind": "approval",
        "message_id": approval["message_id"],
        "subtask_id": approval["subtask_id"],
        "created_at": approval["created_at"],
        "approval": approval,
    }


class ApprovalBroker:
    """Coordinates blocking pre-execution safety approvals across async and sync paths."""

    def __init__(self, policy: PolicyEngine | None = None) -> None:
        self._policy = policy or get_policy_engine()
        self._lock = threading.Lock()
        self._waiters: dict[str, _Waiter] = {}
        # (turn_key, fingerprint) -> consecutive denial count in the same turn
        self._turn_denials: dict[tuple[str, str], int] = {}
        self._hook_secret = secrets.token_urlsafe(32)
        # Optional subtask lifecycle callbacks wired by backend.runtime.subtasks
        self._on_subtask_enter_wait: Callable[[int, int, str, str], None] | None = None
        self._on_subtask_exit_wait: Callable[[int, int, str, str, str], None] | None = None
        self._on_subtask_keepalive: Callable[[int, int], None] | None = None

    def has_waiters(self):
        with self._lock:
            return bool(self._waiters)

    @property
    def hook_secret(self) -> str:
        return self._hook_secret

    def register_subtask_hooks(
        self,
        *,
        on_enter: Callable[[int, int, str, str], None],
        on_exit: Callable[[int, int, str, str, str], None],
        on_keepalive: Callable[[int, int], None],
    ) -> None:
        self._on_subtask_enter_wait = on_enter
        self._on_subtask_exit_wait = on_exit
        self._on_subtask_keepalive = on_keepalive

    def verify_and_consume_token(self, token, expected_fingerprint, **binding) -> bool:
        try:
            with database() as db:
                return action_tokens.consume(db, token, expected_fingerprint, _now_iso(), **binding)
        except sqlite3.Error:
            logger.warning("Failed to consume approval token")
            return False

    # --- Audit Logging (SQLite + JSONL) ---

    def record_audit(
        self,
        *,
        ctx: SafetyContext,
        tool_name: str,
        decision: PolicyDecision,
        outcome: str,
        approval_id: str | None = None,
        reason: str = "",
    ) -> None:
        stamp = _now_iso()
        safe_preview = redact_preview(decision.preview, max_len=1500)
        safe_reason = redact_preview(reason, max_len=500)
        entry = {
            "created_at": stamp,
            "scope_type": ctx.scope_type,
            "message_id": ctx.message_id,
            "subtask_id": ctx.subtask_id,
            "adapter": ctx.adapter,
            "tool_name": tool_name,
            "risk_level": decision.level,
            "category": decision.category,
            "rule_id": decision.rule_id,
            "fingerprint": decision.fingerprint,
            "action_summary": decision.summary,
            "command_preview": safe_preview,
            "outcome": outcome,
            "approval_id": approval_id,
            "reason": safe_reason,
        }
        try:
            with database() as db:
                db.execute(
                    """INSERT INTO safety_audit_log(
                         created_at, scope_type, message_id, subtask_id, adapter,
                         tool_name, risk_level, category, rule_id, fingerprint,
                         action_summary, command_preview, outcome, approval_id, reason
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        entry["created_at"],
                        entry["scope_type"],
                        entry["message_id"],
                        entry["subtask_id"],
                        entry["adapter"],
                        entry["tool_name"],
                        entry["risk_level"],
                        entry["category"],
                        entry["rule_id"],
                        entry["fingerprint"],
                        entry["action_summary"],
                        entry["command_preview"],
                        entry["outcome"],
                        entry["approval_id"],
                        entry["reason"],
                    ),
                )
        except sqlite3.Error:
            logger.warning("Failed to write safety_audit_log to SQLite")

        try:
            audit_dir = config.ROOT / "audit"
            if fs_security.IS_WINDOWS:
                fs_security.ensure_private_dir(audit_dir)
            else:
                audit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            jsonl_path = audit_dir / "safety.jsonl"
            if not jsonl_path.is_symlink():
                fd = fs_security.open_regular_nofollow(
                    jsonl_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600,
                )
                with os.fdopen(fd, "a", encoding="utf8") as fh:
                    if fs_security.IS_WINDOWS:
                        fs_security.verify_private_path(jsonl_path, fd=fh.fileno())
                    fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        except (OSError, ValueError):
            logger.warning("Failed to append safety.jsonl audit file")

    # --- Anti-nag Short Circuit ---

    def _is_short_circuited(self, turn_key: str, fingerprint: str) -> bool:
        with self._lock:
            return self._turn_denials.get((turn_key, fingerprint), 0) >= 2

    def _note_denial(self, turn_key: str, fingerprint: str) -> None:
        with self._lock:
            key = (turn_key, fingerprint)
            self._turn_denials[key] = self._turn_denials.get(key, 0) + 1
            if len(self._turn_denials) > 512:
                # Trim oldest entries
                for old_key in list(self._turn_denials.keys())[:128]:
                    self._turn_denials.pop(old_key, None)

    def clear_turn_denials(self, turn_key: str | None = None) -> None:
        with self._lock:
            if turn_key is None:
                self._turn_denials.clear()
            else:
                for key in [k for k in self._turn_denials if k[0] == turn_key]:
                    self._turn_denials.pop(key, None)

    # --- Persistence & Queries ---

    def _create_pending_record(
        self,
        ctx: SafetyContext,
        tool_name: str,
        decision: PolicyDecision,
        ttl_sec: float,
        *,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        if decision.level not in ("L1", "L2"):
            raise ValueError("仅 L1/L2 操作可发起审批")
        approval_id = approval_id or str(uuid.uuid4())
        created = _now_iso()
        expires = _expires_iso(ttl_sec)
        safe_preview = redact_preview(decision.preview, max_len=4000)
        impact_json = json.dumps(dict(decision.impact_scope or {}, confirmation=decision.level), ensure_ascii=False)
        suggested_json = (
            json.dumps(decision.suggested_rule, ensure_ascii=False)
            if decision.suggested_rule
            else None
        )
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            from backend.runtime.live_input import approval_current

            if not approval_current(db, ctx.session_key):
                raise ValueError("项目执行已结束")
            if ctx.subtask_id is not None and self._attempt_ended(db, ctx.subtask_id, ctx.subtask_attempt):
                raise ValueError("本次任务已结束")
            if ctx.scope_type == "main_chat" and ctx.message_id is not None:
                ctx.message_id = reply_anchor(db, ctx.message_id)
                with self._lock:
                    waiter = self._waiters.get(approval_id)
                    if waiter is not None:
                        waiter.message_id = ctx.message_id
            row = db.execute(
                """INSERT INTO approvals(
                     id, scope_type, message_id, subtask_id, subtask_attempt,
                     adapter, risk_level, category, tool_name, action_summary,
                     command_preview, impact_scope, rule_id, fingerprint,
                     session_key, suggested_rule, status, created_at, expires_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)
                   RETURNING *""",
                (
                    approval_id,
                    ctx.scope_type,
                    ctx.message_id,
                    ctx.subtask_id,
                    ctx.subtask_attempt,
                    ctx.adapter,
                    decision.level,
                    decision.category,
                    tool_name,
                    decision.summary,
                    safe_preview,
                    impact_json,
                    decision.rule_id,
                    decision.fingerprint,
                    ctx.session_key,
                    suggested_json,
                    created,
                    expires,
                ),
            ).fetchone()
            action_tokens.pending(db, row, decision)
        events.emit_domain_event("approval.required", {
            "approval_id": approval_id, "tool_name": tool_name,
            "summary": decision.summary, "scope_type": ctx.scope_type,
        })
        return _row_to_dict(row)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with database() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            return _row_to_dict(row) if row else None

    def list_approvals(
        self,
        *,
        status: str | None = None,
        subtask_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if subtask_id is not None:
            clauses.append("subtask_id=?")
            params.append(subtask_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(200, limit)))
        with database() as db:
            rows = db.execute(
                f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_dict(r) for r in rows]

    # --- Resolve / Expire / Cancel ---

    def _broadcast_resolved(self, record: dict[str, Any], waiter: _Waiter | None) -> None:
        events.publish("approval_resolved", record["id"], {"approval": record})
        events.publish("decision_updated", record["id"], {
            **decision_state.approval_state(record), "message_id": record["message_id"], "inbox_item": None,
        })
        if waiter is not None and waiter.emit_event is not None:
            with suppress(Exception):
                waiter.emit_event({"approval_resolved": record})

    @staticmethod
    def _attempt_ended(db, tid, attempt):
        return db.execute(
            """SELECT 1 FROM subtasks WHERE id=? AND
               (status NOT IN ('running','waiting_approval') OR attempt != ?)""",
            (tid, attempt),
        ).fetchone() is not None

    def resolve(
        self,
        approval_id: str,
        decision_scope: DecisionScope,
        reason: str = "",
        *,
        guard: decision_state.DecisionGuard | None = None,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending approval independently of the active chat."""
        guard = guard or decision_state.DecisionGuard()
        clean_reason = redact_preview((reason or "").strip(), max_len=500)
        new_status: Literal["approved", "denied"] = "denied" if decision_scope == "deny" else "approved"

        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not row:
                raise KeyError("审批请求不存在")
            existing = _row_to_dict(row)
            if existing["risk_level"] == "L3" and decision_scope != "deny":
                raise ValueError("禁止批准 L3 操作")
            if existing["tool_name"] == "native_command" and decision_scope not in ("once", "deny"):
                raise ValueError("此命令只能批准一次或拒绝")
            from backend.runtime.live_input import approval_current

            if not approval_current(db, existing["session_key"]):
                raise decision_state.conflict(decision_state.approval_state(existing), existing)
            if decision_state.check(
                guard, decision_state.approval_state(existing), existing, row["idempotency_key"],
                compatible_replay=decision_scope == row["decision_scope"],
            ):
                return existing
            if existing["risk_level"] == "L2" and decision_scope not in ("once", "deny"):
                raise ValueError("高风险操作只能批准一次或拒绝")
            resolved_at = _now_iso()
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            expired = expires_at <= datetime.now(UTC)
            stale = existing["subtask_id"] is not None and self._attempt_ended(
                db, existing["subtask_id"], existing["subtask_attempt"],
            )
            if stale:
                record = self._write_terminal(db, approval_id, "cancelled", "本次任务已结束", resolved_at)
            elif expired:
                record = self._write_terminal(db, approval_id, "expired", "审批已超时", resolved_at)
            else:
                updated = db.execute(
                    """UPDATE approvals
                       SET status=?, decision_scope=?, decision_reason=?, resolved_at=?,
                           version=version+1, idempotency_key=?, resolved_by_client=?
                       WHERE id=? AND status='pending' AND version=?
                       RETURNING *""",
                    (new_status, decision_scope, clean_reason or None, resolved_at,
                     guard.idempotency_key, client_id, approval_id, existing["version"]),
                ).fetchone()
                token = action_tokens.activate(db, approval_id) if new_status == "approved" else None
                record = _row_to_dict(updated)
                db.notify("briefing")
                suggested = existing.get("suggested_rule") or {}
                if decision_scope == "rule":
                    self._policy.add_persistent_rule(existing.get("suggested_rule"))

        if expired or stale:
            self._release_waiter(record, ApprovalGrant(
                approved=False, status=record["status"], approval_id=approval_id, reason=record["decision_reason"],
            ))
            raise decision_state.conflict(decision_state.approval_state(record), record)

        if decision_scope in ("rule", "session"):
            match_key = suggested.get("match_key") or f"fp:{existing['tool_name']}:{existing['fingerprint']}"
            key = existing["session_key"]
            if key.startswith("lead:live:"):
                # A stop can commit between recording the decision and installing
                # its session grant. Serialize the final check with retirement.
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if approval_current(db, key):
                        self._policy.allow_for_session(key, match_key)
            else:
                self._policy.allow_for_session(key, match_key)

        grant = ApprovalGrant(
            approved=(new_status == "approved"),
            status=new_status,
            approval_id=approval_id,
            decision_scope=decision_scope,
            reason=clean_reason,
            token=token,
        )

        self._release_waiter(record, grant)
        return record

    def _release_waiter(self, record, grant):
        with self._lock:
            waiter = self._waiters.pop(record["id"], None)
        if waiter is not None:
            waiter.set_result(grant)
        self._broadcast_resolved(record, waiter)

    @staticmethod
    def _write_terminal(db, approval_id, status, reason, resolved_at):
        row = db.execute(
            """UPDATE approvals
               SET status=?, decision_reason=?, resolved_at=?, version=version+1
               WHERE id=? AND (status='pending' OR (status='approved' AND consumed_at IS NULL))
               RETURNING *""",
            (status, reason, resolved_at, approval_id),
        ).fetchone()
        if row:
            db.notify("briefing")
        return _row_to_dict(row) if row else None

    def _finalize_terminal(
        self,
        approval_id: str,
        status: Literal["expired", "cancelled"],
        reason: str,
    ) -> dict[str, Any] | None:
        with database() as db:
            record = self._write_terminal(db, approval_id, status, reason, _now_iso())
        if record is None:
            return None
        self._release_waiter(record, ApprovalGrant(
            approved=False, status=status, approval_id=approval_id, reason=reason,
        ))
        return record

    def cancel_for_subtask(self, subtask_id: int, reason: str = "子任务已取消", *, attempt: int | None = None) -> int:
        with database() as db:
            db.execute("""UPDATE approvals SET status='cancelled',decision_reason=?,version=version+1
                          WHERE subtask_id=? AND status='approved' AND consumed_at IS NULL AND (? IS NULL OR subtask_attempt=?)""",
                       (reason, subtask_id, attempt, attempt))
            rows = db.execute(
                "SELECT id FROM approvals WHERE subtask_id=? AND status='pending' "
                "AND (? IS NULL OR subtask_attempt=? OR subtask_attempt IS NULL)",
                (subtask_id, attempt, attempt),
            ).fetchall()
        count = 0
        for row in rows:
            if self._finalize_terminal(row["id"], "cancelled", reason) is not None:
                count += 1
        return count

    def revoke_execution(self, db, session_key, *, clear_session=True):
        reason = "项目已收到新要求或已停止本次执行"
        rows = db.execute("""SELECT id FROM approvals WHERE session_key=?
                             AND (status='pending' OR (status='approved' AND consumed_at IS NULL))""",
                          (session_key,)).fetchall()
        for (aid,) in rows:
            record = self._write_terminal(db, aid, "cancelled", reason, _now_iso())
            if record:
                grant = ApprovalGrant(approved=False, status="cancelled", approval_id=aid, reason=reason)
                db.after_commit(lambda r=record, g=grant: self._release_waiter(r, g))
        if clear_session:
            db.after_commit(lambda: self._policy.clear_session(session_key))

    def revoke_message(self, db, message_id):
        reason = "确认卡已关闭或被替代"
        db.execute("""UPDATE approvals SET status='cancelled', decision_reason=?,version=version+1
                      WHERE message_id=? AND status='approved' AND consumed_at IS NULL""", (reason, message_id))
        rows = db.execute("SELECT id FROM approvals WHERE message_id=? AND status='pending'",
                          (message_id,)).fetchall()
        for (aid,) in rows:
            record = self._write_terminal(db, aid, "cancelled", reason, _now_iso())
            if record:
                grant = ApprovalGrant(approved=False, status="cancelled", approval_id=aid, reason=reason)
                db.after_commit(lambda r=record, g=grant: self._release_waiter(r, g))

    def cancel_for_message(self, message_id: int, reason: str = "用户停止了当前回复") -> int:
        with database() as db:
            db.execute("""UPDATE approvals SET status='cancelled',decision_reason=?,version=version+1
                          WHERE message_id=? AND status='approved' AND consumed_at IS NULL""",
                       (reason, message_id))
            rows = db.execute(
                "SELECT id FROM approvals WHERE message_id=? AND status='pending'",
                (message_id,),
            ).fetchall()
        count = 0
        for row in rows:
            if self._finalize_terminal(row["id"], "cancelled", reason) is not None:
                count += 1
        return count

    def is_waiting_for_message(self, message_id: int) -> bool:
        with self._lock:
            return any(waiter.message_id == message_id for waiter in self._waiters.values())

    def recover(self) -> int:
        """Expire any leftover pending approvals after service restart (fail-closed)."""
        resolved_at = _now_iso()
        with database() as db:
            rows = db.execute(
                """UPDATE approvals
                   SET status='expired', decision_reason='服务重启，原挂起操作已取消', resolved_at=?, version=version+1
                   WHERE status='pending' OR (status='approved' AND consumed_at IS NULL)
                   RETURNING id""",
                (resolved_at,),
            ).fetchall()
        with self._lock:
            self._waiters.clear()
        return len(rows)

    # --- Blocking Waiters (Async & Sync) ---

    async def request_and_wait(
        self,
        tool_name: str,
        decision: PolicyDecision,
        *,
        ctx: SafetyContext | None = None,
        cancel_event: asyncio.Event | None = None,
        ttl_override: float | None = None,
    ) -> ApprovalGrant:
        """Suspend an async tool call until user resolves, cancels, or TTL expires (fail-closed)."""
        eff_ctx = ctx or get_safety_context()
        if decision.level == "L3":
            self.record_audit(
                ctx=eff_ctx,
                tool_name=tool_name,
                decision=decision,
                outcome="hard_denied",
                reason=decision.summary,
            )
            return ApprovalGrant(
                approved=False,
                status="denied",
                reason=decision.summary,
            )

        if self._is_short_circuited(eff_ctx.turn_key, decision.fingerprint):
            reason = "同一高危操作在本轮已被连续拒绝 2 次，已自动拦截，请改用安全方案"
            self.record_audit(
                ctx=eff_ctx,
                tool_name=tool_name,
                decision=decision,
                outcome="short_circuited",
                reason=reason,
            )
            return ApprovalGrant(approved=False, status="short_circuited", reason=reason)

        ttl = ttl_override if ttl_override is not None else float(self._policy.ttl_for(eff_ctx.scope_type))
        approval_id = str(uuid.uuid4())

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalGrant] = loop.create_future()
        waiter = _Waiter(
            loop=loop,
            future=future,
            emit_event=eff_ctx.emit_event,
            message_id=eff_ctx.message_id,
        )
        with self._lock:
            self._waiters[approval_id] = waiter

        create_record = asyncio.create_task(asyncio.to_thread(
            self._create_pending_record, eff_ctx, tool_name, decision, ttl,
            approval_id=approval_id,
        ))
        try:
            record = await asyncio.shield(create_record)
        except asyncio.CancelledError:
            try:
                # The database write can still finish after the request is cancelled.
                with suppress(Exception):
                    await create_record
                    await asyncio.to_thread(self._finalize_terminal, approval_id, "cancelled", "任务已取消")
            finally:
                with self._lock:
                    self._waiters.pop(approval_id, None)
            raise
        except Exception:
            with self._lock:
                self._waiters.pop(approval_id, None)
            raise

        # Enter waiting_approval for subtask (frees SUBTASK_CONCURRENCY slot & pauses idle timeout)
        entered_subtask_wait = False
        if (
            eff_ctx.scope_type == "subtask"
            and eff_ctx.subtask_id is not None
            and eff_ctx.subtask_attempt is not None
            and self._on_subtask_enter_wait is not None
        ):
            await asyncio.to_thread(
                self._on_subtask_enter_wait,
                eff_ctx.subtask_id,
                eff_ctx.subtask_attempt,
                approval_id,
                decision.summary,
            )
            entered_subtask_wait = True

        if waiter.result is None:
            events.publish("approval_required", approval_id, {"approval": record})
            item = pending_approval_item(record)
            events.publish("decision_updated", approval_id, {**item, "inbox_item": item})
        if waiter.result is None and eff_ctx.emit_event is not None:
            with suppress(Exception):
                eff_ctx.emit_event({"approval_required": record})

        async def _keepalive() -> None:
            if not entered_subtask_wait or self._on_subtask_keepalive is None:
                return
            while not future.done():
                await asyncio.sleep(30)
                if future.done():
                    break
                with suppress(Exception):
                    await asyncio.to_thread(
                        self._on_subtask_keepalive,
                        eff_ctx.subtask_id,  # type: ignore[arg-type]
                        eff_ctx.subtask_attempt,  # type: ignore[arg-type]
                    )

        keepalive_task = asyncio.create_task(_keepalive()) if entered_subtask_wait else None
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        token = eff_ctx.cancel_token
        if token is not None and token.is_cancelled:
            await asyncio.to_thread(self._finalize_terminal, approval_id, "cancelled", "用户停止了当前回复")
        grant: ApprovalGrant
        try:
            wait_set: set[asyncio.Future[Any]] = {future}
            if cancel_task is not None:
                wait_set.add(cancel_task)
            done, _ = await asyncio.wait(wait_set, timeout=ttl, return_when=asyncio.FIRST_COMPLETED)
            if (cancel_task is not None and cancel_task in done) or (token is not None and token.is_cancelled):
                await asyncio.to_thread(self._finalize_terminal, approval_id, "cancelled", "任务已取消")
                grant = ApprovalGrant(approved=False, status="cancelled", approval_id=approval_id, reason="任务已取消")
            elif future in done:
                grant = future.result()
            else:
                timeout_msg = "审批超时未响应，按安全策略自动拒绝"
                await asyncio.to_thread(self._finalize_terminal, approval_id, "expired", timeout_msg)
                grant = ApprovalGrant(approved=False, status="expired", approval_id=approval_id, reason=timeout_msg)
        except asyncio.CancelledError:
            await asyncio.to_thread(self._finalize_terminal, approval_id, "cancelled", "任务已取消")
            raise
        finally:
            if keepalive_task is not None:
                keepalive_task.cancel()
                with suppress(asyncio.CancelledError):
                    await keepalive_task
            if cancel_task is not None:
                cancel_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cancel_task
            with self._lock:
                self._waiters.pop(approval_id, None)
            if (
                entered_subtask_wait
                and self._on_subtask_exit_wait is not None
                and eff_ctx.subtask_id is not None
                and eff_ctx.subtask_attempt is not None
            ):
                outcome_status = "approved" if (waiter.result and waiter.result.approved) else "denied"
                outcome_reason = waiter.result.reason if waiter.result else ""
                with suppress(Exception):
                    await asyncio.to_thread(
                        self._on_subtask_exit_wait,
                        eff_ctx.subtask_id,
                        eff_ctx.subtask_attempt,
                        approval_id,
                        outcome_status,
                        outcome_reason or decision.summary,
                    )

        if not grant.approved and grant.status == "denied":
            self._note_denial(eff_ctx.turn_key, decision.fingerprint)
        await asyncio.to_thread(
            self.record_audit,
            ctx=eff_ctx,
            tool_name=tool_name,
            decision=decision,
            outcome=grant.status,
            approval_id=approval_id,
            reason=grant.reason,
        )
        return grant

    def request_and_wait_sync(
        self,
        tool_name: str,
        decision: PolicyDecision,
        *,
        ctx: SafetyContext | None = None,
        cancel_token: Any = None,
        ttl_override: float | None = None,
    ) -> ApprovalGrant:
        """Suspend a synchronous worker thread (e.g. main chat execute_tool) without blocking FastAPI event loop."""
        eff_ctx = ctx or get_safety_context()
        if decision.level == "L3":
            self.record_audit(
                ctx=eff_ctx,
                tool_name=tool_name,
                decision=decision,
                outcome="hard_denied",
                reason=decision.summary,
            )
            return ApprovalGrant(approved=False, status="denied", reason=decision.summary)

        if self._is_short_circuited(eff_ctx.turn_key, decision.fingerprint):
            reason = "同一高危操作在本轮已被连续拒绝 2 次，已自动拦截，请改用安全方案"
            self.record_audit(
                ctx=eff_ctx,
                tool_name=tool_name,
                decision=decision,
                outcome="short_circuited",
                reason=reason,
            )
            return ApprovalGrant(approved=False, status="short_circuited", reason=reason)

        ttl = ttl_override if ttl_override is not None else float(self._policy.ttl_for(eff_ctx.scope_type))
        approval_id = str(uuid.uuid4())

        sync_event = threading.Event()
        waiter = _Waiter(sync_event=sync_event, emit_event=eff_ctx.emit_event, message_id=eff_ctx.message_id)
        with self._lock:
            self._waiters[approval_id] = waiter

        try:
            record = self._create_pending_record(
                eff_ctx, tool_name, decision, ttl, approval_id=approval_id,
            )
        except BaseException:
            with self._lock:
                self._waiters.pop(approval_id, None)
            raise

        token = cancel_token or eff_ctx.cancel_token

        def _on_cancel() -> None:
            self._finalize_terminal(approval_id, "cancelled", "用户停止了当前回复")

        if token is not None and hasattr(token, "add_callback"):
            token.add_callback(_on_cancel)

        events.publish("approval_required", approval_id, {"approval": record})
        item = pending_approval_item(record)
        events.publish("decision_updated", approval_id, {**item, "inbox_item": item})
        if eff_ctx.emit_event is not None:
            with suppress(Exception):
                eff_ctx.emit_event({"approval_required": record})

        try:
            if token is not None and getattr(token, "is_cancelled", False):
                _on_cancel()
            signaled = sync_event.wait(timeout=ttl)
            if signaled and waiter.result is not None:
                grant = waiter.result
            else:
                timeout_msg = "审批超时未响应，按安全策略自动拒绝"
                self._finalize_terminal(approval_id, "expired", timeout_msg)
                grant = ApprovalGrant(approved=False, status="expired", approval_id=approval_id, reason=timeout_msg)
        finally:
            if token is not None and hasattr(token, "remove_callback"):
                token.remove_callback(_on_cancel)
            with self._lock:
                self._waiters.pop(approval_id, None)

        if not grant.approved and grant.status == "denied":
            self._note_denial(eff_ctx.turn_key, decision.fingerprint)
        self.record_audit(
            ctx=eff_ctx,
            tool_name=tool_name,
            decision=decision,
            outcome=grant.status,
            approval_id=approval_id,
            reason=grant.reason,
        )
        return grant


_BROKER = ApprovalBroker()


def get_approval_broker() -> ApprovalBroker:
    return _BROKER
