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


def resolve_auto_provider(
    *,
    fast_ollama: str | None = None,
    strong_ollama: str | None = None,
) -> str:
    """Choose the best live provider for 'auto' ('智能自动') routing.

    Priority:
      1. DeepSeek when explicitly enabled via FAST_PROVIDER=deepseek + API key
      2. Local Ollama when OLLAMA_FAST_MODEL or OLLAMA_STRONG_MODEL is configured
      3. Configured default runtime from ROOT/config.toml [server].runtime (e.g. 'codex')
      4. Local Codex CLI if installed
      5. Local Claude Code (--bare) if installed & ANTHROPIC_API_KEY configured
      6. Local AGY CLI if installed
      7. Rule-only 'local' fallback
    """
    if config.USE_DEEPSEEK and config.DEEPSEEK_API_KEY:
        return "deepseek"
    has_ollama = bool(
        (fast_ollama if fast_ollama is not None else os.getenv("OLLAMA_FAST_MODEL", ""))
        or (
            strong_ollama
            if strong_ollama is not None
            else os.getenv("OLLAMA_STRONG_MODEL", "")
        )
    )
    if has_ollama:
        return "ollama"
    toml_runtime = (
        (config.read_toml_config().get("server") or {}).get("runtime", "")
        if isinstance(config.read_toml_config().get("server"), dict)
        else ""
    )
    if toml_runtime == "codex" and config.CODEX_BIN:
        return "codex"
    if toml_runtime == "copilot" and _ADAPTERS["copilot"].is_configured():
        return "copilot"
    if toml_runtime == "claude" and _ADAPTERS["claude"].is_configured():
        return "claude"
    if toml_runtime == "dsh" and _ADAPTERS["dsh"].is_configured():
        return "dsh"
    if config.CODEX_BIN:
        return "codex"
    if _ADAPTERS["copilot"].is_configured():
        return "copilot"
    if _ADAPTERS["claude"].is_configured():
        return "claude"
    if config.AGY_BIN:
        return "agy"
    return "local"
