"""Untrusted proposal data. Action IDs only select host-owned chat/close semantics."""

import re
from typing import Literal, TypedDict

from backend.core import telemetry

TurnOutcome = Literal["answered", "needs_decision", "dispatched", "blocked"]


class NextAction(TypedDict):
    action_id: str
    label: str


ACTIONS = {
    "choose": "chat",
    "confirm": "chat",
    "replan": "chat",
    "cancel": "cancel",
    "dismiss": "dismiss",
}
INTENTS = ("choose", "confirm", "clarify", "replan", "restart")
ID = r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}"
RESOURCE = r"[a-zA-Z][a-zA-Z0-9_-]{0,31}(?::[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}){1,3}"
REF = r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,126}"
FIELDS = dict.fromkeys(("proposal_id", "plan_id", "supersedes", "idempotency_key"), ID)
FIELDS.update(resource_key=RESOURCE, base_ref=REF)
SCHEMA = {
    key: {"type": "string", "pattern": f"^{pattern}$"}
    for key, pattern in FIELDS.items()
}
SCHEMA["intent"] = {"type": "string", "enum": list(INTENTS)}


def reject(reason):
    telemetry.record_event("card_validation_failed_" + reason)
    raise ValueError("Invalid proposal " + reason)


def metadata(args):
    result = {}

    def inspect(item):
        if not isinstance(item, dict):
            return
        if {
            "command",
            "shell",
            "payload",
            "url",
            "script",
            "args",
            "write",
            "arguments",
        } & item.keys():
            reject("payload")
        if "action_id" in item and (
            not isinstance(item["action_id"], str) or item["action_id"] not in ACTIONS
        ):
            reject("action_id")
        for key in ("questions", "options"):
            if isinstance(item.get(key), list):
                for child in item[key]:
                    inspect(child)

    inspect(args)
    if "intent" in args:
        if args["intent"] not in INTENTS:
            reject("intent")
        result["intent"] = args["intent"]
    for key, pattern in FIELDS.items():
        if key not in args:
            continue
        value = args[key]
        if key == "plan_id" and type(value) is int and value > 0:
            result[key] = value
            continue
        if (
            not isinstance(value, str)
            or not re.fullmatch(pattern, value)
            or ".." in value
        ):
            reject(key)
        if key == "base_ref" and any(
            not s or s.startswith(".") or s.endswith((".", ".lock"))
            for s in value.split("/")
        ):
            reject(key)
        result[key] = value
    return result


def outcome(needs, calls, blocked) -> TurnOutcome:
    if needs:
        return "needs_decision"
    if any(
        c.get("ok")
        and c.get("name")
        in ("dispatch_subtask", "retry_subtask", "schedule_continuation")
        for c in calls
    ):
        return "dispatched"
    return "blocked" if blocked else "answered"


def from_closeout(answer):
    from backend.agent.decisions import normalize_decision
    from backend.runtime.closeout import extract_closeout

    data, _ = extract_closeout(answer)
    options = [
        s.strip() for s in re.split("[；;]", (data or {}).get("next", "")) if s.strip()
    ]
    if 2 <= len(options) <= 6:
        try:
            return normalize_decision({"question": "请选择下一步", "options": options})[
                0
            ]
        except ValueError:
            pass
    return None
