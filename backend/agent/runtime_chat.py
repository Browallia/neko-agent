"""Main conversation entry point for the shared host runtime."""

from backend.agent import cli_chat as cli_chat
from backend.runtime.adapters import get_adapter
from backend.runtime.session_runtime import SessionScope, stream_session


def stream_round(provider, model, messages, tools, effort="", *, mcp_turn_ctx=None, **kwargs):
    scope = SessionScope("main", messages, tools, mcp_turn_ctx)
    yield from stream_session(scope, provider, model, effort, adapter_for=get_adapter, **kwargs)
