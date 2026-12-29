import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_semantic_routing import client, env_home  # noqa: F401

from backend.core import storage
from backend.knowledge import dreaming, loose_ends, routines, topics
from backend.runtime import aux_llm, budget_guard

NOW = datetime(2026, 12, 20, 8, tzinfo=UTC)


def _add(content, *, age=timedelta(days=3), reply="好的", **fields):
    values = {"content": content, "reply": reply, "archived": 0, "created_at": (NOW - age).isoformat(), **fields}
    with storage.database() as db:
        return db.execute(
            f"INSERT INTO messages({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()),
        ).lastrowid


def _topic(status, age):
    stamp = (NOW - age).isoformat()
    with storage.database() as db:
        return db.execute(
            """INSERT INTO space_topics(space_slug,slug,title,status,created_at,updated_at,last_activity_at)
               VALUES('daily',?,?,?, ?,?,?)""", (status + stamp, "项目跟进", status, stamp, stamp, stamp),
        ).lastrowid


def _draft(mid, title, quote):
    return {"source_message_id": mid, "title": title, "quote": quote, "reason": "还没有后续"}


def _review(monkeypatch, *items):
    calls = []

    def respond(messages, **kwargs):
        assert kwargs == {"structured": True, "timeout": 30}
        calls.append(json.loads(messages[1]["content"]))
        return {"items": items if isinstance(items, list) else list(items)}

    monkeypatch.setattr(aux_llm, "complete", respond)
    return calls


def _rows():
    with storage.database() as db:
        return [dict(row) for row in db.execute("SELECT * FROM loose_ends ORDER BY id")]


def test_preflight_time_privacy_tracked_sources_and_later_context(env_home, monkeypatch):  # noqa: F811
    active = _topic("active", timedelta(hours=35))
    stalled = _topic("active", timedelta(days=4))
    closed = _topic("done", timedelta(days=4))
    a = _add("这周找时间把体检约一下", age=timedelta(days=7))
    b = _add("我准备整理部门周报", age=timedelta(hours=6), domain="daily")
    c = _add("我准备联系供应商确认合同", topic_id=stalled, domain="daily", age=timedelta(days=4))
    _add("这周再决定", topic_id=stalled, domain="daily", age=timedelta(days=3))
    _add("我准备写总结", age=timedelta(days=7, seconds=5))
    _add("我准备写总结", age=timedelta(hours=5, minutes=59))
    _add("我准备写总结", topic_id=active, domain="daily")
    _add("我准备写总结", topic_id=closed, domain="daily")
    _add("我准备写总结", filed=1)
    _add("我准备写总结", capture_source="drop")  # A legacy capture may be unfiled now.
    _add("我准备写总结", system_record=1)
    _add("我准备写总结", steer_status="done", context_kind="cancelled", reply="Cancelled.")
    _add("我准备写总结", merged_into_id=a)
    _add("我准备写总结", decision='{"status":"pending"}')
    _add("我准备写总结", tool_calls='[{"name":"update_profile"}]')
    _add("我准备写总结", reply="neko_dev_" + "d77x" * 8)
    _add("我准备写总结，已完成了")
    addressed = _add("我准备写总结")
    _add("已经完成了，谢谢", reply_to=addressed, age=timedelta(days=2))
    _add("我不准备写总结")
    _add("明天整理一下吗？")
    _add("你好", reply="我准备写总结")  # Assistant intent is not evidence.
    task = _add("我准备写总结")
    report_item = _add("我准备整理发票")
    _add("后来没有拿到模板", age=timedelta(hours=4), domain="daily")
    with storage.database() as db:
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (task,))
    calls = _review(monkeypatch, _draft(a, "预约体检", "体检约一下"), _draft(b, "整理周报", "整理部门周报"),
                    _draft(c, "确认供应商合同", "确认合同"))
    assert loose_ends.scan(NOW, {"topics": [{"next_action_items": [{"source_message_id": report_item, "text": "整理发票"}]}]}) == 3
    assert len(calls) == 1
    supplied = {row["source_message_id"]: row for row in calls[0]["candidates"]}
    assert set(supplied) == {a, b, c}
    assert supplied[c]["later_turns"][0]["content"] == "这周再决定"
    assert supplied[b]["later_turns"][0]["content"] == "后来没有拿到模板"
    assert loose_ends.scan(NOW, {}) == 0 and len(calls) == 1
    assert {row["source_message_id"] for row in _rows()} == {a, b, c}


