"""Contracts for Neko in-process plugins."""

from __future__ import annotations

import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from backend.runtime.adapters.base import (
    READ_ONLY_TASK_MODES,
    PendingMessage,
    RunnerResult,
    RuntimeAdapter,
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeTurn,
    TurnControl,
)

if TYPE_CHECKING:
    from fastapi import APIRouter

    from backend.core.attention import AttentionInbox
    from backend.runtime.live_input import LiveSession
    from backend.runtime.live_operations import Operation


SDK_API_VERSION = "1.5"

VIEW_DECLARATIVE_BLOCKS = frozenset(
    {
        "kpi_grid",
        "bar_line_chart",
        "stacked_bar",
        "stacked_bars",
        "heatmap_calendar",
        "alert_list",
        "data_table",
    }
)

STACKED_BARS_TONE_SLOTS = ("deep", "mid", "accent", "warm", "info", "warn")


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


DigestScope = Literal["daily", "weekly", "dreaming"]
DigestSensitivity = Literal["normal", "personal", "sensitive"]


@dataclass(frozen=True)
class DigestRequest:
    """Summarize the supplied date range; the host applies any manifest offset."""

    scope: DigestScope
    period_key: str
    start_date: str
    end_date: str
    timezone: str = "UTC"
    include_facts: bool = False
    force_refresh: bool = False
    max_items: int = 3
    max_fact_chars: int = 320


@dataclass(frozen=True)
class DigestFact:
    """Optional offline evidence with an ID stable within a plugin and period."""

    fact_id: str
    domain: str
    text: str
    kind: Literal["metric", "trend", "alert", "milestone", "blocker"] = "metric"
    tone: Literal["ok", "warn", "danger", "neutral", "info"] = "neutral"
    sensitivity: DigestSensitivity = "normal"
    as_of: str = ""
    deep_link: str = ""
    dedup_key: str = ""


@dataclass(frozen=True)
class DigestItem:
    """A display card with optional evidence and same-plugin reminder dedup keys."""

    section_id: str
    title: str
    subtitle: str = ""
    icon: str = ""
    status: Literal["ok", "empty", "stale", "error"] = "ok"
    badge: dict[str, Any] | None = None
    summary: str = ""
    metrics: list[dict[str, Any]] = field(default_factory=list)
    highlights: list[str] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    sparkline: dict[str, Any] | None = None
    detail_view: dict[str, Any] | None = None
    deep_link: str = ""
    ask_prompt: str = ""
    data_as_of: str = ""
    priority: int | None = None
    dedup_keys: tuple[str, ...] = ()
    facts: list[DigestFact] = field(default_factory=list)


class DigestProvider(Protocol):
    async def collect_digest(
        self, request: DigestRequest
    ) -> Sequence[DigestItem] | DigestItem | None: ...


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
    deep_link: str = ""


PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
BUILTIN_PROVIDER_IDS = frozenset(
    {"auto", "local", "agy", "codex", "claude", "copilot", "dsh", "deepseek", "ollama"}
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
    supports_auxiliary: bool = False
    aux_priority: int = 0
    aux_timeout_sec: float = 10
    cost_class: str = "normal"
    latency_class: str = "normal"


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
    def register_redaction(self, scope: str, values: Sequence[str]) -> None: ...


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


_invocation = ContextVar("plugin_invocation", default=None)


@dataclass(frozen=True)
class RuntimeExecutionPort:
    # Legacy clients switch refs before receiving a durable confirmation.
    supports_session_followup = False
    supports_followup_confirmation = True
    live_input_version = 1
    executor: Callable | None = None
    _owners: Any = field(default=None, repr=False, kw_only=True)
    _authorized: Callable[[str], bool] | None = field(default=None, repr=False, kw_only=True)

    def require_codex_session_access(self, session_id: str, *, operation: str, project_id: str | None = None) -> None:
        """Check the exact current read/link call, including the host-injected owner."""
        from backend.runtime import session_input

        if (not self._owners or not self._owners.active() or not self._authorized
                or not self._authorized("runtime:codex_history")):
            raise PermissionError("未授权查阅本机 Codex 会话")
        current = _invocation.get()
        generation = self._owners.generation
        if current and current[0] is generation:
            _, tool, args = current
            expected = {"none": "read", "write": "link"}.get(tool.get("side_effect", "none"))
            if (expected == operation and args.get("session_id") == session_id and isinstance(session_id, str)
                    and args.get("project_id") == project_id and tool.get("owner_binding", {}).get("id") == "project_id"):
                if self._owners.caller_owner():
                    epoch = self._owners.references().get(session_id)
                    if epoch and generation.codex_epochs.current(project_id, session_id) == epoch:
                        return
                elif session_input.main_reference(generation.package, session_id):
                    return
        raise PermissionError("请在当前会话中提供要查阅的 Codex 会话链接或编号")

    def invalidate_codex_session_access(self, session_id: str, *, project_id: str) -> None:
        """Call on unlink, including when the change originates outside a model turn."""
        if not self._owners or not self._authorized or not self._authorized("runtime:codex_history"):
            raise PermissionError("未授权查阅本机 Codex 会话")
        self._owners.owner(project_id)
        self._owners.generation.codex_epochs.invalidate(project_id, session_id.lower())

    def codex_history_home(self) -> Path:
        """Resolve the history directory only for a currently authorized reader."""
        import os

        if not self._authorized or not self._authorized("runtime:codex_history"):
            raise PermissionError("未授权查阅本机 Codex 会话")
        return Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser().resolve()

    def inspect_repository(self, path, *, branches=False, source=None):
        """Read local checkout facts. No arbitrary Git arguments or remote access."""
        from backend.runtime.task_workspace import inspect_repository

        if not self._authorized or not self._authorized("runtime:repository"):
            raise PermissionError("未授权查看本机 Git 仓库")
        return redact_secret_fields(inspect_repository(path, branches=branches, source=source))

    async def run_turn(self, task, context_messages, on_progress, cancel_event, *args, **kwargs):
        """For live sessions pass owner_id, request_id and execution_id from start().

        Cancellation raises CancelledError. Treat meta.provisional as progress
        only. Persist a final reply inside LiveSession.finish(), including the
        plugin's execution receipt. Never bind a thread from a progress event.
        """
        from backend.runtime import runners

        task = dict(task)
        if {"owner", "_lead", "_plugin_mcp"}.intersection(task):
            raise PermissionError("运行身份和工具由宿主指定")
        if "owner_id" in task:
            if self._owners is None:
                raise PermissionError("插件没有独立会话权限")
            return await self._owners.run(
                self.executor, task, context_messages, on_progress, cancel_event, *args, **kwargs
            )
        return await (self.executor or runners.run_subtask)(task, context_messages, on_progress, cancel_event, *args, **kwargs)

    @property
    def supports_live_input(self) -> bool:
        """Current owner protocol. bind_session_input remains for older clients."""
        return self._owners is not None

    async def wait_owner_ready(self):
        """Called by the plugin worker, never from inside the load hook itself."""
        if self._owners and self._owners.generation.loading:
            await self._owners.generation.owner_ready.wait()
        if not self._owners or not self._owners.active():
            raise PermissionError("项目插件未启用")

    def live_session(self, owner_id: str) -> LiveSession:
        """Owner session protocol v1.

        prepare -> commit plugin message -> confirm -> next_batch/start ->
        run_turn -> finish. Methods on the returned handle are synchronous.
        Keep plugin transactions short and never acquire a host guard inside
        one. See LiveSession for retry, stop and recovery semantics.
        """
        from backend.runtime.live_input import LiveSession

        if not self.supports_live_input:
            raise PermissionError("项目即时输入未启用")
        return LiveSession(self._owners, owner_id)

    def live_operation(self) -> Operation | None:
        """Only available inside a live, authorized, side-effecting owner tool."""
        from backend.runtime.live_operations import current

        op = current.get()
        return op if op and op.owner == self.caller_owner() else None

    def followup_request_id(self) -> str | None:
        """Stable 32-hex ID during an approved continue_work tool invocation only.

        Stage a new ref without replacing the active ref. Return both _followup_id
        and _followup_request_id in the successful result. Neither alone grants access.
        """
        return self._owners.followup_request_id() if self._owners else None

    def followup_confirmed(self, owner_id: str, request_id: str, followup_id: str) -> bool:
        """Poll after tool return or restart. Switch only on True, then revoke the old ref."""
        from backend.runtime import session_input

        return bool(self._owners and session_input.followup_confirmed(
            self._owners.owner(owner_id), request_id, followup_id,
        ))

    def revoke_followup(self, owner_id: str, followup_id: str) -> bool:
        """Idempotently revoke active or pending refs on cancellation."""
        from backend.runtime import session_input

        if not self._owners:
            return False
        owner = self._owners.owner(owner_id)
        operation = self.live_operation()
        if self.caller_owner() and operation is None:
            from backend.runtime.live_input import migrated

            if migrated(owner):
                raise PermissionError("当前工具没有修改关注的权限")
        return session_input.revoke_followup(owner, followup_id, operation=operation)

    def bind_session_input(self, owner_id: str, request_id: str, text: str) -> bool:
        """Match one queued message to the current host request. No ambient grant."""
        from backend.runtime import session_input

        if not self._owners:
            return False
        return session_input.register(
            self._owners.generation.package, self._owners.owner(owner_id), request_id, text,
        )

    def caller_has_input(self) -> bool:
        """True only while the host is executing a tool for a verified session turn."""
        return bool(self._owners and self._owners.caller_has_input())

    def list_tasks(self, owner_id: str) -> list[dict]:
        """Return the host's current tasks for one session owned by this plugin."""
        if self._owners is None:
            raise PermissionError("插件没有会话任务访问权限")
        return self._owners.list_tasks(owner_id)

    def caller_owner(self) -> str | None:
        """Only set during a host-authorized owner tool invocation."""
        return self._owners.caller_owner() if self._owners else None

    def resolve_route(
        self,
        task_mode,
        provider=None,
        model=None,
        effort=None,
        *,
        fallback=("codex", "default"),
    ):
        from backend.agent import preferences
        from backend.runtime import codex_catalog

        kind = "code" if task_mode == "execute" else "complex"
        preferred, selected = None, None
        if not provider or not model:
            preferred, selected = preferences.parse(preferences.read()).get(
                kind, (None, None)
            )
        provider = provider or preferred
        if not provider or provider == "auto":
            provider = fallback[0]
        model = (
            model
            or (selected if preferred == provider else None)
            or (fallback[1] if provider == fallback[0] else "default")
        )
        return dict(
            provider=provider,
            model=model,
            effort=codex_catalog.resolve_effort(
                provider, model, effort or "", task_kind=kind, task_mode=task_mode
            ),
        )

    @property
    def subtask_timeout(self) -> float:
        from backend.core import config

        return config.SUBTASK_TIMEOUT

    def available_routes(self) -> dict[str, list[str]]:
        from backend.runtime import runners

        return runners.available_routes()

    def supported_efforts(
        self, routes: Mapping[str, Sequence[str]]
    ) -> dict[str, dict[str, list[str]]]:
        from backend.runtime import codex_catalog

        return codex_catalog.all_supported_efforts(
            {k: list(v) for k, v in routes.items()}
        )

    def codex_provider(self) -> dict[str, Any] | None:
        from backend.core import config

        return config.codex_provider()

    def validate_codex_provider(self, raw: object) -> dict[str, Any] | None:
        from backend.core import config

        return config.validate_codex_provider(
            dict(raw) if isinstance(raw, Mapping) else raw
        )

    def codex_provider_models(
        self, provider: Mapping[str, Any]
    ) -> dict[str, tuple[str, ...]]:
        from backend.runtime import codex_catalog

        return codex_catalog.provider_models(dict(provider))


@dataclass(frozen=True)
class RemoteEndpoint:
    url: str
    label: str = ""
    ephemeral: bool = False


class ContinuationPort(Protocol):
    def signal(self, ref: str, *, event_id: str, summary: str) -> Literal["accepted", "duplicate", "inactive", "retry"]: ...
    def cancel(self, ref: str) -> bool: ...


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
    services: ServiceSupervisorPort | None = None
    notify_state_changed: Callable[[], None] = lambda: None
    spawn_allowed: frozenset[str] = frozenset()

    secret_vault: PluginSecretVault | None = None
    codex_profiles: CodexProfileFactory | None = None
    notify_providers_changed: Callable[[], Awaitable[None]] = _noop
    refresh_runtime_provider: Callable[[str], Awaitable[ProviderHealth]] | None = None
    runtime: RuntimeExecutionPort | None = None
    attention: AttentionInbox | None = None
    update_badge: Callable | None = None
    http: PluginHttpPort | None = None
    _invalidate_digest_cache: Callable[[], None] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    continuations: ContinuationPort | None = field(default=None, repr=False, kw_only=True)
    _emit_domain_event: Callable[[str, Mapping[str, Any]], bool] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )

    def invalidate_digest_cache(self) -> None:
        """Invalidate this plugin's current daily and weekly cards after committing data.

        The next briefing read fills the missing cards. Calls from a worker thread
        are queued on the host loop. Retired contexts have no effect.
        """
        if self._invalidate_digest_cache is not None:
            self._invalidate_digest_cache()

    def publish_event(self, event: str, payload: dict, *, droppable: bool = False):
        from backend.core.events import publish_plugin_event

        publish_plugin_event(self.plugin_id, event, payload, droppable=droppable)

    def emit_domain_event(self, event: str, data: Mapping[str, Any]) -> bool:
        """Emit a permissioned domain event to healthy subscribed plugins.

        Returns True only when at least one active, non-tripped subscriber accepted
        the event into its queue. Retired generations and unauthorized events return False.
        """
        if self._emit_domain_event is None:
            return False
        return bool(self._emit_domain_event(event, data))

    def set_nav_badge(
        self,
        count: int = 0,
        *,
        label: str = "",
        tone: Literal["default", "attention", "active"] = "attention",
    ):
        if tone not in ("default", "attention", "active"):
            raise ValueError("无效的角标样式")
        if self.update_badge:
            self.update_badge(max(0, int(count)), label, tone)


