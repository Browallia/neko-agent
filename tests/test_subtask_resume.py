import asyncio
import json

from backend.core import config, storage
from backend.agent import agent
from backend.runtime import subtasks
from backend.runtime.adapters import RuntimeEvent


def test_agent_retry_card_appears_on_current_reply(monkeypatch, tmp_path):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    storage.init()
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )

    with storage.database() as db:
        original = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('daily','调研','已派发','2026-01-01',0)"""
        ).lastrowid
        current = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('daily','继续调研','已重新启动后台调研任务','2026-01-02',0)"""
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode) VALUES(?, '调研', 'prompt', 'codex',
               'default', '2026-01-01', 'failed', 'callback')""",
            (original,),
        ).lastrowid
        previous_result = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('daily','','旧结果','2026-01-01',0)"""
        ).lastrowid
        db.execute(
            "UPDATE subtasks SET result_message_id=? WHERE id=?", (previous_result, tid)
        )

    ok, result, _, task = agent.execute_tool(
        "retry_subtask", {"subtask_id": tid}, {"id": current, "domain": "daily"}
    )
    assert ok and result["attempt"] == 2
    assert task["message_id"] == original
    assert task["anchor_message_id"] == current
    assert task["result_message_id"] is None

    with storage.database() as db:
        original_turn = storage.fetch_turn(db, original)
        current_turn = storage.fetch_turn(db, current)
    assert original_turn["subtasks"] == []
    assert original_turn["subtask_id"] is None
    assert original_turn["subtask_refs"] == [
        {"id": tid, "anchor_message_id": current, "title": "调研"}
    ]
    assert [s["id"] for s in current_turn["subtasks"]] == [tid]
    assert current_turn["subtask_id"] == tid
    assert current_turn["subtask_refs"] == []
    assert current_turn["reply"] == "已重新启动后台调研任务"

    events = subtasks.changes(0)
    retry_event = events[-1]
    assert retry_event["anchor_message_id"] == current
    assert retry_event["turn"]["id"] == current
    assert retry_event["origin_turn"]["subtask_refs"][0]["id"] == tid

    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))
    subtasks.finish(tid, 2, "done", result="完成")
    with storage.database() as db:
        result_id = db.execute(
            "SELECT result_message_id FROM subtasks WHERE id=?", (tid,)
        ).fetchone()[0]
        assert db.execute("SELECT reply_to FROM messages WHERE id=?", (result_id,)).fetchone()[0] == current
    assert subtasks.changes(retry_event["event_id"])[-1]["result_turn"]["id"] == result_id

    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='failed' WHERE id=?", (tid,))
    assert subtasks.retry(tid)["anchor_message_id"] == current


def test_native_session_saved_during_stream_and_reused_after_retry_recover(
    monkeypatch, tmp_path
):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    storage.init()
    storage.init()  # additive columns must remain safe on repeated startup
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )

    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('daily','request','','2026-01-01',0)"""
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status) VALUES(?, 'title', 'prompt', 'codex', 'default',
               '2026-01-01', 'running')""",
            (mid,),
        ).lastrowid
        db.execute(
            "INSERT INTO subtask_context VALUES(?,?)",
            (tid, json.dumps([{"role": "user", "content": "prompt"}])),
        )
        task = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())

    sid = "adba748a-80d0-4f1c-811a-a37c242f0780"
    sessions_seen = []

    class Adapter:
        async def stream(self, turn, cancel_event):
            sessions_seen.append(turn.session_id)
            assert turn.idle_timeout == config.SUBTASK_IDLE_TIMEOUT
            await turn.on_idle(60)
            with storage.database() as db:
                pulse = db.execute(
                    "SELECT progress,last_activity_at FROM subtasks WHERE id=?", (tid,)
                ).fetchone()
                assert "已等待 1 分钟" in pulse["progress"]
                assert pulse["last_activity_at"]
            yield RuntimeEvent("session", sid)
            with storage.database() as db:
                assert db.execute(
                    "SELECT native_session_id FROM subtasks WHERE id=?", (tid,)
                ).fetchone()[0] == sid
            yield RuntimeEvent("delta", "完成")
            yield RuntimeEvent("done")

    monkeypatch.setattr("backend.runtime.adapters.get_adapter", lambda name: Adapter())
    asyncio.run(subtasks.execute(task))
    assert sessions_seen == [""]

    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='failed' WHERE id=?", (tid,))
    retried = subtasks.retry(tid)
    assert retried["native_session_id"] == sid
    resumed = subtasks.claim()
    asyncio.run(subtasks.execute(resumed))
    assert sessions_seen == ["", sid]

    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))
    subtasks.recover()
    with storage.database() as db:
        recovered = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
    assert recovered["status"] == "queued"
    assert recovered["native_session_id"] == sid
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='failed' WHERE id=?", (tid,))
    assert subtasks.retry(tid, fresh=True)["native_session_id"] is None
