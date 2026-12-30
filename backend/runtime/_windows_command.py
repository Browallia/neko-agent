"""Native PowerShell guardrails. A Windows Job is not a filesystem sandbox."""

import base64
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import sleep

from backend.core import fs_security, process_control
from backend.runtime.development import TOOL_ROOTS

_PREAMBLE = """$ProgressPreference = 'SilentlyContinue'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try { [Console]::OutputEncoding = $OutputEncoding } catch {}
$PSDefaultParameterValues['Out-File:Encoding'] = 'utf8'
"""
_SYSTEM_ENV = set("""
SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT PATH OS NUMBER_OF_PROCESSORS
PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER COMPUTERNAME PROGRAMFILES
PROGRAMFILES(X86) PROGRAMDATA COMMONPROGRAMFILES
""".split())
_WIN_DANGER = re.compile(
    r"\b(?:diskpart|bcdedit|bootrec|wbadmin|sfc|dism|shutdown|stop-computer|restart-computer|"
    r"clear-disk|initialize-disk|format-volume|regedit|schtasks|netsh|icacls|takeown|set-acl|runas|"
    r"invoke-expression|iex|mshta|cmdkey|vaultcmd|get-storedcredential)\b"
    r"|(?<!-)\bformat(?:\.com)?\s+[a-z]:"
    r"|\bprotecteddata::unprotect\b"
    r"|\b(?:vssadmin(?:\.exe)?\s+delete|cipher(?:\.exe)?\s+/w|"
    r"reg(?:\.exe)?\s+(?:add|delete|import|restore)|sc(?:\.exe)?\s+(?:create|config|delete|stop|start)|"
    r"net(?:\.exe)?\s+(?:user|localgroup)|certutil(?:\.exe)?\s+-urlcache|bitsadmin(?:\.exe)?\s+/transfer)\b"
    r"|\b(?:rd|rmdir|del|erase|remove-item|ri|rm)\b[^;|\n]*?(?:\s|:)(?:"
    r"[a-z]:/+(?![^\s;|)*])|/(?:windows|program files)(?:\b|/)|%userprofile%|"
    r"\$\{?env:userprofile\}?|~(?:[/\s;|)*]|$))"
    r"|\bcmd(?:\.exe)?\s+/(?:c|k)\b"
    r"|\b(?:powershell|pwsh)(?:\.exe)?\b[^;|\n]*\s[-/]e[a-z]*\b"
    r"|\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^;\n]*\|\s*(?:&\s*)?"
    r"(?:iex|invoke-expression|powershell|pwsh|cmd)\b",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(
    r"(?<![\w.-])(?:secrets\.json|server\.env|policy\.toml|plugin_secrets|agent\.sqlite3|"
    r"audit/safety\.jsonl|native/(?:copilot|dsh)|runtime/token|\.docker/config\.json|"
    r"\.(?:ssh|aws|gnupg|kube|netrc|npmrc|pypirc|copilot|codex|agy|azure))(?![\w.])",
    re.IGNORECASE,
)


def reject_reparse(path: Path) -> None:
    # Walk from the root so checking a child never first crosses a junction.
    for part in (*reversed(path.parents), path):
        if fs_security.is_symlink_or_reparse(part):
            raise PermissionError("Windows command paths must not traverse reparse points")


def resolve_powershell(workspace: Path, path: str) -> str:
    # Do not use the current-directory/PATHEXT search performed by Windows.
    candidates = [Path(entry) / "pwsh.exe" for entry in path.split(os.pathsep) if Path(entry).is_absolute()]
    system = Path(os.getenv("SYSTEMROOT", ""))
    if system.is_absolute():
        candidates.append(system / "System32/WindowsPowerShell/v1.0/powershell.exe")
    for exe in candidates:
        try:
            reject_reparse(exe)
            if exe.is_file() and not exe.resolve(strict=True).is_relative_to(workspace):
                return str(exe)
        except OSError:
            continue
    raise PermissionError("No trusted PowerShell executable is available")


def _validate_length(command: str) -> None:
    if len(command) > 8192 or "\0" in command:
        raise ValueError("Invalid PowerShell command length or content")


def build_powershell_argv(shell_exe: str, command: str) -> list[str]:
    _validate_length(command)
    encoded = base64.b64encode((_PREAMBLE + command).encode("utf-16-le")).decode("ascii")
    argv = [shell_exe, "-NoProfile", "-NonInteractive", "-NoLogo", "-EncodedCommand", encoded]
    if len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
        raise ValueError("Encoded PowerShell command is too long")
    return argv


def _without_backticks(command: str) -> str:
    return re.sub(r"`\r?\n|`", "", command)


def quoted_paths(command: str) -> list[str]:
    # Keep quoted paths with spaces intact for the existing .env content check.
    return [m[2].replace("\\", "/") for m in re.finditer(r"(['\"])(.*?)\1", _without_backticks(command))]


def validate_windows_command(command: str, sensitive_paths, agent_root: Path) -> str:
    _validate_length(command)
    # Normalize Windows separators, quotes, and backtick continuations/escapes
    # for matching only. Always pass the original command to PowerShell.
    normalized = _without_backticks(command).replace("'", "").replace('"', "").replace("\\", "/")
    folded = re.sub(r"/+", "/", normalized).casefold()
    if _WIN_DANGER.search(folded) or _CREDENTIAL.search(folded) or any(
        path.as_posix().casefold() in folded for path in (agent_root, *sensitive_paths)
    ):
        raise PermissionError("禁止访问凭证或执行危险命令")
    return normalized


@contextmanager
def private_scratch():
    scratch = tempfile.TemporaryDirectory(prefix="neko-cmd-")
    try:
        root = Path(scratch.name).absolute()
        reject_reparse(root)
        fs_security.protect_private_path(root, is_dir=True)
        fs_security.verify_private_path(root, secret=True, is_dir=True)
        yield root
    finally:
        for delay in (0.05, 0.1, 0.2, None):
            try:
                scratch.cleanup()
                break
            except PermissionError:
                if not process_control.IS_WINDOWS or delay is None:
                    raise
                sleep(delay)


def build_windows_env(base_env, scratch_root, *, development=False, git_env=None):
    normalized = {k.upper(): v for k, v in base_env.items()}
    env = {k: v for k, v in normalized.items() if k in _SYSTEM_ENV}
    # User-supplied tool roots are only useful when the host can verify them.
    if development:
        for key in TOOL_ROOTS:
            path = Path(normalized.get(key, ""))
            if path.is_absolute() and (path / "bin").is_dir():
                env[key] = str(path)
    for key, folder in (("HOME", "home"), ("USERPROFILE", "home"), ("APPDATA", "appdata"),
                        ("LOCALAPPDATA", "localappdata"), ("TEMP", "tmp"), ("TMP", "tmp")):
        target = scratch_root / folder
        target.mkdir(exist_ok=True)
        env[key] = str(target)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_COLOR="1",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return env | (git_env or {})