class PluginBase:
    def __init__(self, ctx: PluginContext):
        self.ctx = ctx

    def get_api_router(self) -> APIRouter | None:
        return None

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        """A successful result may include short, display-only feedback."""
        raise NotImplementedError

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

    def get_remote_endpoints(self) -> Sequence[RemoteEndpoint]:
        return ()

    def get_status_panel(self) -> dict | None:
        return None

    async def build_briefing_section(
        self, request: BriefingRequest
    ) -> BriefingSection | None:
        return None

    async def collect_digest(
        self, request: DigestRequest
    ) -> Sequence[DigestItem] | DigestItem | None:
        return None

    async def render_view(
        self,
        view_id: str,
        params: Mapping[str, Any],
        ctx: ViewRenderContext,
    ) -> ViewPayload | dict[str, Any] | None:
        return None


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    mode: int = 0o600,
    reject_secrets: bool = True,
) -> None:
    """Atomically replace a regular configuration file (0600 by default)."""

    path = Path(path)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("unsafe configuration file")
    if reject_secrets and redact(text) != text:
        raise ValueError("public configuration contains a registered credential")
    from backend.core import fs_security

    fs_security.atomic_write_text(path, text, private=(mode & 0o077) == 0, mode=mode)


def redact(text: str, extra: Sequence[str] = ()) -> str:
    from backend.plugins import secrets

    return secrets.redact(text, extra)


