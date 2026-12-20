"""Text tool protocol for CLI and API channels without function calling."""

import json
import uuid

from backend.runtime.web_tools import WEB_TOOLS

PROTOCOL = (
    "需要公开网页资料时，先单独输出 JSON 对象 "
    '{"calls":[{"name":"web_search","arguments":{"query":"关键词"}}]}，'
    "也可以调用 web_fetch 并在 arguments 中提供 url。每轮最多 3 次调用。"
    "收到应用返回的资料后再继续查询或答复，最终答复只输出面向用户的正文。"
)


def parse_web_calls(output: str, names=WEB_TOOLS) -> list[dict]:
    text = output.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.partition("\n")[2][:-3].strip()
    if not text.startswith("{"):
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    if (
        not isinstance(payload, dict)
        or set(payload) != {"calls"}
        or not isinstance(payload["calls"], list)
    ):
        return []
    return [
        {"id": "web_" + uuid.uuid4().hex, "type": "function", "function": call}
        for call in payload["calls"][:3]
        if isinstance(call, dict)
        and isinstance(call.get("name"), str)
        and call["name"] in names
        and isinstance(call.get("arguments"), dict)
    ]
