"""Dependency gating rejects invalid dispatch/retry before publishing a success."""

import json

import pytest
from fastapi import HTTPException

from backend.agent.tools import execute_tool
from backend.core import config, storage
from backend.runtime import subtasks


@pytest.fixture
def queue(tmp_path, init_test_db, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    monkeypatch.setattr(subtasks, "_classify_terminal", lambda _: None)
    init_test_db()
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('Review','','now',0)").lastrowid

    def add(prompt, **kwargs):
        return subtasks.enqueue_for_message(mid, None, prompt, **kwargs)

    return mid, add


def set_terminal(tid, state):
    outcome = json.dumps({"closeout": {"status": "partial", "blocker_kind": "env_sandbox"}}) if state == "partial" else None
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status=?,runner_meta=?,finished_at=? WHERE id=?",
                   ("done" if outcome else state, outcome, subtasks.now(), tid))


@pytest.mark.parametrize("state", ["partial", "failed", "cancelled"])
@pytest.mark.parametrize("policy", ["fail", "skip"])
def test_enqueue_rejects_terminal_prerequisite(queue, state, policy):
    mid, add = queue
    tid = add("Gather evidence", task_mode="review")["id"]
    set_terminal(tid, state)
    ok, result, _, row = execute_tool("dispatch_subtask", {
        "prompt": "Publish approved findings", "depends_on": [tid], "on_dep_fail": policy,
    }, {"id": mid})
    assert not ok and not result["ok"] and row is None
    assert f"#{tid}" in result["error"] and state in result["error"] and "on_dep_fail=continue" in result["error"]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM subtasks").fetchone()[0] == 1
    resumed = add("Gather independent evidence", depends_on=[tid], on_dep_fail="continue")
    assert resumed["status"] == "queued" and resumed["progress"] is None
    assert subtasks.claim()["id"] == resumed["id"]


@pytest.mark.parametrize("policy,terminal", [("fail", "failed"), ("skip", "cancelled")])
def test_runtime_abort_emits_one_receipt_and_rejects_retry(queue, policy, terminal):
    mid, add = queue
    tid = add("Gather evidence", title="Review changes", task_mode="review")["id"]
    task = add("Publish approved findings", depends_on=[tid], on_dep_fail=policy)
    child = task["id"]
    assert task["progress"] and f"#{tid}" in task["progress"]
    set_terminal(tid, "partial")
    assert subtasks.claim() is None and subtasks.claim() is None
    with pytest.raises(HTTPException) as exc:
        subtasks.retry_for_turn(child, mid)
    assert exc.value.status_code == 409 and f"#{tid}" in exc.value.detail and "partial" in exc.value.detail
    with storage.database() as db:
        saved = db.execute("SELECT * FROM subtasks WHERE id=?", (child,)).fetchone()
        assert saved["status"] == terminal and saved["attempt"] == task["attempt"]
        receipt, = db.execute("SELECT * FROM messages WHERE callback_subtask_id=?", (child,)).fetchall()
        assert saved["result_message_id"] == receipt["id"] and receipt["reply_to"] == mid
        assert "Review changes" in receipt["reply"] and receipt["decision"] is None
        emitted, = db.execute("SELECT * FROM delivery_outbox WHERE task_id=?", (child,)).fetchall()
        assert emitted["status"] == "emitted" and emitted["message_id"] == receipt["id"]
