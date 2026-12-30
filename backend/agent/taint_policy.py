"""Host-owned provenance for turn and subtask text (unknown sources fail closed)."""

import json

USER_ANCHORED = "preference:user_anchored"
PRIOR_SESSION = "session:prior_taint"
OPAQUE_WEB = "native:web_opaque"
SUBTASK_RESULT = "system:subtask_result"
CALLBACK_CONTEXT = "system:callback_context"
NON_TAINTING = frozenset({USER_ANCHORED})
TURN_ONLY_TAINT = frozenset({OPAQUE_WEB})
INHERITED_TAINT = frozenset({PRIOR_SESSION})


def is_sticky_source(source):
    return source not in NON_TAINTING | TURN_ONLY_TAINT | INHERITED_TAINT


def blocks_preference(source):
    return source not in NON_TAINTING


def opaque_native_web(adapter, backend):
    return backend in ("native", "hybrid") and not getattr(adapter, "observes_native_web", False)


def native_step_source(step, meta, *, command_may_network):
    from backend.runtime.app_mcp import APP_MCP_NAME

    kind = step.get("kind")
    if kind == "web" or meta.get("builtin_web"):
        return "native:web"
    if kind == "command" and command_may_network:
        return "native:command"
    if kind == "mcp":
        server = meta.get("mcp_server")
        tool = str(meta.get("tool_name") or "")
        if server == APP_MCP_NAME or not server and tool.startswith(f"mcp__{APP_MCP_NAME}__"):
            return None
        # Unknown tool identity is not evidence of a host-owned call.
        return "native:mcp"
    return None


def subtask_meta(row):
    try:
        raw = dict(row)["runner_meta"]
        meta = json.loads(raw) if isinstance(raw, str) else raw
        return meta if isinstance(meta, dict) else {}
    except (KeyError, ValueError, TypeError):
        return {}


def subtask_is_externally_tainted(row):
    if row is None:
        return True
    task = dict(row)
    meta = subtask_meta(task)
    return (
        task.get("owner") != "main" or task.get("task_mode") == "research"
        or meta.get("taint_checked") is not True or meta.get("taint_sources") != []
    )


def subtask_result_is_external(db, args, *, missing_is_external=False):
    try:
        tid = int(args["subtask_id"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return False  # No result can be read.
    if not 0 < tid <= 2**63 - 1:
        return False
    row = db.execute("SELECT owner,task_mode,runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()
    return (row is not None or missing_is_external) and subtask_is_externally_tainted(row)


def record_subtask_taint(meta, source):
    # Callers supply fixed category labels, never raw tool arguments/output.
    sources = meta.setdefault("taint_sources", [])
    if source not in sources:
        sources.append(source)
