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
    prefix = "A normal reply that is long enough to stream immediately."

    class Adapter:
        async def stream(self, turn, cancel):
            assert turn.stream_response
            yield RuntimeEvent("delta", "private", {"phase": "analysis"})
            yield RuntimeEvent("delta", prefix)
            assert await asyncio.to_thread(release.wait, 2)
            yield RuntimeEvent("delta", " second")
            yield RuntimeEvent("usage", 8, {"input_tokens": 6, "output_tokens": 2})
            yield RuntimeEvent("done", meta={"finish_reason": "stop"})

    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: Adapter())
    stream = runtime_chat.stream_round(
        "deepseek", "example", [{"role": "user", "content": "hi"}], None
    )
    assert next(stream) == {"delta": prefix, "live": True}
    release.set()
    second, end = list(stream)
    assert second == {"delta": " second", "live": True}
    assert end["round_end"]["content"] == prefix + " second"
    assert end["round_end"]["streamed"]


def test_profile_mcp_streams_unphased_text_before_completion(memory_trust_home, monkeypatch):
    import asyncio
    from threading import Event

    from backend.agent import cli_chat, runtime_chat
    from backend.runtime.adapters.base import RuntimeEvent

    release = Event()

    class Profile:
        supports_mcp = True

        def web_capability_key(self):
            return "example"

        async def stream(self, turn, cancel):
            assert turn.effort == "high"
            uri = (memory_trust_home / "agent.sqlite3").as_uri() + "?mode=ro"
            assert uri in turn.user_text and uri not in turn.system_static
            yield RuntimeEvent("delta", "draft", {"phase": "commentary", "message_id": "c"})
            yield RuntimeEvent("delta", "first", {"message_id": "a"})
            assert await asyncio.to_thread(release.wait, 2)
            yield RuntimeEvent("delta", " second", {"message_id": "a"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: Profile())
    monkeypatch.setattr(cli_chat.runtime_registry, "is_profile", lambda pid: pid == "example-profile")
    stream = runtime_chat.stream_round(
        "example-profile", "sample", [{"role": "user", "content": "hello"}], [], "high",
        mcp_turn_ctx={"turn": {"id": 1, "_non_user_turn": False}},
    )
    try:
        assert next(e for e in stream if "delta" in e) == {"delta": "first", "live": True}
    finally:
        release.set()
    delta, end = list(stream)
    assert delta == {"delta": " second", "live": True}
    assert end["round_end"]["content"] == "first second" and end["round_end"]["streamed"]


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


def test_fragmented_protocol_is_not_streamed(memory_trust_home, monkeypatch):
    from backend.agent import runtime_chat
    from backend.runtime.adapters.base import RuntimeEvent

    class Adapter:
        async def stream(self, turn, cancel):
            for piece in ('\n','<','think>hidden','</think>','visible','```','decision\n{}\n```'):
                yield RuntimeEvent('delta', piece)

    monkeypatch.setattr(runtime_chat, 'get_adapter', lambda _: Adapter())
    result = list(runtime_chat.stream_round('example', 'sample', [], None))
    assert not any(event.get('live') for event in result)
    assert 'hidden' not in result[-1]['round_end']['content']


def test_guarded_stream_resets_live_round():
    from backend.app import guarded_stream

    def run(_):
        yield {'delta':'intro', 'live':True}
        yield {'round_reset':True}
        yield {'finish':{'reply':'final', 'tool_calls':[]}}
    events=list(guarded_stream(run,''))
    assert events[1]=={'round_reset':True}
    assert not events[-1]['finish']['streamed_live']


def test_stream_short_tail_distinguishes_markup_and_split_protocol(memory_trust_home, monkeypatch):
    from backend.agent import runtime_chat
    from backend.runtime.adapters.base import RuntimeEvent

    prefix = "An ordinary answer long enough for the first live output. "

    class Adapter:
        async def stream(self, turn, cancel):
            for piece in [prefix, *pieces]:
                yield RuntimeEvent("delta", piece)

    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: Adapter())
    pieces = ["`", "code", "`", " x ", "<", " y", " and `"]
    output = list(runtime_chat.stream_round("example", "sample", [], None))
    assert not any(event.get("round_reset") for event in output)
    assert "".join(event["delta"] for event in output if event.get("live")) == prefix + "".join(pieces)
    for marker in ("<think>", "<closeout>", "```decision", "``` options"):
        pieces = [*marker, "hidden"]
        output = list(runtime_chat.stream_round("example", "sample", [], None))
        assert "".join(event["delta"] for event in output if event.get("live")) == prefix
        assert any(event.get("round_reset") for event in output)
