"""Master authentication token resolution, persistence, and secret redaction."""

from __future__ import annotations

import errno
import ipaddress
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from starlette.requests import Request

from backend.ops import server_runtime as runtime

TOKEN_FILENAME = "token"
TokenSource = Literal["explicit", "auto", "lan_legacy", "none"]
SECRET_ENV_PATTERN = re.compile(r"TOKEN|KEY|PASSWORD|SECRET|CREDENTIAL", re.IGNORECASE)

PROXY_HEADERS = frozenset({
    "forwarded",
    "x-real-ip",
    "via",
    "cf-connecting-ip",
    "true-client-ip",
    "x-cluster-client-ip",
})


def has_proxy_headers(request: Request) -> bool:
    return any(
        key in PROXY_HEADERS or key.startswith("x-forwarded-")
        for key in request.headers
    )


@dataclass(frozen=True)
class TokenConfig:
    value: str
    source: TokenSource
    path: Path | None = None


def explicit_master_token() -> str:
    """Return the explicitly configured master token, treating empty strings as unset."""
    for key in ("PERSONAL_AGENT_TOKEN", "AGENT_TOKEN"):
        raw = os.getenv(key)
        if raw is not None and raw.strip():
            return raw.strip()
    return ""


def local_no_auth_enabled() -> bool:
    """Return True when loopback requests must also authenticate in auto-token mode."""
    return os.getenv("NEKO_LOCAL_NO_AUTH", "").strip().lower() in {"1", "true", "yes", "on"}


def is_loopback_host(host: str) -> bool:
    normalized = str(host or "").strip().strip("[]").lower().rstrip(".")
    if normalized == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(addr.is_loopback or (mapped is not None and mapped.is_loopback))


def _validate_token_stat(path: Path, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} must be a regular file (not a symlink or special file)")
    if info.st_uid != os.getuid():
        raise ValueError(f"{path} must be owned by the current user (uid {os.getuid()})")
    if info.st_mode & 0o077:
        raise ValueError(
            f"{path} has overly permissive permissions ({oct(stat.S_IMODE(info.st_mode))}); "
            f"run `chmod 600 {path}`"
        )


def _read_private_token_file(path: Path) -> str:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{path} must not be a symbolic link") from exc
        raise
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        _validate_token_stat(path, info)
        value = handle.read().strip()
    if not value:
        raise ValueError(f"{path} is empty; remove it to regenerate a master token")
    return value


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _create_private_token_file(path: Path) -> str:
    parent = path.parent
    if parent.is_symlink():
        raise ValueError(f"{parent} must not be a symbolic link")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent_info = parent.lstat()
    if not stat.S_ISDIR(parent_info.st_mode):
        raise ValueError(f"{parent} must be a regular directory (not a symlink)")
    token = secrets.token_urlsafe(32)
    tmp_path = parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((token + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
            _validate_token_stat(tmp_path, os.fstat(handle.fileno()))
        os.link(tmp_path, path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    _fsync_dir(parent)
    return token


def resolve_master_token(root: Path, *, lan: object = None, create: bool = True) -> TokenConfig:
    """Resolve master token using priority: explicit env > legacy AGENT_LAN > auto $AGENT_HOME/token."""
    explicit = explicit_master_token()
    if explicit:
        return TokenConfig(explicit, "explicit", None)

    if lan is not None or os.getenv("AGENT_LAN", "").strip():
        return TokenConfig("", "lan_legacy", None)

    token_path = Path(root) / TOKEN_FILENAME
    try:
        existing = _read_private_token_file(token_path)
        return TokenConfig(existing, "auto", token_path)
    except FileNotFoundError:
        if not create:
            return TokenConfig("", "none", token_path)

    try:
        created = _create_private_token_file(token_path)
        return TokenConfig(created, "auto", token_path)
    except FileExistsError:
        # Another process created the token concurrently; read and validate it.
        existing = _read_private_token_file(token_path)
        return TokenConfig(existing, "auto", token_path)


def read_probe_token(root: Path | None = None) -> str:
    """Best-effort token lookup for local health probes without creating or failing on missing files."""
    explicit = explicit_master_token()
    if explicit:
        return explicit
    base = Path(root) if root is not None else runtime.agent_home()
    try:
        return _read_private_token_file(base / TOKEN_FILENAME)
    except (OSError, ValueError):
        return ""


def known_secret_values(root: Path | None = None) -> set[str]:
    """Collect secret values from env and persisted auto-token for exact log redaction."""
    values = {
        value
        for name, value in os.environ.items()
        if value and SECRET_ENV_PATTERN.search(name)
    }
    disk_token = read_probe_token(root)
    if disk_token:
        values.add(disk_token)
    return values


def _host_within_lan(host: str, lan: object) -> bool:
    normalized = str(host or "").strip().strip("[]").lower().rstrip(".")
    lan_ip = getattr(lan, "ip", None)
    lan_network = getattr(lan, "network", None)
    if lan_ip is None or lan_network is None:
        return False
    if normalized in {"0.0.0.0", str(lan_ip)}:
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    candidate = mapped if mapped is not None else addr
    return isinstance(candidate, ipaddress.IPv4Address) and candidate in lan_network


def assert_bind_security(host: str, token_cfg: TokenConfig, lan: object = None) -> None:
    """Refuse non-loopback listening without authentication."""
    if is_loopback_host(host):
        return
    if token_cfg.source in {"explicit", "auto"} and token_cfg.value:
        return
    if token_cfg.source == "lan_legacy" and lan is not None:
        if _host_within_lan(host, lan):
            return
        raise RuntimeError(
            f"Refusing to listen on host {host!r} outside configured AGENT_LAN ({lan}). "
            "Bind 0.0.0.0, an IP inside AGENT_LAN, or set AGENT_TOKEN."
        )
    raise RuntimeError(
        f"Refusing to listen on non-loopback host {host!r} without authentication. "
        "Set AGENT_TOKEN, allow automatic token generation, or bind HOST=127.0.0.1."
    )
