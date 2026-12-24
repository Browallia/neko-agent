import json
from datetime import UTC, datetime, timedelta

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
        return {"domain": "work", "domain_confidence": "high", "archived": True, "new_topic": {"title": "缓存服务改造"}}

    monkeypatch.setattr(aux_llm, "complete", complete)
    monkeypatch.setattr(organizer, "submit", lambda item: organizer._organize(item["id"]))
    organizer._organize(mid)
    assert not calls
    if status == "api_cancel":
        subtasks.cancel(tid)
    else:
        subtasks.finish(tid, 1, status, result="完成缓存服务改造" if status == "done" else None,
                        error=None if status == "done" else "执行中止", auto_fallback=False)
    assert len(calls) == 1
    assert calls[0]["subtasks"][0]["status"] == ("cancelled" if status == "api_cancel" else status)
    with storage.database() as db:
        host = db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (mid,)).fetchone()
        assert host["domain"] == "work" and host["topic_id"]
        inherited = db.execute("SELECT domain,topic_id,archived FROM messages WHERE id=?", (merged,)).fetchone()
        assert tuple(inherited) == (*host, 1)
        assert db.execute("SELECT domain FROM messages WHERE id=?", (locked,)).fetchone()[0] == "daily"
        if cb := db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]:
            assert db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (cb,)).fetchone()[:] == host[:]


@pytest.mark.parametrize(("signal", "text"), [
    ("recent_turns", "继续吧"),
    ("quote", "重试一下"),
    ("decision_source", "选择：第二项"),
    ("continuation", "【自动续跑 #1】\n继续检查"),
    ("recent_turns", "调整设计稿里的健康看板"),
])
def test_realtime_inherits_context_and_can_correct_weak_space_hint(db_home, monkeypatch, signal, text):
    now = datetime.now(UTC)
    with storage.database() as db:
        tid = topics.write_topic(db, "work", {"title": "应用视觉重构"}, now.isoformat())
        stamp = now if signal == "recent_turns" else now - timedelta(days=2)
        anchor = turn(db, "修改应用的设计稿", domain="work", archived=1, topic_id=tid, created_at=stamp.isoformat())
        turn(db, "不要发送我的私人资料", tool_calls='[{"name":"update_profile"}]')
        mid = turn(db, text, domain="life", reply_to=anchor if signal == "quote" else None)
        if signal == "decision_source":
            db.execute("UPDATE messages SET decision=? WHERE id=?", (
                json.dumps({"status": "resolved", "resolution": {"reply_message_id": mid}}), anchor,
            ))
        if signal == "continuation":
            sub = db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
                   VALUES(?,'设计测试','检查稿件','codex','default',?,'done')""", (anchor, stamp.isoformat()),
            ).lastrowid
            db.execute(
                """INSERT INTO continuation_plans(source_message_id,root_message_id,wait_for_subtask_ids,
                     trigger_mode,next_instruction,created_at,updated_at,message_id)
                   VALUES(?,?,?,'all_done','继续检查',?,?,?)""", (anchor, anchor, json.dumps([sub]), stamp.isoformat(), now.isoformat(), mid),
            )

    calls = []

    def complete(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        assert "不要发送我的私人资料" not in str(payload)
        assert (payload["space_hint"], payload["space_fixed"]) == ("life", False)
        ref = payload["context"][signal]
        if isinstance(ref, list):
            ref = ref[0]
        assert (ref["id"], ref["domain"], ref["topic_id"]) == (anchor, "work", tid)
        assert any(t["id"] == tid for t in payload["space_topics"])
        return {"domain": "work", "archived": True, "domain_confidence": "high", "topic_id": tid}

    monkeypatch.setattr(aux_llm, "complete", complete)
    organizer._organize(mid)
    assert len(calls) == 1
    with storage.database() as db:
        assert db.execute("SELECT domain,topic_id,archived FROM messages WHERE id=?", (mid,)).fetchone()[:] == ("work", tid, 1)


def test_online_save_does_not_assign_keyword_collision(db_home, monkeypatch):
    from backend import app

    monkeypatch.setattr(app, "offline", lambda _: False)
    saved, _ = app.save("调整应用设计稿里的健康看板", "codex", [], None, None)
    assert saved["domain"] is None
    reminder, _ = app.save("提醒我明天取件", "codex", [], None, None)
    assert reminder["domain"] == "daily"
