import json
from datetime import UTC, datetime, timedelta

import pytest

from backend.core import config, storage
from backend.knowledge import organizer, topics
from backend.runtime import aux_llm, subtasks


@pytest.fixture
def db_home(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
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


def test_history_backfill_resumes_over_forty_and_preserves_existing_links(db_home, monkeypatch):
    from backend.knowledge import topic_backfill

    now = datetime.now(UTC)
    stamp = (now - timedelta(days=16)).isoformat()
    with storage.database() as db:
        target = topics.write_topic(db, "work", {"title": "后台调度重构", "progress": "保留原进展"}, stamp)
        assigned = [turn(db, "后台调度重构已有工作", domain="work", archived=1, topic_id=target,
                         created_at=stamp) for _ in range(40)]
        skipped = turn(db, "你好", domain="work", archived=1, created_at=(now - timedelta(days=18)).isoformat())
        missing = [turn(db, f"后台调度重构记录 {n}", domain="work", archived=1,
                        tool_calls='[{"name":"get_subtask_result","ok":true}]', created_at=stamp)
                   for n in range(60)]
        lock = turn(db, "手动移出主题", domain="work", archived=1, topic_locked=1, created_at=stamp)
        secret = turn(db, "不要归类私人画像", domain="work", archived=1,
                      tool_calls='[{"name":"update_profile"}]', created_at=stamp)
        merged = turn(db, "合并到历史宿主", reply="", merged_into_id=assigned[0], created_at=stamp)
        last = turn(db, "后台调度重构后续工作", domain="work", archived=1, topic_id=target, created_at=stamp)

    slices = []

    def complete(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        candidates = payload["messages"]
        slices.append([r["id"] for r in candidates])
        for r in candidates:
            if r["id"] in missing:
                assert r["anchors"]["before"]["topic_id"] == target
                assert r["anchors"]["after"]["topic_id"] == target
        return {"topics": [{"id": target, "message_ids": [r["id"] for r in candidates if r["id"] in missing],
                            "progress": "不得覆盖原进展"}]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    first = topics.backfill_topics(now, days=30, max_batches=1)
    assert first["spaces"]["work"]["assigned"] == 24
    assert first["merged_assigned"] == 1
    with storage.database() as db:
        cursor = topic_backfill.setting(db, "nightly:30:topic:work")
        assert json.loads(cursor)[:2] == [missing[23], last]
    for expected in (25, 11, 0):
        assert topics.backfill_topics(now, days=30, max_batches=1)["spaces"]["work"]["assigned"] == expected
    seen = [mid for part in slices for mid in part if mid in missing]
    assert seen == missing
    assert all(mid not in {lock, secret, merged, last, *assigned} for part in slices for mid in part)
    with storage.database() as db:
        assert db.execute("SELECT COUNT(*) FROM messages WHERE topic_id=?", (target,)).fetchone()[0] == 102
        assert db.execute("SELECT COUNT(*) FROM space_topics").fetchone()[0] == 1
        assert db.execute("SELECT progress FROM space_topics WHERE id=?", (target,)).fetchone()[0] == "保留原进展"
        assert db.execute("SELECT COUNT(*) FROM messages WHERE id IN (?,?,?) AND topic_id IS NULL",
                          (skipped, lock, secret)).fetchone()[0] == 3


def test_history_domain_sweep_advances_past_abstentions_and_chains_topic_link(db_home, monkeypatch):
    now = datetime.now(UTC)
    stamp = (now - timedelta(minutes=5)).isoformat()
    with storage.database() as db:
        tid = topics.write_topic(db, "work", {"title": "产品界面设计稿"}, stamp)
        root = turn(db, "产品界面设计稿", domain="work", archived=1, topic_id=tid, created_at=stamp)
        abstain = [turn(db, f"一个孤立事项 {n}", created_at=stamp) for n in range(12)]
        mid = turn(db, "继续调整健康看板", domain="life", created_at=stamp)
        lock = turn(db, "手动锁定空间和主题", domain="life", domain_locked=1, topic_locked=1, created_at=stamp)
        after = turn(db, "更新界面布局", domain="work", archived=1, topic_id=tid, created_at=stamp)

    pages = []

    def complete(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        if "turns" not in payload:
            return {"topics": [{"id": tid, "message_ids": [mid, lock]}]}
        candidates = payload["turns"]
        pages.append([r["id"] for r in candidates])
        for item in candidates:
            assert item["neighbors"]["before"]["id"] == root
            assert item["neighbors"]["after"]["id"] == after
        return {"assignments": [{"id": mid, "domain": "work", "confidence": "high"}]}

    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "mock")])
    monkeypatch.setattr(aux_llm, "complete", complete)
    assert topics.backfill_topics(now, max_batches=1)["reclassified"] == []
    second = topics.backfill_topics(now, max_batches=1)
    assert [item["id"] for item in second["reclassified"]] == [mid]
    assert second["spaces"]["work"]["assigned"] == 1
    assert pages == [abstain, [mid]]
    with storage.database() as db:
        assert db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (mid,)).fetchone()[:] == ("work", tid)
        assert db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (lock,)).fetchone()[:] == ("life", None)


