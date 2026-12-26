"""Private runtime files shared by the launcher and the restart controller."""

import fcntl
import json
import os
import shlex
import stat
import subprocess
import tempfile
import tomllib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from backend.version import VERSION as VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TERMINAL = {"verified", "failed", "deferred_busy", "rolled_back", "cancelled"}
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000


def timestamp():
    return datetime.now(UTC).isoformat()


def agent_home():
    return Path(
        os.getenv("PERSONAL_AGENT_HOME") or os.getenv("AGENT_HOME") or "~/.myagent"
    ).expanduser().resolve()


def load_environment():
    load_dotenv(PROJECT_ROOT / ".env", override=False, interpolate=False)
    root = agent_home()
    with private_config(root / "server.env") as source:
        if source is not None:
            load_dotenv(stream=source, override=False, interpolate=False)
    if root != agent_home():
        raise ValueError("select the agent home before loading server.env")
    return root


@contextmanager
def private_config(path, *, secret=True):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield None
        return
    with os.fdopen(fd, encoding="utf-8") as source:
        info = os.fstat(source.fileno())
        forbidden = 0o077 if secret else 0o022
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & forbidden:
            raise ValueError(f"{path.name} requires an owner-controlled regular file")
        yield source


def runtime_dir(root):
    path = root / "runtime"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("runtime directory must be private and owned by the current user")
    return path


def lock_file(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"{path.name} requires an owner-controlled regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def append_log(path):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("server log requires a regular file")
    return os.fdopen(fd, "ab")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(value, out, ensure_ascii=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
            temp.replace(path)
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def registration(root, launch, started_at):
    if launch is None:
        yield
        return
    path = runtime_dir(root) / "server.json"
    record = {**launch, "pid": os.getpid(), "started_at": started_at}
    write_json(path, record)
    try:
        yield
    finally:
        try:
            current = read_json(path)
            if (
                isinstance(current, dict)
                and current.get("started_at") == started_at
                and ("pid" not in current or current["pid"] == record["pid"])
            ):
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def has_identity(record):
    return (
        isinstance(record, dict)
        and type(record.get("pid")) is int
        and record["pid"] > 0
        and isinstance(record.get("started_at"), str)
        and bool(record["started_at"])
    )


def same_instance(actual, expected):
    return (
        has_identity(actual)
        and has_identity(expected)
        and actual["pid"] == expected["pid"]
        and actual["started_at"] == expected["started_at"]
    )


def parse_command(raw, name):
    if not isinstance(raw, str):
        raise ValueError(f"{name} must be a command string")
    try:
        command = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"{name} has invalid quoting") from exc
    if not command or not command[0].strip():
        raise ValueError(f"{name} requires a nonempty executable")
    return command


def rollback_command():
    raw = os.getenv("NEKO_ROLLBACK_CMD")
    return None if raw is None else parse_command(raw, "NEKO_ROLLBACK_CMD")


def launch_policy(root):
    server = {}
    with private_config(root / "config.toml", secret=False) as source:
        if source is not None:
            server = tomllib.loads(source.read()).get("server", {})
    if not isinstance(server, dict):
        raise ValueError("config.toml server must be a table")
    if "restart_cmd" in server:
        configured = parse_command(server["restart_cmd"], "server.restart_cmd")
    else:
        configured = None
    rollback_command()
    raw = os.getenv("NEKO_RESTART_CMD")
    if raw is not None:
        return "hook", parse_command(raw, "NEKO_RESTART_CMD")
    if configured is not None:
        return "hook", configured
    setting = os.getenv("NEKO_RESTART_MODE", "auto")
    if setting == "supervised":
        return "supervised", []
    if setting not in {"auto", "standalone"}:
        raise ValueError("NEKO_RESTART_MODE must be auto, supervised or standalone")
    if setting == "standalone":
        return setting, []
    try:
        parent = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(os.getppid())],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
    except FileNotFoundError:
        parent = ""
    manager = Path(parent).name
    if manager == "runsv":
        return "supervised", []
    supervised = (
        os.getpid() == 1
        or manager in {"supervisord", "containerd-shim", "tini", "dumb-init"}
        or (manager == "systemd" and os.getppid() != 1)
        or any(os.getenv(key) for key in ("INVOCATION_ID", "SUPERVISOR_ENABLED", "KUBERNETES_SERVICE_HOST"))
        or os.getenv("XPC_SERVICE_NAME", "0") not in {"", "0"}
    )
    if supervised:
        return "requires_policy", []
    return "standalone", []