def redact_data(value: Any, extra: Sequence[str] = ()) -> Any:
    from backend.plugins import secrets

    return secrets.redact_data(value, extra)


def redact_secrets(text: str, replacement: str = "[已脱敏]") -> str:
    from backend.safety import secret_detector

    return secret_detector.redact_secrets(text, replacement)


def redact_secret_fields(value: Any) -> Any:
    from backend.safety import secret_detector

    return secret_detector.redact_secret_fields(value)


def is_public_address(address: str) -> bool:
    from backend.core import public_network

    return public_network.is_public_address(address)


def validate_provider_endpoint(url: str) -> str:
    from backend.runtime.provider_security import endpoint

    return endpoint(url)


def validate_http_header(name: str, value: str, *, public: bool = False) -> str:
    from backend.runtime.provider_security import header

    return header(name, value, public=public)


def read_credential_env(name: str) -> str | None:
    from backend.runtime.provider_security import credential_env

    return credential_env(name)


def read_provider_catalog(path: Path | str) -> Any:
    from backend.runtime.provider_security import catalog

    return catalog(path)


def extract_closeout(
    text: str | None, *, workdir: str | None = None
) -> tuple[dict[str, str] | None, str]:
    from backend.runtime import closeout

    return closeout.extract_closeout(text, workdir=workdir)


