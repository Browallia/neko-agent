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


# Importing adapter types must not instantiate configured runtimes (notably when
# plugins import the SDK before the host registry has initialized).
def __getattr__(name):
    if name in ("get_adapter", "list_adapters", "resolve_auto_provider"):
        from backend.runtime.adapters import registry

        return getattr(registry, name)
    raise AttributeError(name)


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
