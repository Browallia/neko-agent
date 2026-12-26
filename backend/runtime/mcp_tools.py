"""Mount explicitly configured MCP tools on the existing ToolRegistry."""

import asyncio
import logging
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from backend.core import config
from backend.knowledge.router import SECRET
from backend.runtime.adapters.process import wait_or_cancel
from backend.runtime.local_tools import ToolRegistry, ToolSpec
from backend.runtime.tool_output import (
    POLICIES,
    ToolOutput,
    declared_policy,
    mark_untrusted_external,
    redact_output,
)

logger = logging.getLogger(__name__)
_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


@dataclass(frozen=True)
class Server:
    name: str
    tools: frozenset[str]
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    token_env: str = ""
    risk: tuple[tuple[str, str], ...] = ()
    output_policy: tuple[tuple[str, str], ...] = ()


def _servers() -> list[Server]:
    path = config.ROOT / "config.toml"
    try:
        if not path.is_file():
            return []
        section = config.read_toml_config().get("mcp", {})
        if not isinstance(section, dict) or not isinstance(section.get("servers", {}), dict):
            raise ValueError("invalid MCP configuration")
        servers = []
        for name, entry in section.get("servers", {}).items():
            if not _NAME.fullmatch(name) or not isinstance(entry, dict):
                continue
            tools = entry.get("tools")
            if not isinstance(tools, list) or not tools or not all(isinstance(t, str) for t in tools):
                continue
            command, url = entry.get("command", ""), entry.get("url", "")
            args, token_env = entry.get("args", []), entry.get("token_env", "")
            if not all(isinstance(s, str) for s in (command, url, token_env)):
                continue
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                continue
            if bool(command) == bool(url):
                continue
            if url:
                parsed = urlsplit(url)
                if (
                    not parsed.hostname or parsed.username or parsed.password
                    or parsed.fragment or parsed.query
                    or (
                        parsed.scheme != "https" and (
                            parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                        )
                    )
                ):
                    continue
            raw_risk = entry.get("risk")
            risk_pairs: list[tuple[str, str]] = []
            if isinstance(raw_risk, dict):
                for rk, rv in raw_risk.items():
                    if isinstance(rk, str) and rv in ("L0", "L1", "L2", "L3"):
                        risk_pairs.append((rk, str(rv)))
            raw_policies = entry.get("output_policy")
            policies = tuple(
                (key, value) for key, value in raw_policies.items() if key in tools and value in POLICIES
            ) if isinstance(raw_policies, dict) else ()
            servers.append(Server(name, frozenset(tools), command, tuple(args), url, token_env,
                                  tuple(risk_pairs), policies))
        return servers
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError):
        logger.warning("Could not read MCP server configuration")
        return []


@asynccontextmanager
async def _connect(server: Server):
    async with AsyncExitStack() as stack:
        token = os.getenv(server.token_env, "") if server.token_env else ""
        if server.token_env and not token:
            raise ValueError("MCP credentials are unavailable")
        if server.url:
            client = await stack.enter_async_context(httpx.AsyncClient(
                headers={"Authorization": f"Bearer {token}"} if token else {},
                timeout=10,
                trust_env=False,
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(server.url, http_client=client))
        else:
            cwd = Path(config.ROOT)
            read, write = await stack.enter_async_context(stdio_client(
                StdioServerParameters(
                    command=server.command, args=list(server.args), cwd=str(cwd),
                    env={server.token_env: token} if token else None,
                )
            ))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        yield session


def _redact(text: str, servers: list[Server]) -> str:
    from backend.plugins.secrets import redact

    text = redact(SECRET.sub("[已脱敏]", text))
    for server in servers:
        token = os.getenv(server.token_env, "") if server.token_env else ""
        if token:
            text = text.replace(token, "[已脱敏]")
    return text


async def _call(
    server: Server,
    tool: str,
    arguments: dict | None = None,
    /,
    *,
    cancel_event=None,
):
    payload = dict(arguments or {})

    async def invoke():
        async with asyncio.timeout(30), _connect(server) as session:
            result = await session.call_tool(tool, payload)
            content = result.structuredContent
            if content is None:
                text_items = [item.text for item in result.content if item.type == "text"]
                content = text_items[0] if len(text_items) == 1 else text_items
            if result.isError:
                raise RuntimeError("MCP 工具返回错误")
            return ToolOutput(
                mark_untrusted_external(redact_output(content, lambda text: _redact(text, [server])), source=tool),
                declared_policy(getattr(result, "meta", None)),
            )

    try:
        return await wait_or_cancel(invoke(), cancel_event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("MCP tool call failed (%s)", type(exc).__name__)
        raise RuntimeError("MCP 工具暂不可用") from None


async def _discover_server(server: Server, servers: list[Server]) -> list[ToolSpec]:
    specs: list[ToolSpec] = []
    try:
        async with asyncio.timeout(8), _connect(server) as session:
            cursor = None
            for _ in range(8):
                page = await session.list_tools(cursor)
                for tool in page.tools:
                    name = f"mcp_{server.name}_{tool.name}"
                    if (
                        tool.name not in server.tools
                        or len(name) > 64
                        or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                    ):
                        continue
                    specs.append(
                        ToolSpec(
                            name=name,
                            description=_redact(tool.description or tool.name, servers)[:800],
                            parameters=tool.inputSchema,
                            handler=partial(_call, server, tool.name),
                            accepts_cancel=True,
                            pass_args_dict=True,
                            source="mcp",
                            risk_hint=dict(server.risk).get(tool.name),
                            output_policy=dict(server.output_policy).get(tool.name)
                            or declared_policy(getattr(tool, "meta", None)) or "compact",
                        )
                    )
                cursor = page.nextCursor
                if not cursor:
                    break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("MCP discovery failed for %s (%s)", server.name, type(exc).__name__)
    return specs


async def mount(registry: ToolRegistry) -> list[str]:
    servers = _servers()
    if not servers:
        return []
    discovered = await asyncio.gather(
        *(_discover_server(server, servers) for server in servers)
    )
    names = []
    for specs in discovered:
        for spec in specs:
            if registry.get(spec.name) is not None:
                continue
            registry.register(spec)
            names.append(spec.name)
    return names
