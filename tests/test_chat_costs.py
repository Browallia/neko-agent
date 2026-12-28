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