def summarize_step(
    kind: str,
    payload: Mapping[str, Any],
    workdir: str | None = None,
    *,
    status: str | None = None,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    from backend.runtime import step_summary

    return step_summary.summarize_step(
        kind, dict(payload), workdir, status=status, duration_ms=duration_ms
    )


class ServiceSupervisorPort(Protocol):
    allowed: frozenset[str]

    def resolve_binary(self, binary: str, *, binary_path: str | None = None) -> str: ...
    async def probe(
        self,
        binary: str,
        args: Sequence[str] = (),
        *,
        binary_path: str | None = None,
        timeout: float = 5.0,  # noqa: ASYNC109 - enforced by the host
        max_output_bytes: int = 256 * 1024,
    ) -> str: ...
    async def spawn(
        self,
        binary: str,
        args: Sequence[str] = (),
        *,
        secret_env: Mapping[str, str] | None = None,
        binary_path: str | None = None,
    ) -> Any: ...


class PluginSdkError(Exception):
    """Base error raised by host-managed SDK ports."""


class PluginHttpError(PluginSdkError):
    """Base error for ctx.http outbound requests."""


class PluginHttpPermissionError(PluginHttpError):
    """The target or operation is not authorized by the declared permissions."""


class PluginHttpSSRFError(PluginHttpPermissionError):
    """The destination violates the host's network address policy."""


class PluginHttpConnectError(PluginHttpError):
    """Unable to resolve or establish a connection to the target."""


class PluginHttpTimeoutError(PluginHttpError):
    """The connection or request deadline was exceeded."""


class PluginHttpLimitError(PluginHttpError):
    """Response or redirect limits were exceeded."""


class PluginHttpStatusError(PluginHttpError):
    def __init__(self, status_code: int, message: str = ""):
        self.status_code = status_code
        try:
            detail = redact(redact_secrets(message)) if message else ""
        except NotImplementedError:  # Isolated SDK has no host redaction service.
            detail = ""
        super().__init__(detail or f"HTTP {status_code}")


@dataclass(frozen=True)
class PluginHttpResponse:
    status_code: int
    headers: Mapping[str, str] = field(repr=False)
    content: bytes = field(repr=False)
    url: str = field(repr=False)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        import json

        return json.loads(self.content)

    def raise_for_status(self) -> PluginHttpResponse:
        if not self.is_success:
            raise PluginHttpStatusError(self.status_code)
        return self


class PluginHttpStream(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def url(self) -> str: ...
    @property
    def is_success(self) -> bool: ...
    def raise_for_status(self) -> None: ...
    def aiter_bytes(self, chunk_size: int = 16384) -> AsyncIterator[bytes]: ...
    def aiter_lines(self) -> AsyncIterator[str]: ...
    async def aread(self, *, max_bytes: int | None = None) -> bytes: ...
    async def json(self, *, max_bytes: int | None = None) -> Any: ...


class PluginHttpPort(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        json: Any = None,
        timeout: float = 15.0,  # noqa: ASYNC109 - enforced by the host
        connect_timeout: float | None = None,
        max_response_bytes: int = 2 * 1024 * 1024,
        follow_redirects: bool = False,
        max_redirects: int = 5,
        allow_loopback: bool = False,
        allow_private: bool = False,
        allow_env_proxy: bool = False,
    ) -> PluginHttpResponse: ...

    async def get(self, url: str, **kwargs) -> PluginHttpResponse: ...
    async def post(self, url: str, **kwargs) -> PluginHttpResponse: ...
    async def head(self, url: str, **kwargs) -> PluginHttpResponse: ...

    def stream(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        json: Any = None,
        timeout: float = 30.0,
        connect_timeout: float | None = None,
        max_response_bytes: int = 16 * 1024 * 1024,
        follow_redirects: bool = False,
        max_redirects: int = 5,
        allow_loopback: bool = False,
        allow_private: bool = False,
        allow_env_proxy: bool = False,
    ) -> AbstractAsyncContextManager[PluginHttpStream]: ...


__all__ = [
    "SDK_API_VERSION",
    "ActionResult",
    "BriefingRequest",
    "BriefingSection",
    "BUILTIN_PROVIDER_IDS",
    "CodexProfileFactory",
    "CodexProfileSpec",
    "DeliveryResult",
    "DigestFact",
    "DigestItem",
    "DigestProvider",
    "DigestRequest",
    "DigestScope",
    "DigestSensitivity",
    "FunctionRuntimeAdapter",
    "HostRuntimeInfo",
    "ModelDescriptor",
    "NotificationChannel",
    "NotificationMessage",
    "PendingMessage",
    "PluginBase",
    "PluginContext",
    "PluginHttpConnectError",
    "PluginHttpError",
    "PluginHttpLimitError",
    "PluginHttpPermissionError",
    "PluginHttpPort",
    "PluginHttpResponse",
    "PluginHttpSSRFError",
    "PluginHttpStatusError",
    "PluginHttpStream",
    "PluginHttpTimeoutError",
    "PluginSdkError",
    "PluginSecretVault",
    "PROVIDER_ID_RE",
    "ProviderCapabilities",
    "ProviderDescriptor",
    "ProviderHealth",
    "READ_ONLY_TASK_MODES",
    "RemoteEndpoint",
    "RunnerResult",
    "RuntimeAdapter",
    "RuntimeEvent",
    "RuntimeExecutionPort",
    "RuntimeFailure",
    "RuntimeHealth",
    "RuntimeProvider",
    "RuntimeTurn",
    "ServiceSupervisorPort",
    "STACKED_BARS_TONE_SLOTS",
    "TurnControl",
    "VIEW_DECLARATIVE_BLOCKS",
    "ViewPayload",
    "ViewRenderContext",
    "ContinuationPort",
    "WebhookRequest",
    "atomic_write_text",
    "extract_closeout",
    "is_public_address",
    "read_credential_env",
    "read_provider_catalog",
    "redact",
    "redact_data",
    "redact_secret_fields",
    "redact_secrets",
    "summarize_step",
    "validate_http_header",
    "validate_provider_endpoint",
]

# Fall back to the same module even in older embeddings that only ship backend/.
sys.modules.setdefault("neko_plugin_sdk", sys.modules[__name__])
