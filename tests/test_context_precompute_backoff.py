from backend.agent import compaction as c


def test_repair_circuit(monkeypatch, tmp_path):
    key = tmp_path, 1
    events = []
    monkeypatch.setattr(c.telemetry, "record_event", events.append)
    monkeypatch.setattr(c, "monotonic", lambda: 0)
    c._prewrite_failed(key)
    assert c._blocked(key, True)
    c._prewrite_failed(key)
    monkeypatch.setattr(c, "monotonic", lambda: 1000)
    assert c._blocked(key, True) and not c._blocked((tmp_path, 2), True)
    assert events[-1] == "summary_prewrite_circuit_open"


def test_topic_worker_runs_while_summary_waits(monkeypatch):
    from threading import Event

    from backend.knowledge import organizer

    release, ran = Event(), Event()
    monkeypatch.setattr(organizer, "organize", lambda _: ran.set())
    monkeypatch.setattr("backend.runtime.aux_llm.routes", lambda: [("configured", "light")])
    try:
        assert organizer.submit_context(release.wait, 3)
        organizer.submit({"id": 5})
        assert ran.wait(1)
    finally:
        release.set()
