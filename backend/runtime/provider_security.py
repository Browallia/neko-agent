"""Shared validation for configured upstreams (no redirects or implicit proxies)."""

import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit


def endpoint(url):
    u = urlsplit(url)
    if (
        not u.hostname
        or u.username is not None
        or u.password is not None
        or u.query
        or u.fragment
        or re.search(r"[\s\x00-\x1f\x7f\\]", url)
        or u.scheme not in ("http", "https")
        or u.scheme == "http"
        and u.hostname not in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("invalid upstream URL")
    _ = u.port
    return url.rstrip("/")


def header(name, value, *, public=False):
    if (
        not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
        or name.lower() in ("host", "content-length", "transfer-encoding", "connection")
        or public
        and re.search("auth|key|token|secret|cookie|credential", name, re.IGNORECASE)
        or not isinstance(value, str)
        or re.search(r"[\x00-\x1f\x7f]", value)
    ):
        raise ValueError("invalid or sensitive HTTP header")
    return value


def credential_env(name):
    if (
        not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", name)
        or name.startswith(
            (
                "AGENT_",
                "PERSONAL_AGENT_",
                "AWS_",
                "SSH_",
                "CODEX_",
                "GITHUB_",
                "CI_",
                "AZURE_",
                "GOOGLE_CLOUD_",
            )
        )
        or (name.startswith("NEKO_") and not name.startswith("NEKO_PROVIDER_"))
        or not name.endswith(("_KEY", "_TOKEN", "_SECRET"))
    ):
        raise ValueError("invalid credential variable")
    return os.getenv(name)


def catalog(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("catalog must be an absolute regular file")
    limit = 2 * 1024 * 1024
    with ExitStack() as stack:
        # Traverse components by directory descriptor to reject symlink swaps before open().
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(path.anchor, flags)
        stack.callback(os.close, fd)
        for part in path.parts[1:-1]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        f = stack.enter_context(
            os.fdopen(
                os.open(
                    path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd
                ),
                "rb",
            )
        )
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid catalog file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("catalog too large")
    return json.loads(data.decode("utf8"))
