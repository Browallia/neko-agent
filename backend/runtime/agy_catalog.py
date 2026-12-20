"""Discover selectable AGY models without blocking route construction."""

import os
import re
import subprocess
from dataclasses import dataclass
from threading import Event, Lock, Thread
from time import monotonic

from backend.core import config
from backend.runtime.adapters.agy import agy_env

_TTL_SECONDS = 300
_RETRY_SECONDS = 30
_TIMEOUT_SECONDS = 10
_ANSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_SLUG_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}")
_HEADER_SLUGS = {"slug", "id", "model"}
_lock = Lock()


@dataclass
class _Catalog:
    binary: str
    models: tuple[str, ...] = ()
    refresh_at: float = 0
    pending: Event | None = None


_catalog = _Catalog("")


def _parse_models(output: str) -> tuple[str, ...]:
    # `agy models` prints one tab-separated slug and display name per row.
    models: dict[str, None] = {}
    for line in _ANSI_RE.sub("", output).splitlines():
        slug, _, name = line.strip().partition("\t")
        if slug.casefold() in _HEADER_SLUGS:
            continue
        if name.strip() and _SLUG_RE.fullmatch(slug) and slug != "default":
            models[slug] = None
    return tuple(models)


def _refresh(catalog: _Catalog, done: Event) -> None:
    try:
        result = subprocess.run(
            [catalog.binary, "models"], env=agy_env(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_TIMEOUT_SECONDS, check=True,
        )
        models = _parse_models(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        models = ()
    with _lock:
        if models:
            catalog.models = models
            catalog.refresh_at = monotonic() + _TTL_SECONDS
        else:
            catalog.refresh_at = monotonic() + _RETRY_SECONDS
        catalog.pending = None
        done.set()


def _discovery(binary: str) -> tuple[tuple[str, ...], Event | None]:
    global _catalog
    with _lock:
        if binary != _catalog.binary:
            _catalog = _Catalog(binary)
        if _catalog.pending is None and monotonic() >= _catalog.refresh_at:
            # While one refresh is in flight, callers can keep using the cached choices.
            done = _catalog.pending = Event()
            try:
                Thread(target=_refresh, args=(_catalog, done), daemon=True).start()
            except RuntimeError:
                _catalog.pending = None
                _catalog.refresh_at = monotonic() + _RETRY_SECONDS
        return _catalog.models, _catalog.pending


def warmup() -> None:
    if binary := config.AGY_BIN:
        _discovery(binary)


def wait_for_cold_models() -> tuple[str, ...]:
    if not (binary := config.AGY_BIN):
        return ()
    models, pending = _discovery(binary)
    if not models and pending is not None and pending.wait(_TIMEOUT_SECONDS):
        models, _ = _discovery(binary)
    return models


def choices() -> list[str]:
    binary = config.AGY_BIN
    if not binary:
        return []
    models, _ = _discovery(binary)
    env_models = [m.strip() for m in os.getenv("AGY_MODELS", "").split(",")]
    runtimes = config.read_toml_config().get("runtimes")
    agy = runtimes.get("agy") if isinstance(runtimes, dict) else None
    configured = agy.get("models") if isinstance(agy, dict) else None
    toml_models = (
        [m.strip() for m in configured if isinstance(m, str)]
        if isinstance(configured, list)
        else []
    )
    # Route selection uses the first choice when no model was requested.
    merged = (config.AGY_DEFAULT_MODEL, *models, *env_models, *toml_models)
    return list(dict.fromkeys(filter(None, merged))) or ["default"]
