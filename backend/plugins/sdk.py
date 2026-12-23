"""Contracts for Neko in-process plugins."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from backend.plugins.daemon import ServiceSupervisor
    from backend.runtime.adapters.base import RuntimeAdapter


VIEW_DECLARATIVE_BLOCKS = frozenset(
    {
        "kpi_grid",
        "bar_line_chart",
        "stacked_bar",
        "heatmap_calendar",
        "alert_list",
        "data_table",
    }
)


@dataclass(frozen=True)
class NotificationMessage:
    title: str
    body: str
    severity: Literal["info", "normal", "warning", "urgent"] = "normal"
    category: str = "general"
    group: str = ""
    url: str = ""
    dedup_key: str = ""
    bypass_quiet_hours: bool = False
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveryResult:
    ok: bool
    channel_id: str
    provider_message_id: str = ""
    skipped_reason: str = ""
    error: str = ""


class NotificationChannel(Protocol):
    channel_id: str

    async def send(self, message: NotificationMessage) -> DeliveryResult: ...
    async def test_connection(self) -> DeliveryResult: ...


@dataclass(frozen=True)
class WebhookRequest:
    """Data exposed to the plugin after ingress authentication."""

    endpoint: str
    method: str
    query_params: Mapping[str, str] = field(repr=False)
    headers_subset: Mapping[str, str] = field(repr=False)
    body_bytes: bytes = field(repr=False)
    client_ip: str | None


@dataclass(frozen=True)
class HostRuntimeInfo:
    token_configured: bool
    token_strength: Literal["none", "weak", "strong"]
    bind_host: str
    port: int
    trusted_lan_enabled: bool = False

    def require_token(self, *, strong: bool = True) -> None:
        if not self.token_configured:
            raise ValueError("请先配置宿主 AGENT_TOKEN")
        if strong and self.token_strength != "strong":
            raise ValueError("请先配置足够强的宿主 AGENT_TOKEN")


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str = ""
    error: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BriefingRequest:
    period_type: Literal["daily", "weekly"]
    period_key: str
    start_date: str
    end_date: str
    timezone: str = "UTC"
    force_refresh: bool = False


@dataclass(frozen=True)
class BriefingSection:
    section_id: str
    title: str
    subtitle: str = ""
    status: Literal["ok", "empty", "stale", "error"] = "ok"
    badge: dict[str, Any] | None = None
    summary: str = ""
    metrics: list[dict[str, Any]] = field(default_factory=list)
    highlights: list[str] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    sparkline: dict[str, Any] | None = None
    detail_view: dict[str, Any] | None = None
    ask_prompt: str = ""
    data_as_of: str = ""


@dataclass(frozen=True)
class ViewRenderContext:
    """Host-injected rendering context for plugin views."""

    theme: Literal["light", "dark"] = "light"
    viewport: Literal["mobile", "desktop"] = "desktop"
    surface: Literal[
        "chat_card", "briefing_card", "briefing_drawer", "plugin_preview"
    ] = "chat_card"
    locale: str = "zh-CN"


@dataclass(frozen=True)
class ViewPayload:
    """Dual-mode plugin view payload (declarative blocks or sandboxed offline HTML)."""

    view_id: str
    title: str
    subtitle: str = ""
    mode: Literal["declarative", "sandbox_html"] = "declarative"
    spec: dict[str, Any] | None = None
    html: str = ""
    height_hint: int = 320
    max_height: int = 720
    interactive_params: dict[str, Any] = field(default_factory=dict)
    as_of: str = ""
    fallback_markdown: str = ""
    status: Literal["ok", "empty", "error"] = "ok"
    ask_prompt: str = ""


PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
BUILTIN_PROVIDER_IDS = frozenset(
    {"auto", "local", "agy", "codex", "claude", "dsh", "deepseek", "ollama"}
)


@dataclass(frozen=True)
class ProviderCapabilities:
    execution_kind: Literal["api", "codex_profile"] = "api"
    supports_main_chat: bool = True
    supports_subtasks: bool = True
    supports_streaming: bool = True
    supports_tools: bool = True
    supports_vision: bool = False
    supports_native_tools: bool = False
    supports_reasoning_effort: bool = False
    supports_session_resume: bool = False
    supports_web_search: bool = False


@dataclass(frozen=True)
class ModelDescriptor:
    id: str
    display_name: str = ""
    reasoning_efforts: tuple[str, ...] = ()
    context_window: int | None = None
    supports_web_search: bool | None = None
    supports_vision: bool = False
    is_default: bool = False


@dataclass(frozen=True)
class ProviderHealth:
    available: bool
    status: Literal[
        "ready",
        "unconfigured",
        "not_installed",
        "not_logged_in",
        "unavailable",
        "degraded",
    ]
    detail: str = ""
    auth_required: bool = False


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    display_name: str
    tagline: str = ""
    protocol: str = "custom"  # e.g. "openai-chat", "openai-responses", "anthropic-messages", "codex-cli-profile"
    capabilities: ProviderCapabilities = field(default_factory=ProviderCapabilities)
    badge_color: str = ""  # 可选 CSS hex，如 "#0ea5e9"，宿主做正则白名单校验
    default_model: str = ""


@dataclass(frozen=True)
class CodexProfileSpec:
    """Host-managed isolated Codex CLI profile specification.

    Plugins NEVER pass raw CLI argv, arbitrary env vars, or plaintext secrets here.
    """

    profile_id: str
    display_name: str
    base_url: str
    wire_api: Literal["responses", "chat"] = "responses"
    auth_mode: Literal["none", "api_key"] = "none"
    api_key_secret_name: str | None = None  # key inside plugin's SecretVault
    api_key_env_var: str | None = None  # optional allowlisted local env var name
    custom_headers: Mapping[str, str] = field(default_factory=dict)
    header_secret_refs: Mapping[str, str] = field(
        default_factory=dict
    )  # header -> secret_name
    default_model: str = ""
    model_catalog_path: str | None = None
    models: tuple[ModelDescriptor, ...] = ()
    supports_web_search: bool = False
    request_max_retries: int = 1
    stream_max_retries: int = 1


class PluginSecretVault(Protocol):
    """Scoped dynamic credential storage backed by host SecretStore (0600 + global redaction)."""

    def list_keys(self) -> tuple[str, ...]: ...
    def has(self, name: str) -> bool: ...
    def get(self, name: str) -> str | None: ...
    async def set(self, name: str, value: str) -> None: ...
    async def delete(self, name: str) -> None: ...


class CodexProfileFactory(Protocol):
    """Host-provided factory for creating isolated CodexAppServerAdapter instances."""

    def create_adapter(self, spec: CodexProfileSpec) -> RuntimeAdapter: ...
    async def cleanup_profile(self, profile_id: str) -> None: ...


class RuntimeProvider(Protocol):
    """Interface implemented by each runtime provider instance exported by a plugin."""

    def descriptor(self) -> ProviderDescriptor: ...
    async def health_check(self) -> ProviderHealth: ...
    async def list_models(self) -> Sequence[ModelDescriptor]: ...
    def create_runner(self) -> RuntimeAdapter: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class FunctionRuntimeAdapter:
    name: str
    stream_fn: Callable
    health_fn: Callable

    def is_configured(self):
        return True

    def stream(self, turn, cancel_event=None):
        return self.stream_fn(turn, cancel_event)

    async def probe_health(self):
        return await self.health_fn()


async def _noop():
    pass


@dataclass
class PluginContext:
    plugin_id: str
    config: Mapping[str, Any]
    secrets: Mapping[str, str] = field(repr=False)
    deliver_with_dedup: Callable[
        [NotificationChannel, NotificationMessage], Awaitable[DeliveryResult]
    ]
    host_info: HostRuntimeInfo | None = None
    data_dir: Path | None = None
    services: ServiceSupervisor | None = None
    notify_state_changed: Callable[[], None] = lambda: None
    spawn_allowed: frozenset[str] = frozenset()

    secret_vault: PluginSecretVault | None = None
    codex_profiles: CodexProfileFactory | None = None
    notify_providers_changed: Callable[[], Awaitable[None]] = _noop
    refresh_runtime_provider: Callable[[str], Awaitable[ProviderHealth]] | None = None


class PluginBase:
    def __init__(self, ctx: PluginContext):
        self.ctx = ctx

    async def get_runtime_providers(self) -> Sequence[RuntimeProvider]:
        return ()

    async def on_load(self) -> None:
        pass

    async def on_unload(self) -> None:
        pass

    def validate_config(self, config: Mapping[str, Any]) -> None:
        pass

    async def on_config_changed(
        self, old: Mapping[str, Any], new: Mapping[str, Any]
    ) -> None:
        pass

    def get_status_panel(self) -> dict | None:
        return None

    async def build_briefing_section(
        self, request: BriefingRequest
    ) -> BriefingSection | None:
        return None

    async def render_view(
        self,
        view_id: str,
        params: Mapping[str, Any],
        ctx: ViewRenderContext,
    ) -> ViewPayload | dict[str, Any] | None:
        return None
