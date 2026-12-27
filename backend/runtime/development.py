"""Tool discovery for code workers. Authority stays with the host and adapter."""

import os


def environment(env: dict[str, str], enabled: bool) -> dict[str, str]:
    """Only extend the adapter's already-filtered environment. No login shell."""
    if not enabled:
        return env
    paths = [p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]
    for name in ("JAVA_HOME", "GOROOT", "CARGO_HOME", "VOLTA_HOME"):
        value = os.getenv(name, "")
        if os.path.isabs(value) and os.path.isdir(os.path.join(value, "bin")):
            paths.append(os.path.join(value, "bin"))
    for path in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if os.path.isdir(path):
            paths.append(path)
    return {**env, "PATH": os.pathsep.join(dict.fromkeys(paths)), "GIT_TERMINAL_PROMPT": "0"}