def test_unsupported_model_and_empty_candidates_do_not_guess(env_home, monkeypatch):  # noqa: F811
    complete = aux_llm.complete
    calls = _review(monkeypatch)
    assert loose_ends.scan(NOW, {}) == 0 and not calls
    _add("I need to book a dentist appointment")
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(aux_llm, "complete", complete)
    assert loose_ends.scan(NOW, {}) == 0 and not _rows()


def test_evidence_validation_and_cross_source_dedup(env_home, monkeypatch):  # noqa: F811
    a = _add("我明天准备预约全身体检")
    b = _add("我准备预约全身体检")
    c = _add("我准备给学校回邮件")
    d = _add("我计划整理报销票据")
    e = _add("下周整理采购账单")
    todo = _add("整理报销票据", filed=1)
    with storage.database() as db:
        db.execute("INSERT INTO tasks(source_msg_id,status,summary) VALUES(?,'todo','整理报销票据')", (todo,))
    _review(monkeypatch,
            _draft(a, "预约全身体检", "明天肯定去体检"), _draft(65432, "无来源", "预约全身体检"),
            _draft(a, "预约全身体检", "预约全身体检"), _draft(b, "预约全身体检！", "预约全身体检"),
            _draft(c, "给学校回邮件", "给学校回邮件"), _draft(d, "整理报销票据", "整理报销票据"),
            _draft(e, "整理采购账单", "整理采购账单"))
    report = {"topics": [{"next_actions": ["整理采购账单"]}]}
    assert loose_ends.scan(NOW, report) == 2
    item_a, item_c = _rows()
    loose_ends.transition(item_a["id"], "dismiss", NOW)
    loose_ends.transition(item_c["id"], "done", NOW)
    _review(monkeypatch, _draft(b, "预约全身体检", "预约全身体检"))
    assert loose_ends.scan(NOW + timedelta(days=1), {}) == 0


def test_concurrent_todo_and_morning_snapshot_hydration(client, monkeypatch):  # noqa: F811
    mid = _add("我准备交一下孩子的校服费用", domain="life")
    _review(monkeypatch, _draft(mid, "交校服费", "交一下孩子的校服费用"))
    assert loose_ends.scan(NOW, {}) == 1
    item, = _rows()
    with storage.database() as db:
        assert dreaming.morning_sections(db, NOW)[0]["loose_ends"][0]["source_message_id"] == mid
    assert _rows()[0]["shown_count"] == 0  # Reads don't spend a reminder.
    with storage.database() as db:
        first = routines._publish_morning_message(db, NOW)
        routines._publish_morning_message(db, NOW + timedelta(hours=2))
        dreaming.save_daily_briefing_snapshot(db, NOW)
    assert _rows()[0]["shown_count"] == 1
    url = f"/api/loose-ends/{item['id']}/action"
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: client.post(url, json={"action": "todo"}), range(8)))
    assert all(res.status_code == 200 for res in results)
    todo_id, = {res.json()["item"]["todo_message_id"] for res in results}
    with storage.database() as db:
        task, = db.execute("SELECT * FROM tasks").fetchall()
        assert task["source_msg_id"] == todo_id and task["summary"] == "交校服费"
        assert storage.fetch_turn(db, todo_id)["filed"] == 1
    turn = client.get(f"/api/messages/{first}").json()
    live, = next(s for s in turn["morning_briefing"]["sections"] if s["kind"] == "loose_ends")["items"]
    assert (live["status"], live["todo_message_id"], live["source_message_id"]) == ("converted_todo", todo_id, mid)
    history = client.get("/api/briefing", params={"date": NOW.date().isoformat()}).json()
    assert history["morning_briefing"]["loose_ends"][0]["status"] == "converted_todo"
    with storage.database() as db:
        db.execute("DELETE FROM search WHERE rowid=?", (mid,))
        db.execute("DELETE FROM messages WHERE id=?", (mid,))
        assert not any(s["kind"] == "loose_ends" for s in storage.fetch_turn(db, first)["morning_briefing"]["sections"])


