"""Private stdio bridge for native CLIs that accept configured MCP tools."""

import asyncio
import json
import os

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from backend.core.storage import web_search_settings
from backend.runtime.local_tools import ToolRegistry
from backend.runtime.web_cli import MCP_NAME
from backend.runtime.web_tools import WebTools


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    settings = web_search_settings()
    if settings.mode in ("auto", "builtin"):
        WebTools(settings).mount(registry)
    return registry


async def list_web_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name=fn["name"],
            description=fn["description"],
            inputSchema=fn["parameters"],
        )
        for schema in (await asyncio.to_thread(_registry)).schemas()
        for fn in [schema["function"]]
    ]


async def call_web_tool(name: str, arguments: dict, *, context_window=128_000):
    registry = await asyncio.to_thread(_registry)
    registry.context_window = context_window
    result = await registry.execute(
        {"function": {"name": name, "arguments": arguments}}
    )
    try:
        return json.loads(result)
    except json.JSONDecodeError:
        return types.CallToolResult(
            isError=True, content=[types.TextContent(type="text", text=result)]
        )


async def main() -> None:
    server = Server(MCP_NAME)
    server.list_tools()(list_web_tools)
    server.call_tool()(call_web_tool)

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    # This process inherits only the explicit MCP config and the CLI's sanitized environment.
    os.environ.pop("ANTHROPIC_API_KEY", None)
    asyncio.run(main())
