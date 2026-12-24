import json
from datetime import UTC, datetime

import pytest

from backend.core import config, storage
from backend.knowledge import organizer, topics
from backend.runtime import aux_llm, subtasks


@pytest.fixture
def db_home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    return tmp_path


def turn(db, content, **values):
    fields = dict(content=content, reply="已记录", created_at=datetime.now(UTC).isoformat(), archived=0) | values
    return db.execute(
        f"INSERT INTO messages({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
        tuple(fields.values()),
    ).lastrowid


@pytest.mark.parametrize(("calls", "private"), [
    ([{"name": "present_options"}], False),
    ('[{"name":"present_options"}]', False),
    (None, False),
    ("[broken", True),
    (42, True),
    ("null", True),
    ([{"name": "update_profile"}], True),
    ([{"name": "manage_profile", "arguments": {"scope": "behavior"}}], False),
    ([{"name": "manage_profile", "arguments": []}], True),
])
def test_private_turn(calls, private):
    assert topics.private_turn({"tool_calls": calls}) is private
    with pytest.raises(KeyError):
        topics.private_turn({})


@pytest.mark.parametrize("status", ["done", "failed", "cancelled", "api_cancel"])
def test_terminal_subtask_and_steer_close_both_classification_gaps(db_home, monkeypatch, status):
    with storage.database() as db:
        mid = turn(db, "重构缓存服务", tool_calls='[{"name":"dispatch_subtask","ok":true}]')
        merged = turn(db, "保留缓存降级方案", reply="", merged_into_id=mid, steer_status="merged")
        locked = turn(db, "手动归类", reply="", merged_into_id=mid, domain="daily", domain_locked=1)
        tid = db.execute(
            """INSERT INTO subtasks(message_id, anchor_message_id, title, prompt, target_provider,
                       target_model, created_at, status, delivery_mode)
               VALUES (?, ?, '缓存服务改造', '为降级逻辑编写测试', 'codex', 'default', ?, 'running', 'callback')""",
            (mid, mid, subtasks.now()),
        ).lastrowid

    calls = []

    def complete(messages, **kwargs):
        calls.append(json.loads(messages[-1]["content"]))
        return {"domain": "work", "confidence": "high", "new_topic": {"title": "缓存服务改造"}}

    monkeypatch.setattr(aux_llm, "complete", complete)
    monkeypatch.setattr(organizer, "submit", lambda item: organizer._organize(item["id"]))
    organizer._organize(mid)
    assert not calls
    if status == "api_cancel":
        subtasks.cancel(tid)
    else:
        subtasks.finish(tid, 1, status, result="完成缓存服务改造" if status == "done" else None,
                        error=None if status == "done" else "执行中止", auto_fallback=False)
    with storage.database() as db:
        host = db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (mid,)).fetchone()
        assert host["domain"] == "work" and host["topic_id"]
        inherited = db.execute("SELECT domain,topic_id,archived FROM messages WHERE id=?", (merged,)).fetchone()
        assert tuple(inherited) == (*host, 1)
        assert db.execute("SELECT domain FROM messages WHERE id=?", (locked,)).fetchone()[0] == "daily"
        if cb := db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]:
            assert db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (cb,)).fetchone()[:] == host[:]
