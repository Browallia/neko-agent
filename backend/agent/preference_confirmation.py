"""Host-side delivery and application of exact preference confirmations."""

import sqlite3

from fastapi import HTTPException

from backend.agent import decisions, delivery, memory_trust, preference_writes
from backend.agent.tools import edit_profile
from backend.core import i18n, storage


def deliver(mid, proposal, answer):
    card, lead = decisions.normalize_decision({"preference_write": proposal, "preference_confirm": True})
    body = answer or lead
    if delivery.deliver(mid, card, body, recovered=True)["ok"]:
        return card, body
    return None, answer


def receipt(db, source, reply_id):
    """Apply only the saved preview, while the same writer transaction locks the resolution."""
    card = source["decision"]
    questions = card["questions"]
    resolution = card["resolution"]
    answer = resolution["answers"][0]
    original = next(storage.iter_trusted_user_utterances(db, message_id=source["id"]), None)
    try:
        change = preference_writes.proposal(card["preference_write"])
        if (not original or card.get("preference_confirm") is not True or len(questions) != 1
                or questions[0]["prompt"] != preference_writes.preview(change)
                or resolution["reply_message_id"] != reply_id or answer["mode"] != "option"
                or answer.get("custom_text") or answer["option_id"] not in ("remember", "keep")):
            raise ValueError
        if answer["option_id"] == "keep":
            return i18n.ui_text(db, "write.preference_skipped")
        memory_trust.reject_injected_targets(original, [change["content"], change.get("replacement", "")])
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(409, "确认内容已变更或无法核对，未写入长期偏好。") from exc

    try:
        result = edit_profile(preference_writes.writer_args(change), source=reply_id, db=db)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise HTTPException(409, "条目已变更或无法保存，未写入长期偏好。") from exc
    return i18n.ui_text(db, "write.preference_saved" if result["changed"] else "write.preference_unchanged")
