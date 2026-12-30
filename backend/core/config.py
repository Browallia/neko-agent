import ipaddress
import json
import os
import re
import shutil
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from backend.core.storage_acl import ensure_data_directory
from backend.safety.secret_detector import contains_secret

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env", override=False, interpolate=False)

ROOT = Path(
    os.getenv("PERSONAL_AGENT_HOME") or os.getenv("AGENT_HOME") or "~/.myagent"
).expanduser()
ROOT = Path(os.path.abspath(ROOT)) if os.name == "nt" else ROOT.resolve()
DEEPSEEK_BASE_URL = (
    os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
)
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "").strip().rstrip("/")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
CLAUDE_DEFAULT_MODEL = os.getenv("CLAUDE_DEFAULT_MODEL", "default").strip() or "default"


def read_toml_config() -> dict:
    """Read optional ROOT/config.toml without failing if missing or malformed."""
    path = ROOT / "config.toml"
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def subtask_default_efforts() -> dict[str, str]:
    """Read optional [subtasks.default_effort] overrides from ROOT/config.toml."""
    raw = read_toml_config().get("subtasks")
    if not isinstance(raw, dict):
        return {}
    section = raw.get("default_effort")
    if not isinstance(section, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in section.items():
        if isinstance(k, str) and isinstance(v, str):
            key = k.strip().lower()
            val = v.strip().lower()
            if key and val:
                out[key] = val
    return out


def read_secrets():
    path = ROOT / "secrets.json"
    if path.is_symlink():
        raise ValueError("凭证文件不能是符号链接")
    if not path.exists():
        return {}
    values = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(values, dict) or not isinstance(
        values.get("DEEPSEEK_API_KEY", ""), str
    ):
        raise ValueError("请检查本机凭证文件格式")
    return values


def activate_deepseek(saved: str):
    global DEEPSEEK_API_KEY, USE_DEEPSEEK
    DEEPSEEK_API_KEY = saved.strip() or os.getenv("DEEPSEEK_API_KEY", "").strip()
    USE_DEEPSEEK = os.getenv(
        "FAST_PROVIDER", "local"
    ).strip().lower() == "deepseek" and bool(DEEPSEEK_API_KEY)


def _detect_binary(env_name: str, fallback_names: tuple[str, ...]) -> str:
    configured = os.getenv(env_name)
    if configured is not None:
        configured = configured.strip()
        if not configured:
            return ""
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        found = shutil.which(configured)
        return found or ""
    for name in fallback_names:
        candidate = Path(name).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        found = shutil.which(name)
        if found:
            return found
    return ""


def detect_copilot_binary() -> str:
    if os.name == "nt":
        candidates = ["copilot"]
        if local := os.getenv("LOCALAPPDATA"):
            candidates.extend(
                str(Path(local) / "Programs" / folder / "copilot.exe")
                for folder in ("GitHub Copilot", "GitHub Copilot CLI", "Copilot")
            )
        if roaming := os.getenv("APPDATA"):
            candidates.append(str(Path(roaming) / "npm" / "copilot.cmd"))
    else:
        candidates = ["~/.local/bin/copilot", "copilot", "/opt/homebrew/bin/copilot", "/usr/local/bin/copilot"]
    return _detect_binary("COPILOT_BIN", tuple(candidates))


AGY_BIN = _detect_binary("AGY_BIN", ("~/.local/bin/agy", "agy"))
CODEX_BIN = _detect_binary(
    "CODEX_BIN",
    (
        "~/.local/bin/codex",
        "codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    ),
)
CLAUDE_BIN = _detect_binary("CLAUDE_BIN", ("~/.local/bin/claude", "claude"))
COPILOT_BIN = detect_copilot_binary()
DSH_DEFAULT_MODEL = os.getenv("DSH_DEFAULT_MODEL", "deepseek-chat").strip() or "deepseek-chat"
AGY_DEFAULT_MODEL = os.getenv("AGY_DEFAULT_MODEL", "default").strip() or "default"
CODEX_DEFAULT_MODEL = os.getenv("CODEX_DEFAULT_MODEL", "default").strip() or "default"
COPILOT_DEFAULT_MODEL = os.getenv("COPILOT_DEFAULT_MODEL", "auto").strip() or "auto"
CODEX_SANDBOX = os.getenv("CODEX_SANDBOX", "danger-full-access").strip() or "danger-full-access"
if CODEX_SANDBOX not in {"read-only", "workspace-write", "danger-full-access"}:
    CODEX_SANDBOX = "read-only"


def resolve_codex_home() -> Path:
    """Resolve the Codex runtime home without mutating the user's ~/.codex."""
    explicit = os.getenv("PERSONAL_AGENT_CODEX_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    toml_cfg = read_toml_config()
    toml_home = (
        (toml_cfg.get("runtimes") or {}).get("codex", {}).get("codex_home", "")
        if isinstance(toml_cfg.get("runtimes"), dict)
        else ""
    )
    if isinstance(toml_home, str) and toml_home.strip():
        return Path(toml_home.strip()).expanduser().resolve()
    env_home = os.getenv("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    local_native = ROOT / "native" / "codex-local"
    if local_native.is_dir():
        return local_native.resolve()
    return Path("~/.codex").expanduser().resolve()


def resolve_copilot_home() -> Path:
    """Resolve an isolated Copilot runtime home that never writes to ~/.copilot/session-state."""
    explicit = os.getenv("PERSONAL_AGENT_COPILOT_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    toml_cfg = read_toml_config()
    toml_home = (
        (toml_cfg.get("runtimes") or {}).get("copilot", {}).get("copilot_home", "")
        if isinstance(toml_cfg.get("runtimes"), dict)
        else ""
    )
    if isinstance(toml_home, str) and toml_home.strip():
        return Path(toml_home.strip()).expanduser().resolve()
    return (ROOT / "native" / "copilot").resolve()


SUBTASK_WORKDIR = os.getenv("SUBTASK_WORKDIR", str(PROJECT_ROOT)).strip() or str(
    PROJECT_ROOT
)
SUBTASK_TIMEOUT = max(0, int(os.getenv("SUBTASK_TIMEOUT") or "0"))
SUBTASK_IDLE_TIMEOUT = max(0, int(os.getenv("SUBTASK_IDLE_TIMEOUT") or "600"))
SUBTASK_STALL_WARN_SECONDS = max(0, int(os.getenv("SUBTASK_STALL_WARN_SECONDS") or "180"))
SUBTASK_CONCURRENCY = max(1, min(16, int(os.getenv("SUBTASK_CONCURRENCY", "16") or "16")))


def router_workspace() -> Path:
    """Return the persistent, stable workspace directory for main-chat CLI sessions."""
    ws = ROOT / "router_workspace"
    ensure_data_directory(ws)
    for target_name in ("memory", "uploads"):
        target = ROOT / target_name
        ensure_data_directory(target)
        link = ws / target_name
        if not link.exists() and not link.is_symlink():
            try:
                if os.name == "nt":
                    from backend.ops.win_junction import create_junction

                    create_junction(link, target)
                else:
                    link.symlink_to(target)
            except OSError:
                pass
    return ws


def validate_deepseek_endpoint():
    endpoint = urlsplit(DEEPSEEK_BASE_URL)
    if (
        not endpoint.hostname
        or endpoint.username
        or endpoint.query
        or endpoint.fragment
        or not DEEPSEEK_MODEL
    ):
        raise ValueError("请检查 DEEPSEEK_BASE_URL 和 DEEPSEEK_MODEL")
    if endpoint.scheme != "https" and not (
        endpoint.scheme == "http"
        and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("远程 DeepSeek 接口需要 HTTPS")


activate_deepseek(read_secrets().get("DEEPSEEK_API_KEY", ""))
if DEEPSEEK_API_KEY:
    validate_deepseek_endpoint()


def validate_codex_provider(raw: object) -> dict | None:
    """Only public routing metadata may cross the process command line."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    url = raw.get("base_url")
    catalog = raw.get("model_catalog_json")
    headers = raw.get("http_headers", {})
    if not (
        isinstance(name, str)
        and re.fullmatch(r"[A-Za-z0-9_-]+", name)
        and isinstance(url, str)
        and not re.search(r"[\s\\?#\x00-\x1f]", url)
        and isinstance(catalog, str)
        and catalog
        and "\0" not in catalog
        and isinstance(headers, dict)
        and not any(contains_secret(field) for field in (name, url, catalog))
    ):
        return None
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.username is not None or parts.port == 0:
            return None
        if parts.scheme != "https" and not (
            parts.scheme == "http"
            and (
                parts.hostname == "localhost"
                or ipaddress.ip_address(parts.hostname).is_loopback
            )
        ):
            return None
        path = Path(catalog).expanduser()
        if ".." in path.parts:
            return None
        if path.is_absolute():
            # System ancestors (e.g. macOS /tmp) may be aliases. Only guard
            # the file and components within the user or agent data tree.
            if path.is_symlink():
                return None
            roots = (Path.home().resolve(), ROOT.resolve())
            for parent in path.parents:
                if parent.is_symlink():
                    # Resolve only the prefix, not the link under inspection.
                    prefix = parent.parent.resolve()
                    if any(prefix.is_relative_to(root) for root in roots):
                        return None
            resolved_catalog = path
        else:
            root_real = ROOT.resolve()
            cursor = ROOT
            if cursor.is_symlink():
                return None
            for part in path.parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    return None
            resolved_catalog = ROOT / path
            if not resolved_catalog.resolve(strict=False).is_relative_to(root_real):
                return None
    except (ValueError, RuntimeError, OSError):
        return None
    # Only public, fixed surface metadata may appear on a CLI command line.
    if any(
        not isinstance(k, str) or not re.fullmatch(r"X-[A-Za-z0-9-]{1,48}-Surface", k)
        or contains_secret(k) or v != "codex"
        for k, v in headers.items()
    ):
        return None
    return dict(
        name=name,
        base_url=url.rstrip("/"),
        model_catalog_json=str(resolved_catalog),
        http_headers=headers,
    )


def runtime_codex_provider() -> dict | None:
    from backend.core import fs_security

    directory = ROOT / "runtime"
    try:
        if fs_security.is_symlink_or_reparse(directory):
            return None
        path = directory / "codex_provider.json"
        fd = fs_security.open_regular_nofollow(path, os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            fs_security.verify_private_path(path, info=info, fd=stream.fileno(), secret=True, is_dir=False)
            raw = json.load(stream)
            # Registrations left by a crashed plugin host must not outlive it.
            if (
                not isinstance(raw, dict)
                or type(raw.get("host_pid")) is not int
                or raw["host_pid"] != os.getpid()
            ):
                return None
            return validate_codex_provider(raw)
    except (OSError, ValueError, RecursionError):
        return None


def codex_provider() -> dict | None:
    current = read_toml_config()
    for key in ("runtimes", "codex", "provider"):
        if not isinstance(current, dict) or key not in current:
            return runtime_codex_provider()
        current = current[key]
    provider = validate_codex_provider(current)
    if provider and current.get("separate_models") is True:
        provider["separate_models"] = True
    return provider


STT_DEFAULTS = {"stt_base_url": "", "stt_model": "whisper-1"}
STT_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_stt_endpoint(value: str) -> str:
    from backend.core.public_network import is_public_address

    value = value.strip().rstrip("/")
    try:
        endpoint = urlsplit(value)
        host = endpoint.hostname
        if (
            len(value) > 2048 or not host or endpoint.port == 0
            or endpoint.netloc.endswith(":") or any(c in value for c in "?#\\")
            or any(c in endpoint.netloc for c in "@%")
            or any(c.isspace() or not c.isprintable() for c in value)
            or (endpoint.scheme != "https" and not (endpoint.scheme == "http" and host in STT_LOOPBACK))
        ):
            raise ValueError
        if host not in STT_LOOPBACK:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                # Do not allow local names, numeric shorthand, or known metadata names.
                name = host.rstrip(".").encode("idna").decode("ascii")
                if (
                    "." not in name or name.endswith((".local", ".localhost", ".internal"))
                    or not re.fullmatch(r"[a-zA-Z0-9.-]+", name)
                    or all(piece.isdecimal() for piece in name.split("."))
                ):
                    raise ValueError from None
            else:
                if not is_public_address(host):
                    raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("语音服务需使用有效的公网 HTTPS 或本机地址") from None
    return value


def stt_api_key() -> str:
    from backend.ops.server_runtime import private_config

    with private_config(ROOT / "secrets.json") as source:
        values = json.load(source) if source is not None else {}
    key = values.get("STT_API_KEY", "") if isinstance(values, dict) else None
    if not isinstance(key, str) or len(key) > 512 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("语音服务凭证格式无效")
    return key
