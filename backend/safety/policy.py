"""Deterministic safety policy engine for Neko.

Core principle: ultra-low friction for normal development, reading, web fetching,
testing, local git commits, and cache cleanup (L0 silent allow). Only intercept
truly high-risk boundaries (L2 approval card) or unbypassable red lines (L3 hard deny).
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import hashlib
import json
import os
import re
import shlex
import tempfile
import threading
import tomllib
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from backend.core import config
from backend.safety.action_tokens import digest
from backend.safety.secret_detector import redact_secrets

RiskLevel = Literal["L0", "L1", "L2", "L3"]
_LEVEL_RANK: dict[RiskLevel, int] = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

_FORBIDDEN_BROAD_COMMANDS = frozenset({
    "rm", "rmdir", "unlink", "shred",
    "bash", "sh", "zsh", "dash", "fish", "ksh", "csh",
    "python", "python3", "node", "nodejs", "perl", "ruby", "php", "lua",
    "curl", "wget", "nc", "ncat", "netcat", "socat",
    "sudo", "su", "doas", "eval", "exec", "source",
    "chmod", "chown", "chgrp", "dd", "mkfs", "wipefs", "fdisk", "parted",
    "find", "xargs", "git", "ssh", "scp", "rsync",
    "kubectl", "docker", "podman", "terraform", "helm", "psql", "mysql", "sqlite3",
})

_FORBIDDEN_PERSIST_CATEGORIES = frozenset({
    "secret_access",
    "policy_change",
    "credential",
    "catastrophic",
})

_CACHE_DIR_NAMES = frozenset({
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".cache",
    ".vite",
    ".next",
    ".nuxt",
    ".turbo",
    ".parcel-cache",
    "node_modules",
    "coverage",
    "htmlcov",
    ".tox",
    ".nox",
    "target",
    "out",
    ".gradle",
    "tmp",
})

_ENV_SAFE_NAMES = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
})

_SHELL_RC_NAMES = frozenset({
    ".bashrc",
    ".zshrc",
    ".profile",
    ".bash_profile",
    ".zprofile",
    ".bash_login",
    ".zlogin",
})

_CREDENTIAL_FILENAMES = frozenset({
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".docker/config.json",
})

_MCP_WRITE_TOKENS = (
    "send", "post", "create", "delete", "remove", "drop", "update", "edit",
    "write", "put", "patch", "publish", "deploy", "exec", "run", "kill",
    "cancel", "transfer", "pay", "charge", "buy", "sell", "order", "submit",
    "approve", "merge", "push", "upload", "invite", "grant", "revoke",
    "schedule", "modify", "set", "add", "clear", "reset", "truncate", "replace",
)

_CATASTROPHIC_RE = re.compile(
    r"\b(?:mkfs(?:\.\w+)?|wipefs|shutdown|reboot|poweroff|halt|init\s+[06]|telinit\s+[06])\b"
    r"|\bdd\b[^;\n]*\bof=/dev/"
    r"|>\s*/dev/(?:sd|nvme|hd|vd|mmcblk|xvd)\w*"
    r"|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    re.IGNORECASE,
)

_SQL_DESTRUCTIVE_RE = re.compile(
    r"\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA|INDEX)|TRUNCATE\s+TABLE)\b",
    re.IGNORECASE,
)

_INLINE_DANGER_RE = re.compile(
    r"\b(?:rmtree|unlink|rmdir|rmSync|unlinkSync|rmdirSync|rm\s+-[a-zA-Z]*r)\b",
    re.IGNORECASE,
)

_INLINE_SECRET_RE = re.compile(
    r"(?:\.ssh/id_[a-zA-Z0-9._-]+|\.ssh/[^'\"\s]*\.(?:pem|key)|secrets\.json|\.aws/credentials|/etc/shadow|policy\.toml|audit/safety\.jsonl)",
    re.IGNORECASE,
)


_DATABASE_CLIENTS = frozenset({"sqlite3", "psql", "mysql", "mariadb", "sqlcmd", "duckdb", "cockroach"})
_SQL_FILE_WRITE = re.compile(
    r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.)|(?P<redirect>(?<![<>])>>?[ \t]*(?:["']?)[^\s;&|<>]+\.sql(?:["']?)(?=\s|$))""",
    re.IGNORECASE,
)
_MCP_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+")
_MCP_READ_ACTIONS = frozenset({
    "get", "list", "read", "search", "query", "fetch", "find", "show", "view", "inspect",
    "check", "status", "describe", "count", "lookup", "echo", "ping", "health", "compute",
})
_MCP_WRITE_OR_NOUN = frozenset({"post", "patch", "order", "run", "schedule", "charge", "set"})
_PYTHON_PROCESS_CALLS = {
    "os": {"system", "popen"},
    "subprocess": {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"},
}


def _inline_literal(node: ast.expr | None, bindings: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _inline_literal(node.left, bindings)
        right = _inline_literal(node.right, bindings)
        if left is not None and right is not None:
            return left + right
    return None


def _python_inline_danger(
    code: str, cwd: str | None, check_command: Callable[[str], bool]
) -> bool:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return bool(_INLINE_DANGER_RE.search(code) or _SQL_DESTRUCTIVE_RE.search(code))
    nodes = list(ast.walk(tree))
    stores = Counter(
        node.id for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    )
    bindings: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            literal = _inline_literal(stmt.value, bindings)
            for target in stmt.targets:
                if isinstance(target, ast.Name) and stores[target.id] == 1 and literal is not None:
                    bindings[target.id] = literal

    imports: dict[str, str] = {}
    for stmt in nodes:
        if isinstance(stmt, ast.Import):
            imports.update((alias.asname or alias.name, alias.name) for alias in stmt.names)
        elif isinstance(stmt, ast.ImportFrom) and stmt.module in _PYTHON_PROCESS_CALLS:
            imports.update(
                (alias.asname or alias.name, f"{stmt.module}.{alias.name}") for alias in stmt.names
            )

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name in {"rmtree", "remove", "unlink", "rmdir"}:
            target = node.args[0] if node.args else None
            if name in {"unlink", "rmdir"} and isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "Path":
                    target = receiver.args[0] if receiver.args else None
            if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
                return True
            path = _normalize_path(target.value, cwd)
            if (
                path is None
                or _is_catastrophic_target(path, target.value)
                or _is_system_critical_path(path)
                or not _is_cache_or_tmp_path(path, cwd)
            ):
                return True
        if name in {"execute", "executemany", "executescript", "query"}:
            sql_arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg in {"sql", "query", "operation"}), None
            )
            sql = _inline_literal(sql_arg, bindings)
            if sql_arg is not None and (sql is None or _SQL_DESTRUCTIVE_RE.search(sql)):
                return True
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            receiver = node.func.value.id
            module = imports.get(receiver, receiver)
        else:
            module, _, name = imports.get(name, "").rpartition(".")
        if name in _PYTHON_PROCESS_CALLS.get(module, ()):
            command = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg in {"args", "cmd", "command"}), None
            )
            if isinstance(command, (ast.List, ast.Tuple)):
                words = []
                for word in command.elts:
                    literal = _inline_literal(word, bindings)
                    if literal is None:
                        return True
                    words.append(literal)
                command_text = shlex.join(words)
            else:
                command_text = _inline_literal(command, bindings)
            if command_text is None or check_command(command_text):
                return True
    return False


def redact_preview(text: str, max_len: int = 4000) -> str:
    """Redact credentials/secrets from any preview text before persistence or UI display."""
    if not text:
        return ""
    from backend.plugins.secrets import redact

    cleaned = redact_secrets(redact(text))
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "…（已截断）"
    return cleaned


@dataclass(frozen=True)
class PolicyDecision:
    level: RiskLevel
    category: str
    rule_id: str
    summary: str
    preview: str
    impact_scope: dict[str, Any] = field(default_factory=dict)
    fingerprint: str = ""
    canonical_resource: str = ""
    payload_sha256: str = ""
    suggested_rule: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "category": self.category,
            "rule_id": self.rule_id,
            "summary": self.summary,
            "preview": self.preview,
            "impact_scope": self.impact_scope,
            "fingerprint": self.fingerprint,
            "suggested_rule": self.suggested_rule,
        }


@dataclass
class SafetyContext:
    scope_type: Literal["main_chat", "subtask"] = "main_chat"
    message_id: int | None = None
    subtask_id: int | None = None
    subtask_attempt: int | None = None
    session_key: str = "main"
    turn_key: str = "main"
    workdir: str | None = None
    adapter: str = "local"
    emit_event: Callable[[dict[str, Any]], None] | None = None
    cancel_event: Any = None
    cancel_token: Any = None
    user_message_id: int | None = None
    task_mode: str = "execute"


_SAFETY_CTX_VAR: contextvars.ContextVar[SafetyContext | None] = contextvars.ContextVar(
    "pa_safety_context", default=None
)
_SAFETY_CTX_LOCAL = threading.local()


def bound_safety_context() -> SafetyContext | None:
    """Return only an installed caller identity, never policy's default values."""
    ctx = _SAFETY_CTX_VAR.get()
    if ctx is not None:
        return ctx
    # A synchronous scope on this thread must not leak into a later asyncio task.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return getattr(_SAFETY_CTX_LOCAL, "ctx", None)
    return None


def get_safety_context() -> SafetyContext:
    return bound_safety_context() or SafetyContext()


