"""Shared optimistic concurrency and receipt format for decisions."""

from fastapi import HTTPException
from pydantic import BaseModel, Field


class DecisionGuard(BaseModel):
    item_uid: str | None = Field(default=None, max_length=160)
    expected_version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def decision_uid(mid, card):
    return f"decision:{mid}:{card.get('card_id') or f'legacy_{mid}'}"


def decision_version(card):
    return card.get("state_version", 1)


def snapshot(uid, version, status, *, summary=None, resolved_at=None, client_id=None):
    return {
        "item_uid": uid,
        "state_version": version,
        "status": status,
        "resolution_summary": summary,
        "resolved_at": resolved_at,
        "client_id": client_id,
    }


def message_state(mid, card):
    receipt = card.get("resolution") or {}
    return snapshot(
        decision_uid(mid, card), decision_version(card), card["status"],
        summary=receipt.get("summary"), resolved_at=receipt.get("resolved_at"),
        client_id=receipt.get("client_id"),
    )


def approval_state(approval):
    return snapshot(
        f"approval:{approval['id']}", approval["version"], approval["status"],
        summary={
            "once": "已批准一次", "session": "本会话放行", "rule": "已记住规则",
            "deny": "已拒绝",
        }.get(approval["decision_scope"]) or approval["decision_reason"],
        resolved_at=approval["resolved_at"], client_id=approval["resolved_by_client"],
    )


def conflict(state, latest, *, changed=False):
    return HTTPException(409, {
        "code": "DECISION_CHANGED" if changed else "ALREADY_RESOLVED",
        "message": "确认内容有更新，请查看后再提交" if changed else "这项确认已处理",
        "current_status": state["status"],
        "current_version": state["state_version"],
        "latest": latest,
        **state,
    })


def check(guard, state, latest, saved_key, *, compatible_replay=True):
    """Return True for a replay, raise on a stale request, or allow a fresh write."""
    if guard.item_uid is not None and guard.item_uid != state["item_uid"]:
        raise conflict(state, latest, changed=True)
    if state["status"] != "pending":
        if (guard.idempotency_key and guard.idempotency_key == saved_key
                and compatible_replay):
            return True
        raise conflict(state, latest)
    if guard.expected_version is not None and guard.expected_version != state["state_version"]:
        raise conflict(state, latest, changed=True)
    return False


def set_resolution(card, resolution, guard, client_id):
    return {
        **card,
        "state_version": decision_version(card) + 1,
        "status": "resolved",
        "resolution": {
            **resolution,
            "idempotency_key": guard.idempotency_key,
            "client_id": client_id,
        },
    }


def request_client(request):
    value = request.headers.get("x-neko-client-id", "") if request else ""
    return value[:128] or None


def check_message(guard, turn, *, mode=None):
    card = turn["decision"]
    resolution = card.get("resolution") or {}
    return check(
        guard, message_state(turn["id"], card), turn, resolution.get("idempotency_key"),
        compatible_replay=mode == resolution.get("mode") if mode is not None
        else resolution.get("mode") in ("option", "custom", "delegate"),
    )
