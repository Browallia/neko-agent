import time

from backend.core import storage, telemetry


def test_costs_are_numeric_not_prompt_or_arguments(memory_trust_home):
    trace = telemetry.Trace()
    with telemetry.track(trace):
        telemetry.prompt([{"role": "user", "content": "private question"}], [])
        telemetry.usage({"input_tokens": 480, "cached_input_tokens": 250})
        telemetry.tool(time.monotonic(), True, "search_tools", 13)
        telemetry.prompt([], [])
        telemetry.usage({"input_tokens": 520})
    with storage.database() as db:
        trace.save(db, "sample", "default", "ok")
        costs = telemetry.cost_summary(db)
        assert (
            "private"
            not in db.execute("SELECT costs_json FROM runtime_traces").fetchone()[0]
        )
    by_name = {row["name"]: row["metrics"] for row in costs}
    assert by_name["initial"]["input_tokens"]["p50"] == 480
    assert by_name["main"]["input_tokens"]["p50"] == 1000
    assert by_name["search_tools"]["duration_ms"]["p50"] == 13


def test_non_cli_delta_precedes_provider_completion(memory_trust_home, monkeypatch):
    import asyncio
    import threading

    from backend.agent import runtime_chat
    from backend.runtime.adapters.base import RuntimeEvent

    release = threading.Event()

    class Adapter:
        async def stream(self, turn, cancel):
            assert turn.stream_response
            yield RuntimeEvent("delta", "private", {"phase": "analysis"})
            yield RuntimeEvent("delta", "First")
            assert await asyncio.to_thread(release.wait, 2)
            yield RuntimeEvent("delta", " second")
            yield RuntimeEvent("usage", 8, {"input_tokens": 6, "output_tokens": 2})
            yield RuntimeEvent("done", meta={"finish_reason": "stop"})

    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: Adapter())
    stream = runtime_chat.stream_round(
        "deepseek", "example", [{"role": "user", "content": "hi"}], None
    )
    assert next(stream) == {"delta": "First", "live": True}
    release.set()
    second, end = list(stream)
    assert second == {"delta": " second", "live": True}
    assert end["round_end"]["content"] == "First second"
    assert end["round_end"]["streamed"]


def test_light_path_preserves_provider_model_and_effort(memory_trust_home, monkeypatch):
    from backend.agent import agent, tool_schemas
    from backend.runtime import app_mcp

    seen = []

    def fake(provider, model, messages, tools, effort, **kwargs):
        seen.append((provider, model, effort, {t["function"]["name"] for t in tools}))
        yield {"round_end": {"content": "OK", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", fake)
    monkeypatch.setattr(
        agent.plugins,
        "schemas",
        lambda: (_ for _ in ()).throw(AssertionError("eager plugin discovery")),
    )
    monkeypatch.setattr(agent.codex_catalog, "resolve_main_effort", lambda *_: "high")
    for enabled in ("0", "1"):
        monkeypatch.setenv("NEKO_LIGHT_CHAT", enabled)
        list(
            agent.run_turn(
                {"id": 1, "content": "Hello", "domain": "work"},
                "Hello",
                "deepseek",
                "test-model",
            )
        )
    normal, light = seen
    assert normal[:3] == light[:3] == ("deepseek", "test-model", "high")
    assert tool_schemas.LIGHT_TOOLS <= light[3] < normal[3]
    assert "dispatch_subtask" not in light[3]
    assert "dispatch_subtask" in {
        t["name"] for t in app_mcp._search_secondary_tools("dispatch_subtask", set())
    }