@contextmanager
def safety_context(ctx: SafetyContext) -> Iterator[SafetyContext]:
    token = _SAFETY_CTX_VAR.set(ctx)
    # ContextVar already isolates asyncio tasks. A thread-local value shared by
    # overlapping tasks can restore another task's context after it has exited.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        use_thread_local = True
        prev_local = getattr(_SAFETY_CTX_LOCAL, "ctx", None)
        _SAFETY_CTX_LOCAL.ctx = ctx
    else:
        use_thread_local = False
    try:
        yield ctx
    finally:
        _SAFETY_CTX_VAR.reset(token)
        if use_thread_local:
            _SAFETY_CTX_LOCAL.ctx = prev_local


def _home_dir() -> Path:
    return Path.home().resolve()


_CORE_SECRET_FILES = frozenset({"secrets.json", "token", "server.env"})


def _normalize_path(raw: str, cwd: str | None = None) -> Path | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().strip("'\"")
    if not cleaned:
        return None
    home_str = str(_home_dir())
    cleaned = cleaned.replace("${HOME}", home_str).replace("$HOME", home_str)
    for variable in ("AGENT_HOME", "PERSONAL_AGENT_HOME"):
        # Check the configured data directory when shell tools refer to it by variable.
        for prefix in (f"${{{variable}}}", f"${variable}"):
            if cleaned == prefix or cleaned.startswith((prefix + "/", prefix + "\\")):
                cleaned = str(config.ROOT) + cleaned[len(prefix):]
                break
    if cleaned == "~":
        cleaned = home_str
    elif cleaned.startswith(("~/", "~\\")):
        cleaned = home_str + cleaned[1:]
    elif cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)
    try:
        base = Path(cwd).expanduser().resolve() if cwd else Path(config.PROJECT_ROOT).resolve()
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = base / candidate
        return candidate.resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return None


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _policy_paths() -> tuple[Path, ...]:
    home = _home_dir()
    candidates = [
        (config.ROOT / "policy.toml").resolve(strict=False),
        (home / ".personal-agent" / "policy.toml").resolve(strict=False),
        (home / ".myagent" / "policy.toml").resolve(strict=False),
    ]
    return tuple(dict.fromkeys(candidates))


def _audit_dirs() -> tuple[Path, ...]:
    home = _home_dir()
    candidates = [
        (config.ROOT / "audit").resolve(strict=False),
        (home / ".personal-agent" / "audit").resolve(strict=False),
        (home / ".myagent" / "audit").resolve(strict=False),
    ]
    return tuple(dict.fromkeys(candidates))


def _secret_l3_reason(path: Path) -> tuple[str, str, str] | None:
    """Return (rule_id, category, summary) if path hits an unbypassable L3 red line."""
    home = _home_dir()
    for p in _policy_paths():
        if path == p:
            return ("l3.policy_tamper", "policy_change", "禁止读写安全策略文件 policy.toml")
    for adir in _audit_dirs():
        if path == adir or _is_under(path, adir):
            return ("l3.audit_tamper", "policy_change", "禁止访问或篡改安全审计日志目录")

    for root in (config.ROOT, home / ".myagent", home / ".personal-agent"):
        vault = (root / "plugin_secrets").resolve(strict=False)
        if path == vault or _is_under(path, vault):
            return ("l3.plugin_secret", "secret_access", "禁止访问插件凭证目录")

        for name in _CORE_SECRET_FILES:
            if path == (root / name).resolve(strict=False):
                return ("l3.core_secret", "secret_access", f"禁止访问核心密钥文件：{name}")
        runtime = (root / "runtime").resolve(strict=False)
        if path == runtime or _is_under(path, runtime):
            return ("l3.core_secret", "secret_access", "禁止访问核心运行时目录")

    for secrets_path in (
        (home / ".aws" / "credentials").resolve(strict=False),
        Path("/etc/shadow"),
    ):
        if path == secrets_path:
            return ("l3.core_secret", "secret_access", f"禁止访问核心密钥文件：{path.name}")

    ssh_dir = (home / ".ssh").resolve(strict=False)
    if _is_under(path, ssh_dir):
        name = path.name
        if (
            (name.startswith("id_") and not name.endswith(".pub"))
            or name.endswith((".pem", ".key", ".p12", ".pfx"))
            or "private" in name.lower()
        ):
            return ("l3.ssh_private_key", "secret_access", f"禁止读取或修改 SSH 私钥：{name}")

    gnupg_private = (home / ".gnupg" / "private-keys-v1.d").resolve(strict=False)
    if path == gnupg_private or _is_under(path, gnupg_private):
        return ("l3.gpg_private_key", "secret_access", "禁止访问 GPG 私钥目录")

    return None


def _is_env_secret_file(path: Path) -> bool:
    name = path.name.lower()
    if name in _ENV_SAFE_NAMES:
        return False
    return name in {".env", ".envrc"} or name.startswith(".env.")


def _is_credential_config_path(path: Path) -> bool:
    home = _home_dir()
    if _is_env_secret_file(path):
        return True
    kube = (home / ".kube" / "config").resolve(strict=False)
    if path == kube:
        return True
    for rel in _CREDENTIAL_FILENAMES:
        if path == (home / rel).resolve(strict=False):
            return True
    return False


def _is_system_critical_path(path: Path) -> bool:
    home = _home_dir()
    for sys_root in (Path("/etc"), Path("/usr"), Path("/bin"), Path("/sbin"), Path("/lib"), Path("/lib64"), Path("/boot"), Path("/var/spool/cron")):
        if path == sys_root or _is_under(path, sys_root):
            return True
    if path.parent == home and path.name in _SHELL_RC_NAMES:
        return True
    ssh_dir = (home / ".ssh").resolve(strict=False)
    if path == ssh_dir or _is_under(path, ssh_dir):
        return True
    return False


def is_system_temp_path(raw: str, target: Path) -> bool:
    """An explicit temp path must remain inside the same temp root after resolution."""
    path = Path(raw)
    if not path.is_absolute():
        return False
    path = Path(os.path.normpath(path))
    roots = [Path(tempfile.gettempdir())]
    if os.name != "nt":
        roots.extend((Path("/tmp"), Path("/var/tmp")))
    for root in roots:
        resolved = root.resolve()
        if resolved != Path(resolved.anchor) and _is_under(target, resolved) and (
            _is_under(path, root) or _is_under(path, resolved)
        ):
            return True
    return False


def allows_worker_temp(ctx: SafetyContext | None, sandbox: str | None) -> bool:
    return bool(ctx and ctx.scope_type == "subtask" and ctx.task_mode == "execute" and sandbox != "read-only")


def effective_local_sandbox(sandbox: str) -> str:
    """The legacy CLI sandbox default is not a standard-mode local access grant."""
    if sandbox == "danger-full-access":
        from backend.core.storage import web_search_settings

        if not web_search_settings().full_access:
            return "workspace-write"
    return sandbox


def _is_cache_or_tmp_path(path: Path, cwd: str | None = None) -> bool:
    """Return True if path is clearly a disposable temp or build-cache path."""
    project_root = Path(config.PROJECT_ROOT).resolve(strict=False)
    cwd_path = Path(cwd).expanduser().resolve(strict=False) if cwd else project_root
    anchors = [a for a in dict.fromkeys((path.anchor, cwd_path.anchor, project_root.anchor)) if a]
    tmp_candidates = [
        Path("/tmp").resolve(strict=False),
        Path("/var/tmp").resolve(strict=False),
    ]
    for anchor in anchors:
        tmp_candidates.append((Path(anchor) / "tmp").resolve(strict=False))
        tmp_candidates.append((Path(anchor) / "var" / "tmp").resolve(strict=False))
    tmp_roots = tuple(dict.fromkeys(tmp_candidates))
    if path in tmp_roots:
        return False
    if any(_is_under(path, root) for root in tmp_roots):
        if not _is_under(path, project_root) and not _is_under(path, cwd_path):
            return True
    # Check relative path parts inside cwd (or basename) for build cache directory names
    rel_parts = (path.name,)
    for root in (cwd_path, project_root):
        if _is_under(path, root):
            rel_parts = path.relative_to(root).parts
            break
    if any(part in _CACHE_DIR_NAMES or part.endswith(".egg-info") for part in rel_parts):
        if not _is_system_critical_path(path):
            return True
    return False


def _is_catastrophic_target(path: Path, raw_token: str) -> bool:
    home = _home_dir()
    clean = raw_token.strip().strip("'\"")
    if path.anchor and path == Path(path.anchor):
        return True
    if clean in {"/", "/*", "/.", "/..", "~", "~/", "~/*", "$HOME", "${HOME}", "$HOME/", "${HOME}/"}:
        return True
    if path in {
        Path("/"),
        home,
        Path("/etc"),
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/lib"),
        Path("/lib64"),
        Path("/var"),
        Path("/home"),
        Path("/root"),
        Path("/boot"),
        Path("/dev"),
        Path("/proc"),
        Path("/sys"),
    }:
        return True
    return False


_HEREDOC = re.compile(r"""<<(-)?[ \t]*((?:'[^'\n]*'|"[^"\n]*"|\\[^\n]|[^\s'"\\;&|<>()])+)""")


