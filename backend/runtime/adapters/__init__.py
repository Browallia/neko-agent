"""Pluggable Runtime Adapter layer for Neko."""

from backend.runtime.adapters.base import (
    PendingMessage,
    RuntimeAdapter,
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeTurn,
    TurnControl,
)
from backend.runtime.adapters.registry import (
    get_adapter,
    list_adapters,
    resolve_auto_provider,
)

__all__ = [
    "PendingMessage",
    "RuntimeAdapter",
    "RuntimeEvent",
    "RuntimeFailure",
    "RuntimeIdleTimeout",
    "RuntimeHealth",
    "RuntimeTurn",
    "TurnControl",
    "get_adapter",
    "list_adapters",
    "resolve_auto_provider",
]
