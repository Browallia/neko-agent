"""Tool discovery for code workers. Authority stays with the host and adapter."""

import os
from pathlib import Path

from backend.core import config
from backend.runtime.adapters.base import RuntimeFailure

TOOL_ROOTS = ("JAVA_HOME", "GOROOT", "CARGO_HOME", "VOLTA_HOME")


def effective_workdir(requested: str | None) -> str:
    """Only an omitted workdir may select the configured default or project root."""
    if requested is None:
        default = Path(config.SUBTASK_WORKDIR).expanduser()
        return str(default.resolve() if default.is_dir() else config.PROJECT_ROOT)

    # This is an environment failure, not a model failure eligible for failover.
    failure = "执行环境无法使用指定的工作目录（workdir），已停止执行"
    if not isinstance(requested, str) or not requested.strip():
        raise RuntimeFailure(f"{failure}：路径必须是非空字符串")
    try:
        # Whitespace can be part of a filename; stripping it could select a different repo.
        candidate = Path(requested).expanduser()
        if not candidate.is_dir():
            raise NotADirectoryError
        resolved = candidate.resolve(strict=True)
        if not os.access(resolved, os.R_OK | os.X_OK):
            raise PermissionError
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise RuntimeFailure(f"{failure}：路径不存在或不是目录") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeFailure(f"{failure}：请检查路径及访问权限") from exc
    return str(resolved)


def environment(env: dict[str, str], enabled: bool) -> dict[str, str]:
    """Only extend the adapter's already-filtered environment. No login shell."""
    if not enabled:
        return env
    roots = {}
    for name in TOOL_ROOTS:
        value = os.getenv(name, "")
        if os.path.isabs(value) and os.path.isdir(os.path.join(value, "bin")):
            roots[name] = value
    paths = [os.path.join(root, "bin") for root in roots.values()]
    paths.extend(p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
    for path in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if os.path.isdir(path):
            paths.append(path)
    return {**env, **roots, "PATH": os.pathsep.join(dict.fromkeys(paths)), "GIT_TERMINAL_PROMPT": "0"}