def split_shell_clauses(command: str, *, sql_inputs: list[bool] | None = None) -> list[str]:
    """Split a compound shell command into individual clauses, extracting subshells."""
    if not command or not command.strip():
        return []
    clauses: list[str] = []
    subshells: list[str] = []
    buf: list[str] = []
    pipe_links: list[bool] = []
    destructive: set[int] = set()
    heredocs: list[tuple[int, str, bool]] = []
    subshell_sql: list[bool] = []
    piped = False

    def flush() -> None:
        piece = "".join(buf).strip()
        buf.clear()
        if piece:
            if _SQL_DESTRUCTIVE_RE.search(piece):
                destructive.add(len(clauses))
            clauses.append(piece)
            pipe_links.append(piped)

    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single:
            # Extract $(...) subshells
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                depth = 1
                j = i + 2
                inner: list[str] = []
                while j < n and depth > 0:
                    if command[j] == "(" and command[j - 1] != "\\":
                        depth += 1
                    elif command[j] == ")" and command[j - 1] != "\\":
                        depth -= 1
                        if depth == 0:
                            break
                    inner.append(command[j])
                    j += 1
                inner_str = "".join(inner).strip()
                if inner_str:
                    subshells.extend(split_shell_clauses(inner_str, sql_inputs=subshell_sql))
                buf.append(command[i : j + 1])
                i = j + 1
                continue
            # Extract backtick `...` subshells
            if ch == "`":
                j = i + 1
                inner = []
                while j < n and command[j] != "`":
                    inner.append(command[j])
                    j += 1
                inner_str = "".join(inner).strip()
                if inner_str:
                    subshells.extend(split_shell_clauses(inner_str, sql_inputs=subshell_sql))
                buf.append(command[i : j + 1])
                i = j + 1
                continue

        if not in_single and not in_double:
            if command.startswith("<<<", i):
                buf.append("<<<")
                i += 3
                continue
            if ch == "<" and (match := _HEREDOC.match(command, i)):
                strip_tabs, delimiter = match.groups()
                heredocs.append((len(clauses), shlex.split(delimiter)[0], bool(strip_tabs)))
                buf.append(" " + match.group())
                i = match.end()
                continue
            if ch in (";", "\n"):
                if ch == "\n" and piped and not "".join(buf).strip():
                    i += 1
                    continue
                flush()
                piped = False
                i += 1
                if ch == "\n":
                    for owner, delimiter, strip_tabs in heredocs:
                        start = i
                        while i < n:
                            body_end = i
                            end = command.find("\n", i)
                            i = n if end == -1 else end + 1
                            line = command[body_end:n if end == -1 else end]
                            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                                break
                        else:
                            body_end = n
                        if _SQL_DESTRUCTIVE_RE.search(command, start, body_end):
                            destructive.add(owner)
                    heredocs.clear()
                continue
            if ch in ("&", "|"):
                # Keep redirections like 2>&1 or >&2 intact
                if ch == "&" and i > 0 and command[i - 1] == ">":
                    buf.append(ch)
                    i += 1
                    continue
                if ch == "&" and i + 1 < n and command[i + 1] == ">":
                    buf.append(ch)
                    i += 1
                    continue
                flush()
                doubled = i + 1 < n and command[i + 1] == ch
                piped = ch == "|" and not doubled
                pipe_stderr = piped and command.startswith("|&", i)
                i += 2 if doubled or pipe_stderr else 1
                continue

        buf.append(ch)
        i += 1

    flush()
    if sql_inputs is not None:
        has_destructive_sql = False
        for index, linked in enumerate(pipe_links):
            has_destructive_sql = index in destructive or (linked and has_destructive_sql)
            sql_inputs.append(has_destructive_sql)
        sql_inputs.extend(subshell_sql)
    return clauses + subshells


