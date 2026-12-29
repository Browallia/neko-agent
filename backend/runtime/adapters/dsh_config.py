"""DSH launch configuration and fail-closed host checks."""

import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from backend.core import config
from backend.runtime import app_mcp, dsh_catalog
from backend.runtime.adapters.base import RuntimeFailure, RuntimeHealth, RuntimeTurn
from backend.runtime.adapters.process import cli_env, subtask_env
from backend.runtime.development import environment
from backend.runtime.web_cli import MCP_NAME

INSTALL = "npm i -g @deepseek-ai/dsh"
NODE_RANGE = "^24.22.3 || >=26.13.1"
_DISABLED = (
    "hmr",
    "credentials",
    "authorization",
    "deepseek-account",
    "llm-deepseek-account",
    "settings",
    "config-editor",
    "remote-access",
    "typert-gateway",
    "user-questions",
    "plugin-manager",
    "tool-plugin-manager",
    "ptc-runtime",
    "tool-registry-ptc",
    "web",
    "tool-web",
    "web-search-deepseek",
    "web-deepseek-api",
    "web-fetch-http",
)
_READ_ONLY_DISABLED = (
    "tool-bash",
    "tool-pwsh",
    "tool-jobs",
    "tool-skill",
    "tool-agent-team",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-subagent-control",
    "tool-todo",
    "tool-goal",
    "command-goal",
    "goal-round-driver",
)


def binary() -> str:
    value = str(dsh_catalog.options().get("bin") or os.getenv("DSH_BIN") or "dsh")
    return shutil.which(os.path.expanduser(value), path=cli_env().get("PATH")) or ""


def credentials() -> tuple[str, str, str]:
    opts = dsh_catalog.options()
    key = str(
        os.getenv("DSH_API_KEY") or opts.get("api_key") or config.DEEPSEEK_API_KEY or ""
    ).strip()
    endpoint = str(opts.get("base_url") or config.DEEPSEEK_BASE_URL).strip()
    return key, endpoint, str(opts.get("provider_type") or "deepseek-official")


def shared_balance() -> bool:
    key, endpoint, provider = credentials()
    return (
        provider == "deepseek-official"
        and key == config.DEEPSEEK_API_KEY
        and endpoint == config.DEEPSEEK_BASE_URL
    )


def home_path() -> Path:
    root = config.ROOT.resolve()
    path = root / "native" / "dsh-local"
    if path.resolve() != path or path == (Path.home() / ".dsh").resolve():
        raise RuntimeFailure("DSH 隔离目录不能指向符号链接或宿主 ~/.dsh")
    return path


def home() -> Path:
    path = home_path()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def verify_profile(profile: str) -> None:
    """An automated profile uses only the CLI's shipped bundles and our patch."""
    directory = home_path()
    profiles = directory / "profiles"
    location = profiles / profile
    manifest = location / "package.json"
    expected = [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-acp-app" if profile == "acp" else "@deepseek-ai/dsh-headless",
    ]
    for path in (
        profiles,
        location,
        manifest,
        location / "cordis.yml",
        location / "pnpm-workspace.yaml",
        directory / "sessions",
        directory / "read-only",
        directory / "workspace-write",
        directory / "danger-full-access",
    ):
        if path.is_symlink():
            raise RuntimeFailure("DSH 自动化目录含符号链接，请检查 native/dsh-local")
    for path in (directory / "cordis.patch.yml", location / "cordis.patch.yml"):
        if path.is_symlink() or (
            path.exists()
            and any(
                line.strip() not in ("", "[]") and not line.lstrip().startswith("#")
                for line in path.read_text(encoding="utf-8").splitlines()
            )
        ):
            raise RuntimeFailure(
                "DSH 自动化 Profile 只接受 [runtimes.dsh] 配置，请检查 native/dsh-local"
            )
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            bundles = data["dsh"]["profile"]["bundles"]
            if bundles != expected or any(
                data.get(key)
                for key in (
                    "dependencies",
                    "devDependencies",
                    "optionalDependencies",
                )
            ):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError):
            raise RuntimeFailure(
                "DSH 自动化 Profile 需要使用 CLI 内置的 bundle"
            ) from None


def readonly(turn: RuntimeTurn) -> bool:
    return turn.sandbox not in ("workspace-write", "danger-full-access") or not turn.allow_native_tools


def permission_mode(turn: RuntimeTurn) -> str:
    return "read-only" if readonly(turn) else turn.sandbox


