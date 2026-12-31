"""Exact, user-visible proposals for single-entry preference edits."""

import unicodedata

from backend.knowledge.router import SECRET

_TOOLS = {"manage_behavior": "交互行为规则", "manage_profile": "个人画像"}
_SCOPES = {"manage_behavior": "behavior", "manage_profile": "profile"}
_ACTIONS = {"add": "新增", "remove": "删除", "replace": "替换"}
MAX_ENTRY = 1200


def _entry(value):
    text = value.strip().removeprefix("- ").strip() if isinstance(value, str) else ""
    if (not text or SECRET.search(text) or text.startswith("- ") or len(text) > MAX_ENTRY or len(text.splitlines()) != 1
            or any(unicodedata.category(c) in {"Cc", "Cf"} for c in text)):
        raise ValueError("拟修改的偏好须为一条完整、可见、不含敏感信息的单行条目")
    return text


def proposal(raw):
    """Validate without truncation or fuzzy matching; mirror the writer's bullet/edge trim."""
    if not isinstance(raw, dict):
        raise ValueError("没有找到可确认的偏好变更")
    tool, action = raw.get("tool"), raw.get("action")
    if not isinstance(tool, str) or tool not in _TOOLS or not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("只支持新增、删除或替换一条交互规则或个人画像")
    fields = {"tool", "action", "content", "replacement"} if action == "replace" else {"tool", "action", "content"}
    if raw.keys() != fields:
        raise ValueError("请提供完整条目；替换时须同时提供原条目和新条目")
    change = {"tool": tool, "action": action, "content": _entry(raw["content"])}
    if action == "replace":
        change["replacement"] = _entry(raw["replacement"])
    return change


def preview(change):
    title = f"拟{_ACTIONS[change['action']]}{_TOOLS[change['tool']]}"
    if change["action"] == "replace":
        return f"{title}\n原条目：{change['content']}\n新条目：{change['replacement']}"
    return f"{title}：\n{change['content']}"


def from_tool(tool, args):
    if tool not in _SCOPES or args.get("scope", _SCOPES[tool]) != _SCOPES[tool]:
        return None
    try:
        return proposal({"tool": tool, **{
            key: args[key] for key in ("action", "content", "replacement") if key in args
        }})
    except ValueError:
        return None


def is_write(name, args):
    from backend.agent.tool_schemas import PREFERENCE_TOOLS

    return name in PREFERENCE_TOOLS and args.get("action") != "list"


def blocked_proposal(name, result):
    if name not in _SCOPES or result.get("blocked_by") != "untrusted_source_guard":
        return None
    try:
        return proposal(result.get("preference_write"))
    except ValueError:
        return None


def writer_args(change):
    return {"scope": _SCOPES[change["tool"]], **{key: value for key, value in change.items() if key != "tool"}}


SCHEMA = {
    "type": "object",
    "description": "Exact single-entry write to approve. Copy the write tool and operands verbatim, not a summary.",
    "additionalProperties": False,
    "properties": {
        "tool": {"type": "string", "enum": list(_TOOLS)},
        "action": {"type": "string", "enum": list(_ACTIONS)},
        "content": {"type": "string", "minLength": 1, "maxLength": MAX_ENTRY},
        "replacement": {"type": "string", "minLength": 1, "maxLength": MAX_ENTRY},
    },
    "required": ["tool", "action", "content"],
}