def test_daytime_scheduler_obeys_idle_threshold_cadence_and_batch_budget(db_home, monkeypatch):
    from backend.core import events
    from backend.knowledge import routines
    from backend.runtime import budget_guard

    now = datetime.now(UTC)
    stamp = (now - timedelta(minutes=5)).isoformat()
    with storage.database() as db:
        for n in range(29):
            turn(db, f"历史待挂主题 {n}", archived=1, domain="work", created_at=stamp)
    calls = []
    monkeypatch.setattr(aux_llm, "routes", lambda: pytest.fail("HTTP-only routes used"))
    monkeypatch.setattr(aux_llm, "internal_routes", lambda: [("mock", "mock")])

    def complete(messages, **kwargs):
        assert kwargs["internal"] and budget_guard.dreaming_budget.get() is not None
        calls.append(len(json.loads(messages[-1]["content"])["messages"]))
        return {"topics": []}

    monkeypatch.setattr(aux_llm, "complete", complete)
    # Other suites exercise detached workers; control both idle signals for this clock test.
    monkeypatch.setattr(events, "activity_reasons", lambda: ("active_request",))
    monkeypatch.setattr(organizer, "idle", lambda: True)
    routines._incremental_topics(now)
    assert calls == []
    monkeypatch.setattr(events, "activity_reasons", lambda: ())
    monkeypatch.setattr(organizer, "idle", lambda: False)
    routines._incremental_topics(now)
    assert calls == []
    monkeypatch.setattr(organizer, "idle", lambda: True)
    routines._incremental_topics(now)
    routines._incremental_topics(now + timedelta(minutes=60))
    routines._incremental_topics(now + timedelta(hours=2))  # Only four misses left, below the threshold.
    assert calls == [25]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages WHERE topic_id IS NULL").fetchone()[0] == 4


def test_cli_dry_run_is_read_only_on_temp_db_and_apply_is_explicit(db_home, monkeypatch, capsys):
    from backend.ops import topic_backfill

    path = db_home / "agent.sqlite3"
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(db_home))
    with storage.database() as db:
        mid = turn(db, "排查调度服务", domain="work", archived=1)
    before = path.read_bytes()
    arguments = ["--home", str(db_home), "--days", "30", "--batch-size", "2", "--max-batches", "1"]
    assert topic_backfill.main(arguments + ["--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["eligible_upper_bound"] == {"domain": 0, "topic": 1, "merged": 0}
    assert not (db_home / ".topic-backfill.lock").exists()
    assert path.read_bytes() == before

    monkeypatch.setattr(aux_llm, "routes", lambda: pytest.fail("HTTP-only routes used"))
    monkeypatch.setattr(aux_llm, "internal_routes", lambda: [("mock", "mock")])
    monkeypatch.setattr(aux_llm, "complete", lambda *a, **kw: {"topics": [{"title": "调度服务排查", "message_ids": [mid]}]})
    for assigned in (1, 0):
        assert topic_backfill.main(arguments + ["--apply"]) == 0
        assert json.loads(capsys.readouterr().out)["spaces"]["work"]["assigned"] == assigned


def test_pending_chat_and_aux_failure_are_deferred_without_losing_historical_repair(db_home, monkeypatch, caplog):
    with storage.database() as db:
        mid = turn(db, "部署检查清单", domain="work", archived=1, steer_status="running")
    calls = []

    def complete(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload)
        if "messages" in payload:
            return {"topics": [{"title": "部署检查清单", "message_ids": [mid]}]}
        assert kwargs["internal"] and "max_attempts" not in kwargs
        return {}

    monkeypatch.setattr(aux_llm, "complete", complete)
    organizer._organize(mid)
    assert calls == []
    with storage.database() as db:
        db.execute("UPDATE messages SET steer_status='done' WHERE id=?", (mid,))
    organizer._organize(mid)
    assert len(calls) == 1
    assert "辅助模型未返回摘要" in caplog.text
    with storage.database() as db:
        assert db.execute("SELECT topic_id FROM messages WHERE id=?", (mid,)).fetchone()[0] is None
    assert topics.backfill_topics()["spaces"]["work"]["assigned"] == 1
    assert topics.backfill_topics()["spaces"]["work"]["assigned"] == 0
