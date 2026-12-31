"""Transport-neutral contracts for pluggable LLM/CLI runtime adapters."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

READ_ONLY_TASK_MODES = frozenset({"design", "review"})


@dataclass
class RunnerResult:
    text: str | None
    tokens: int | None = None
    error: str | None = None
    meta: dict = field(default_factory=dict)


class RuntimeFailure(ValueError):
    """Raised when a runtime adapter fails to complete a turn."""


class RuntimeSessionUnavailable(RuntimeFailure):
    """A bound native session could not be opened before submitting input."""


class RuntimeIndeterminateTurn(RuntimeFailure):
    """The turn may have executed; callers must not automatically replay it."""


class RuntimeIdleTimeout(RuntimeFailure):
    """Raised when the native runtime stops emitting stdout frames."""


@dataclass(frozen=True)
class PendingMessage:
    """A follow-up user message queued or steered into a running subtask."""

    id: int
    content: str
    mode: Literal["queue", "steer"] = "queue"
    source: str = "main_chat"


@dataclass
class TurnControl:
    """Live inbox for active subtasks.

    pop_next reserves a message. Report its final done/failed/cancelled status
    via complete_turn, or use pending with empty text to release an unstarted claim.
    """

    steer_event: asyncio.Event
    pop_next: Callable[[], Awaitable[PendingMessage | None]]
    complete_turn: Callable[[int | None, str, str], Awaitable[None]]
    initial_message_id: int | None = None
    on_message_started: Callable[[PendingMessage], Awaitable[None]] | None = None


@dataclass(frozen=True)
class SteerMessage:
    id: int
    text: str
    images: Sequence[tuple[str, bytes]] = ()
    content: str = ""
    image_hints: tuple[str, ...] = ()


@dataclass
class MidLoopSteerHook:
    peek_pending: Callable[[], list[SteerMessage]]
    commit_claimed: Callable[[list[int]], None]
    reply_id: Callable[[], int]
    mark_indeterminate: Callable[[list[int]], None] | None = None
    _wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = field(default=None, init=False)

    def wake_event(self):
        event = asyncio.Event()
        self._wake = (asyncio.get_running_loop(), event)
        # Check the durable inbox for messages that arrived before the runtime bound its event.
        event.set()
        return event

    def notify(self):
        wake = self._wake
        if wake is not None:
            loop, event = wake
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # The native runtime's loop has already exited.
                pass

    def claim(self):
        messages = self.peek_pending()
        if messages:
            self.commit_claimed([message.id for message in messages])
        return messages


@dataclass(frozen=True)
class CodexMcpSnapshot:
    """Single-attempt config scan shared by taint detection and slot identity."""

    external_enabled: bool
    reserved_name: bool
    fingerprint: str


@dataclass(frozen=True)
class RuntimeTurn:
    """Unified execution request across API and native CLI runtimes."""

    messages: list[dict[str, Any]]
    model: str = "default"
    workdir: str = "/"
    system_static: str = ""
    system_dynamic: str = ""
    tools: list[dict[str, Any]] | None = None
    effort: str = ""
    session_id: str = ""
    sandbox: str = "read-only"
    development: bool = False
    json_mode: bool = False
    allow_native_tools: bool = False
    auxiliary: bool = False
    isolated_auxiliary: bool = False  # Dedicated scratch cwd, not a tool-disabled chat turn.
    main_session: bool = False
    networked_read_only_shell: bool = False
    web_backend: str = ""
    web_mcp: bool = False
    # Main chat can reuse its app MCP; plugin-only subprocesses use a separate server.
    app_mcp_web: bool = False
    owner_tools: bool = False
    owner_web: bool = False
    trust_turn_id: int | None = None
    subtask_id: int | None = None
    isolated_checkout: bool = False
    app_mcp_context: str = ""
    app_mcp_list_subtasks: bool = False  # Main chat only; eligible for the Codex fast path.
    safety_hook_url: str = ""
    safety_secret_file: str = ""
    on_native_session: Callable[[str, bool], Awaitable[None]] | None = field(default=None, repr=False)
    require_session: bool = False
    stream_response: bool = True
    max_output_tokens: int | None = None
    timeout: float | None = 180.0
    idle_timeout: float | None = None
    on_idle: Callable[[float], Awaitable[None]] | None = None
    is_idle_paused: Callable[[], bool] | None = field(default=None, repr=False)
    images: Sequence[tuple[str, bytes]] = field(default=(), repr=False)
    midloop_steer: MidLoopSteerHook | None = field(default=None, repr=False)
    control: TurnControl | None = field(default=None, repr=False)
    fallback_prompt: str = field(default="", repr=False)
    fallback_prompt_factory: Callable[[], str] | None = field(default=None, repr=False)
    codex_mcp_snapshot: CodexMcpSnapshot | None = field(default=None, repr=False)

    provider_id: str = ""
    provider_protocol: str = ""
    metered_request: Callable | None = field(default=None, repr=False)

    @property
    def shell_network_enabled(self) -> bool:
        if not self.allow_native_tools or self.sandbox != "read-only" or self.auxiliary or self.owner_tools:
            return False
        # Workers use the host sandbox policy. Only a chat turn needs verified direct input.
        if self.subtask_id is not None:
            return True
        return self.networked_read_only_shell and self.web_backend in ("native", "builtin", "hybrid")

    @property
    def encoded_images(self) -> list[tuple[str, str]]:
        return [(mime, b64encode(data).decode("ascii")) for mime, data in self.images]

    @property
    def timeout_seconds(self) -> float | None:
        return self.timeout if self.timeout is not None and self.timeout > 0 else None

    def timeout_context(self) -> asyncio.Timeout | nullcontext[None]:
        seconds = self.timeout_seconds
        return asyncio.timeout(seconds) if seconds is not None else nullcontext()

    @property
    def system_prompt(self) -> str:
        parts = [p.strip() for p in (self.system_static, self.system_dynamic) if p and p.strip()]
        if parts:
            return "\n\n".join(parts)
        for msg in self.messages:
            if msg.get("role") == "system" and isinstance(msg.get("content"), str):
                return msg["content"]
        return ""

    @property
    def user_text(self) -> str:
        for msg in reversed(self.messages):
            if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                return msg["content"]
        return self.messages[-1]["content"] if self.messages else ""


@dataclass(frozen=True)
class RuntimeEvent:
    """Normalized streaming event emitted by any runtime adapter.

    Kinds:
      - "session": native session/thread id (str)
      - "delta": incremental assistant text chunk (str), optionally grouped by meta["message_id"]
      - "message_phase": late phase classification for meta["message_id"] (str)
      - "replace_text": authoritative final text replacing prior delta chunks
      - "live_delta": draft incremental preview chunk (does not alter final response)
      - "progress": human-readable background status (str), optionally tagged with a public phase
      - "step": structured redacted step dict (item_id, kind, status, title, summary, output_preview, duration_ms)
      - "turn_boundary": marker when a live multi-turn subtask switches to the next user message
      - "tool_calls": list of OpenAI-format tool calls at round end
      - "usage": token count (int) or usage dict
      - "meta": metadata dict update
      - "done": completion marker (optional finish_reason in meta)
    """

    kind: str
    value: Any = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeHealth:
    """Health and authentication probe snapshot for a runtime."""

    available: bool
    status: str  # "ready" | "not_installed" | "not_logged_in" | "unconfigured" | "unavailable"
    detail: str = ""
    auth_required: bool = False


class RuntimeAdapter(Protocol):
    name: str
    observes_native_web: bool = False

    def is_configured(self) -> bool: ...

    async def probe_health(self) -> RuntimeHealth: ...

    def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]: ...
