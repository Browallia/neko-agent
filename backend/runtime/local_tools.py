"""Provider-agnostic local tools, security guardrails, and extensible ToolRegistry.

Designed for OpenAI-compatible API subtask loops and future thin MCP client adapters.
Commands run inside a workspace sandbox.
"""

import asyncio
import inspect
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.core import config
from backend.runtime.development import TOOL_ROOTS, environment
from backend.runtime.tool_output import (
    ARTIFACT_TTL,
    MAX_ARTIFACT_BYTES,
    OutputPolicy,
    ToolOutput,
    artifact_dir,
    artifact_for_read,
    encode,
    file_lines,
    format_tool_output,
    redact_output,
)
from backend.safety.secret_detector import SECRET, redact_secrets

TOOL_ERROR_PREFIX = "工具错误"
TOOL_ERROR_PREFIXES = (TOOL_ERROR_PREFIX, "命令执行失败", "Tool error:", "Command failed:")
COMMAND_OUTPUT_BYTES = 256 * 1024
ENV_LIMIT = 65536
DEFAULT_COMMAND_TIMEOUT = 30.0
MIN_COMMAND_TIMEOUT = 0.1
MAX_COMMAND_TIMEOUT = 120.0

ProgressCallback = Callable[[str], Awaitable[None]]

_ENV_SAFE_NAMES = {
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
}
_SECRET_ENV_KEY = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE)(?:$|_)",
    re.IGNORECASE,
)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$")
_ENV_CMD_REF = re.compile(
    r"(?:^|[\s=<>:;,(\[\{])([^\s;&|),:\]\}']*?/)?(\.env(?:\.[A-Za-z0-9_-]+)?)(?=$|[\s;&|),:\]\}'])"
)
_STRIPPED_ENV_KEYS = {
    "AGENT_TOKEN",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
}
_CREDENTIAL_LOCATIONS = {
    "AGY_HOME",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AZURE_CONFIG_DIR",
    "CLOUDSDK_CONFIG",
    "CODEX_HOME",
    "GITHUB_TOKEN_FILE",
    "GNUPGHOME",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "KUBECONFIG",
    "NETRC",
    "SSH_AUTH_SOCK",
}
_COMMAND_RUNTIME = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/etc/alternatives",
    "/etc/ld.so.cache",
    "/etc/localtime",
    "/etc/nsswitch.conf",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/ssl/certs",
    "/etc/pki",
)
_VIRTUAL_PATHS = (Path("/dev"), Path("/proc"), Path("/sys"))

# Only on-disk format settings, with closed value sets as well as exact keys.
# In particular, never copy an arbitrary extensions.* value (e.g. a remote name).
_GIT_BOOLEANS = frozenset({"true", "false"})
_GIT_BOOLEAN_ALIASES = dict.fromkeys(("yes", "on", "1"), "true") | dict.fromkeys(("no", "off", "0", ""), "false")
_GIT_PROXY_CONFIG = {
    "core.repositoryformatversion": {"0", "1"},
    "core.filemode": _GIT_BOOLEANS,
    "core.bare": _GIT_BOOLEANS,
    "core.ignorecase": _GIT_BOOLEANS,
    "core.precomposeunicode": _GIT_BOOLEANS,
    "extensions.objectformat": {"sha1", "sha256"},
    "extensions.refstorage": {"files", "reftable"},
    "extensions.preciousobjects": _GIT_BOOLEANS,
}
_GIT_PROXY_DIRS = ("objects", "refs", "info", "reftable")
_GIT_PROXY_COMMON_FILES = ("packed-refs", "shallow")
_GIT_PROXY_ADMIN_FILES = ("index",)

# Set the overrides for Git, not the shell: a command may cd, chain commands,
# or initialize a separate repository. This shim is for discovery, not security;
# Seatbelt still protects the originals if the shim or its overrides are bypassed.
_GIT_PROXY_SHIM = r'''
args=("$@")
if [[ -n ${GIT_DIR+x}${GIT_COMMON_DIR+x}${GIT_WORK_TREE+x} ]]; then
    exec "$real_git" "${args[@]}"
fi
export GIT_CONFIG_NOSYSTEM=1
original=$(pwd -P) || exit 1
while (( $# )); do
    case "$1" in
        -C) dir=${2-}; [[ $# -ge 2 ]] || break
            if [[ -n $dir ]]; then
                if [[ $dir != /* ]]; then dir=./$dir; fi
                CDPATH= cd -P -- "$dir" || exit 1
            fi
            shift 2 ;;
        -c|--config-env) [[ $# -ge 2 ]] || break; shift 2 ;;
        --config-env=*|--no-pager|-P|--paginate|-p|--no-optional-locks|--no-replace-objects|--literal-pathspecs|--glob-pathspecs|--noglob-pathspecs|--icase-pathspecs) shift ;;
        --git-dir*|--work-tree*|--bare|init|clone) break ;;
        -*) break ;;
        *) probe=$(pwd -P) || exit 1
           while [[ $probe == "$base" || $probe == "$base/"* ]]; do
               if [[ $probe == "$base" ]]; then
                   export GIT_DIR="$admin" GIT_COMMON_DIR="$common" GIT_WORK_TREE="$base"
                   break
               fi
               if [[ -e $probe/.git || -L $probe/.git ]]; then break; fi
               probe=${probe%/*}
           done
           break ;;
    esac
done
cd -- "$original" || exit 1
exec "$real_git" "${args[@]}"
'''

_MAC_SYSTEM_GIT = Path("/usr/bin/git")


