"""Central pluggable adapter registry and smart auto-routing."""

from __future__ import annotations

import os
from typing import Any

from backend.core import config
from backend.runtime.adapters.agy import AgyAdapter
from backend.runtime.adapters.base import RuntimeAdapter
from backend.runtime.adapters.claude import ClaudeBareAdapter
from backend.runtime.adapters.codex import CodexAppServerAdapter
from backend.runtime.adapters.copilot import CopilotAcpAdapter
from backend.runtime.adapters.dsh import DshAdapter
from backend.runtime.adapters.openai_compat import OllamaAdapter, OpenAICompatAdapter
from backend.runtime.provider_registry import registry

_ADAPTERS: dict[str, Any] = {
    "agy": AgyAdapter(),
    "codex": CodexAppServerAdapter(),
    "claude": ClaudeBareAdapter(),
    "copilot": CopilotAcpAdapter(),
    "deepseek": OpenAICompatAdapter(),
    "dsh": DshAdapter(),
    "ollama": OllamaAdapter(),
}


def get_adapter(name: str) -> RuntimeAdapter | None:
    return registry.get_adapter(name)


def list_adapters() -> dict[str, RuntimeAdapter]:
    return _ADAPTERS | {pid: r.adapter for pid, r in registry.snapshot().items()}


def _preferred_runtime() -> str | None:
    section = config.read_toml_config().get("server")
    return section.get("runtime") if isinstance(section, dict) else None


def resolve_auto_provider(
    *,
    fast_ollama: str | None = None,
    strong_ollama: str | None = None,
) -> str:
    """Route to configured APIs or a local runtime; Copilot needs an attested login."""
    # Import lazily: provider diagnostics also depend on the adapter package.
    from backend.runtime import providers

    if config.USE_DEEPSEEK and config.DEEPSEEK_API_KEY:
        return "deepseek"
    if (
        (fast_ollama if fast_ollama is not None else os.getenv("OLLAMA_FAST_MODEL", "")).strip()
        or (strong_ollama if strong_ollama is not None else os.getenv("OLLAMA_STRONG_MODEL", "")).strip()
    ):
        return "ollama"
    preferred = _preferred_runtime()
    ready = {
        "codex": lambda: bool(config.CODEX_BIN),
        "copilot": providers.copilot_ready,
        "claude": _ADAPTERS["claude"].is_configured,
        "dsh": _ADAPTERS["dsh"].is_configured,
        "agy": lambda: bool(config.AGY_BIN),
    }
    if preferred in ("codex", "copilot", "claude", "dsh") and ready[preferred]():
        return preferred
    for name in ("codex", "copilot", "claude", "agy"):
        if name != preferred and ready[name]():
            return name
    return "local"
