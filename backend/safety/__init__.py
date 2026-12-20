"""Deterministic safety harness: policy engine and in-flight approval broker."""

from importlib import import_module

__all__ = [
    "ApprovalBroker",
    "ApprovalGrant",
    "PolicyDecision",
    "PolicyEngine",
    "SafetyContext",
    "get_approval_broker",
    "get_policy_engine",
    "get_safety_context",
    "redact_preview",
    "safety_context",
]


def __getattr__(name):
    # Standalone credential detection is also needed while storage is importing.
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = "broker" if name in {"ApprovalBroker", "ApprovalGrant", "get_approval_broker"} else "policy"
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value