def env(turn: RuntimeTurn) -> dict[str, str]:
    key, endpoint, provider = credentials()
    if (
        provider == "deepseek-official"
        and endpoint.rstrip("/") == "https://api.deepseek.com"
    ):
        endpoint = "https://api.deepseek.com/anthropic"
    child = cli_env(
        {
            **subtask_env(turn.subtask_id),
            "DSH_HOME": str(home()),
            "DSH_PERMISSION_MODE": permission_mode(turn),
            "DEEPSEEK_API_KEY": key,
        }
    )
    if endpoint:
        child["DEEPSEEK_BASE_URL"] = endpoint
    return environment(child, turn.development)


def _check(argv: list[str], *, timeout=4) -> str:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=cli_env({"DSH_HOME": str(home_path())}),
            cwd=config.ROOT,
        )
    except (OSError, RuntimeFailure, subprocess.TimeoutExpired):
        return ""
    return (result.stdout.strip() or "ok") if result.returncode == 0 else ""


def _sandbox_probe() -> bool:
    if platform.system() == "Linux":
        return bool(
            _check(
                [
                    "bwrap",
                    "--ro-bind",
                    "/",
                    "/",
                    "--dev",
                    "/dev",
                    "--unshare-pid",
                    "--proc",
                    "/proc",
                    "--die-with-parent",
                    "--",
                    "/bin/true",
                ]
            )
        )
    if platform.system() == "Darwin":
        return bool(
            _check(
                [
                    "sandbox-exec",
                    "-p",
                    "(version 1)(allow default)(deny file-write*)",
                    "/usr/bin/true",
                ]
            )
        )
    return False


_health_cache: tuple[tuple, float, RuntimeHealth] | None = None
_health_lock = threading.Lock()


def health(*, refresh: bool = False) -> RuntimeHealth:
    global _health_cache
    exe = binary()
    if not exe:
        return RuntimeHealth(
            False, "not_installed", f"未检测到 dsh CLI，请运行 {INSTALL}"
        )
    key, endpoint, provider = credentials()
    identity = (exe, os.environ.get("PATH"), bool(key), endpoint, provider, config.ROOT)
    with _health_lock:
        if (
            not refresh
            and _health_cache
            and _health_cache[0] == identity
            and _health_cache[1] > time.monotonic()
        ):
            return _health_cache[2]
        result = _probe(exe, key, endpoint, provider)
        _health_cache = (identity, time.monotonic() + 30, result)
        return result


async def probe_health(*, refresh: bool = False) -> RuntimeHealth:
    return await asyncio.to_thread(health, refresh=refresh)


