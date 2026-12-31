"""Secondary tool and declared settings action dispatch."""

import asyncio
import logging
from dataclasses import asdict

from jsonschema import Draft202012Validator

from backend.plugins import secrets
from backend.plugins.models import (
    FAILURE_LIMIT,
    Package,
    PluginError,
)
from backend.plugins.sdk import (
    ActionResult,
    DeliveryResult,
    PluginBase,
)

logger = logging.getLogger(__name__)


class ToolBridge:
    def __init__(self):
        self.tools: dict[str, tuple[Package, dict, PluginBase]] = {}

    async def action(self, plugin_id, action, *, get, perform, note_result):
        package = get(plugin_id)
        if action not in package.actions():
            raise PluginError("插件动作不存在", 404)
        if not package.instance:
            raise PluginError("请先启用插件", 409)
        if (
            package.actions()[action].get("requires_configured", True)
            and package.missing()
        ):
            raise PluginError("请先填写插件必填配置", 409)
        handler = getattr(package.instance, action, None)
        if not callable(handler):
            raise PluginError("插件动作不存在", 404)
        result = await perform(package, package.instance, handler)
        if isinstance(result, DeliveryResult):
            note_result(package, result.ok, result.skipped_reason)
            return secrets.redact_data(asdict(result))
        if isinstance(result, ActionResult):
            result = asdict(result)
        return secrets.redact_data(result)

    def rebuild_tools(self, *, packages):
        from backend.agent.tool_schemas import TOOLS

        tools = {}
        reserved = {schema["function"]["name"] for schema in TOOLS} | {
            "invoke_app_tool"
        }
        for package in packages.values():
            if not package.instance or package.missing():
                continue
            for tool in package.manifest.get("tools", []):
                name = tool["name"]
                # API providers accept letters, digits, underscores and hyphens in tool names.
                canonical = f"plugin__{package.id}__{name}"
                tools[canonical] = (package, tool, package.instance)
                if tool.get("scope") != "owner" and package.official and name not in reserved and name not in tools:
                    tools[name] = (package, tool, package.instance)
        self.tools = tools

    def schemas(self):
        found = []
        for name, (package, tool, instance) in self.tools.items():
            if tool.get("scope") == "owner" or package.failures >= FAILURE_LIMIT:
                continue
            if name.startswith("plugin__") and self.tools.get(tool["name"]) == (
                package,
                tool,
                instance,
            ):
                continue
            found.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": tool["description"],
                        "parameters": tool["parameters"],
                    },
                }
            )
        return found

    def invoke_sync(self, name, args, binding, *, loop, invoke):
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            raise PluginError("插件工具必须从工作线程调用", 500)
        future = asyncio.run_coroutine_threadsafe(invoke(name, args, binding), loop)
        return future.result()

    def binding(self, name):
        binding = self.tools.get(name)
        if binding and binding[0].failures < FAILURE_LIMIT:
            return binding
        return None

    async def invoke(self, name, args, expected, *, perform, note_result):
        binding = self.binding(name)
        if binding is not expected:
            # Re-check identity after policy evaluation and any approval wait.
            if (
                not binding
                or binding[0] is not expected[0]
                or binding[1] is not expected[1]
                or binding[2] is not expected[2]
            ):
                raise PluginError("插件工具已停用或重载", 409)
        package, tool, instance = binding
        if tool.get("scope") == "owner":
            from backend.runtime.lead import check_owner_tool

            check_owner_tool(binding, args)
        if not Draft202012Validator(tool["parameters"]).is_valid(args):
            raise PluginError("插件工具参数无效")
        args = secrets.redact_data(args)
        from backend.plugins.sdk import _invocation

        entry = [getattr(package, "generation", None), tool, dict(args)]
        token = _invocation.set(entry)
        try:
            result = await perform(package, instance, instance.invoke_tool, tool["name"], args)
        finally:
            entry.clear()
            _invocation.reset(token)
        if not isinstance(result, dict):
            raise PluginError("插件工具返回无效", 502)
        note_result(package, bool(result.get("ok")), result.get("skipped", ""))
        from backend.runtime.tool_output import POLICIES

        result = secrets.redact_data(result)
        policy = result.pop("_output_policy", None)
        if policy not in POLICIES:
            policy = tool.get("output_policy")
        if policy is not None:
            result["_output_policy"] = policy
        return result