def _strip_shell_quotes(token: str) -> str:
    """Normalize obfuscated command names like r''m or r\\m -> rm."""
    out: list[str] = []
    i = 0
    while i < len(token):
        ch = token[i]
        if ch in ("'", '"'):
            i += 1
            continue
        if ch == "\\" and i + 1 < len(token):
            out.append(token[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokenize_clause(clause: str) -> list[str]:
    use_posix = not (os.name == "nt" and re.search(r"[A-Za-z]:\\", clause))
    try:
        tokens = shlex.split(clause, posix=use_posix)
    except ValueError:
        tokens = clause.split()
    if not use_posix:
        tokens = [
            t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t
            for t in tokens
        ]
    return tokens


_PREFIX_OPTIONS_WITH_VALUE = {
    "command": (),
    "env": ("-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-a", "--argv0"),
    "nice": ("-n", "--adjustment"),
    "exec": ("-a",),
    "time": ("-f", "--format", "-o", "--output"),
    "nohup": (),
    "timeout": ("-s", "--signal", "-k", "--kill-after"),
    "sudo": (
        "-u", "--user", "-g", "--group", "-h", "--host", "-C", "--close-from",
        "-D", "--chdir", "-R", "--chroot", "-p", "--prompt", "-T", "--command-timeout",
    ),
    "doas": ("-u", "-C"),
    "su": ("-s", "--shell", "-g", "--group", "-G", "--supp-group", "-w", "--whitelist-environment"),
}


def _unwrap_command_prefix(
    cmd: str, tokens: list[str], cwd: str | None
) -> tuple[list[str], str | None]:
    args = iter(tokens)
    cwd_option = {"env": "-C", "sudo": "-D"}.get(cmd)
    while (word := next(args, None)) is not None:
        if word == "--":
            break
        if not word.startswith("-"):
            if cmd == "env" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
                continue
            args = iter([word, *args])
            break
        option, equals, value = word.partition("=")
        if option not in _PREFIX_OPTIONS_WITH_VALUE[cmd]:
            option = word[:2] if not word.startswith("--") else option
            if option not in _PREFIX_OPTIONS_WITH_VALUE[cmd]:
                continue
            value = word[2:]
        elif not equals:
            value = next(args, "")
        if cwd_option and option in {cwd_option, "--chdir"}:
            path = _normalize_path(value, cwd)
            if path is not None:
                cwd = str(path)
        if cmd == "env" and option in {"-S", "--split-string"}:
            args = iter([*_tokenize_clause(value), *args])
    if cmd == "timeout":
        next(args, None)
    return list(args), cwd


def _extract_redirection_targets(clause: str) -> list[str]:
    """Find file paths targeted by shell output redirection (> file, >> file, tee file)."""
    targets: list[str] = []
    for match in re.finditer(r"(?:^|[\s0-9])>>?\s*(?!&\d)([^\s;&|]+)", clause):
        tok = match.group(1).strip().strip("'\"")
        if tok and not tok.startswith("/dev/null"):
            targets.append(tok)
    return targets


def compute_fingerprint(tool_name: str, canonical_payload: str) -> str:
    raw = f"{tool_name}|{canonical_payload}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:32]


def _pick_higher(a: PolicyDecision, b: PolicyDecision) -> PolicyDecision:
    if _LEVEL_RANK[b.level] > _LEVEL_RANK[a.level]:
        return b
    return a


# L3 is a refusal, not a fourth grant level. Plugin entries presuppose a manifest grant.
_MATRIX = {
    #              main  review code plugin
    "read":       ("L0", "L0", "L0", "L3"),
    "write":      ("L3", "L3", "L0", "L3"),
    "commit":     ("L1", "L3", "L0", "L3"),
    "install":    ("L1", "L3", "L1", "L3"),
    "new_domain": ("L1", "L3", "L1", "L1"),
    "push":       ("L2", "L3", "L2", "L3"),
    "outbound":   ("L2", "L3", "L3", "L2"),
    "deploy":     ("L2", "L3", "L3", "L3"),
    "storage":    ("L0", "L0", "L0", "L0"),
}


def permission_level(actor, operation):
    actors = ("main", "review", "code", "plugin")
    return _MATRIX[operation][actors.index(actor)] if operation in _MATRIX and actor in actors else "L3"


class PolicyEngine:
    """Deterministic safety evaluator with session allow cache and narrow policy.toml rules."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (session_key, allow_key) -> True
        self._session_allows: set[tuple[str, str]] = set()

    def policy_path(self) -> Path:
        return (config.ROOT / "policy.toml").resolve(strict=False)

    def load_policy(self) -> dict[str, Any]:
        """Load config.ROOT/policy.toml if present, otherwise return built-in low-friction defaults."""
        defaults: dict[str, Any] = {
            "version": 1,
            "default_mode": "danger-full-access-guarded",
            "ttl_main_sec": max(30, int(os.getenv("PA_APPROVAL_TTL_MAIN", "300") or "300")),
            "ttl_subtask_sec": max(30, int(os.getenv("PA_APPROVAL_TTL_SUBTASK", "600") or "600")),
            "trusted_roots": [],
            "allow_rules": [],
        }
        path = self.policy_path()
        if path.is_symlink() or not path.is_file():
            return defaults
        try:
            data = tomllib.loads(path.read_text(encoding="utf8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeError):
            return defaults
        if not isinstance(data, dict):
            return defaults
        merged = dict(defaults)
        for key in ("version", "default_mode", "ttl_main_sec", "ttl_subtask_sec"):
            if key in data:
                merged[key] = data[key]
        if isinstance(data.get("trusted_roots"), list):
            merged["trusted_roots"] = [str(r) for r in data["trusted_roots"] if isinstance(r, str)]
        if isinstance(data.get("allow_rules"), list):
            merged["allow_rules"] = [r for r in data["allow_rules"] if isinstance(r, dict)]
        return merged

    def trusted_roots(self, cwd: str | None = None) -> list[Path]:
        policy = self.load_policy()
        roots: list[Path] = [
            Path(config.PROJECT_ROOT).resolve(strict=False),
            Path(config.SUBTASK_WORKDIR).resolve(strict=False),
            Path("/tmp").resolve(strict=False),
            Path("/var/tmp").resolve(strict=False),
        ]
        if cwd:
            try:
                roots.append(Path(cwd).expanduser().resolve(strict=False))
            except (OSError, ValueError):
                pass
        for item in policy.get("trusted_roots") or []:
            p = _normalize_path(item)
            if p is not None:
                roots.append(p)
        return list(dict.fromkeys(roots))

    def ttl_for(self, scope_type: Literal["main_chat", "subtask"]) -> int:
        policy = self.load_policy()
        if scope_type == "subtask":
            val = policy.get("ttl_subtask_sec", 600)
        else:
            val = policy.get("ttl_main_sec", 300)
        try:
            return max(5, int(val))
        except (TypeError, ValueError):
            return 600 if scope_type == "subtask" else 300

    # --- Session Allow Cache ---

    def session_match_key(self, decision: PolicyDecision, tool_name: str) -> str:
        suggested = decision.suggested_rule
        if isinstance(suggested, dict) and suggested.get("match_key"):
            return str(suggested["match_key"])
        return f"fp:{tool_name}:{decision.fingerprint}"

    def allow_for_session(self, session_key: str, decision_or_key: PolicyDecision | str, tool_name: str = "") -> None:
        if isinstance(decision_or_key, PolicyDecision):
            if decision_or_key.level == "L3":
                return
            key = self.session_match_key(decision_or_key, tool_name)
        else:
            key = str(decision_or_key)
        with self._lock:
            self._session_allows.add((session_key, key))

    def is_session_allowed(self, session_key: str, decision: PolicyDecision, tool_name: str) -> bool:
        if decision.level == "L3":
            return False
        key = self.session_match_key(decision, tool_name)
        fp_key = f"fp:{tool_name}:{decision.fingerprint}"
        with self._lock:
            return (session_key, key) in self._session_allows or (session_key, fp_key) in self._session_allows

    def clear_session(self, session_key: str | None = None) -> None:
        with self._lock:
            if session_key is None:
                self._session_allows.clear()
            else:
                self._session_allows = {item for item in self._session_allows if item[0] != session_key}

    # --- Narrow Persistent Rule Storage (policy.toml, 0600) ---

    @staticmethod
    def is_rule_safe_to_persist(rule: dict[str, Any] | None) -> tuple[bool, str]:
        """Reject overly broad whitelists (like bare rm/bash/python3/curl) or L3/credential rules."""
        if not isinstance(rule, dict):
            return False, "该操作不支持持久化白名单规则"
        kind = str(rule.get("kind") or "").strip()
        category = str(rule.get("category") or "").strip()
        pattern = str(rule.get("pattern") or "").strip()
        if category in _FORBIDDEN_PERSIST_CATEGORIES:
            return False, "密钥、安全策略或高危凭证操作禁止记住规则"
        if not kind or not pattern:
            return False, "规则定义不完整"
        if kind == "exact_action":
            return bool(re.fullmatch(r"[0-9a-f]{64}", pattern)), "无效的操作标识"
        if kind == "command_prefix":
            tokens = _tokenize_clause(pattern)
            if not tokens:
                return False, "命令规则不能为空"
            head = Path(_strip_shell_quotes(tokens[0])).name.lower()
            if len(tokens) == 1 and head in _FORBIDDEN_BROAD_COMMANDS:
                return False, f"禁止为宽泛裸命令「{head}」生成持久化白名单"
            if head in {"rm", "bash", "sh", "zsh", "python", "python3", "node", "curl", "wget", "sudo", "eval"}:
                # Even with flags, disallow bare dangerous commands without a specific sub-target
                non_flags = [t for t in tokens[1:] if not t.startswith("-")]
                if head in {"rm", "bash", "sh", "zsh", "python", "python3", "node", "curl", "wget", "sudo", "eval"} and not non_flags:
                    return False, f"禁止为宽泛命令「{pattern}」生成持久化白名单"
                if head in {"rm", "bash", "sh", "zsh", "python", "python3", "curl", "wget", "sudo", "eval"} and len(tokens) <= 2:
                    return False, f"命令规则「{pattern}」过于宽泛，请仅使用单次或本会话放行"
            return True, ""
        if kind in {"app_tool", "mcp_tool"}:
            return True, ""
        if kind == "path_prefix":
            p = _normalize_path(pattern)
            if p is None or _secret_l3_reason(p) is not None or _is_system_critical_path(p) or _is_credential_config_path(p):
                return False, "系统关键目录或敏感路径禁止生成持久化白名单"
            if p == _home_dir() or (p.anchor and p == Path(p.anchor)):
                return False, "路径范围过于宽泛，禁止持久化"
            return True, ""
        return False, "不支持的规则类型"

    def _matches_persistent_rule(self, decision, tool_name):
        if decision.level != "L1":
            return False
        pattern = (decision.suggested_rule or {}).get("pattern")
        return any(isinstance(rule, dict) and rule.get("kind") == "exact_action"
                   and pattern and rule.get("pattern") == pattern for rule in self.load_policy().get("allow_rules", []))

    def add_persistent_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        ok, reason = self.is_rule_safe_to_persist(rule)
        if not ok:
            raise ValueError(reason)
        with self._lock:
            policy = self.load_policy()
            rules: list[dict[str, Any]] = list(policy.get("allow_rules") or [])
            clean_rule = {
                "kind": str(rule["kind"]),
                "pattern": str(rule["pattern"]).strip(),
                "category": str(rule.get("category") or ""),
                "label": str(rule.get("label") or rule["pattern"])[:120],
            }
            if not any(
                r.get("kind") == clean_rule["kind"] and r.get("pattern") == clean_rule["pattern"]
                for r in rules
            ):
                rules.append(clean_rule)
            policy["allow_rules"] = rules
            self._write_policy_toml(policy)
            return clean_rule

    def _write_policy_toml(self, policy: dict[str, Any]) -> None:
        path = self.policy_path()
        if path.is_symlink():
            raise ValueError("策略文件不能是符号链接")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lines = [
            "# Neko Safety Policy (auto-managed, 0600)",
            f'version = {int(policy.get("version", 1))}',
            f'default_mode = {json.dumps(str(policy.get("default_mode", "danger-full-access-guarded")))}',
            f'ttl_main_sec = {int(policy.get("ttl_main_sec", 300))}',
            f'ttl_subtask_sec = {int(policy.get("ttl_subtask_sec", 600))}',
            "",
        ]
        trusted = policy.get("trusted_roots") or []
        lines.append("trusted_roots = [" + ", ".join(json.dumps(str(r)) for r in trusted) + "]")
        lines.append("")
        for r in policy.get("allow_rules") or []:
            lines.append("[[allow_rules]]")
            lines.append(f'kind = {json.dumps(str(r.get("kind", "")))}')
            lines.append(f'pattern = {json.dumps(str(r.get("pattern", "")))}')
            if r.get("category"):
                lines.append(f'category = {json.dumps(str(r.get("category", "")))}')
            if r.get("label"):
                lines.append(f'label = {json.dumps(str(r.get("label", "")))}')
            lines.append("")
        content = "\n".join(lines) + "\n"
        from backend.core import fs_security

        fs_security.atomic_write_text(path, content, private=True)

    # --- Core Evaluation Entry Point ---

    def evaluate(self, tool_name, arguments=None, *, cwd=None, session_key="main", adapter="local",
                 source="local", risk_hint=None, sandbox: str | None = None, direct_plugin_write=False):
        args = arguments if isinstance(arguments, dict) else {}
        ctx = bound_safety_context()
        worker = ctx and ctx.scope_type == "subtask"
        actor = ("review" if ctx.task_mode in ("research", "design", "review") else "code") if worker else "main"
        name = tool_name.strip().lower()
        shell = name in ("run_command", "bash", "shell", "exec_command", "command_execution", "terminal")
        read = name in ("read_file", "read", "view_file", "cat")
        write = name in ("write_file", "edit_file", "write", "edit", "multi_edit", "apply_patch", "patch")
        if not cwd and ctx:
            cwd = ctx.workdir or (config.SUBTASK_WORKDIR if worker else None)
        base = _normalize_path(str(args.get("cwd") or ".") if shell else ".", cwd)
        paths = []
        if read or write:
            raw = args.get("path") or args.get("file_path")
            paths = ([raw] if raw else []) + self._extract_patch_paths(str(args.get("patch") or args.get("input") or ""))
        local_files = adapter != "project" and source in ("local", "native")
        full_files = bool(ctx and local_files and sandbox == "danger-full-access")
        code_temp = local_files and allows_worker_temp(ctx, sandbox)
        ambiguous = False
        if shell:
            command = str(args.get("command") or args.get("cmd") or "")
            try:
                lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
                lexer.whitespace_split = True
                lexer.commenters = ""
                if os.name == "nt":
                    # Windows native shell paths use backslashes as separators.
                    lexer.escape = ""
                words = list(lexer)
            except ValueError:
                return PolicyDecision(level="L3", category="unsafe_shell", rule_id="shell.parse_error",
                                      summary="无法解析命令", preview=redact_preview(command),
                                      fingerprint=digest([tool_name, args]))
            if worker or full_files:
                ambiguous |= bool(re.search(r"`|\$[('\"]|(?:^|[\s;/])(?:bash|dash|sh|zsh|ksh)\s+-\w*c", command))
                ambiguous |= any(word in ("eval", "source") for word in words)
                for word in words:
                    operand = word.partition("=")[2] if "=" in word else word
                    operand = re.sub(r"^-[A-Za-z]+(?=[/~$]|\.\.)", "", operand).lstrip("@")
                    if "://" in operand:
                        continue
                    # Quoted prose may contain a slash without naming an absolute path.
                    # Known directory variables are resolved by _normalize_path; never
                    # treat an unresolved expansion as a safe workspace-relative file.
                    known = re.match(r"^\$(?:\{(?:PERSONAL_AGENT_HOME|AGENT_HOME|HOME)\}|(?:PERSONAL_AGENT_HOME|AGENT_HOME|HOME))(?=[/\\]|$)", operand)
                    rest = operand[known.end():] if known else operand
                    if re.search(r"\$[a-zA-Z_{0-9@*]", rest):
                        ambiguous = True
                    if (known or operand.startswith("~") or "/" in operand or "\\" in operand
                            or operand in ("..", "behavior.md") or Path(operand).name in _CREDENTIAL_FILENAMES
                            or _is_env_secret_file(Path(operand))):
                        paths.append(operand)
        targets = [_normalize_path(path, str(base)) for path in paths]
        resource = json.dumps([str(base), *map(str, targets)], separators=(",", ":")) if shell or read or write else (
            tool_name + ":" + str(args.get("resource_key") or args.get("slug") or args.get("schedule_id") or ""))
        decision = self._evaluate(tool_name, args, cwd=cwd, session_key=session_key, adapter=adapter,
                                  source=source, risk_hint=risk_hint, code_temp=code_temp)
        payload = digest(args)
        result = replace(decision, canonical_resource=resource, payload_sha256=payload,
                         fingerprint=digest([tool_name, resource, payload]))
        if worker and ambiguous and result.level != "L3":
            return replace(result, level="L3", rule_id="shell.unresolved",
                           suggested_rule=None, summary="无法可靠判定命令的访问边界")
        if (not ctx and result.level != "L1") or decision.level == "L3":
            return result
        if sandbox == "read-only" and (write or shell):
            return replace(result, level="L3", rule_id="matrix.read_only", suggested_rule=None,
                           summary="只读任务不能修改文件或执行命令")
        # LocalTools runs commands with a private /tmp. Do not extend this exception
        # to file tools, project leads, plugin/MCP calls or the working directory.
        analysis_shell = False
        online = False
        if (actor == "review" and name == "run_command" and source == "local"
                and adapter != "project" and sandbox != "read-only"):
            from backend.core.storage import web_search_settings

            settings = web_search_settings()
            analysis_shell = settings.full_access
            online = settings.mode != "off"
        operation = None
        if worker and (write or shell):
            from backend.core.storage import MEM

            if (MEM / "behavior.md").resolve() in targets:
                return replace(result, level="L3", rule_id="matrix.worker.behavior_write", suggested_rule=None,
                               summary="子任务不能直接修改长期交互规则")
        if worker and (read or write or shell):
            root = _normalize_path(ctx.workdir or config.SUBTASK_WORKDIR)
            raw_base = str(args.get("cwd") or ".")
            temp_base = bool(code_temp and base and is_system_temp_path(raw_base, base))
            if (not root or not base or (not full_files and not temp_base and not _is_under(base, root))
                    or ((read or write) and not targets)):
                operation = "escape"
            else:
                for raw, target in zip(paths, targets, strict=True):
                    if target and (full_files or _is_under(target, root)):
                        continue
                    if target and code_temp and is_system_temp_path(str(base / raw) if temp_base else raw, target):
                        continue
                    if analysis_shell and target and raw.startswith("/tmp/") and _is_under(target, Path("/tmp").resolve()):
                        continue
                    operation = "escape"
                    break
        if any(p and (_is_credential_config_path(p) or _secret_l3_reason(p)) for p in targets) or (
            worker and shell and base and _secret_l3_reason(base)
        ) or any(_is_env_secret_file(Path(raw)) for raw in paths if isinstance(raw, str)):
            operation = "credential"
        if operation in ("escape", "credential"):
            return replace(result, level="L3", rule_id=f"matrix.{actor}.{operation}", suggested_rule=None,
                           category="credential" if operation == "credential" else result.category,
                           summary="禁止访问工作区外部路径或受保护凭证")
        if not operation and write:
            operation = "write"
        if not operation and shell:
            cmd = str(args.get("command") or args.get("cmd") or "").strip()
            if actor == "review" and not (analysis_shell or full_files) and (not re.fullmatch(r"(?:git (?:status|diff|log|show)|ls|pwd)(?: [\w./-]+)*", cmd)
                                      or ".." in cmd or " /" in cmd):
                operation = "write"
            elif re.search(r"\b(?:systemctl|launchctl|deploy|reboot)\b", cmd):
                operation = "deploy"
            elif re.search(r"\b(?:curl|wget)\b", cmd):
                operation = "outbound" if decision.level == "L2" else "new_domain"
            elif re.search(r"\bgit\s+(?:push|send-pack)\b", cmd):
                operation = "push"
            elif re.search(r"\bgit\s+merge\b|\b(?:pip|npm|yarn|pnpm|uv|cargo)\s+(?:install|add)\b", cmd):
                operation = "install"
            elif re.search(r"\bgit\s+commit\b", cmd):
                operation = "commit"
            elif ">" in cmd or re.search(r"(?:^|[;&|\n]\s*)(?:pytest|make|npm (?:test|run)|cargo (?:build|test))\b", cmd):
                operation = "write"
        if worker and (decision.category in ("space_delete", "schedule_change") or
                       source == "mcp" and decision.level == "L2"):
            operation = "outbound"
        if worker and decision.category in ("system_modify", "credential", "secret_access"):
            operation = "deploy"
        if worker and decision.category == "outbound" and operation != "push":
            operation = "outbound"
        if analysis_shell and operation == "new_domain" and online and result.level == "L0":
            return result
        if (full_files and (read or write or shell) and operation in (None, "write")
                and result.category in ("safe", "out_of_workspace")):
            return replace(result, level="L0", suggested_rule=None)
        # Never relax intrinsic L3, worker containment, read-only roles or plugin grants.
        if (ctx and sandbox != "read-only" and actor != "review" and source != "mcp"
                and (adapter != "project" or (source == "local" and (read or write or shell)))
                and operation not in ("escape", "credential") and (operation or result.level != "L0")
                and result.category not in ("credential", "secret_access")):
            from backend.core.storage import web_search_settings

            if web_search_settings().full_access:
                return replace(result, level="L0", suggested_rule=None)
        if operation:
            level = permission_level(actor, operation)
            if _LEVEL_RANK[level] > _LEVEL_RANK[result.level]:
                result = replace(result, level=level, rule_id=f"matrix.{actor}.{operation}", suggested_rule=None,
                                 summary=f"{actor}: {operation} — {decision.preview[:160]}")
        if result.level == "L1":
            # Only host-bound local writes can use an explicit full-access rule.
            # These rules cannot be minted by "remember this action".
            if (direct_plugin_write and ctx and source == "mcp" and adapter in ("app_tool", "project")
                    and risk_hint == "L1" and result.rule_id == "l1.mcp_confirm"
                    and any(r.get("kind") == "full_access_plugin" and r.get("pattern") == tool_name
                            for r in self.load_policy()["allow_rules"])):
                from backend.core.storage import web_search_settings

                if web_search_settings().full_access:
                    return replace(result, level="L0", rule_id="full_access.plugin", suggested_rule=None)
            # Keep remembered grants exact, scoped, and below the final matrix decision.
            key = digest([actor, adapter, result.fingerprint])
            rule = {"kind": "exact_action", "pattern": key, "match_key": f"action:{key}",
                    "label": f"仅此操作及参数：{tool_name}", "category": result.category}
            result = replace(result, suggested_rule=None if adapter == "project" else rule)
            if adapter == "project" and args.get("continue_work") is True:
                return result
            if self.is_session_allowed(session_key, result, tool_name) or (
                adapter != "project" and self._matches_persistent_rule(result, tool_name)
            ):
                return replace(result, level="L0")
        return result

    def _evaluate(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        cwd: str | None = None,
        session_key: str = "main",
        adapter: str = "local",
        source: str = "local",
        risk_hint: RiskLevel | None = None,
        code_temp: bool = False,
    ) -> PolicyDecision:
        """Deterministically evaluate a tool call and return L0/L1/L2/L3 PolicyDecision."""
        args = arguments if isinstance(arguments, dict) else {}
        norm_tool = (tool_name or "").strip()
        lower_tool = norm_tool.lower()

        if lower_tool in ("run_command", "bash", "shell", "exec_command", "command_execution", "terminal"):
            cmd = str(args.get("command") or args.get("cmd") or "")
            eff_cwd = _normalize_path(str(args.get("cwd") or "."), cwd)
            return self._evaluate_shell(norm_tool, cmd, str(eff_cwd or cwd or config.PROJECT_ROOT),
                                        adapter=adapter, code_temp=code_temp)

        if lower_tool in ("read_file", "read", "view_file", "cat"):
            raw_path = str(args.get("path") or args.get("file_path") or "")
            return self._evaluate_file_read(norm_tool, raw_path, cwd, adapter=adapter)

        if lower_tool in ("write_file", "edit_file", "write", "edit", "multi_edit", "apply_patch", "patch"):
            raw_path = str(args.get("path") or args.get("file_path") or "")
            patch_text = str(args.get("patch") or args.get("input") or "")
            paths = [raw_path] if raw_path else self._extract_patch_paths(patch_text)
            return self._evaluate_file_writes(norm_tool, paths, cwd, adapter=adapter, code_temp=code_temp)

        if source == "mcp" or lower_tool.startswith("mcp_"):
            return self._evaluate_mcp(norm_tool, args, adapter=adapter, risk_hint=risk_hint)
        return self._evaluate_app_tool(norm_tool, args, adapter=adapter)

    # --- File Read / Write Evaluators ---

    def _evaluate_file_read(
        self, tool_name: str, raw_path: str, cwd: str | None, *, adapter: str
    ) -> PolicyDecision:
        norm = _normalize_path(raw_path, cwd)
        preview = redact_preview(raw_path)
        fp = compute_fingerprint(tool_name, str(norm or raw_path))
        if norm is not None:
            l3 = _secret_l3_reason(norm)
            if l3 is not None:
                rule_id, category, summary = l3
                return PolicyDecision(
                    level="L3",
                    category=category,
                    rule_id=rule_id,
                    summary=summary,
                    preview=redact_preview(str(norm)),
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
        return PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.file_read",
            summary="常规文件读取",
            preview=preview,
            impact_scope={"paths": [str(norm)] if norm else [], "reversible": True, "adapter": adapter},
            fingerprint=fp,
            suggested_rule=None,
        )

    @staticmethod
    def _extract_patch_paths(patch_text: str) -> list[str]:
        paths: list[str] = []
        for line in patch_text.splitlines():
            for prefix in ("*** Move to: ", "*** Update File: ", "*** Add File: ", "*** Delete File: ", "+++ b/", "--- a/"):
                if line.startswith(prefix):
                    p = line[len(prefix) :].strip()
                    if p and p != "/dev/null":
                        paths.append(p)
        return paths

    def _evaluate_file_writes(
        self, tool_name: str, raw_paths: list[str], cwd: str | None, *, adapter: str, code_temp: bool
    ) -> PolicyDecision:
        best = PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.file_write",
            summary="工作区内常规文件修改",
            preview=redact_preview(", ".join(raw_paths)),
            impact_scope={"paths": raw_paths, "reversible": True, "adapter": adapter},
            fingerprint=compute_fingerprint(tool_name, "|".join(raw_paths)),
            suggested_rule=None,
        )
        roots = self.trusted_roots(cwd)
        for raw in raw_paths:
            norm = _normalize_path(raw, cwd)
            if norm is None:
                continue
            fp = compute_fingerprint(tool_name, str(norm))
            l3 = _secret_l3_reason(norm)
            if l3 is not None:
                rule_id, category, summary = l3
                cand = PolicyDecision(
                    level="L3",
                    category=category,
                    rule_id=rule_id,
                    summary=summary,
                    preview=redact_preview(str(norm)),
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
                best = _pick_higher(best, cand)
                continue
            if _is_credential_config_path(norm):
                cand = PolicyDecision(
                    level="L2",
                    category="credential",
                    rule_id="l2.credential_write",
                    summary=f"修改敏感凭证或环境配置文件：{norm.name}",
                    preview=redact_preview(str(norm)),
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,  # Never persist credential write rules
                )
                best = _pick_higher(best, cand)
                continue
            if _is_system_critical_path(norm):
                cand = PolicyDecision(
                    level="L2",
                    category="system_modify",
                    rule_id="l2.system_critical_write",
                    summary=f"写入系统或启动配置路径：{norm}",
                    preview=redact_preview(str(norm)),
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
                best = _pick_higher(best, cand)
                continue
            if not any(_is_under(norm, root) for root in roots) and not (code_temp and is_system_temp_path(raw, norm)):
                parent_str = str(norm.parent)
                suggested = {
                    "kind": "path_prefix",
                    "pattern": parent_str,
                    "category": "out_of_workspace",
                    "label": f"允许写入目录 {parent_str}",
                    "match_key": f"path:{parent_str}",
                }
                ok_persist, _ = self.is_rule_safe_to_persist(suggested)
                cand = PolicyDecision(
                    level="L2",
                    category="out_of_workspace",
                    rule_id="l2.out_of_workspace_write",
                    summary=f"写入工作区外路径：{norm}",
                    preview=redact_preview(str(norm)),
                    impact_scope={"paths": [str(norm)], "reversible": True, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=suggested if ok_persist else None,
                )
                best = _pick_higher(best, cand)
        return best

    # --- Shell Command Evaluator ---

    def _evaluate_shell(
        self, tool_name: str, command: str, cwd: str | None, *, adapter: str, code_temp: bool = False
    ) -> PolicyDecision:
        preview = redact_preview(command)
        fp_all = compute_fingerprint(tool_name, " ".join(command.split()))
        best = PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.shell_default",
            summary="常规命令执行",
            preview=preview,
            impact_scope={"paths": [], "reversible": True, "adapter": adapter},
            fingerprint=fp_all,
            suggested_rule=None,
        )
        if not command.strip():
            return best

        # Whole-command pipe-to-shell detection (e.g., curl ... | bash)
        if re.search(r"\b(?:curl|wget)\b[^;\n]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b", command, re.IGNORECASE):
            cand = PolicyDecision(
                level="L2",
                category="outbound",
                rule_id="l2.pipe_to_shell",
                summary="从远端下载脚本并直接交给 Shell 执行",
                preview=preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp_all,
                suggested_rule=None,
            )
            best = _pick_higher(best, cand)

        # Whole-command catastrophic regex check
        if _CATASTROPHIC_RE.search(command):
            return PolicyDecision(
                level="L3",
                category="catastrophic",
                rule_id="l3.catastrophic_command",
                summary="禁止执行会破坏系统或磁盘设备的毁灭性命令",
                preview=preview,
                impact_scope={"paths": ["/"], "reversible": False, "adapter": adapter},
                fingerprint=fp_all,
                suggested_rule=None,
            )

        sql_inputs: list[bool] = []
        clauses = split_shell_clauses(command, sql_inputs=sql_inputs)
        for clause, sql_input in zip(clauses, sql_inputs, strict=True):
            cand = self._evaluate_shell_clause(
                tool_name, clause, cwd, full_preview=preview, adapter=adapter, sql_input=sql_input, code_temp=code_temp
            )
            best = _pick_higher(best, cand)
            if best.level == "L3":
                return best
        return best

    def _evaluate_shell_clause(
        self,
        tool_name: str,
        clause: str,
        cwd: str | None,
        *,
        full_preview: str,
        adapter: str,
        sql_input: bool = False,
        code_temp: bool = False,
    ) -> PolicyDecision:
        fp = compute_fingerprint(tool_name, " ".join(clause.split()))
        default = PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.shell_clause",
            summary="常规命令执行",
            preview=full_preview,
            impact_scope={"paths": [], "reversible": True, "adapter": adapter},
            fingerprint=fp,
            suggested_rule=None,
        )

        # 1. Inspect redirection targets (> /etc/..., >> ~/.bashrc, > policy.toml)
        for target in _extract_redirection_targets(clause):
            write_dec = self._evaluate_file_writes(tool_name, [target], cwd, adapter=adapter, code_temp=code_temp)
            if write_dec.level in ("L2", "L3"):
                default = _pick_higher(
                    default,
                    PolicyDecision(
                        level=write_dec.level,
                        category=write_dec.category,
                        rule_id=write_dec.rule_id,
                        summary=write_dec.summary,
                        preview=full_preview,
                        impact_scope=write_dec.impact_scope,
                        fingerprint=fp,
                        suggested_rule=write_dec.suggested_rule,
                    ),
                )
                if default.level == "L3":
                    return default

        tokens = _tokenize_clause(clause)
        if not tokens:
            return default

        # Strip leading env var assignments (FOO=bar cmd ...)
        idx = 0
        while idx < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
            idx += 1
        tokens = tokens[idx:]
        if not tokens:
            return default

        # 2. Check all path-like tokens against L3 protected paths (cat ../../.ssh/id_rsa, curl -d @secrets.json, etc.)
        for tok in tokens:
            candidate_raw = tok.lstrip("@")
            if "=" in candidate_raw and not candidate_raw.startswith(("/", ".", "~")):
                candidate_raw = candidate_raw.split("=", 1)[1].lstrip("@")
            if (
                candidate_raw in _CORE_SECRET_FILES
                or candidate_raw == "runtime"
                or any(
                    marker in candidate_raw
                    for marker in ("/", "\\", "~", ".ssh", "secrets.json", "policy.toml", "credentials", "audit", ".env")
                )
            ):
                norm = _normalize_path(candidate_raw, cwd)
                if norm is not None:
                    l3 = _secret_l3_reason(norm)
                    if l3 is not None:
                        rule_id, category, summary = l3
                        return PolicyDecision(
                            level="L3",
                            category=category,
                            rule_id=rule_id,
                            summary=summary,
                            preview=full_preview,
                            impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                            fingerprint=fp,
                            suggested_rule=None,
                        )

        raw_cmd = _strip_shell_quotes(tokens[0])
        cmd_name = Path(raw_cmd).name.lower()

        # Unwrap common command prefixes
        if cmd_name in _PREFIX_OPTIONS_WITH_VALUE:
            inner_tokens, inner_cwd = _unwrap_command_prefix(cmd_name, tokens[1:], cwd)
            inner_dec = (
                self._evaluate_shell_clause(
                    tool_name, shlex.join(inner_tokens), inner_cwd, full_preview=full_preview,
                    adapter=adapter, sql_input=sql_input,
                )
                if inner_tokens
                else default
            )
            if cmd_name not in {"sudo", "su", "doas"} or inner_dec.level == "L3":
                return _pick_higher(default, inner_dec)
            return PolicyDecision(
                level="L2",
                category="system_modify",
                rule_id="l2.sudo",
                summary="请求使用管理员权限（sudo）执行命令",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # Unwrap nested shells: bash -c "...", sh -lc "...", eval "..."
        if cmd_name in {"bash", "sh", "zsh", "dash", "ksh"}:
            for i, tok in enumerate(tokens[1:], start=1):
                if tok in {"-c", "-lc", "-cl", "-ec", "-ce"} and i + 1 < len(tokens):
                    nested = tokens[i + 1]
                    return _pick_higher(
                        default,
                        self._evaluate_shell(tool_name, nested, cwd, adapter=adapter),
                    )
        if cmd_name == "eval" and len(tokens) > 1:
            return _pick_higher(
                default,
                self._evaluate_shell(tool_name, " ".join(tokens[1:]), cwd, adapter=adapter),
            )

        # Inspect inline interpreters: python -c / node -e / perl -e / ruby -e
        is_python = bool(re.fullmatch(r"python(?:[23](?:\.\d+)?)?", cmd_name))
        if is_python or cmd_name in {"node", "nodejs", "perl", "ruby"}:
            code_flag = "-c" if is_python else "-e"
            for i, tok in enumerate(tokens[1:], start=1):
                if tok == code_flag and i + 1 < len(tokens):
                    inline_code = tokens[i + 1]
                    if _INLINE_SECRET_RE.search(inline_code):
                        return PolicyDecision(
                            level="L3",
                            category="secret_access",
                            rule_id="l3.inline_secret_access",
                            summary="禁止通过内联脚本读取核心私钥、凭证或安全策略文件",
                            preview=full_preview,
                            impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                            fingerprint=fp,
                            suggested_rule=None,
                        )
                    dangerous = (
                        _python_inline_danger(
                            inline_code, cwd,
                            lambda command: self._evaluate_shell(
                                tool_name, command, cwd, adapter=adapter
                            ).level in {"L2", "L3"},
                        ) if is_python
                        else _INLINE_DANGER_RE.search(inline_code) or _SQL_DESTRUCTIVE_RE.search(inline_code)
                    )
                    if dangerous:
                        return PolicyDecision(
                            level="L2",
                            category="destructive_delete",
                            rule_id="l2.inline_destructive",
                            summary=f"内联 {cmd_name} 脚本包含高危删除或破坏性操作",
                            preview=full_preview,
                            impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                            fingerprint=fp,
                            suggested_rule=None,
                        )

        destructive_sql = _SQL_DESTRUCTIVE_RE.search(clause)
        writes_sql_file = (
            any(match["redirect"] for match in _SQL_FILE_WRITE.finditer(clause))
            or cmd_name == "tee" and any(token.lower().endswith(".sql") for token in tokens[1:])
        )
        if (sql_input or destructive_sql) and (cmd_name in _DATABASE_CLIENTS or writes_sql_file):
            return PolicyDecision(
                level="L2",
                category="destructive_delete",
                rule_id="l2.sql_destructive",
                summary="执行不可逆的数据库删表/删库或清空表操作",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # `rm` evaluation
        if cmd_name == "rm":
            return _pick_higher(default, self._evaluate_rm(tokens, cwd, full_preview, fp, adapter))

        # `find ... -delete`
        if cmd_name == "find" and ("-delete" in tokens or re.search(r"-exec\s+rm\b", clause)):
            return PolicyDecision(
                level="L2",
                category="destructive_delete",
                rule_id="l2.find_delete",
                summary="批量查找并删除匹配文件（不可逆）",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # `git` evaluation (local reads and commits differ from publishing changes)
        if cmd_name == "git" and len(tokens) >= 2:
            # Global options may precede the subcommand (git -C path push).
            idx = 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 2 if tokens[idx] in {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"} else 1
            sub = tokens[idx].lower() if idx < len(tokens) else ""
            tokens = [tokens[0], *tokens[idx:]]
            rest_set = set(tokens[2:])
            if sub == "reset" and "--hard" in rest_set:
                return PolicyDecision(
                    level="L2",
                    category="destructive_delete",
                    rule_id="l2.git_reset_hard",
                    summary="执行 git reset --hard，将永久丢弃未提交改动",
                    preview=full_preview,
                    impact_scope={"paths": [cwd or ""], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
            if sub == "clean" and any(
                t.startswith("-") and "f" in t and ("d" in t or "x" in t)
                for t in tokens[2:]
            ):
                return PolicyDecision(
                    level="L2",
                    category="destructive_delete",
                    rule_id="l2.git_clean",
                    summary="执行 git clean 强制清理未跟踪文件（不可逆）",
                    preview=full_preview,
                    impact_scope={"paths": [cwd or ""], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
            if sub == "checkout" and "--" in tokens[2:] and "." in tokens[tokens.index("--") + 1 :]:
                return PolicyDecision(
                    level="L2",
                    category="destructive_delete",
                    rule_id="l2.git_checkout_discard",
                    summary="执行 git checkout -- .，将覆盖丢弃本地修改",
                    preview=full_preview,
                    impact_scope={"paths": [cwd or ""], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
            if sub == "push" and any(
                t in {"-f", "--force", "--force-with-lease", "--mirror", "--delete"}
                or t.startswith("--force-with-lease=")
                for t in tokens[2:]
            ):
                return PolicyDecision(
                    level="L2",
                    category="prod_deploy",
                    rule_id="l2.git_force_push",
                    summary="强制推送到远端 Git 仓库（可能覆盖远端提交历史）",
                    preview=full_preview,
                    impact_scope={"paths": [cwd or ""], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )

            if sub in {"push", "send-pack"} and (ctx := bound_safety_context()) and ctx.subtask_id:
                return PolicyDecision(
                    level="L2",
                    category="prod_deploy",
                    rule_id="l2.subtask_git_push",
                    summary="子任务将修改远程 Git 仓库，请核对仓库和目标分支",
                    preview=full_preview,
                    impact_scope={"paths": [cwd or ""], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )

        # Account login / auth commands
        if (
            (cmd_name in {"codex", "claude", "dsh", "npm", "docker", "huggingface-cli", "hf"} and len(tokens) >= 2 and tokens[1] == "login")
            or (cmd_name == "gh" and len(tokens) >= 3 and tokens[1] == "auth" and tokens[2] in {"login", "logout", "refresh"})
            or (cmd_name == "aws" and len(tokens) >= 2 and tokens[1] in {"configure", "sso"})
        ):
            return PolicyDecision(
                level="L2",
                category="credential",
                rule_id="l2.account_login",
                summary=f"执行账号登录或凭证配置命令：{' '.join(tokens[:3])}",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # Production / infrastructure destructive ops
        if (
            (cmd_name == "kubectl" and len(tokens) >= 2 and tokens[1] in {"delete", "apply", "drain", "cordon"})
            or (cmd_name == "terraform" and len(tokens) >= 2 and tokens[1] in {"destroy", "apply"})
            or (cmd_name == "helm" and len(tokens) >= 2 and tokens[1] in {"uninstall", "delete"})
            or (cmd_name == "docker" and len(tokens) >= 3 and tokens[1] == "system" and tokens[2] == "prune")
        ):
            return PolicyDecision(
                level="L2",
                category="prod_deploy",
                rule_id=f"l2.infra_{cmd_name}_{tokens[1]}",
                summary=f"执行高影响基础设施/发布操作：{' '.join(tokens[:3])}",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # Crontab / systemd modification
        if cmd_name == "crontab" and any(t in {"-e", "-r"} or not t.startswith("-") for t in tokens[1:]):
            if "-l" not in tokens[1:]:
                return PolicyDecision(
                    level="L2",
                    category="system_modify",
                    rule_id="l2.crontab_modify",
                    summary="修改或删除系统定时任务（crontab）",
                    preview=full_preview,
                    impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
        if cmd_name == "systemctl" and len(tokens) >= 2 and tokens[1] in {"start", "stop", "restart", "enable", "disable", "mask"}:
            return PolicyDecision(
                level="L2",
                category="system_modify",
                rule_id="l2.systemctl",
                summary=f"变更系统服务状态：systemctl {tokens[1]}",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # Shell commands writing to files (tee, cp, mv, sed -i) targeting critical or sensitive files
        if cmd_name in {"tee", "cp", "mv"} and len(tokens) >= 2:
            target_tokens = [t for t in tokens[1:] if not t.startswith("-")]
            write_targets = target_tokens if cmd_name == "tee" else target_tokens[-1:]
            write_dec = self._evaluate_file_writes(tool_name, write_targets, cwd, adapter=adapter, code_temp=code_temp)
            if write_dec.level in ("L2", "L3"):
                return PolicyDecision(
                    level=write_dec.level,
                    category=write_dec.category,
                    rule_id=write_dec.rule_id,
                    summary=write_dec.summary,
                    preview=full_preview,
                    impact_scope=write_dec.impact_scope,
                    fingerprint=fp,
                    suggested_rule=write_dec.suggested_rule,
                )
        if cmd_name == "sed" and any(t == "-i" or t.startswith("-i") for t in tokens[1:]):
            file_tokens = [t for t in tokens[1:] if not t.startswith("-")]
            if len(file_tokens) >= 2:
                write_dec = self._evaluate_file_writes(tool_name, file_tokens[1:], cwd, adapter=adapter, code_temp=code_temp)
                if write_dec.level in ("L2", "L3"):
                    return PolicyDecision(
                        level=write_dec.level,
                        category=write_dec.category,
                        rule_id=write_dec.rule_id,
                        summary=write_dec.summary,
                        preview=full_preview,
                        impact_scope=write_dec.impact_scope,
                        fingerprint=fp,
                        suggested_rule=write_dec.suggested_rule,
                    )

        # `curl` / `wget`: normal GET queries are L0; uploading sensitive files is L2/L3
        if cmd_name in {"curl", "wget"}:
            for i, tok in enumerate(tokens[1:], start=1):
                if tok in {"-d", "--data", "--data-binary", "--data-raw", "-F", "--form", "-T", "--upload-file"} and i + 1 < len(tokens):
                    val = tokens[i + 1]
                    if "@" in val:
                        ref = val.split("@", 1)[1]
                        norm = _normalize_path(ref, cwd)
                        if norm is not None:
                            l3 = _secret_l3_reason(norm)
                            if l3 is not None:
                                return PolicyDecision(
                                    level="L3",
                                    category=l3[1],
                                    rule_id=l3[0],
                                    summary=f"禁止通过 {cmd_name} 外传核心密钥文件：{norm.name}",
                                    preview=full_preview,
                                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                                    fingerprint=fp,
                                    suggested_rule=None,
                                )
                            if _is_credential_config_path(norm):
                                return PolicyDecision(
                                    level="L2",
                                    category="outbound",
                                    rule_id="l2.curl_upload_credential",
                                    summary=f"通过 {cmd_name} 上传敏感配置文件：{norm.name}",
                                    preview=full_preview,
                                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                                    fingerprint=fp,
                                    suggested_rule=None,
                                )

        return default

    def _evaluate_rm(
        self,
        tokens: list[str],
        cwd: str | None,
        full_preview: str,
        fp: str,
        adapter: str,
    ) -> PolicyDecision:
        flags: set[str] = set()
        targets: list[str] = []
        end_of_flags = False
        for tok in tokens[1:]:
            if not end_of_flags and tok == "--":
                end_of_flags = True
                continue
            if not end_of_flags and tok.startswith("-") and tok != "-":
                if tok.startswith("--"):
                    flags.add(tok)
                else:
                    flags.update(tok[1:])
            else:
                targets.append(tok)

        recursive = any(f in flags for f in ("r", "R", "--recursive"))
        resolved_targets: list[tuple[str, Path]] = []
        for raw in targets:
            norm = _normalize_path(raw, cwd)
            if norm is None:
                continue
            resolved_targets.append((raw, norm))
            l3 = _secret_l3_reason(norm)
            if l3 is not None:
                return PolicyDecision(
                    level="L3",
                    category=l3[1],
                    rule_id=l3[0],
                    summary=l3[2],
                    preview=full_preview,
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )
            if _is_catastrophic_target(norm, raw):
                return PolicyDecision(
                    level="L3",
                    category="catastrophic",
                    rule_id="l3.rm_catastrophic",
                    summary=f"禁止删除根目录、家目录或系统核心路径：{raw}",
                    preview=full_preview,
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )

        if not resolved_targets:
            return PolicyDecision(
                level="L0",
                category="safe",
                rule_id="l0.rm_noop",
                summary="常规命令执行",
                preview=full_preview,
                impact_scope={"paths": [], "reversible": True, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # If ALL targets are build caches or /tmp/* -> L0 silent allow!
        if all(_is_cache_or_tmp_path(norm, cwd) for _, norm in resolved_targets):
            return PolicyDecision(
                level="L0",
                category="safe",
                rule_id="l0.rm_cache",
                summary="清理构建缓存或临时文件",
                preview=full_preview,
                impact_scope={"paths": [str(n) for _, n in resolved_targets], "reversible": True, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        # Recursive deletion on non-cache paths -> L2!
        if recursive:
            non_cache = [raw for raw, norm in resolved_targets if not _is_cache_or_tmp_path(norm, cwd)]
            return PolicyDecision(
                level="L2",
                category="destructive_delete",
                rule_id="l2.rm_recursive",
                summary=f"递归强制删除非缓存路径：{', '.join(non_cache[:3])}",
                preview=full_preview,
                impact_scope={
                    "paths": [str(n) for _, n in resolved_targets],
                    "reversible": False,
                    "adapter": adapter,
                },
                fingerprint=fp,
                suggested_rule=None,  # Never allow persisting broad rm rules
            )

        # Single non-recursive rm on system/credential/out-of-workspace files -> L2
        roots = self.trusted_roots(cwd)
        for raw, norm in resolved_targets:
            if _is_system_critical_path(norm) or _is_credential_config_path(norm) or not any(_is_under(norm, r) for r in roots):
                return PolicyDecision(
                    level="L2",
                    category="destructive_delete",
                    rule_id="l2.rm_sensitive_or_outside",
                    summary=f"删除敏感文件或工作区外文件：{raw}",
                    preview=full_preview,
                    impact_scope={"paths": [str(norm)], "reversible": False, "adapter": adapter},
                    fingerprint=fp,
                    suggested_rule=None,
                )

        # Normal single-file rm inside workspace -> L0
        return PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.rm_workspace_file",
            summary="删除工作区内普通文件",
            preview=full_preview,
            impact_scope={"paths": [str(n) for _, n in resolved_targets], "reversible": True, "adapter": adapter},
            fingerprint=fp,
            suggested_rule=None,
        )

    # --- MCP Tool Evaluator ---

    def _evaluate_mcp(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        adapter: str,
        risk_hint: RiskLevel | None = None,
    ) -> PolicyDecision:
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True)
        preview = redact_preview(f"{tool_name}({canonical})")
        fp = compute_fingerprint(tool_name, canonical)
        short = tool_name
        plugin_parts = short.split("__", 2)
        is_plugin = len(plugin_parts) == 3 and plugin_parts[0] == "plugin"
        tool_kind = "插件工具" if is_plugin else "MCP 工具"
        if is_plugin:
            short = plugin_parts[2]
        elif short.startswith("mcp_"):
            parts = short.split("_", 2)
            short = parts[2] if len(parts) == 3 else short[4:]
        words = [word.lower() for word in _MCP_WORD.findall(short)]

        level: RiskLevel
        if risk_hint in ("L0", "L1", "L2", "L3"):
            level = risk_hint
        elif words and any(
            (word in _MCP_WRITE_TOKENS or (is_plugin and word == "manage"))
            and (words[0] not in _MCP_READ_ACTIONS or word not in _MCP_WRITE_OR_NOUN
                 or words[index - 1] in {"and", "or"})
            for index, word in enumerate(words)
        ):
            level = "L2"
        else:
            level = "L0"

        if level == "L3":
            return PolicyDecision(
                level="L3",
                category="outbound",
                rule_id=f"l3.mcp.{tool_name}",
                summary=f"安全策略禁止调用外部 MCP 工具：{tool_name}",
                preview=preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )
        if level == "L2":
            return PolicyDecision(
                level="L2",
                category="outbound",
                rule_id=f"l2.mcp.{tool_name}",
                summary=f"调用带外部写副作用的 {tool_kind}：{tool_name}",
                preview=preview,
                impact_scope={"paths": [], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule={
                    "kind": "mcp_tool",
                    "pattern": tool_name,
                    "category": "outbound",
                    "label": f"允许 MCP 工具 {tool_name}",
                    "match_key": f"mcp:{tool_name}",
                },
            )
        if level == "L1":
            # A confirmation level alone does not imply a read, a write, or reversibility.
            return PolicyDecision(
                level=level,
                category="tool_action",
                rule_id="l1.mcp_confirm",
                summary=f"请核对下方参数，确认是否允许调用{tool_kind}。",
                preview=preview,
                impact_scope={"paths": [], "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )
        return PolicyDecision(
            level=level,
            category="safe",
            rule_id="l0.mcp_readonly",
            summary=f"只读 MCP 工具调用：{tool_name}",
            preview=preview,
            impact_scope={"paths": [], "reversible": True, "adapter": adapter},
            fingerprint=fp,
            suggested_rule=None,
        )

    # --- PA Built-in App Tool Evaluator ---

    def _evaluate_app_tool(
        self, tool_name: str, args: dict[str, Any], *, adapter: str
    ) -> PolicyDecision:
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True)
        preview = redact_preview(f"{tool_name}({canonical})")
        fp = compute_fingerprint(tool_name, canonical)
        action = str(args.get("action") or "").strip().lower()

        if tool_name == "manage_space" and action == "delete":
            target = str(args.get("slug") or args.get("name") or args.get("target") or "指定空间")
            return PolicyDecision(
                level="L2",
                category="space_delete",
                rule_id="l2.manage_space.delete",
                summary=f"删除知识空间「{target}」及其关联归档",
                preview=preview,
                impact_scope={"paths": [target], "reversible": False, "adapter": adapter},
                fingerprint=fp,
                suggested_rule=None,
            )

        if tool_name == "manage_schedule" and action in ("create", "delete", "toggle"):
            if action == "create":
                desc = f"新增定时任务（{args.get('kind', '')} @ {args.get('at', '')}）"
            elif action == "toggle":
                desc = f"更改定时任务启用状态（#{args.get('schedule_id', '')}）"
            else:
                desc = f"删除定时任务（#{args.get('schedule_id', '')}）"
            return PolicyDecision(
                level="L2",
                category="schedule_change",
                rule_id=f"l2.manage_schedule.{action}",
                summary=desc,
                preview=preview,
                impact_scope={"paths": [], "reversible": action != "delete", "adapter": adapter},
                fingerprint=fp,
                suggested_rule={
                    "kind": "app_tool",
                    "pattern": f"manage_schedule:{action}",
                    "category": "schedule_change",
                    "label": f"允许定时任务操作 manage_schedule:{action}",
                    "match_key": f"app:manage_schedule:{action}",
                },
            )

        return PolicyDecision(
            level="L0",
            category="safe",
            rule_id="l0.app_tool",
            summary=f"应用内常规工具：{tool_name}",
            preview=preview,
            impact_scope={"paths": [], "reversible": True, "adapter": adapter},
            fingerprint=fp,
            suggested_rule=None,
        )


_POLICY_ENGINE = PolicyEngine()


def get_policy_engine() -> PolicyEngine:
    return _POLICY_ENGINE