def test_continue_is_draft_only_done_dismiss_reopen_and_expiry(client, monkeypatch):  # noqa: F811
    mid_a = _add("这周找时间联系牙医")
    mid_b = _add("我准备整理家里的相册")
    _review(monkeypatch, _draft(mid_a, "联系牙医", "联系牙医"), _draft(mid_b, "整理家中相册", "整理家里的相册"))
    assert loose_ends.scan(NOW, {}) == 2
    a, b = _rows()
    url = f"/api/loose-ends/{a['id']}/action"
    cont = client.post(url, json={"action": "continue"}).json()
    assert cont["quote"] == {"reply_to": mid_a, "quoted_role": "user", "quoted_text": "联系牙医"}
    assert cont["draft"] and cont["item"]["status"] == "continued"
    assert client.post(url, json={"action": "continue"}).json() == cont
    assert client.post(url, json={"action": "todo"}).status_code == 409
    assert client.post(url, json={"action": "send"}).status_code == 422
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    for action, target in [("done", "done"), ("reopen", "open"), ("dismiss", "dismissed"), ("reopen", "open")]:
        assert loose_ends.transition(b["id"], action, NOW)["item"]["status"] == target
    for day in (NOW, NOW, NOW + timedelta(days=1)):
        with storage.database() as db:
            routines._publish_morning_message(db, day)
    assert _rows()[1]["shown_count"] == 2
    later = NOW + timedelta(days=2)
    with storage.database() as db:
        assert not dreaming.morning_sections(db, later)[0]["loose_ends"]
    assert loose_ends.scan(later, {}) == 0 and _rows()[1]["status"] == "expired"


def test_rechecks_concurrent_completion_and_self_heals(env_home, monkeypatch):  # noqa: F811
    mid = _add("下周处理供应商付款")

    def complete(*args, **kwargs):
        with storage.database() as db:
            db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))
        return {"items": [_draft(mid, "供应商付款", "处理供应商付款")]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert loose_ends.scan(NOW, {}) == 0
    with storage.database() as db:
        db.execute("DELETE FROM tasks WHERE source_msg_id=?", (mid,))
    _review(monkeypatch, _draft(mid, "供应商付款", "处理供应商付款"))
    assert loose_ends.scan(NOW, {}) == 1
    with storage.database() as db:
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))
        assert loose_ends.morning_items(db, NOW, []) == []
    loose_ends.scan(NOW, {})
    assert _rows()[0]["status"] == "done"