def _mac_git_executable(scratch: Path) -> tuple[Path, Path | None]:
    """Resolve Apple's Git outside Seatbelt, without a worker-selected toolchain."""
    if sys.platform != "darwin":
        return _MAC_SYSTEM_GIT, None
    try:
        result = subprocess.run(
            ["/usr/bin/xcrun", "--find", "git"], cwd=scratch,
            env={"HOME": str(scratch), "PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=True,
        )
        git = Path(os.fsdecode(result.stdout).rstrip("\n")).resolve(strict=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _MAC_SYSTEM_GIT, None
    if git == Path("/Library/Developer/CommandLineTools/usr/bin/git"):
        return git, None  # already readable under /Library/Developer
    if re.fullmatch(r"/Applications/Xcode[^/]*\.app/Contents/Developer/usr/bin/git", str(git)):
        # Git's executable, dylibs, helpers and templates live under Developer/usr.
        return git, git.parent.parent
    return _MAC_SYSTEM_GIT, None


_DANGER = re.compile(
    r"\b(?:mkfs(?:\.\w+)?|shutdown|reboot|poweroff|halt|init\s+[06]|telinit\s+[06]|wipefs)\b"
    r"|\bsystemctl\s+(?:poweroff|reboot|halt)\b"
    r"|\bdd\b[^;\n]*\bof=/dev/"
    r"|>\s*/dev/(?:sd|nvme|hd|vd|mmcblk|xvd)\w*"
    r"|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"
    r"|\brm\b[^;\n|&]*?\s(?:/+|/+(?:\*|\.\.?)(?:/\*)?|"
    r"/(?:etc|usr|bin|sbin|lib|lib64|boot|dev|proc|sys|root|var|home)/?(?:\*)?|"
    r"~/?(?:\*)?|\$\{?HOME\}?/?(?:\*)?)(?=\s|[;&|)]|$)",
    re.IGNORECASE,
)


def _object_schema(
    properties: dict[str, dict[str, Any]],
    required: Iterable[str] = (),
    *,
    additional_properties: bool = False,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": additional_properties,
    }


def _simple_schema(required: Iterable[str], **fields: str) -> dict[str, Any]:
    return _object_schema(
        {k: {"type": v} for k, v in fields.items()},
        required=required,
    )


@dataclass(frozen=True)
class ToolSpec:
    """Metadata and callable binding for a single tool (local primitive or MCP tool)."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    progress: Callable[[dict[str, Any]], str] | None = None
    accepts_cancel: bool = False
    pass_args_dict: bool = False
    source: str = "local"
    risk_hint: str | None = None
    output_policy: OutputPolicy = "compact"
    max_output_chars: int | None = None

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Extensible registry and dispatcher for OpenAI-compatible function calling.

    Future MCP clients (e.g. Playwright MCP) can mount their tools via `register`
    or `register_many` without modifying the API tool loop.
    """

    def __init__(
        self,
        sanitizer: Callable[[str], str] | None = None,
        *,
        workdir: str | Path | None = None,
        safety_enabled: bool = True,
        context_window: int = 128_000,
    ):
        self._tools: dict[str, ToolSpec] = {}
        self._sanitizers: list[Callable[[str], str]] = []
        self._workdir = str(Path(workdir).expanduser().resolve()) if workdir else None
        self._safety_enabled = safety_enabled
        self.context_window = context_window
        if sanitizer is not None:
            self._sanitizers.append(sanitizer)

    def add_sanitizer(self, fn: Callable[[str], str]) -> None:
        self._sanitizers.append(fn)

    def sanitize(self, text: str) -> str:
        from backend.plugins.secrets import redact

        text = redact_secrets(redact(text))
        for fn in self._sanitizers:
            text = fn(text)
        return text

    def register(self, spec: ToolSpec) -> None:
        if not spec.name or not isinstance(spec.name, str):
            raise ValueError("工具名称不能为空")
        self._tools[spec.name] = spec

    def register_many(self, specs: Iterable[ToolSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def schemas(self) -> list[dict[str, Any]]:
        return [spec.to_openai_schema() for spec in self._tools.values()]

    async def execute(
        self,
        call: dict[str, Any],
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("subtask cancelled")
        spec = None
        scope = ""
        try:
            fn = call["function"]
            name = fn["name"]
            raw_args = fn.get("arguments")
            if raw_args is None or raw_args == "":
                args: Any = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = json.loads(raw_args)
            if not isinstance(args, dict):
                raise ValueError("工具参数必须为对象")
            spec = self._tools.get(name)
            if spec is None:
                raise KeyError(f"未知工具：{name}")
            from backend.safety.policy import get_safety_context

            ctx = get_safety_context()
            if self.get("read_file") and ctx.subtask_id:
                scope = f"subtask:{ctx.subtask_id}"
            if self._safety_enabled:
                from backend.safety.broker import get_approval_broker
                from backend.safety.policy import (
                    SafetyContext,
                    get_policy_engine,
                )

                eff_cwd = self._workdir or ctx.workdir
                eff_adapter = "mcp" if spec.source == "mcp" else (ctx.adapter or "local")
                policy = get_policy_engine()
                decision = policy.evaluate(
                    name,
                    args,
                    cwd=eff_cwd,
                    session_key=ctx.session_key,
                    adapter=eff_adapter,
                    source=spec.source,
                    risk_hint=spec.risk_hint,  # type: ignore[arg-type]
                )
                if decision.level == "L3":
                    broker = get_approval_broker()
                    broker.record_audit(
                        ctx=SafetyContext(
                            scope_type=ctx.scope_type,
                            message_id=ctx.message_id,
                            subtask_id=ctx.subtask_id,
                            subtask_attempt=ctx.subtask_attempt,
                            session_key=ctx.session_key,
                            turn_key=ctx.turn_key,
                            workdir=eff_cwd,
                            adapter=eff_adapter,
                        ),
                        tool_name=name,
                        decision=decision,
                        outcome="hard_denied",
                        reason=decision.summary,
                    )
                    return self.sanitize(f"安全策略禁止执行：{decision.summary}")
                if decision.level == "L2":
                    broker = get_approval_broker()
                    eff_ctx = SafetyContext(
                        scope_type=ctx.scope_type,
                        message_id=ctx.message_id,
                        subtask_id=ctx.subtask_id,
                        subtask_attempt=ctx.subtask_attempt,
                        session_key=ctx.session_key,
                        turn_key=ctx.turn_key,
                        workdir=eff_cwd,
                        adapter=eff_adapter,
                        emit_event=ctx.emit_event,
                        cancel_event=cancel_event or ctx.cancel_event,
                        cancel_token=ctx.cancel_token,
                    )
                    grant = await broker.request_and_wait(
                        name,
                        decision,
                        ctx=eff_ctx,
                        cancel_event=cancel_event or ctx.cancel_event,
                    )
                    if not grant.approved:
                        return self.sanitize(
                            f"用户拒绝执行该操作：{grant.reason or '未获批准'}"
                        )
                    if not broker.verify_and_consume_token(
                        grant.token, decision.fingerprint
                    ):
                        return self.sanitize(f"{TOOL_ERROR_PREFIX}：审批一次性令牌无效或已过期")

            if on_progress is not None:
                label = (
                    spec.progress(args)
                    if spec.progress is not None
                    else f"正在调用工具：{name}"
                )
                await on_progress(self.sanitize(label)[:180])
            if spec.pass_args_dict:
                extra = {"cancel_event": cancel_event} if spec.accepts_cancel else {}
                if inspect.iscoroutinefunction(spec.handler):
                    result = await spec.handler(dict(args), **extra)
                else:
                    result = await asyncio.to_thread(spec.handler, dict(args), **extra)
                    if inspect.isawaitable(result):
                        result = await result
            else:
                call_kwargs = dict(args)
                if spec.accepts_cancel:
                    call_kwargs["cancel_event"] = cancel_event
                if inspect.iscoroutinefunction(spec.handler):
                    result = await spec.handler(**call_kwargs)
                else:
                    result = await asyncio.to_thread(spec.handler, **call_kwargs)
                    if inspect.isawaitable(result):
                        result = await result
        except asyncio.CancelledError:
            raise
        except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
            result = f"{TOOL_ERROR_PREFIX}：{exc}"
        try:
            return encode(format_tool_output(
                result, spec.output_policy if spec else "compact",
                max_output_chars=spec.max_output_chars if spec else None,
                context_window=self.context_window, sanitizer=self._sanitize_tool_result,
                artifact_scope=scope,
            ))
        except (ValueError, TypeError, RecursionError):
            return f"{TOOL_ERROR_PREFIX}：输出格式无效"

    def _sanitize_tool_result(self, text: str) -> str:
        for fn in self._sanitizers:
            text = fn(text)
        return text


def _values(value: Any):
    if isinstance(value, dict):
        for child in value.values():
            yield from _values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _values(child)
    elif isinstance(value, str) and value.strip():
        yield value.strip()


def _is_env_filename(name: str) -> bool:
    lower = (name or "").lower()
    return lower in {".env", ".envrc"} or (
        lower.startswith(".env.") and lower not in _ENV_SAFE_NAMES
    )


def _strip_env_value(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    if " #" in value:
        value = value.split(" #", 1)[0].strip()
    return value


def _extract_env_secrets(text: str) -> tuple[bool, list[str]]:
    """Inspect .env content and return (has_secrets, secret_values)."""
    found: list[str] = []
    has_secret = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE.match(stripped)
        if match:
            key, raw_val = match.group(1), match.group(2)
            val = _strip_env_value(raw_val)
            if not val:
                continue
            if (
                _SECRET_ENV_KEY.search(key)
                or SECRET.search(f"{key}={val}")
                or SECRET.search(val)
            ):
                has_secret = True
                if len(val) >= 4:
                    found.append(val)
        elif SECRET.search(stripped):
            has_secret = True
    return has_secret, found


def _file_has_env_secrets(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            data = fh.read(ENV_LIMIT + 1)
    except OSError:
        return True
    if len(data) > ENV_LIMIT:
        return True
    has_secret, _ = _extract_env_secrets(data.decode("utf8", errors="replace"))
    return has_secret


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (TimeoutError, ProcessLookupError):
        pass


class LocalTools:
    """High-leverage local primitives with secret-file and dangerous-command guardrails."""

    def __init__(self, workdir: str | Path, env: dict[str, str] | None = None, *, development=False, git_dir=None):
        self.development = development
        self.base = Path(workdir).expanduser().resolve()
        self.git_dir = (self.base / Path(git_dir).expanduser()).resolve() if git_dir else None
        self._git_admin, self._git_common = self._git_metadata()
        self._git_private: set[Path] = set()
        if self._git_common is not None:
            self._git_private.add(self._git_common / "config")
            if self._git_admin == self._git_common:
                self._git_private.add(self.base / ".git" / "config")
            assert self._git_admin is not None
            self._git_private.add(self._git_admin / "config.worktree")
        self._git_private.update(path.resolve() for path in tuple(self._git_private))
        home = Path.home()
        raw_env = dict(os.environ if env is None else env)
        self.secret_paths = {
            config.ROOT / "secrets.json",
            home / ".myagent/secrets.json",
            config.ROOT / "plugin_secrets",
            home / ".myagent/plugin_secrets",
            home / ".personal-agent/plugin_secrets",
        }
        self.sensitive_paths = (
            self.secret_paths
            | {
                home / name
                for name in (
                    ".ssh",
                    ".codex",
                    ".agy",
                    ".aws",
                    ".gnupg",
                    ".gemini",
                    ".netrc",
                    ".npmrc",
                    ".pypirc",
                    ".kube",
                    ".config/gcloud",
                )
            }
            | {
                config.ROOT / f"agent.sqlite3{suffix}"
                for suffix in ("", "-wal", "-shm", "-journal")
            }
            | {
                config.ROOT / "policy.toml",
                config.ROOT / "audit",
                artifact_dir(),
                home / ".myagent/policy.toml",
                home / ".myagent/audit",
                home / ".personal-agent/policy.toml",
                home / ".personal-agent/audit",
            }
        )
        self.sensitive_paths.update(self._git_private)
        for source in (os.environ, raw_env):
            for name in _CREDENTIAL_LOCATIONS:
                for value in source.get(name, "").split(os.pathsep):
                    if value:
                        path = Path(value).expanduser()
                        self.sensitive_paths.add(
                            path if path.is_absolute() else self.base / path
                        )
        if self.base == Path("/") or self._is_sensitive(self.base, self.base):
            raise PermissionError("禁止使用该工作目录")
        keys: set[str] = set()
        if config.DEEPSEEK_API_KEY:
            keys.add(config.DEEPSEEK_API_KEY)
        for path in self.secret_paths:
            if path.is_file():
                try:
                    keys.update(_values(json.loads(path.read_text(encoding="utf8"))))
                except (OSError, ValueError):
                    pass
        for env_path in self._candidate_env_files(self.base):
            if env_path.is_file():
                try:
                    with env_path.open(encoding="utf8", errors="replace") as stream:
                        has_secret, vals = _extract_env_secrets(stream.read(ENV_LIMIT))
                    if has_secret:
                        keys.update(vals)
                except OSError:
                    pass
        for k, v in raw_env.items():
            if _SECRET_ENV_KEY.search(k) and len(v.strip()) >= 4:
                keys.add(v.strip())
        self.keys = sorted(filter(None, keys), key=len, reverse=True)
        self.env = {
            k: v
            for k, v in raw_env.items()
            if k not in _STRIPPED_ENV_KEYS
            and k not in _CREDENTIAL_LOCATIONS
            and not _SECRET_ENV_KEY.search(k)
            and self.clean(v) == v
            and not SECRET.search(f"{k}={v}")
        }

        self.env = environment(self.env, development)

    def _git_metadata(self) -> tuple[Path | None, Path | None]:
        dotgit = self.base / ".git"
        if self.git_dir is None:
            if dotgit.is_dir():
                admin = dotgit.resolve()
                return admin, admin
            return None, None
        admin = self.git_dir
        error = "无效的 Git 工作树元数据目录"
        if not admin.is_dir():
            raise ValueError(error)
        if dotgit.is_dir() and admin == dotgit.resolve():
            return admin, admin
        if admin.parent.name != "worktrees":
            raise ValueError(error)
        common = admin.parent.parent
        try:
            marker = admin / "commondir"
            if (
                marker.is_symlink()
                or not marker.is_file()
                or (admin / os.fsdecode(marker.read_bytes()).rstrip("\r\n")).resolve(strict=True) != common
            ):
                raise ValueError(error)
            backlink = admin / "gitdir"
            if (
                backlink.is_symlink()
                or not backlink.is_file()
                or (admin / os.fsdecode(backlink.read_bytes()).rstrip("\r\n")).resolve(strict=True) != dotgit
            ):
                raise ValueError(error)
        except (OSError, RuntimeError) as exc:
            raise ValueError(error) from exc
        return admin, common

    def _candidate_env_files(self, directory: Path | None = None) -> list[Path]:
        dirs = [config.PROJECT_ROOT, config.ROOT, self.base]
        if directory is not None:
            dirs.append(directory)
        seen: set[Path] = set()
        out: list[Path] = []
        for d in dirs:
            try:
                resolved_dir = d.resolve()
            except OSError:
                continue
            if not resolved_dir.is_dir():
                continue
            try:
                entries = list(resolved_dir.iterdir())
            except OSError:
                continue
            for entry in entries:
                if _is_env_filename(entry.name) and entry.is_file():
                    try:
                        resolved = entry.resolve()
                    except OSError:
                        continue
                    if resolved not in seen:
                        seen.add(resolved)
                        out.append(resolved)
        return out

    def clean(self, text: str) -> str:
        for key in self.keys:
            text = text.replace(key, "[已隐藏]" + "".join(re.findall(r"\r?\n", key)))
        return text

    def _is_sensitive(self, candidate: Path, resolved: Path) -> bool:
        lexical = Path(os.path.normpath(candidate))
        if any(
            lexical.is_relative_to(root) or resolved.is_relative_to(root)
            for root in _VIRTUAL_PATHS
        ):
            return True
        for secret in self.sensitive_paths:
            real_secret = secret.resolve()
            if lexical.is_relative_to(secret) or resolved.is_relative_to(real_secret):
                return True
            if secret.is_file():
                try:
                    if resolved.samefile(secret):
                        return True
                except OSError:
                    pass
        return False

    def path(
        self, name: str, *, writing: bool = False, content: str | None = None
    ) -> Path:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("路径不能为空")
        raw = Path(name).expanduser()
        candidate = raw if raw.is_absolute() else (self.base / raw)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.base):
            raise PermissionError("路径超出工作目录")
        if self._is_sensitive(candidate, resolved):
            raise PermissionError("禁止访问凭证文件")
        env_file = _is_env_filename(candidate.name) or _is_env_filename(resolved.name)
        if env_file or resolved in self._candidate_env_files(resolved.parent):
            if resolved.is_file() and _file_has_env_secrets(resolved):
                raise PermissionError("禁止访问含密钥的环境文件")
            if writing and content is not None:
                has_secret, _ = _extract_env_secrets(content)
                if has_secret:
                    raise PermissionError("禁止写入含密钥的环境文件")
        return resolved

    @contextmanager
    def _open_workspace_file(self, target: Path, *, writing: bool = False):
        # Traverse the resolved path using directory FDs so a later symlink
        # replacement cannot redirect the actual read or write.
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.base, dir_flags)
        try:
            parts = target.relative_to(self.base).parts
            for part in parts[:-1]:
                if writing:
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                parent = os.open(part, dir_flags, dir_fd=fd)
                os.close(fd)
                fd = parent
            flags = os.O_WRONLY | os.O_CREAT if writing else os.O_RDONLY
            file_fd = os.open(
                parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=fd
            )
            with os.fdopen(file_fd, "wb" if writing else "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("需要普通文件")
                if writing:
                    stream.truncate()
                yield stream
        finally:
            os.close(fd)

    def read_file(
        self, path: str, start_line: int = 1, end_line: int | None = None
    ) -> str:
        return encode(format_tool_output(self._read_file(path, start_line, end_line), sanitizer=self.clean))

    def _read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> ToolOutput:
        if start_line is None:
            start_line = 1
        if isinstance(start_line, bool) or not isinstance(start_line, int):
            raise ValueError("start_line 必须为整数")
        if end_line is not None and (
            isinstance(end_line, bool) or not isinstance(end_line, int)
        ):
            raise ValueError("end_line 必须为整数")
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise ValueError("行号无效")
        from backend.safety.policy import get_safety_context

        subtask_id = get_safety_context().subtask_id
        artifact = artifact_for_read(path, f"subtask:{subtask_id}") if subtask_id else None
        if artifact:
            fd = os.open(artifact, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("需要普通文件")
                if time.time() - info.st_mtime >= ARTIFACT_TTL:
                    raise ValueError("工具结果已过期，请重新查询")
                raw = stream.read(MAX_ARTIFACT_BYTES + 1)
        else:
            target = self.path(path, writing=False)
            if not target.is_file():
                raise ValueError("需要普通文件")
            with self._open_workspace_file(target) as stream:
                raw = stream.read(MAX_ARTIFACT_BYTES + 1)
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise ValueError("文件超过 2 MB，请先在工作目录生成较小的文件再读取")
        # Redact the whole file before selecting a page, including credentials
        # whose opening markers occur on a previous line.
        cleaned = redact_output(
            raw.decode("utf8", "strict"), self.clean, parse_json=False,
            redact_personal_data=artifact is not None,
        )
        lines = file_lines(cleaned)
        return ToolOutput("".join(lines[start_line - 1:end_line]), "exact", start_line, len(lines), path)

    def write_file(self, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ValueError("content 必须为字符串")
        target = self.path(path, writing=True, content=content)
        if target.exists() and not target.is_file():
            raise ValueError("需要普通文件")
        with self._open_workspace_file(target, writing=True) as stream:
            stream.write(content.encode("utf8"))
        return "已写入文件"

    def edit_file(self, path: str, target: str, replacement: str) -> str:
        if not isinstance(target, str) or not target:
            raise ValueError("target 不能为空")
        if not isinstance(replacement, str):
            raise ValueError("replacement 必须为字符串")
        file_path = self.path(path, writing=True, content=replacement)
        if not file_path.is_file():
            raise ValueError("目标文件不存在或不是普通文件")
        with self._open_workspace_file(file_path) as stream:
            text = stream.read().decode("utf8")
        count = text.count(target)
        if count == 0:
            raise ValueError("未在文件中找到匹配的目标片段")
        if count > 1:
            raise ValueError(f"目标片段出现 {count} 次，请提供更多上下文以唯一匹配")
        updated = text.replace(target, replacement, 1)
        if self.path(path, writing=True, content=updated) != file_path:
            raise PermissionError("目标路径已变更")
        with self._open_workspace_file(file_path, writing=True) as stream:
            stream.write(updated.encode("utf8"))
        return "已更新文件（替换 1 处）"

    def _validate_command(self, command: str, directory: Path) -> None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("命令不能为空")
        normalized = re.sub(r"""['"\\]""", "", command)
        if "secrets.json" in normalized or _DANGER.search(normalized):
            raise PermissionError("禁止访问凭证或执行危险命令")
        for match in _ENV_CMD_REF.finditer(normalized):
            prefix, token = match.group(1) or "", match.group(2)
            if _is_env_filename(token):
                raw_path = Path(prefix + token).expanduser()
                candidate = (
                    raw_path if raw_path.is_absolute() else (directory / raw_path)
                ).resolve()
                if _file_has_env_secrets(candidate):
                    raise PermissionError("禁止访问含密钥的环境文件")

    def _command_sandbox(self) -> list[str]:
        bwrap = shutil.which("bwrap", path=self.env.get("PATH"))
        if not bwrap:
            raise PermissionError("缺少 bwrap，无法隔离工作目录及凭证文件")
        argv = [
            bwrap,
            "--unshare-pid",
            "--dir",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--cap-drop",
            "ALL",
            "--die-with-parent",
        ]
        runtime = [Path(path) for path in _COMMAND_RUNTIME if Path(path).exists()]
        for path in runtime:
            argv.extend(["--ro-bind", str(path), str(path)])
        argv.extend(["--bind", str(self.base), str(self.base)])
        argv.extend(["--setenv", "HOME", "/tmp"])

        protected = {path.resolve() for path in self.sensitive_paths if path.exists()}
        # Walk real workspace directories once. Symlink targets outside the
        # workspace are absent from the sandbox unless explicitly mounted.
        for directory, dirs, files in os.walk(self.base):
            parent = Path(directory)
            dirs[:] = [name for name in dirs if parent / name not in protected]
            for name in files:
                if _is_env_filename(name):
                    path = (parent / name).resolve()
                    if _file_has_env_secrets(path):
                        protected.add(path)

        for path in sorted(protected):
            if not any(path.is_relative_to(root) for root in (self.base, *runtime)):
                continue
            if path.is_dir():
                argv.extend(["--tmpfs", str(path)])
            elif path.is_file():
                argv.extend(["--ro-bind", "/dev/null", str(path)])
        return argv

    async def run_command(
        self,
        command: str,
        cwd: str | None = None,
        timeout_sec: float = DEFAULT_COMMAND_TIMEOUT,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        code, output = await self.run_command_result(command, cwd, timeout_sec, cancel_event=cancel_event)
        status = f"退出码 {code}" if code is not None else "命令超时"
        return status + "\n" + output

    async def run_command_result(
        self,
        command: str,
        cwd: str | None = None,
        timeout_sec: float = DEFAULT_COMMAND_TIMEOUT,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[int | None, str]:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("subtask cancelled")
        if timeout_sec is None:
            timeout_sec = DEFAULT_COMMAND_TIMEOUT
        if isinstance(timeout_sec, bool):
            raise ValueError("timeout_sec 必须为数字")
        timeout_val = float(timeout_sec)
        if not math.isfinite(timeout_val):
            raise ValueError("timeout_sec 必须为有限数字")
        timeout = min(MAX_COMMAND_TIMEOUT, max(MIN_COMMAND_TIMEOUT, timeout_val))

        directory = self.path(cwd or ".", writing=False)
        if not directory.is_dir():
            raise ValueError("工作目录不存在")
        self._validate_command(command, directory)
        shell = ["/bin/bash", "--noprofile", "--norc", "-c", command]
        if self.development and sys.platform == "darwin":
            with tempfile.TemporaryDirectory(prefix="neko-command-") as tmp:
                argv, child = await asyncio.to_thread(self._mac_command, Path(tmp), directory)
                return await self._spawn([*argv, *shell], directory, child, timeout, cancel_event)
        argv = await asyncio.to_thread(self._command_sandbox)
        return await self._spawn([*argv, "--chdir", str(directory), "--", *shell],
                                 directory, self.env, timeout, cancel_event)

    def _git_proxy_entries(self):
        common, admin = self._git_common, self._git_admin
        if common is None or admin is None:
            return
        for folder, names, is_dir in (
            (common, _GIT_PROXY_DIRS, True),
            (common, _GIT_PROXY_COMMON_FILES, False),
            (admin, _GIT_PROXY_ADMIN_FILES, False),
        ):
            for name in names:
                path = folder / name
                if not path.is_symlink() and (path.is_dir() if is_dir else path.is_file()):
                    yield path, is_dir

    def _write_git_proxy_config(self, target: Path, scratch: Path) -> None:
        assert self._git_common is not None
        source = self._git_common / "config"
        sections: dict[str, dict[str, str]] = {}
        if source.is_file():
            # Use Git's parser without loading includes, templates or helpers.
            # Never include Git's diagnostics or original values in errors/output.
            try:
                result = subprocess.run(
                    ["/usr/bin/git", "config", "--file", str(source),
                     "--no-includes", "--null", "--list"],
                    cwd=scratch, env={"HOME": str(scratch), "PATH": "/usr/bin:/bin"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=5, check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError("无法净化 Git 仓库配置") from exc
            for entry in result.stdout.decode("utf-8", errors="replace").split("\0"):
                key, separator, value = entry.partition("\n")
                allowed = _GIT_PROXY_CONFIG.get(key)
                if allowed is None:
                    continue
                # Git also recognizes implicit booleans and these spellings.
                if allowed is _GIT_BOOLEANS:
                    value = value.lower() if separator else "true"
                    value = _GIT_BOOLEAN_ALIASES.get(value, value)
                if value in allowed:
                    section, name = key.split(".")
                    sections.setdefault(section, {})[name] = value
        target.write_text("".join(
            f"[{section}]\n" + "".join(f"\t{name} = {value}\n" for name, value in values.items())
            for section, values in sections.items()
        ), encoding="utf-8")
        target.chmod(0o444)

    def _make_git_proxy(self, scratch: Path, git: Path) -> Path | None:
        if self._git_common is None or self._git_admin is None:
            return None
        proxy = scratch / "git-proxy"
        common = proxy / "common"
        common.mkdir(parents=True)
        admin = common
        if self._git_admin != self._git_common:
            admin = proxy / "admin"
            admin.mkdir()
            (admin / "commondir").write_text("../common\n", encoding="utf-8")
        for source, is_dir in self._git_proxy_entries():
            folder = admin if source.parent != self._git_common else common
            (folder / source.name).symlink_to(source, target_is_directory=is_dir)
        # Git interprets a symlinked HEAD itself as a symbolic ref. An
        # absolute symlink to the original HEAD would fail repository discovery.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self._git_admin / "HEAD", flags), "rb") as head:
            if not stat.S_ISREG(os.fstat(head.fileno()).st_mode):
                raise ValueError("无效的 Git HEAD")
            data = head.read(4097)
        if len(data) > 4096:
            raise ValueError("无效的 Git HEAD")
        (admin / "HEAD").write_bytes(data)
        self._write_git_proxy_config(common / "config", scratch)
        shim = proxy / "git"
        settings = {"base": self.base, "admin": admin, "common": common, "real_git": git}
        shim.write_text("#!/bin/bash\n" + "".join(
            f"{key}={shlex.quote(str(value))}\n" for key, value in settings.items()
        ) + _GIT_PROXY_SHIM, encoding="utf-8")
        shim.chmod(0o555)
        return proxy

    def _mac_command(self, scratch: Path, directory: Path):
        scratch = scratch.resolve()
        git, git_runtime = _mac_git_executable(scratch) if self._git_common else (_MAC_SYSTEM_GIT, None)
        proxy = self._make_git_proxy(scratch, git)
        child = {k: self.env[k] for k in (*TOOL_ROOTS, "PATH", "LANG", "LC_ALL", "GIT_TERMINAL_PROMPT",
                 "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
                 if k in self.env}
        child.update(HOME=str(scratch), TMPDIR=str(scratch), GIT_OPTIONAL_LOCKS="0")
        if proxy is not None:
            child["PATH"] = str(proxy) + os.pathsep + child["PATH"]
        return self._mac_sandbox(scratch, directory, proxy, git_runtime), child

    def _mac_sandbox(self, scratch, directory, proxy: Path | None = None, git_runtime: Path | None = None):
        # Never interpolate paths into Scheme. No fallback to an unrestricted shell.
        argv = ["/usr/bin/sandbox-exec", "-D", f"WORK={self.base}", "-D", f"TEMP={scratch}"]
        profile = r"""
(version 1)
(deny default)
(allow process-exec process-fork sysctl-read)
(allow file-read-metadata)
(allow file-read* (literal "/") (subpath "/System") (subpath "/bin")
  (subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/libexec")
  (subpath "/Library/Developer") (subpath "/opt/homebrew/Cellar")
  (subpath "/opt/homebrew/bin") (subpath "/usr/local/Cellar") (subpath "/usr/local/bin")
  (subpath "/opt/homebrew/opt") (subpath "/opt/homebrew/lib") (subpath "/opt/homebrew/share")
  (subpath "/private/etc/ssl") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-read* file-write* (subpath (param "WORK")) (subpath (param "TEMP")) (literal "/dev/null"))
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")
                   (global-name "com.apple.dnssd.service"))
(deny file-read* file-write* (regex #"/(\.ssh|\.npmrc|\.netrc|\.aws)(/|$)"))
"""
        # Cargo keeps registry credentials next to bin. Expose the executables only.
        roots = [Path(self.env[k]).resolve() for k in ("JAVA_HOME", "GOROOT") if k in self.env]
        for name in ("CARGO_HOME", "VOLTA_HOME"):
            if name in self.env:
                roots.append(Path(self.env[name]).resolve() / "bin")
        if "VOLTA_HOME" in self.env:
            roots.append(Path(self.env["VOLTA_HOME"]).resolve() / "tools")
        if git_runtime is not None:
            roots.append(git_runtime)
        for n, root in enumerate(roots):
            if root == Path("/") or root == Path.home() or self._is_sensitive(root, root):
                continue
            argv.extend(["-D", f"READ{n}={root}"])
            profile += f'(allow file-read* (subpath (param "READ{n}")))\n'

        if self._git_common is not None:
            argv.extend(["-D", f"GIT_ORIGINAL={self._git_common}", "-D", f"GIT_ENTRY={self.base / '.git'}"])
            profile += '(deny file-write* (subpath (param "GIT_ORIGINAL")) (subpath (param "GIT_ENTRY")))\n'
            metadata_filters = []
            for n, (path, is_dir) in enumerate(self._git_proxy_entries()):
                argv.extend(["-D", f"GIT{n}={path}"])
                selector = f'({"subpath" if is_dir else "literal"} (param "GIT{n}"))'
                profile += f'(allow file-read* {selector})\n'
                metadata_filters.append(f'(require-not {selector})')
            if self._git_admin != self._git_common:
                # Exclude allowed metadata from the data-read deny itself: a
                # file-read* allow does not override the more specific deny.
                blocked_metadata = ' '.join(['(subpath (param "GIT_ORIGINAL"))', *metadata_filters])
                profile += f'(deny file-read-data (require-all {blocked_metadata}))\n'
        else:
            profile += r'(deny file-write* (regex #"/\.git(/|$)"))' + '\n'
        if proxy is not None:
            argv.extend(["-D", f"GIT_PROXY={proxy}"])
            profile += '(deny file-write* (subpath (param "GIT_PROXY")))\n'

        # Deny env files by default, including newly created ones. Only a verified,
        # non-secret template gets a read exception for its exact path.
        exceptions = []
        # Avoid a recursive repository scan on every command.
        for folder in {self.base, directory}:
            for name in _ENV_SAFE_NAMES:
                template = folder / name
                if template.is_symlink() or not template.is_file() or _file_has_env_secrets(template):
                    continue
                key = f"TEMPLATE{len(exceptions)}"
                argv.extend(["-D", f"{key}={template}"])
                exceptions.append(f'(require-not (literal (param "{key}")))')
        profile += r'(deny file-read* (require-all (regex #"/\.env[^/]*(/|$)") ' + " ".join(exceptions) + '))\n'
        profile += r'(deny file-write* (regex #"/\.env[^/]*(/|$)"))' + '\n'
        private = set(self._git_private)
        private.update(path.resolve() for path in self._git_private)
        for path in self.sensitive_paths:
            target = path.resolve()
            if (
                target.is_relative_to(self.base)
                or any(target.is_relative_to(root) for root in roots)
            ):
                private.add(target)
        for n, path in enumerate(sorted(private)):
            argv.extend(["-D", f"PRIVATE{n}={path}"])
            profile += f'(deny file-read* file-write* (subpath (param "PRIVATE{n}")))\n'
        return [*argv, "-p", profile]

    async def _spawn(self, argv, directory, env, limit, cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("subtask cancelled")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=directory,
            env=env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        data = bytearray()

        overflow = False

        async def _drain() -> int:
            nonlocal overflow
            assert proc.stdout is not None
            while chunk := await proc.stdout.read(65536):
                if not overflow:
                    if len(data) + len(chunk) > COMMAND_OUTPUT_BYTES:
                        data.clear()
                        overflow = True
                    else:
                        data.extend(chunk)
            return await proc.wait()

        drain_task = asyncio.create_task(_drain())
        cancel_task = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        code = None
        try:
            wait_tasks: list[asyncio.Task[Any]] = [drain_task]
            if cancel_task is not None:
                wait_tasks.append(cancel_task)
            done, _ = await asyncio.wait(
                wait_tasks,
                timeout=limit,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task is not None and (
                cancel_task in done
                or (cancel_event is not None and cancel_event.is_set())
            ):
                raise asyncio.CancelledError("subtask cancelled")
            if drain_task in done:
                code = drain_task.result()
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    proc.kill()
            for task in (drain_task, cancel_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(t for t in (drain_task, cancel_task) if t is not None),
                return_exceptions=True,
            )
            if proc.returncode is None:
                await _kill_process_group(proc)

        if overflow:
            return code, "输出超过 256 KB。请缩小命令输出范围后重试。"
        return code, data.decode("utf8", "replace")

    def specs(self) -> list[ToolSpec]:
        bindings = {
            "run_command": (
                self.run_command,
                lambda args: f"正在执行命令：{args.get('command', '')}",
                True,
            ),
            "read_file": (
                self._read_file,
                lambda args: f"正在读取文件：{args.get('path', '')}",
                False,
            ),
            "write_file": (
                self.write_file,
                lambda args: f"正在写入文件：{args.get('path', '')}",
                False,
            ),
            "edit_file": (
                self.edit_file,
                lambda args: f"正在编辑文件：{args.get('path', '')}",
                False,
            ),
        }
        result: list[ToolSpec] = []
        for name, description, parameters in _LOCAL_TOOL_METADATA:
            handler, progress, accepts_cancel = bindings[name]
            result.append(
                ToolSpec(
                    name=name,
                    description=description,
                    parameters=parameters,
                    handler=handler,
                    progress=progress,
                    accepts_cancel=accepts_cancel,
                    output_policy={"read_file": "exact", "run_command": "compact"}.get(name, "passthrough"),
                )
            )
        return result

    def register_into(self, registry: ToolRegistry) -> ToolRegistry:
        if registry._workdir is None:
            registry._workdir = str(self.base)
        registry.add_sanitizer(self.clean)
        registry.register_many(self.specs())
        return registry

    async def execute(
        self,
        call: dict[str, Any],
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        registry = self.register_into(ToolRegistry())
        return await registry.execute(
            call, on_progress=on_progress, cancel_event=cancel_event
        )


def create_local_tool_registry(
    workdir: str | Path, env: dict[str, str] | None = None, *, development=False, git_dir=None
) -> ToolRegistry:
    """Create a ToolRegistry preloaded with the default local primitives."""
    local = LocalTools(workdir, env, development=development, git_dir=git_dir)
    return local.register_into(ToolRegistry())


_LOCAL_TOOL_METADATA = (
    (
        "run_command",
        "执行本机 Bash 命令，默认超时 30 秒，最长 120 秒。",
        _simple_schema(
            ["command"],
            command="string",
            cwd="string",
            timeout_sec="number",
        ),
    ),
    (
        "read_file",
        "读取 UTF-8 文本文件，行号从 1 开始，包含首尾行。",
        _simple_schema(
            ["path"],
            path="string",
            start_line="integer",
            end_line="integer",
        ),
    ),
    (
        "write_file",
        "创建或覆盖 UTF-8 文本文件，自动创建父目录。",
        _simple_schema(
            ["path", "content"],
            path="string",
            content="string",
        ),
    ),
    (
        "edit_file",
        "局部精准替换文本文件中的唯一匹配片段，避免整文件重写。",
        _simple_schema(
            ["path", "target", "replacement"],
            path="string",
            target="string",
            replacement="string",
        ),
    ),
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }
    for name, description, parameters in _LOCAL_TOOL_METADATA
]
