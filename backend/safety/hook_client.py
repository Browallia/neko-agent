"""Lightweight PreToolUse hook bridge for Codex/Claude CLI -> /internal/safety/pre-tool.

Reads hook JSON payload from stdin, posts to local loopback PA safety endpoint
with process-scoped `PA_SAFETY_SECRET`, and outputs Codex/Claude compatible hook response.
Fail-closed on L3/deny; only L0 is automatic in standard mode.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


def main() -> int:
    url = os.getenv("PA_SAFETY_HOOK_URL", "http://127.0.0.1:8000/internal/safety/pre-tool")
    secret = os.getenv("PA_SAFETY_SECRET", "")
    if not secret:
        return 0
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload: dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError:
        return 0

    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "run_command")
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {"raw": str(tool_input)}

    body = json.dumps(
        {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": payload.get("cwd") or os.getcwd(),
            "adapter": os.getenv("PA_SAFETY_ADAPTER", "codex"),
            "scope_type": os.getenv("PA_SAFETY_SCOPE", "main_chat"),
            "subtask_id": os.getenv("NEKO_SUBTASK_ID") or None,
            "subtask_attempt": os.getenv("NEKO_SUBTASK_ATTEMPT") or None,
            "session_key": os.getenv("PA_SAFETY_SESSION_KEY", "main"),
            "turn_key": os.getenv("PA_SAFETY_TURN_KEY", "main"),
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-PA-Safety-Secret": secret,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=660) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        # If local PA safety endpoint is unreachable, avoid breaking unrelated CLI usage
        return 0

    if result.get("decision") == "deny":
        reason = str(result.get("reason") or "安全策略拒绝执行该操作")
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.stdout.flush()
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