def test_dreaming_calls_radar_once_and_isolates_errors_or_pause(env_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(topics, "backfill_topics", lambda *args, **kw: {"reclassified": []})
    monkeypatch.setattr(topics, "reconcile_open_topics", lambda **kw: None)
    for name in ("discover_spaces", "review_shared_memory", "discover_skills", "verify_lint", "curate_wiki", "extract_wiki_relations"):
        monkeypatch.setattr(dreaming, name, lambda *args, **kw: None)
    monkeypatch.setattr(dreaming, "_collect_plugin_dreaming_facts_sync", lambda *args: [])
    monkeypatch.setattr(dreaming, "build_dream_report", lambda *args, **kw: {"headline": "original"})
    calls = []

    def scan(now, report):
        calls.append((now, report.copy()))
        raise RuntimeError("isolated")

    monkeypatch.setattr(loose_ends, "scan", scan)
    assert routines._dream_with_budget(NOW, "02:30", True, None)[1] == "original"
    assert len(calls) == 1 and calls[0][0] == NOW
    assert calls[0][1]["headline"] == "original"
    assert calls[0][1]["wiki_audit"]["documents"] == 0
    assert routines._dream_with_budget(NOW, "02:30", True, SimpleNamespace(paused=True))[1] == "original"
    assert len(calls) == 1


@pytest.mark.parametrize("cloud_block", ["token_cap", "fallback_disabled"])
def test_scan_uses_local_route_when_budget_blocks_first_cloud_route(env_home, monkeypatch, cloud_block):  # noqa: F811
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)
    storage.set_settings({"budget_preset": "custom", "budget_dreaming_tokens": 100, "budget_dreaming_calls": 4,
                          "budget_dreaming_cloud_fallback": "false"})
    mid = _add("明天准备预约体检")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("deepseek", "chat"), ("ollama", "local")])
    called = []

    async def invoke(provider, model, messages, structured, **kwargs):
        called.append((provider, model, kwargs["require_local"]))
        return json.dumps({"items": [_draft(mid, "预约体检", "预约体检")]}), 30, {}

    monkeypatch.setattr(aux_llm, "_invoke", invoke)
    with budget_guard.dreaming_run() as budget:
        if cloud_block == "token_cap":
            with storage.database() as db:
                budget_guard.record(db, "dreaming", "deepseek", "metered_api", execution=budget.key, calls=1, reported=100)
        else:
            budget.local_unavailable = True
        assert loose_ends.scan(NOW, {}) == 1
        assert not budget.paused
        assert budget.cloud_limit_hit == (cloud_block == "token_cap")
    assert called == [("ollama", "local", True)]
    item, = _rows()
    assert item["source_message_id"] == mid


def test_naive_local_and_offset_timestamps_use_same_scan_window(env_home, monkeypatch):  # noqa: F811
    now = NOW.astimezone(timezone(timedelta(hours=8)))
    start = (now - timedelta(days=7)).astimezone().replace(tzinfo=None)
    end = now - timedelta(hours=6)
    local = _add("我准备预约年度体检", created_at=start.isoformat(sep=" "))
    offset = _add("我准备整理采购发票", created_at=end.isoformat())
    _add("我准备联系医生", created_at=(start - timedelta(seconds=1)).isoformat(sep=" "))
    _add("我准备写邮件", created_at=(end + timedelta(seconds=1)).isoformat())
    calls = _review(monkeypatch, _draft(local, "年度体检", "预约年度体检"), _draft(offset, "采购发票", "整理采购发票"))
    assert loose_ends.scan(now, {}) == 2
    assert {row["source_message_id"] for row in calls[0]["candidates"]} == {local, offset}


def test_old_dismissed_and_expired_items_purged_even_with_full_open_pool(client, monkeypatch):  # noqa: F811
    from backend.api import loose_ends as api

    titles = ["预约医生", "整理发票", "联系厂商", "整理账单", "写年度总结", "买生活用品"]
    drafts = [_draft(_add(f"我准备{title}"), title, title) for title in titles]
    _review(monkeypatch, *drafts[:3])
    assert loose_ends.scan(NOW, {}) == 3
    old_dismissed, old_expired, recent = _rows()
    loose_ends.transition(old_dismissed["id"], "dismiss", NOW - timedelta(days=91))
    loose_ends.transition(recent["id"], "dismiss", NOW - timedelta(days=89))
    with storage.database() as db:
        db.execute("UPDATE loose_ends SET status='expired',resolved_at=? WHERE id=?",
                   ((NOW - timedelta(days=91)).isoformat(), old_expired["id"]))
    calls = _review(monkeypatch, *drafts[3:])
    assert loose_ends.scan(NOW, {}) == 3
    assert loose_ends.scan(NOW, {}) == 0 and len(calls) == 1
    assert not {old_dismissed["id"], old_expired["id"]} & {item["id"] for item in _rows()}
    monkeypatch.setattr(api, "datetime", SimpleNamespace(now=lambda: NOW))
    response = client.post(f"/api/loose-ends/{recent['id']}/action", json={"action": "reopen"})
    assert response.status_code == 409
    assert [(item["id"], item["status"]) for item in _rows() if item["status"] != "open"] == [(recent["id"], "dismissed")]
