import asyncio

import pytest

from backend.core import events, storage
from backend.runtime import budget_guard, step_summary, subtask_progress, subtasks


@pytest.mark.parametrize("phase,text", [
    ("analysis", "internal"), ("final_answer", "final answer"), (None, "plain"), ([], "bad phase"),
    ("commentary", None), ("commentary", {}), ("commentary", " \n "),
    ("commentary", '{"tool":"example"}'), ("commentary", '[ \n {"tool":"example"}]'), ("commentary", "```json\n{}\n```"),
])
def test_non_public_or_empty_milestones(phase, text):
    assert subtask_progress.milestone_text(phase, text) == ""


def test_milestone_projection_notification_and_retention(batch_a_home, monkeypatch):
    start = "2026-01-01T00:00:00+00:00"
    stamp = "2026-01-01T00:00:34+00:00"
    monkeypatch.setattr(subtasks, "now", lambda: stamp)
    with storage.database() as db:
        tid = db.execute(
            """INSERT INTO subtasks(title,prompt,target_provider,target_model,created_at,started_at,status,attempt)
               VALUES('A task','prompt','codex','default',?,?,'running',1)""",
            (start, start),
        ).lastrowid
    assert subtasks.detail(tid)["latest_milestone"] is None
    legacy = subtasks.execution(tid)
    assert legacy["milestones"] == legacy["execution_trace"] == []
    command = step_summary.summarize_step("command", {"command": "git status", "stdout": "not for the trace"},
                                          status="done", duration_ms=500)
    subtasks.record_step(tid, 1, command)
    progress = subtasks.detail(tid)["progress"]
    text = "Checked the workspace.\nContact: example@example.com"

    async def receive():
        subscriber = events.subscribe()
        try:
            await asyncio.to_thread(subtasks.record_step, tid, 1, {"kind": "milestone", "detail": text})
            frame = await asyncio.wait_for(subscriber[1].get(), 2)
            assert frame == {"type": "subtask_progress", "id": tid}
            assert subtasks.detail(tid)["latest_milestone"] == "Checked the workspace."
        finally:
            events.unsubscribe(subscriber)

    asyncio.run(receive())
    subtasks.record_step(tid, 1, {"kind": "milestone", "detail": text})
    subtasks.record_step(tid, 2, {"kind": "milestone", "detail": "stale attempt"})
    detail = subtasks.execution(tid)
    assert detail["progress"] == progress
    assert all(step["kind"] != "milestone" for step in detail["steps"])
    (stage,) = detail["milestones"]
    assert stage["elapsed_ms"] == 34_000
    assert stage["detail"] == "Contact: [已隐藏]"
    (group,) = detail["execution_trace"]
    assert group["operations"][0]["label"] == "git status"
    assert "not for the trace" not in str(group)
    assert subtasks.listing(before=None, limit=10, status=None)["items"][0]["latest_milestone"] == stage["summary"]
    with storage.database() as db:
        assert budget_guard.task_steps(db, {"id": tid, "attempt": 1}) == 1
    for index in range(subtask_progress._RETAINED_MILESTONES + 1):
        subtasks.record_step(tid, 1, {"kind": "milestone", "detail": f"Update {index}"})
    assert len(subtasks.execution(tid)["milestones"]) == subtask_progress._RETAINED_MILESTONES
    with storage.database() as db:
        db.execute("UPDATE subtasks SET attempt=2 WHERE id=?", (tid,))
    assert subtasks.detail(tid)["latest_milestone"] is None
    assert subtasks.execution(tid)["milestones"] == []
