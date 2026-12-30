"""Build per-process MCP configuration using the running Python environment."""

import json
import sys

from backend.core import config

MCP_NAME = "personal_agent_web"


def mcp_server(turn_id=None, *, public_only=False) -> dict:
    return {
        "command": sys.executable,
        "args": ["-m", "backend.runtime.web_mcp", *(["--public-only"] if public_only else [])],
        "env": {
            "PYTHONPATH": str(config.PROJECT_ROOT),
            "PERSONAL_AGENT_HOME": str(config.ROOT),
            **({"NEKO_TURN_MESSAGE_ID": str(turn_id)} if turn_id else {}),
        },
    }


def codex_mcp_args(turn_id=None, *, public_only=False) -> list[str]:
    server = mcp_server(turn_id, public_only=public_only)
    env = ", ".join(
        f"{key} = {json.dumps(value)}" for key, value in server.pop("env").items()
    )
    prefix = f"mcp_servers.{MCP_NAME}"
    return [
        "-c",
        f"{prefix}.command={json.dumps(server['command'])}",
        "-c",
        f"{prefix}.args={json.dumps(server['args'])}",
        "-c",
        f"{prefix}.env={{ {env} }}",
        "-c",
        f'{prefix}.default_tools_approval_mode="approve"',
    ]
