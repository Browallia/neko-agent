"""Lock-free approval resolution API and loopback-only PreToolUse safety hook endpoint.

Approval resolution runs independently of the main-chat worker.
"""

from __future__ import annotations

import hmac
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.agent.tool_schemas import TOOLS
from backend.core.auth_token import has_proxy_headers
from backend.core.decision_state import DecisionGuard, request_client
from backend.runtime.app_mcp import APP_MCP_ADAPTER, APP_MCP_NAME
from backend.safety.broker import DecisionScope, get_approval_broker
from backend.safety.policy import SafetyContext, get_policy_engine, safety_context

router = APIRouter()

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_APP_MCP_TOOLS = {
    f"mcp_{APP_MCP_NAME}_{schema['function']['name']}": schema["function"]["name"]
    for schema in TOOLS
}


class ResolveApprovalBody(DecisionGuard):
    model_config = ConfigDict(extra="forbid")

    decision: DecisionScope
    reason: str = Field(default="", max_length=500)


class PreToolHookBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool_name: str = Field(min_length=1, max_length=128)
    tool_input: dict[str, Any] = Field(default_factory=dict)
    cwd: str | None = Field(default=None, max_length=1024)
    adapter: str = Field(default="codex", max_length=64)
    scope_type: Literal["main_chat", "subtask"] = "main_chat"
    message_id: int | None = None
    subtask_id: int | None = None
    subtask_attempt: int | None = None
    session_key: str = Field(default="main", max_length=128)
    turn_key: str = Field(default="main", max_length=128)
    ttl_override: float | None = Field(default=None, gt=0, le=3600)


@router.get("/api/approvals")
def list_approvals(
    status: Literal["pending", "approved", "denied", "expired", "cancelled"] | None = Query(None),
    subtask_id: int | None = Query(None, gt=0),
    limit: int = Query(50, ge=1, le=200),
):
    broker = get_approval_broker()
    items = broker.list_approvals(status=status, subtask_id=subtask_id, limit=limit)
    return {"items": items}


@router.post("/api/approvals/{approval_id}/resolve")
def resolve_approval(approval_id: str, body: ResolveApprovalBody, request: Request):
    broker = get_approval_broker()
    try:
        record = broker.resolve(approval_id, body.decision, body.reason, guard=body,
                                client_id=request_client(request))
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0] if exc.args else "审批请求不存在")) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "approval": record}


@router.post("/internal/safety/pre-tool")
async def internal_pre_tool(request: Request, body: PreToolHookBody):
    """Loopback + process-secret authenticated endpoint for Codex/Claude PreToolUse hooks."""
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_HOSTS or has_proxy_headers(request):
        raise HTTPException(403, "仅允许本机回环调用")

    broker = get_approval_broker()
    provided = request.headers.get("x-pa-safety-secret", "")
    if not provided or not hmac.compare_digest(provided, broker.hook_secret):
        raise HTTPException(403, "内部安全秘钥校验失败")
    if body.session_key.startswith("lead:") or body.turn_key.startswith("lead:"):
        raise HTTPException(403, "项目授权仅允许由宿主发起")

    tool_name = body.tool_name
    source = "mcp" if tool_name.lower().startswith("mcp_") else "cli_hook"
    if body.adapter == APP_MCP_ADAPTER:
        # This adapter is used by our authenticated stdio subprocess after resolving
        # invoke_app_tool. Generic CLI hooks and external MCP registries keep their policy.
        tool_name = _APP_MCP_TOOLS.get(tool_name)
        if tool_name is None:
            raise HTTPException(400, "未知内置 MCP 应用工具")
        source = "app_tool"

    policy = get_policy_engine()
    ctx = SafetyContext(
        scope_type=body.scope_type,
        message_id=body.message_id,
        subtask_id=body.subtask_id,
        subtask_attempt=body.subtask_attempt,
        session_key=body.session_key,
        turn_key=body.turn_key,
        workdir=body.cwd,
        adapter=body.adapter,
    )

    if ctx.scope_type == "subtask":
        from backend.core.storage import database

        with database() as db:
            row = db.execute("""SELECT workdir,task_mode FROM subtasks WHERE id=? AND attempt=?
                                 AND status IN ('running','waiting_approval')""",
                             (ctx.subtask_id, ctx.subtask_attempt)).fetchone()
        if not row:
            return {"decision": "deny", "risk_level": "L3", "reason": "任务已失效"}
        ctx.workdir, ctx.task_mode = row["workdir"], row["task_mode"]
        ctx.session_key = f"subtask:{ctx.subtask_id}"
    with safety_context(ctx):
        decision = policy.evaluate(
            tool_name,
            body.tool_input,
            cwd=body.cwd,
            session_key=ctx.session_key,
            adapter=body.adapter,
            source=source,
        )

    if decision.level == "L0":
        return {
            "decision": "allow",
            "risk_level": decision.level,
            "rule_id": decision.rule_id,
            "summary": decision.summary,
        }

    if decision.level == "L3":
        broker.record_audit(
            ctx=ctx,
            tool_name=body.tool_name,
            decision=decision,
            outcome="hard_denied",
            reason=decision.summary,
        )
        return {
            "decision": "deny",
            "risk_level": "L3",
            "rule_id": decision.rule_id,
            "reason": f"安全策略禁止执行：{decision.summary}",
        }

    execution = getattr(request.app.state, "chat_execution", None)
    if execution and ctx.scope_type == "main_chat" and ctx.message_id in (
        execution.root_message_id, execution.reply_message_id,
    ):
        ctx.message_id = execution.reply_message_id
        ctx.turn_key = f"msg:{execution.root_message_id}"
        ctx.cancel_token = execution.cancel_token
        ctx.emit_event = execution.emit
    else:
        execution = None
    try:
        grant = await broker.request_and_wait(
            tool_name,
            decision,
            ctx=ctx,
            ttl_override=body.ttl_override,
        )
    finally:
        if execution and execution.steer_hook:
            execution.steer_hook.notify()
    if not grant.approved:
        return {
            "decision": "deny",
            "risk_level": decision.level,
            "rule_id": decision.rule_id,
            "approval_id": grant.approval_id,
            "status": grant.status,
            "reason": grant.reason or "用户拒绝执行该操作",
        }

    with safety_context(ctx):
        current = policy.evaluate(tool_name, body.tool_input, cwd=body.cwd, session_key=ctx.session_key,
                                  adapter=ctx.adapter, source=source)
    if current.level == "L3" or not broker.verify_and_consume_token(
        grant.token, current.fingerprint, action=tool_name, payload=body.tool_input,
        resource=current.canonical_resource, attempt=ctx.subtask_attempt,
    ):
        return {
            "decision": "deny",
            "risk_level": decision.level,
            "rule_id": decision.rule_id,
            "approval_id": grant.approval_id,
            "reason": "审批一次性令牌校验失败或已被消费",
        }

    return {
        "decision": "allow",
        "risk_level": decision.level,
        "rule_id": decision.rule_id,
        "approval_id": grant.approval_id,
        "decision_scope": grant.decision_scope,
    }
