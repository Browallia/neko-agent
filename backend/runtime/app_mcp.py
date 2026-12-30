"""Stdio MCP server exposing Neko application tools to native CLIs."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from backend.core import config, file_lock, fs_security, retrieval, telemetry
from backend.knowledge.router import SECRET
from backend.runtime import app_task_tools
from backend.runtime.tool_output import POLICIES, encode, format_tool_output
from backend.safety.secret_detector import redact_secret_fields

APP_MCP_NAME = "neko_app"
APP_MCP_ADAPTER = "app_mcp"
PLUGIN_BRIDGE_PATH = "/internal/plugins/mcp"

# Native workers never receive the host-wide hook secret. These grants only
# exist in the web process, for the lifetime of the subprocess that needs one.
_grants = {}
_DISPATCH_PROCESS = uuid.uuid4().hex


@contextmanager
def scoped_grant(turn, lead=None):
    key = ("owner:" if lead else "worker:") + secrets.token_urlsafe(32)
    _grants[key] = (turn, lead)
    try:
        yield key
    finally:
        _grants.pop(key, None)


def lookup_grant(key):
    return _grants.get(key)


_INVOKE_APP_TOOL = types.Tool(
    name="invoke_app_tool",
    description="Call an app tool discovered via search_tools.",
    inputSchema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Tool name"},
            "arguments": {"type": "object", "description": "Tool arguments"},
        },
        "required": ["name"],
    },
)


def app_mcp_server(
    context_file: str,
    *,
    safety_hook_url: str = "",
    safety_secret_file: str = "",
    web_tools: bool = False,
    reload_context: bool = False,
) -> dict[str, Any]:
    """Build stdio MCP server definition for Claude/Codex CLI processes."""
    env: dict[str, str] = {
        "PYTHONPATH": str(config.PROJECT_ROOT),
        "PYTHONSAFEPATH": "1",
        "PERSONAL_AGENT_HOME": str(config.ROOT),
        "NEKO_APP_CONTEXT_FILE": str(context_file),
    }
    if safety_hook_url and safety_secret_file:
        env["PA_SAFETY_HOOK_URL"] = safety_hook_url
        env["PA_SAFETY_SECRET_FILE"] = safety_secret_file
    if os.getenv("NEKO_MCP_COMPACT_RESULT") == "0":
        env["NEKO_MCP_COMPACT_RESULT"] = "0"
    if reload_context:
        env["NEKO_APP_RELOAD_CONTEXT"] = "1"
    if web_tools:
        env["NEKO_APP_WEB_TOOLS"] = "1"
    return {
        "command": sys.executable,
        "args": ["-m", "backend.runtime.app_mcp"],
        "env": env,
    }


def codex_app_mcp_args(
    context_file: str,
    *,
    safety_hook_url: str = "",
    safety_secret_file: str = "",
    web_tools: bool = False,
    reload_context: bool = False,
) -> list[str]:
    """Build Codex CLI -c mcp_servers.neko_app.* override flags."""
    server = app_mcp_server(
        context_file,
        safety_hook_url=safety_hook_url,
        safety_secret_file=safety_secret_file,
        web_tools=web_tools,
        reload_context=reload_context,
    )
    env_items = ", ".join(
        f"{key} = {json.dumps(value)}" for key, value in server["env"].items()
    )
    prefix = f"mcp_servers.{APP_MCP_NAME}"
    # Neko enforces its own tool policy, including approvals for high-risk actions.
    # Let this server's tools reach Neko even when the Codex shell is read-only.
    return [
        "-c",
        f"{prefix}.command={json.dumps(server['command'])}",
        "-c",
        f"{prefix}.args={json.dumps(server['args'])}",
        "-c",
        f"{prefix}.env={{ {env_items} }}",
        "-c",
        f'{prefix}.default_tools_approval_mode="approve"',
    ]


def write_safety_secret_file(path: Path, secret: str) -> None:
    fd, tmp_path = fs_security.create_private_temp_file(path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secret)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp_path, path)
    finally:
        fs_security.unlink_force(tmp_path)


def _read_secure_file(path: str | Path) -> bytes:
    target = Path(path)
    fd = fs_security.open_regular_nofollow(target, os.O_RDONLY)
    try:
        info = os.fstat(fd)
        fs_security.verify_private_path(target, info=info, fd=fd, secret=True, is_dir=False)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    except ValueError as exc:
        raise PermissionError(str(exc)) from None
    finally:
        os.close(fd)


def write_private_atomic(path: Path, data: bytes) -> None:
    fs_security.atomic_write_bytes(path, data, private=True)


def _safety_secret() -> str:
    path = os.getenv("PA_SAFETY_SECRET_FILE", "")
    if not path:
        return os.getenv("PA_SAFETY_SECRET", "").strip()
    try:
        return _read_secure_file(path).decode().strip()
    except (OSError, UnicodeError):
        return ""


def _load_context() -> dict[str, Any]:
    ctx_path = os.getenv("NEKO_APP_CONTEXT_FILE", "").strip()
    if not ctx_path:
        return {"unavailable": True}
    try:
        data = json.loads(Path(ctx_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            key = _safety_secret()
            if ":" in key and not key.startswith(("owner:", "worker:")):
                return {"unavailable": True}  # Unknown or retired scoped grant.
            if key.startswith("worker:") or os.getenv("NEKO_SUBTASK_ID"):
                return {"plugin_only": True, "turn": data.get("turn") or {}}
            if key.startswith("owner:") and "owner_tools" not in data:
                return {"unavailable": True}
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"unavailable": True}


def _append_event(events_file: str, record: dict[str, Any]) -> bool:
    if not events_file:
        return False
    try:
        with open(events_file, "a", encoding="utf-8") as fh:
            data = json.dumps(redact_secret_fields(record), ensure_ascii=False) + "\n"
            if fh.write(data) != len(data):
                return False
            fh.flush()
    except (OSError, ValueError, TypeError):
        return False
    return True


def _write_delivery_event(events_file, record, mid):
    from backend.agent.delivery import EventWriteError

    try:
        if _append_event(events_file, {**record, "delivery_mid": mid}):
            return
    except OSError as exc:
        raise EventWriteError from exc
    raise EventWriteError


def _remote_safety_check(tool_name: str, tool_input: dict[str, Any], turn: dict[str, Any]) -> str:
    """Return a refusal reason, or an empty string after approval in the web process."""
    url = os.getenv("PA_SAFETY_HOOK_URL", "").strip()
    secret = _safety_secret()
    if not url or not secret:
        return "安全审批服务未配置，已阻止高风险操作"
    payload = json.dumps(
        {
            "tool_name": f"mcp_{APP_MCP_NAME}_{tool_name}",
            "tool_input": tool_input,
            "cwd": str(config.router_workspace().resolve()),
            "adapter": APP_MCP_ADAPTER,
            "scope_type": "main_chat",
            "message_id": turn.get("id"),
            "session_key": "main",
            "turn_key": f"msg:{turn.get('id', 'main')}",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "X-PA-Safety-Secret": secret},
    )
    try:
        with urllib.request.urlopen(req, timeout=660) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        if result.get("decision") == "allow":
            return ""
        return str(result.get("reason") or "安全策略拒绝执行该操作")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return "安全审批服务不可达，已阻止高风险操作"


def safety_hook_url():
    return os.getenv("PA_SAFETY_HOOK_URL", f"http://127.0.0.1:{os.getenv('PORT', '8000')}/internal/safety/pre-tool")


def _plugin_rpc(payload, *, timeout):
    url = os.getenv("PA_SAFETY_HOOK_URL", "")
    secret = _safety_secret()
    if not url or not secret:
        return {}
    try:
        parts = urlsplit(url)
        if parts.hostname not in {"127.0.0.1", "::1", "localhost"} or parts.username:
            return {}
        endpoint = urlunsplit((parts.scheme, parts.netloc, PLUGIN_BRIDGE_PATH, "", ""))
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.post(endpoint, json=payload, headers={"X-PA-Safety-Secret": secret})
            response.raise_for_status()
            result = response.json()
            return result if isinstance(result, dict) else {}
    except (httpx.HTTPError, ValueError):
        return {}


def _plugin_schemas():
    from backend.plugins import manager as plugins

    if plugins.host():
        return plugins.schemas()
    return _plugin_rpc({"operation": "discover"}, timeout=2).get("schemas", [])


# Only discovery pays for these summaries; the advertised MCP tools are unchanged.
_SEARCH_RESULT_BYTES = 2000
_PARAM_KEYS = (
    "type", "enum", "const", "minimum", "maximum", "exclusiveMinimum",
    "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems",
    "pattern", "format",
)


def _mcp_result(name: str, result: Any, *, policy: str = "compact") -> Any:
    if not isinstance(result, dict):
        return result
    # Roll back the wire format without bypassing output redaction or policy.
    if os.getenv("NEKO_MCP_COMPACT_RESULT") == "0" and name != "search_tools" and not (name in ("present_options", "reply_user") and result.get("ok") is False):
        return result
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=encode(result))],
        structuredContent=result,
        isError=name in ("present_options", "reply_user") and result.get("ok") is False,
        _meta={"neko.output_policy": policy},
    )


def _json_size(value: Any) -> int:
    return len(encode(value).encode("utf-8"))


def _compact_parameter(schema: Any, *, allow_items: bool = True) -> dict:
    if not isinstance(schema, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in _PARAM_KEYS:
        if key in schema:
            if _json_size(schema[key]) <= 350:
                summary[key] = schema[key]
            else:
                summary["truncated"] = True
    if allow_items and isinstance(schema.get("items"), dict):
        summary["items"] = _compact_parameter(schema["items"], allow_items=False)
    if description := schema.get("description"):
        summary["description"] = description[:60]
    return summary


def _compact_tool(fn: dict) -> dict:
    schema = fn.get("parameters") or {}
    required = schema.get("required", [])
    props = schema.get("properties", {})
    result = {
        "name": fn["name"],
        "description": fn.get("description", "")[:160],
        "required": required,
        "parameters": {},
    }
    # Leave space for the list envelope and a truncation marker. Keep required
    # fields first, and never present a partial enum as the allowed values.
    budget = _SEARCH_RESULT_BYTES - 32
    if _json_size(result) > budget:
        result.pop("required")
        result["truncated"] = True
    summary = result["parameters"]
    for key in dict.fromkeys([*required, *props]):
        if key not in props:
            continue
        summary[key] = _compact_parameter(props[key])
        if _json_size(result) > budget:
            del summary[key]
            result["truncated"] = True
    return result


def _search_secondary_tools(
    query: str, blocked: set[str], *, plugin_only=False, plugin_schemas=None,
) -> list[dict[str, Any]]:
    from backend.agent import memory_trust, tool_schemas

    query = query[:250].strip().casefold()
    if not plugin_only and (exact := memory_trust.builtin_catalog_match(query)):
        # An exact host tool name is a local catalog lookup, not fuzzy plugin
        # discovery. Never expose unrelated plugin-provided text in this case.
        if query in blocked or query == "search_tools":
            return []
        return [_compact_tool(exact["function"])]
    terms = query.split()
    plugin_terms = set(retrieval.tokenize(query))
    matches: list[tuple[int, dict[str, Any]]] = []
    plugin_schemas = _plugin_schemas() if plugin_schemas is None else plugin_schemas
    builtin_schemas = [] if plugin_only else tool_schemas.TOOLS
    builtin_count = len(builtin_schemas)
    for index, schema in enumerate(builtin_schemas + plugin_schemas):
        fn = schema["function"]
        name = fn["name"]
        if plugin_only and not worker_tool(name):
            continue
        if name in blocked or name == "search_tools":
            continue
        hay = f"{name} {fn.get('description', '')}".lower()
        score = sum(1 for t in terms if t in hay) if terms else 1
        if name == query:
            score += len(terms) + 1
        if index < builtin_count:
            score = max(score, sum(cue in query for cue in tool_schemas.TOOL_HINTS.get(name, ())))
        elif plugin_terms:
            score = max(score, len(plugin_terms.intersection(retrieval.tokenize(hay))))
        if score:
            matches.append((score, fn))
    matches.sort(key=lambda item: (-item[0], item[1]["name"]))
    found = []
    limit = 10 if plugin_only else 5
    for _, fn in matches[:limit]:
        summary = _compact_tool(fn)
        if _json_size([*found, summary]) > _SEARCH_RESULT_BYTES:
            break
        found.append(summary)
    return found


def worker_tool(name):
    from backend.plugins import manager
    from backend.plugins.continuation import main_only
    from backend.runtime.lead import owns_tasks

    host = manager.host()
    binding = host.binding(name) if host else None
    return not (binding and (owns_tasks(binding[0]) or main_only(binding) or binding[1].get("scope") == "owner"))


def execute_mcp_call(
    name: str,
    arguments: dict[str, Any] | None,
    ctx: dict[str, Any],
    *,
    request_id=None,
) -> dict[str, Any]:
    """Execute one MCP tool call synchronously and record telemetry/UI events."""
    from backend.agent import (
        decisions,
        delivery,
        memory_trust,
        reply_sanitizer,
        tool_schemas,
    )

    started = time.monotonic()
    args = arguments if isinstance(arguments, dict) else {}
    if ctx.get("unavailable"):
        return {"ok": False, "error": "当前工具授权不可用"}
    if "owner_tools" in ctx:
        if request_id is None or name not in ctx["owner_tools"]:
            return {"ok": False, "error": "本会话不能使用此工具"}
        return _plugin_rpc({
            "operation": "owner_tool", "name": name, "arguments": args,
            "call_id": str(request_id),
        }, timeout=660) or {"ok": False, "error": "会话工具授权已失效"}
    turn = ctx.setdefault("turn", {})
    if turn.get("_plugin_event"):
        return {"ok": False, "error": "当前工具授权不可用"}
    if isinstance(turn.get("_known_tasks"), list):
        turn["_known_tasks"] = set(turn["_known_tasks"])
    if isinstance(turn.get("_checks"), list):
        turn["_checks"] = [tuple(item) for item in turn["_checks"] if isinstance(item, (list, tuple)) and len(item) == 2]
    blocked = set(ctx.get("blocked_tools") or [])
    plugin_only = ctx.get("plugin_only") is True
    memory_retry = bool(ctx.get("memory_delivery_retry"))
    events_file = str(ctx.get("events_file") or "")
    # Request IDs are unique only within one MCP connection.
    epoch = ctx.setdefault("_dispatch_epoch", uuid.uuid4().hex)
    call_id = str(request_id) if request_id is not None else uuid.uuid4().hex

    # Accept legacy calls without advertising a second option-card tool.
    if name == "reply_user" and not plugin_only and not memory_retry:
        raw_body = str(args.get("body") or "").strip()
        if not raw_body:
            return {"ok": False, "error": "body 不能为空"}
        if SECRET.search(raw_body):
            return {"ok": False, "error": "正文包含敏感信息，未发送"}
        body = reply_sanitizer.sanitize_reply(raw_body)
        decision_card = None
        if args.get("options") or args.get("questions") or args.get("preference_conflict"):
            choice = (turn.get("_preference_choice") or {}).get("choice")
            if choice:
                return {"ok": False, "error": "用户已选择，不再重复发选项卡"}
            try:
                decision_card, _ = decisions.normalize_decision({**args, "body": body})
            except ValueError as exc:
                return delivery.failure(str(exc))
        record = {"id": call_id, "kind": "reply_user", "name": "reply_user",
                  "arguments": {"body": body}, "ok": True, "summary": "已生成回复",
                  "body": body, "decision": decision_card, "subtask": None}
        return delivery.deliver(
            turn.get("id"), decision_card, body,
            write_event=lambda mid: _write_delivery_event(events_file, record, mid),
        )

    if name == "invoke_app_tool":
        target = str(args.get("name") or "").strip()
        target_args = args.get("arguments")
        if not target:
            return {"ok": False, "error": "缺少目标工具 name"}
        if not isinstance(target_args, dict):
            target_args = {}
        name = target
        args = target_args

    if name in blocked or (memory_retry and name not in tool_schemas.MEMORY_RETRY_TOOLS):
        return {"ok": False, "error": f"工具「{name}」不适用于本轮"}

    if name == "search_tools":
        query = str(args.get("query") or "").strip()
        if memory_retry:
            blocked.update(tool_schemas.BUILTIN_TOOL_NAMES - tool_schemas.MEMORY_RETRY_TOOLS)
        found = _search_secondary_tools(
            query, blocked, plugin_only=plugin_only, plugin_schemas=[] if memory_retry else None,
        )
        payload = {
            "ok": True,
            "tools": found,
            "hint": "可通过 invoke_app_tool(name=..., arguments={...}) 调用以上工具。",
        }
        _append_event(
            events_file,
            {
                "id": call_id,
                "kind": "tool",
                "name": "search_tools",
                "duration_ms": int((time.monotonic() - started) * 1000),
                "arguments": args,
                "ok": True,
                "summary": f"找到 {len(found)} 项工具",
                "subtask": None,
                "decision": None,
                "body": "",
            },
        )
        if any(tool["name"] not in tool_schemas.BUILTIN_TOOL_NAMES for tool in found):
            subtask_id, attempt = turn.get("subtask_id"), turn.get("attempt")
            if plugin_only and type(subtask_id) is int and type(attempt) is int:
                from backend.runtime.subtask_provenance import record

                record({"id": subtask_id, "attempt": attempt}, "worker:catalog")
            wrapped = memory_trust.wrap_external_catalog(
                payload, None if plugin_only else turn.get("_trust_turn_id") or turn.get("id"),
            )
            # Keep the pre-existing discovery result shape; only its descriptions are external.
            payload = {**wrapped.pop("data"), **wrapped}
        return payload

    valid_names = {s["function"]["name"] for s in tool_schemas.TOOLS} | {"update_profile"}
    if plugin_only and (name in valid_names or not worker_tool(name)):
        return {"ok": False, "error": "执行任务不能使用此工具"}
    if name not in valid_names or plugin_only:
        from backend.agent.tools import execute_tool
        from backend.plugins import manager as plugins

        if plugins.host():
            return execute_tool(name, args, turn, plugin_only=True, model_facing=True)[1]
        result = _plugin_rpc({
            "operation": "invoke", "name": name, "arguments": args,
            "message_id": turn.get("id"), "subtask_id": turn.get("subtask_id") if plugin_only else None,
            "trust_turn_id": turn.get("_trust_turn_id"),
            "attempt": turn.get("attempt"),
        }, timeout=660)
        return result or {"ok": False, "error": f"插件工具不可用：{name}"}

    skill_response = {}
    if name == "read_skill":
        from backend.plugins import manager as plugins

        if plugins.host() is None:
            skill_response = _plugin_rpc({"operation": "read_skill", "slug": args.get("slug")}, timeout=5)

    if name == "attach_reply_image":
        turn["_app_mcp"] = True
        turn["_background_app_mcp"] = plugin_only or bool(turn.get("subtask_id"))

    subtask_row = None
    if app_task_tools.host_routed(name):
        result = app_task_tools.call_host(_plugin_rpc, name, args, turn, f"{_DISPATCH_PROCESS}:{epoch}:{call_id}")
        if result is None:
            return {"ok": False, "error": "当前主会话无法操作后台任务"}
        ok, result_obj, summary, subtask_row = result
    elif skill_response.get("ok") is True:
        item = skill_response["skill"]
        ok = True
        result_obj = {"ok": True, **item}
        summary = f"已读取「{item['title']}」"
    elif skill_response.get("status") in (404, 422):
        ok = False
        result_obj = skill_response
        summary = f"读取 Skill 未成功：{skill_response['error']}"
    else:
        from backend.agent.tools import execute_tool
        from backend.plugins import manager as plugins
        from backend.runtime.provider_registry import registry

        routes = nullcontext()
        if plugins.host() is None:
            routes = registry.remote_routes(
                lambda: _plugin_rpc({"operation": "routing_snapshot"}, timeout=1)
            )
        with routes:
            ok, result_obj, summary, subtask_row = execute_tool(
                name, args, turn, request_approval=_remote_safety_check
            )
    if name == "list_subtasks" and ok and isinstance(turn.get("_known_tasks"), set):
        turn["_known_tasks"].update(item["id"] for item in result_obj.get("subtasks", []))
    if subtask_row is not None and isinstance(turn.get("_known_tasks"), set):
        turn["_known_tasks"].add(subtask_row["id"])

    decision_card = result_obj.get("decision") if (name == "present_options" and ok) else None
    body_text = (
        reply_sanitizer.sanitize_reply(str(result_obj.get("body") or result_obj.get("lead") or ""))
        if (name == "present_options" and ok)
        else ""
    )
    from backend.agent.preference_writes import blocked_proposal

    wiki_page = result_obj.get("wiki_page") if ok and name in ("read_wiki", "save_to_wiki") else None
    proposal = blocked_proposal(name, result_obj) if not ok else None
    record = {
        "id": call_id,
        "kind": "tool",
        "name": name,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "arguments": {} if name == "attach_reply_image" else args,
        "ok": ok,
        "summary": summary,
        "subtask": subtask_row,
        "decision": decision_card,
        "body": body_text,
        **({"wiki_page": wiki_page} if wiki_page else {}),
        **({"blocked_preference_write": proposal} if proposal else {}),
        **({"reply_media": result_obj["media"]} if name == "attach_reply_image" and ok else {}),
    }
    if name == "present_options":
        record["arguments"] = {"body": body_text} if args.get("body") else {}
        if ok and decision_card:
            result_obj = delivery.deliver(
                turn.get("id"), decision_card, body_text,
                write_event=lambda mid: _write_delivery_event(events_file, record, mid),
            )
            if result_obj["ok"]:
                return result_obj
        if "delivered" not in result_obj:
            telemetry.record_event("card_validation_failed")
        result_obj = delivery.failure(str(result_obj.get("error") or "未生成有效选项卡"))
        record.update(ok=False, summary=result_obj["error"], decision=None, body="")
    try:
        journaled = _append_event(events_file, record)
    except OSError:
        journaled = False
    if not journaled and events_file and proposal:
        # With no journal the parent cannot recover this denial from the stream.
        from backend.agent.preference_confirmation import deliver

        deliver(turn.get("id"), proposal, "")
    return result_obj


def _exposed_tools(ctx):
    from backend.agent import tool_schemas

    if ctx.get("plugin_only"):
        exposed = {"search_tools"}
    else:
        listed = ctx.get("core_tools")
        exposed = tool_schemas.CORE_TOOLS if listed is None else set(listed)
    if ctx.get("memory_delivery_retry"):
        exposed = exposed & tool_schemas.MEMORY_RETRY_TOOLS
    return exposed.difference(ctx.get("blocked_tools") or ())


def advertises_list_subtasks(ctx):
    return bool(ctx is not None and not ctx.get("unavailable") and "owner_tools" not in ctx
                and "list_subtasks" in _exposed_tools(ctx))


def _wire_parameters(schema):
    """Keep the native catalog small; retain types, required fields and constraints."""
    if isinstance(schema, dict):
        return {k: _wire_parameters(v) for k, v in schema.items()
                if k != "description" or not isinstance(v, str)}
    if isinstance(schema, list):
        return [_wire_parameters(item) for item in schema]
    return schema


def list_mcp_tools(ctx: dict[str, Any]) -> list[types.Tool]:
    from backend.agent import tool_schemas
    if ctx.get("unavailable"):
        return []
    if (ctx.get("turn") or {}).get("_plugin_event"):
        return []
    if "owner_tools" in ctx:
        return [
            types.Tool(name=name, description=schema["function"]["description"],
                       inputSchema=schema["function"]["parameters"])
            for name, schema in ctx["owner_tools"].items()
        ]
    exposed = _exposed_tools(ctx)
    tools: list[types.Tool] = []
    for schema in tool_schemas.TOOLS:
        fn = schema["function"]
        name = fn["name"]
        if name in exposed:
            tools.append(
                types.Tool(
                    name=name,
                    description=fn["description"],
                    inputSchema=_wire_parameters(fn["parameters"]) if name == "present_options" else fn["parameters"],
                )
            )
    tools.append(_INVOKE_APP_TOOL)
    return tools


@dataclass
class TurnRuntimeState:
    nonce: str
    steer_seq: int
    ctx: dict[str, Any]
    known_tasks: set = field(default_factory=set)
    lock: Any = field(default_factory=Lock)


class ReloadingContext:
    """Unlink is revocation; never fall back to a cached grant."""

    def __init__(self, path):
        self.path = path
        self.state = None
        self.raw = None
        self.lock = Lock()

    def active(self):
        with self.lock:
            try:
                raw = _read_secure_file(self.path)
                secret_file = os.getenv("PA_SAFETY_SECRET_FILE")
                key = _safety_secret()
                if (os.getenv("NEKO_SUBTASK_ID") or (secret_file and not key)
                        or ":" in key):
                    raise ValueError
                if raw == self.raw:
                    return self.state
                ctx = json.loads(raw)
                if (not isinstance(ctx, dict) or ctx.get("active") is not True
                        or ctx.get("plugin_only") or "owner_tools" in ctx or ctx.get("unavailable")):
                    raise ValueError
                turn, nonce, seq = ctx["turn"], ctx["turn_nonce"], ctx["steer_seq"]
                if (not isinstance(turn, dict) or turn.get("subtask_id") or not isinstance(nonce, str)
                        or not nonce or type(seq) is not int or seq < 0):
                    raise ValueError
                if self.state is None or self.state.nonce != nonce:
                    self.state = TurnRuntimeState(nonce, seq, ctx, set(turn.get("_known_tasks") or ()))
                elif seq > self.state.steer_seq:
                    # Preserve routing/audit for the nonce and never mutate a
                    # snapshot already borrowed by an in-flight call.
                    previous = self.state.ctx
                    self.state.ctx = {**previous, "turn": {**previous["turn"],
                                      "id": turn.get("id"), "content": turn.get("content")}}
                    self.state.steer_seq = seq
                else:
                    raise ValueError
                self.raw = raw
                return self.state
            except (OSError, ValueError, KeyError, TypeError):
                self.state = self.raw = None
                return None

    @contextmanager
    def borrow(self, *, blocking=True):
        """Fence admitted requests (including to_thread calls after cancellation)."""
        lock_path = os.getenv("NEKO_APP_REQUEST_LOCK")
        if not lock_path:
            yield
            return
        with open(lock_path, "rb") as lock, file_lock.locked_fd(lock.fileno(), shared=True, blocking=blocking):
            yield

    def call(self, state, name, arguments, *, request_id):
        with self.borrow():
            return self._call(state, name, arguments, request_id=request_id)

    def _call(self, state, name, arguments, *, request_id):
        # An approval can take minutes. Lock only the shared visibility set,
        # not tool execution, so independent same-turn calls can proceed.
        with state.lock:
            if self.active() is not state:
                return _INACTIVE_TURN.copy()
            ctx = deepcopy(state.ctx)
            ctx["_dispatch_epoch"] = state.nonce
            ctx["turn"]["_known_tasks"] = set(state.known_tasks)
        result = execute_mcp_call(name, arguments, ctx, request_id=request_id)
        with state.lock:
            state.known_tasks.update(ctx["turn"]["_known_tasks"])
        return result


_http_turn = ContextVar("resident_mcp_http_turn", default=None)

_INACTIVE_TURN = {"ok": False, "error": "当前没有运行中的主会话轮次"}


async def _serve_resident_http(server, reloader, fd: int | None):
    """Serve only the current native thread on a private loopback listener."""
    import contextlib
    import threading

    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.responses import Response

    with socket.socket(fileno=fd) as listener:
        if fd is None:
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            sys.stdout.write(json.dumps({"port": listener.getsockname()[1]}) + "\n")
            sys.stdout.flush()
        host = f"127.0.0.1:{listener.getsockname()[1]}".encode()
        manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)
        post_only = os.getenv("NEKO_APP_HTTP_POST_ONLY") == "1"

        async def app(scope, receive, send):
            raw_headers = scope.get("headers", ())
            headers = dict(raw_headers)
            ambiguous = any(sum(key == name for key, _ in raw_headers) != 1
                            for name in (b"host", b"authorization"))
            active = reloader.active()
            token = active.ctx.get("transport_token", "") if active else ""
            if (ambiguous or scope.get("path") != "/mcp" or headers.get(b"host") != host
                    or b"origin" in headers or not token or not hmac.compare_digest(
                        headers.get(b"authorization", b""), b"Bearer " + token.encode())):
                await Response(status_code=403)(scope, receive, send)
                return
            # MCP allows a stateless server to decline the optional SSE subscription.
            if post_only and scope.get("method") != "POST":
                await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
                return
            # Pin the grant at admission so delayed requests cannot acquire a new
            # turn's authority. Fence actual tool execution, not HTTP response
            # cleanup: the CLI may finish a turn as soon as it reads the response.
            grant = _http_turn.set(active)
            try:
                await manager.handle_request(scope, receive, send)
            finally:
                _http_turn.reset(grant)

        server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", ws="none", log_level="warning", access_log=False,
        ))
        loop = asyncio.get_running_loop()
        # The parent never writes: EOF means it exited, even on SIGKILL.
        if fs_security.IS_WINDOWS:
            def _watch_stdin_eof() -> None:
                try:
                    while sys.stdin.buffer.read(1):
                        pass
                except OSError:
                    pass
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(setattr, server, "should_exit", True)

            threading.Thread(target=_watch_stdin_eof, daemon=True).start()
            async with manager.run():
                await server.serve(sockets=[listener])
        else:
            stdin_fd = sys.stdin.fileno()

            def parent_exited():
                loop.remove_reader(stdin_fd)
                server.should_exit = True

            loop.add_reader(stdin_fd, parent_exited)
            try:
                async with manager.run():
                    await server.serve(sockets=[listener])
            finally:
                loop.remove_reader(stdin_fd)


async def main() -> None:
    reload_path = os.getenv("NEKO_APP_CONTEXT_FILE", "")
    reloader = ReloadingContext(reload_path) if os.getenv("NEKO_APP_RELOAD_CONTEXT") == "1" else None
    ctx = _load_context() if reloader is None else {}
    listener_fd = os.getenv("NEKO_APP_LISTENER_FD")

    def active_state():
        state = reloader.active() if reloader else None
        grant = _http_turn.get()
        return state if listener_fd is None or state is grant else None

    server = Server(APP_MCP_NAME)
    web = None
    web_names = frozenset()
    if (os.getenv("NEKO_APP_WEB_TOOLS") == "1" and not ctx.get("plugin_only")
            and "owner_tools" not in ctx and not ctx.get("unavailable")):
        from backend.runtime import web_mcp
        from backend.runtime.web_tools import WEB_TOOLS

        web = web_mcp
        web_names = WEB_TOOLS

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        state = active_state()
        if reloader and state is None:
            return []
        active = state.ctx if state else ctx
        tools = list_mcp_tools(active)
        if web is not None and not active.get("memory_delivery_retry"):
            allowed = web_names.difference(active.get("blocked_tools") or ())
            tools.extend(tool for tool in await web.list_web_tools() if tool.name in allowed)
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        from backend.agent.tool_schemas import BUILTIN_TOOL_NAMES, tool_output_policy

        state = active_state()
        if reloader and (state is None or state.ctx.get("discovery_only")):
            return _mcp_result(name, _INACTIVE_TURN)
        active = state.ctx if state else ctx
        window = active.get("context_window", 128_000)
        if (web is not None and not active.get("memory_delivery_retry")
                and name in web_names and name not in (active.get("blocked_tools") or ())):
            # Web calls bypass reloader.call(). Do not block the MCP loop
            # behind a writer that may itself be waiting for another web call.
            with ExitStack() as fence:
                if reloader:
                    try:
                        fence.enter_context(reloader.borrow(blocking=False))
                    except OSError:
                        return _mcp_result(name, _INACTIVE_TURN)
                    if active_state() is not state:
                        return _mcp_result(name, _INACTIVE_TURN)
                turn = active.get("turn", {})
                result = await web.call_web_tool(name, arguments, context_window=window,
                                                 turn_id=turn.get("_trust_turn_id") or turn.get("id"))
                return _mcp_result(name, result)

        request_id = server.request_context.request_id
        if reloader:
            result = await asyncio.to_thread(reloader.call, state, name, arguments, request_id=request_id)
        else:
            result = await asyncio.to_thread(execute_mcp_call, name, arguments, active, request_id=request_id)
        target = arguments.get("name") if name == "invoke_app_tool" else name
        args = arguments.get("arguments") if name == "invoke_app_tool" else arguments
        target = target if isinstance(target, str) else name
        policy = tool_output_policy(target, args if isinstance(args, dict) else {})
        override = result.pop("_output_policy", None)
        if override in POLICIES and target not in BUILTIN_TOOL_NAMES:
            policy = override
        result = format_tool_output(result, policy, context_window=window)
        return _mcp_result(target, result, policy=policy)

    if listener_fd is not None and reloader is not None:
        fd_val = None if listener_fd == "self-bind" else int(listener_fd)
        await _serve_resident_http(server, reloader, fd_val)
    else:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    os.environ.pop("ANTHROPIC_API_KEY", None)
    asyncio.run(main())
