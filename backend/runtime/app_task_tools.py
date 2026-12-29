"""MCP task routing without importing the host tool executor in the CLI process."""

import os

TASK_INTERVENTIONS = frozenset({"send_subtask_message", "cancel_subtask", "retry_subtask"})
GLOBAL_TASK_TOOLS = TASK_INTERVENTIONS | {"dispatch_subtask", "list_subtasks", "get_subtask_result"}


def host_routed(name) -> bool:
    # Dispatch always needs a live host grant. Standalone MCP can still inspect local tasks.
    return name in GLOBAL_TASK_TOOLS and bool(
        name == "dispatch_subtask" or os.getenv("PA_SAFETY_SECRET_FILE") or os.getenv("PA_SAFETY_SECRET")
    )


def call_host(rpc, name, args, turn, call_id):
    reply = rpc({
        "operation": "main_task", "name": name, "arguments": args, "call_id": call_id,
        "message_id": turn.get("id"), "known_tasks": sorted(turn.get("_known_tasks", ())),
    }, timeout=660)
    if not isinstance((reply or {}).get("result"), dict):
        return None
    result = reply["result"]
    return result.get("ok") is True, result, reply["summary"], reply.get("subtask")