def _probe(exe: str, key: str, endpoint: str, provider: str, *, check=None) -> RuntimeHealth:
    check = _check if check is None else check
    version = check(["node", "--version"])
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    node = tuple(map(int, match.groups())) if match else (0, 0, 0)
    if not ((24, 22, 3) <= node < (25, 0, 0) or node >= (26, 13, 1)):
        return RuntimeHealth(
            False,
            "unavailable",
            f"需要 Node.js {NODE_RANGE}（当前 {version if match else '未检测到兼容版本'}）",
        )
    reported = check([exe, "--version"])
    dsh_version = re.search(r"\b\d+\.\d+\.\d+(?:-[\w.-]+)?", reported)
    if not dsh_version:
        return RuntimeHealth(
            False, "unavailable", f"dsh --version 无法运行，请检查安装（{INSTALL}）"
        )
    if not key:
        return RuntimeHealth(
            False, "unconfigured", "请绑定 DeepSeek API Key，或配置 DSH_API_KEY", True
        )
    try:
        host = urlsplit(endpoint)
        valid_endpoint = not endpoint or (
            bool(host.hostname)
            and not (host.username or host.password or host.query or host.fragment)
            and (
                host.scheme == "https"
                or (
                    host.scheme == "http"
                    and host.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        valid_endpoint = False
    if (
        provider not in {"deepseek-official", "openai-compat"}
        or not valid_endpoint
        or (provider == "openai-compat" and not endpoint)
    ):
        return RuntimeHealth(
            False, "unavailable", "请检查 [runtimes.dsh] 的 provider_type 和 base_url"
        )
    try:
        for profile in ("headless", "acp"):
            verify_profile(profile)
    except (OSError, RuntimeFailure, UnicodeError):
        return RuntimeHealth(
            False,
            "unavailable",
            "DSH 自动化目录或 Profile 无效，请检查 native/dsh-local",
        )
    if not _sandbox_probe():
        return RuntimeHealth(
            False,
            "unavailable",
            "DSH 沙箱探针失败。Linux 需要可用的 bwrap 用户命名空间，macOS 需要 Seatbelt（sandbox-exec）。",
        )
    return RuntimeHealth(True, "ready", f"dsh {dsh_version.group()}")


def _web_server() -> dict:
    return {
        "command": sys.executable,
        "args": ["-m", "backend.runtime.web_mcp"],
        "env": {
            "PYTHONPATH": str(config.PROJECT_ROOT),
            "PERSONAL_AGENT_HOME": str(config.ROOT),
        },
    }


def patch(
    turn: RuntimeTurn, profile: str, *, app_context: str = "", secret_file: str = ""
) -> list[dict]:
    workdir = str(Path(turn.workdir).resolve())
    read_only = readonly(turn)
    mode = permission_mode(turn)
    # Session permission events are persisted. Keep different sandbox modes in
    # different stores so an ACP resume cannot restore a broader grant.
    store = Path(workdir) if turn.isolated_auxiliary else home() / mode
    disabled = _DISABLED + (_READ_ONLY_DISABLED if read_only else ())
    rows = [{"id": plugin, "disabled": True} for plugin in disabled]
    rows.extend(
        [
            {
                "id": "sandbox-policy",
                "inject": [],
                "config": {
                    "mode": mode,
                    "workspaceRoot": workdir,
                    "additionalWritableRoots": [],
                },
            },
            {"id": "approval", "config": {"policy": "never"}},
            {
                "id": "permission",
                "config": {
                    "defaultPreset": mode,
                    "presets": {mode: {"sandbox": mode, "approval": "never"}},
                },
            },
            {
                "id": "session-persistence-jsonl",
                "config": {"root": str(store / "sessions")},
            },
            {
                "id": "session-query-sqlite",
                "config": {"path": str(store / "session-query.sqlite")},
            },
            {
                "id": "system-prompt",
                "config": {
                    "personaPrefix": turn.system_static
                    or (turn.system_prompt if not turn.system_dynamic else ""),
                    "personaSuffix": turn.system_dynamic,
                    "includeHarnessIdentity": False,
                    "includeRuntimeContext": not turn.main_session,
                },
            },
        ]
    )
    if read_only:
        rows.append(
            {
                "id": "tool-fs",
                "config": {
                    "read": turn.allow_native_tools,
                    "readImage": turn.allow_native_tools,
                    "write": False,
                    "edit": False,
                    "applyPatch": False,
                },
            }
        )
        if not turn.allow_native_tools:
            rows.append({"id": "tool-fs-search", "disabled": True})
    _, endpoint, provider = credentials()
    model = (
        turn.model if turn.model not in ("", "default") else dsh_catalog.choices()[0]
    )
    route = {"provider": provider, "model": model}
    if provider == "openai-compat":
        rows.extend(
            [
                {"id": "llm-deepseek", "disabled": True},
                {
                    "id": "llm-pi-ai",
                    "config": {
                        "providers": {
                            provider: {
                                "api": "openai-completions",
                                "apiKeyEnv": "DEEPSEEK_API_KEY",
                                "baseURL": endpoint,
                                "models": [{"id": model}],
                            }
                        }
                    },
                },
            ]
        )
    elif turn.effort in dsh_catalog.efforts(model):
        rows.append({"id": "llm-deepseek", "config": {"reasoningEffort": turn.effort}})
    rows.append(
        {"id": "acp" if profile == "acp" else "agent-default-model", "config": route}
    )

    servers = {}
    # App actions are available in the interactive router and in execute workers
    # through the existing broker. Read-only workers only get the web bridge.
    if turn.app_mcp_context and (turn.main_session or not read_only):
        servers[app_mcp.APP_MCP_NAME] = app_mcp.app_mcp_server(
            app_context or turn.app_mcp_context,
            safety_hook_url=turn.safety_hook_url,
            safety_secret_file=secret_file or turn.safety_secret_file,
            web_tools=turn.app_mcp_web,
        )
        if app_context:
            servers[app_mcp.APP_MCP_NAME]["env"]["NEKO_APP_RELOAD_CONTEXT"] = "1"
    if turn.web_mcp and not (turn.app_mcp_web and servers):
        servers[MCP_NAME] = _web_server()
        if turn.trust_turn_id:
            servers[MCP_NAME]["env"]["NEKO_TURN_MESSAGE_ID"] = str(turn.trust_turn_id)
    if servers:
        rows.append(
            {
                "insert": [
                    {
                        "id": f"neko-mcp-{name}",
                        "name": "@deepseek-ai/dsh-mcp-client",
                        "config": {
                            "serverName": name,
                            "transport": "stdio",
                            "cwd": workdir,
                            "failOnStartupError": True,
                            **server,
                        },
                    }
                    for name, server in servers.items()
                ]
            }
        )
    return rows


@contextmanager
def temporary_patch(rows: list[dict]):
    with tempfile.TemporaryDirectory(prefix="neko-dsh-") as tmp:
        path = Path(tmp) / "patch.json"
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        yield str(path)
