import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.core import delivery_gate as gate
from backend.core import storage
from backend.knowledge import routines
from backend.plugins import manager
from backend.plugins.event_bus import EventBus
from backend.plugins.sdk import DeliveryResult, NotificationMessage


@pytest.fixture
def db_root(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    monkeypatch.setattr(gate, "local_now", lambda: at(12))
    return tmp_path


def at(hour, minute=0, day=2):
    return datetime(2026, 1, day, hour, minute, tzinfo=UTC)


def candidate(i="1", **kwargs):
    return gate.Candidate(
        kwargs.pop("source_kind", "local_trigger"),
        i,
        kwargs.pop("category", "trigger"),
        kwargs.pop("title", f"标题 {i}"),
        **kwargs,
    )


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(23, 0, True), (2, 0, True), (7, 59, True), (8, 0, False)],
)
def test_quiet_boundaries(db_root, hour, minute, expected):
    result = gate.admit(candidate(), now=at(hour, minute))
    assert result.disposition == ("defer_morning" if expected else "push_now")
    if expected:
        with storage.database() as db:
            row = db.execute("SELECT * FROM delivery_deferred_items").fetchone()
            assert row["target_day"] == ("2026-01-03" if hour == 23 else "2026-01-02")


def test_dedup_has_exact_and_normalized_content_and_rolls_over(db_root):
    start = at(12)
    first = gate.admit(
        candidate(
            title="  Ａlpha  新闻 ", summary=" Hello \n World ", dedup_key="serial-a"
        ),
        now=start,
    )
    assert first.disposition == "push_now"
    assert (
        gate.admit(
            candidate("2", title="alpha 新闻", summary="hello world"), now=start
        ).reason
        == "dedup_24h"
    )
    assert (
        gate.admit(candidate("3", dedup_key="serial-a"), now=start).reason
        == "dedup_24h"
    )
    assert (
        gate.admit(
            candidate("3", dedup_key="serial-a"), now=start + timedelta(hours=24)
        ).disposition
        == "push_now"
    )


def test_quota_is_atomic_and_failure_refunds_exact_bucket(db_root):
    storage.set_settings(
        {
            "delivery_daily_preset": "custom",
            "delivery_daily_limit": 3,
            "delivery_urgent_reserve": 1,
        }
    )
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(
            pool.map(lambda i: gate.admit(candidate(str(i)), now=at(12)), range(10))
        )
    admitted = [d for d in results if d.disposition == "push_now"]
    assert len(admitted) == 3
    urgent = gate.admit(candidate("urgent", severity="urgent"), now=at(12))
    assert urgent.disposition == "push_now"
    assert (
        gate.admit(candidate("urgent-too", severity="urgent"), now=at(12)).reason
        == "daily_cap"
    )
    gate.settle(urgent, False)
    gate.settle(urgent, False)
    gate.settle(admitted[0], False)
    manual = candidate("manual", category="manual", hard_bypass=True)
    assert gate.admit(manual, now=at(2)).reason == "hard_bypass"
    approval = gate.from_channel(
        NotificationMessage("approval", ""), event="approval.required"
    )
    assert gate.admit(approval, now=at(2)).reason == "hard_bypass"
    with storage.database() as db:
        assert tuple(
            db.execute(
                "SELECT used_normal,used_urgent FROM delivery_daily_quota"
            ).fetchone()
        ) == (2, 0)


def test_online_feed_stale_and_hard_policy(db_root):
    now = at(12)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES ('chat','ok',?,0)",
            (now.isoformat(),),
        ).lastrowid
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES (?,'done')", (mid,))
        db.execute(
            "INSERT INTO decision_echoes(id,status,decision_quote,due_date,created_at) VALUES (44,'resolved','echo','2026-01-02',?)",
            (now.isoformat(),),
        )
    result = gate.admit(candidate(), now=now, web_online=True)
    assert (result.disposition, result.reason) == ("feed_silent", "user_active_in_web")
    with storage.database() as db:
        msg = storage.fetch_turn(db, result.message_id)
        assert (
            msg["system_record"]
            and msg["delivery_event"]["source_kind"] == "local_trigger"
        )
        assert (
            db.execute(
                f"SELECT id FROM messages WHERE {storage.CONTEXT_TURN_FILTER}"
            ).fetchall()[0][0]
            == mid
        )
        assert not db.execute("SELECT * FROM delivery_daily_quota").fetchall()
    for kind, sid in [
        ("todo", mid),
        ("echo", 44),
        ("decision", mid),
        ("custom_watch", 123),
    ]:
        assert gate.admit(
            candidate(source_kind=kind, subject_id=sid), now=now
        ).reason.startswith("silence_veto")
    assert (
        gate.admit(candidate("silent", notify_policy="silent_log"), now=now).disposition
        == "drop"
    )
    assert (
        gate.admit(
            candidate("expired", expires_at=now.timestamp()), now=now
        ).disposition
        == "drop"
    )


def test_digest_collapse_preview_atomic_publish_and_overflow(db_root, monkeypatch):
    morning = routines.create(routines.Schedule(kind="morning", at="08:00"))
    monkeypatch.setattr(
        routines.dreaming, "_collect_plugin_sections_sync", lambda **_: []
    )
    for index in range(10):
        gate.admit(candidate(str(index)), now=at(2))
    gate.admit(candidate("0", summary="latest", severity="warning"), now=at(2, 1))
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        preview = routines._publish_morning_message(db, at(7))
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM delivery_deferred_items WHERE status='queued'"
            ).fetchone()[0]
            == 10
        )
        section = storage.fetch_turn(db, preview)["morning_briefing"]["sections"][-1]
        assert (
            section["kind"] == "watch_digest"
            and section["schema_version"] == 2
            and len(section["overnight"]["items"]) == 5
            and section["overnight"]["overflow_count"] == 5
            and section["overnight"]["completed_count"] == 10
        )
        assert (
            section["overnight"]["items"][0]["occurrence_count"] == 2
            and section["overnight"]["items"][0]["summary"] == "latest"
        )
    published = routines.run(morning["id"], now=at(8))
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM delivery_deferred_items WHERE status='delivered' AND delivered_message_id=?",
                (published["message_id"],),
            ).fetchone()[0]
            == 10
        )
    gate.admit(candidate("post", notify_policy="morning_only"), now=at(10))
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT target_day FROM delivery_deferred_items WHERE status='queued'"
            ).fetchone()[0]
            == "2026-01-03"
        )


def test_channel_fail_skip_throw_and_bypass(db_root):
    storage.set_settings(
        {"delivery_quiet_start": "00:00", "delivery_quiet_end": "00:00"}
    )
    package = SimpleNamespace(id="fixture")
    received = []

    async def send(message):
        received.append(message)
        if message.title == "raise":
            raise RuntimeError("send failed")
        return DeliveryResult(
            message.title != "failed",
            "fixture",
            skipped_reason="quiet" if message.title == "skip" else "",
        )

    channel = SimpleNamespace(channel_id="fixture", send=send)
    bus = EventBus()

    async def scenario():
        for title in ("failed", "skip", "raise", "success"):
            msg = NotificationMessage(title, "", dedup_key=title)
            kwargs = dict(clock=lambda: 1000, reserve=bus.reserve, settle=bus.settle)
            if title == "raise":
                with pytest.raises(RuntimeError):
                    await bus.deliver(package, channel, msg, **kwargs)
            else:
                await bus.deliver(package, channel, msg, **kwargs)
        storage.set_settings(
            {"delivery_quiet_start": "00:00", "delivery_quiet_end": "23:59"}
        )

        async def approval_hook(event, data):
            return await bus.deliver(
                package,
                channel,
                NotificationMessage("urgent auth", "approve"),
                **kwargs,
            )

        package.timeout = 5
        package.manifest = {
            "hooks": [{"event": "approval.required", "handler": "approval_hook"}]
        }
        package.instance = SimpleNamespace(approval_hook=approval_hook)
        await bus.dispatch_hooks(
            package,
            "approval.required",
            {"approval_id": "123"},
            note_result=lambda *_: None,
        )
        assert received[-1].title == "urgent auth" and received[-1].bypass_quiet_hours
        denied = await bus.deliver(
            package,
            channel,
            NotificationMessage("later", ""),
            clock=lambda: 1000,
            reserve=bus.reserve,
            settle=bus.settle,
        )
        assert denied.skipped_reason == "gate:quiet_hours"
        package.failures = 4
        manager.PluginManager(db_root).note_result(
            package, denied.ok, denied.skipped_reason
        )
        assert package.failures == 4

    asyncio.run(scenario())
    with storage.database() as db:
        assert (
            db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT count(*) FROM delivery_gate_log WHERE delivery_state='failed'"
            ).fetchone()[0]
            == 3
        )
        assert (
            db.execute("SELECT count(*) FROM delivery_deferred_items").fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("event", [None, "briefing.morning", "approval.resolved"])
@pytest.mark.parametrize("category", ["approval", "manual"])
def test_message_category_does_not_grant_hard_bypass(db_root, event, category):
    msg = NotificationMessage("test", "", category=category, bypass_quiet_hours=True)
    decision = gate.admit(gate.from_channel(msg, event=event), now=at(2))
    assert (decision.disposition, decision.reason) == ("defer_morning", "quiet_hours")


def test_child_task_does_not_keep_approval_privileges_after_hook(db_root):
    storage.set_settings(
        {"delivery_quiet_start": "00:00", "delivery_quiet_end": "23:59"}
    )
    bus = EventBus()

    async def scenario():
        resumed = asyncio.Event()
        background = None

        async def deliver_later():
            await resumed.wait()
            return await bus.deliver(
                package,
                channel,
                NotificationMessage("background", "", category="approval"),
                clock=lambda: 1000,
                reserve=bus.reserve,
                settle=bus.settle,
            )

        async def approval_hook(event, data):
            nonlocal background
            background = asyncio.create_task(deliver_later())

        async def send(message):
            pytest.fail("The background task no longer has the approval hook context")

        package = SimpleNamespace(
            id="test",
            timeout=5,
            instance=SimpleNamespace(approval_hook=approval_hook),
            manifest={
                "hooks": [{"event": "approval.required", "handler": "approval_hook"}]
            },
        )
        channel = SimpleNamespace(channel_id="test", send=send)
        await bus.dispatch_hooks(
            package, "approval.required", {}, note_result=lambda *_: None
        )
        assert background is not None
        resumed.set()
        assert (
            await asyncio.wait_for(background, 5)
        ).skipped_reason == "gate:quiet_hours"

    asyncio.run(scenario())


def test_plugin_todo_category_does_not_bypass_web_suppression(db_root):
    with storage.database() as db:
        db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES ('chat','ok',?,0)",
            (at(12).isoformat(),),
        )
    msg = NotificationMessage("Plugin update", "", category="todo")
    decision = gate.admit(gate.from_channel(msg), web_online=True)
    assert decision.reason == "user_active_in_web"


def test_prepared_fanout_is_charged_once_and_never_trusts_metadata(
    db_root, monkeypatch
):
    storage.set_settings({"delivery_quiet_enabled": "false"})
    sent = []

    async def scenario():
        m = manager.PluginManager(db_root)
        monkeypatch.setattr(manager, "host", lambda: m)
        for pid in ("test1", "test2"):

            async def send(message, pid=pid):
                sent.append((pid, message))
                return DeliveryResult(True, pid)

            instance = SimpleNamespace(channel_id=pid, send=send)
            m.packages[pid] = SimpleNamespace(
                id=pid,
                instance=instance,
                failures=0,
                missing=lambda: False,
                manifest={"channels": [{"id": pid}]},
            )
        monkeypatch.setattr(m, "channel", lambda instance, _: instance)

        async def perform(package, instance, func, *args):
            return await func(*args)

        monkeypatch.setattr(m, "perform", perform)
        c = candidate()
        d = gate.admit(c)
        result = await gate.deliver_candidate(c, d)
        assert result.disposition == "push_now" and len(sent) == 2
        with storage.database() as db:
            assert (
                db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0]
                == 1
            )
        storage.set_settings(
            {
                "delivery_quiet_enabled": "true",
                "delivery_quiet_start": "00:00",
                "delivery_quiet_end": "23:59",
            }
        )
        # A plugin has no access to the trusted host argument even if it supplies the same integer.
        results = await m.notify_user(
            NotificationMessage("fake id", "", metadata={"_gate_decision_id": d.id})
        )
        assert all(r.skipped_reason == "gate:quiet_hours" for r in results)
        assert len(sent) == 2

    asyncio.run(scenario())


def test_digest_transaction_rollback_does_not_consume(db_root, monkeypatch):
    gate.admit(candidate(), now=at(2))
    with pytest.raises(RuntimeError), storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        routines._publish_morning_message(db, at(8), "2026-01-02")
        raise RuntimeError("force transaction rollback")
    with storage.database() as db:
        assert (
            db.execute("SELECT status FROM delivery_deferred_items").fetchone()[0]
            == "queued"
        )
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_restart_recovers_unsettled_quota_without_replaying_push(db_root):
    pending = gate.admit(candidate())
    assert pending.disposition == "push_now"
    gate.recover()
    gate.recover()
    with storage.database() as db:
        assert (
            db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0]
            == 0
        )
        assert (
            db.execute(
                "SELECT delivery_state FROM delivery_gate_log WHERE id=?", (pending.id,)
            ).fetchone()[0]
            == "interrupted"
        )
    assert gate.admit(candidate()).reason == "dedup_24h"


def _insert_briefing(db, *sections):
    return db.execute(
        "INSERT INTO messages(content,reply,created_at,morning_briefing,archived) VALUES ('','',?,?,0)",
        (at(8).isoformat(), json.dumps({"date": "2026-01-02", "sections": sections})),
    ).lastrowid


def _approval(db, sid, *, status="pending", expires=None):
    db.execute(
        """INSERT INTO approvals(id,scope_type,adapter,risk_level,category,tool_name,action_summary,
           rule_id,fingerprint,session_key,status,created_at,expires_at)
           VALUES (?,'main_chat','codex','L3','fixture','test','Review action','r','f','s',?,?,?)""",
        (sid, status, at(1).isoformat(), (expires or at(9)).isoformat()),
    )


@pytest.mark.parametrize("status", ["approved", "denied", "expired", "cancelled"])
def test_terminal_approval_and_clock_expiry_are_stale(db_root, status):
    with storage.database() as db:
        _approval(db, "active")
        _approval(db, "terminal", status=status)
        _approval(db, "just-expired", expires=at(8))
        assert not gate._stale(db, "approval", "active", now=at(8))
        for sid in ("terminal", "just-expired", "missing"):
            assert gate._stale(db, "approval", sid, now=at(8))


def _subtask_callback(db, *, status="done", write_callback=True):
    msg = db.execute(
        "INSERT INTO messages(content,reply,created_at,archived) VALUES ('work','',?,0)",
        (at(1).isoformat(),),
    ).lastrowid
    tid = db.execute(
        """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
           VALUES (?,'Review rollout','','codex','gpt',?,?)""",
        (msg, at(1).isoformat(), status),
    ).lastrowid
    if not write_callback:
        return tid, None
    mid = db.execute(
        "INSERT INTO messages(content,reply,created_at,callback_subtask_id,archived) VALUES ('','',?,?,0)",
        (at(2).isoformat(), tid),
    ).lastrowid
    db.execute("UPDATE subtasks SET result_message_id=? WHERE id=?", (mid, tid))
    return tid, mid


@pytest.mark.parametrize(("source", "web_online", "feed"), [
    ("callback", True, False),
    ("callback", False, False),
    ("missing_callback", True, True),
    ("inline_result", True, True),
    ("custom_watch", True, True),
    ("plugin", True, True),
])
def test_subtask_completion_reuses_existing_main_callback(db_root, source, web_online, feed):
    with storage.database() as db:
        tid, mid = _subtask_callback(db, write_callback=source != "missing_callback")
        db.execute("UPDATE messages SET created_at=? WHERE content='work'", (at(12).isoformat(),))
        if source == "inline_result":
            db.execute("UPDATE messages SET callback_subtask_id=NULL WHERE id=?", (mid,))
        before = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    message = NotificationMessage("Task completed", "Result ready")
    if source == "custom_watch":
        c = candidate(source_kind=source, subject_id=tid)
    elif source == "plugin":
        c = gate.from_channel(message, data={"subtask_id": tid})
    else:
        c = gate.from_channel(message, event="subtask.completed", data={"subtask_id": tid, "attempt": 1})
    decision = gate.admit(c, web_online=web_online)
    assert (decision.disposition, decision.reason) == (
        ("feed_silent", "user_active_in_web") if web_online else ("push_now", "admitted")
    )
    assert (decision.message_id is not None) == feed
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == before + feed
        assert tuple(db.execute(
            "SELECT disposition,reason,message_id FROM delivery_gate_log WHERE id=?", (decision.id,),
        ).fetchone()) == (decision.disposition, decision.reason, decision.message_id)


def test_async_subtask_decision_attachment_reconciles_assembly_and_history(db_root, monkeypatch):
    monkeypatch.setattr(gate, "local_now", lambda: at(8))
    with storage.database() as db:
        tid, mid = _subtask_callback(db)
    c = gate.from_channel(
        NotificationMessage("[Needs review] Review rollout (gpt-5)", "Plugin body"),
        event="subtask.completed",
        data={"subtask_id": tid, "attempt": 1, "title": "Review rollout",
              "needs_attention": True, "attention_reason": "Ready to ship?", "decision_message_id": mid},
    )
    assert gate.admit(c, now=at(2)).disposition == "defer_morning"
    with storage.database() as db:
        assert db.execute("SELECT decision FROM messages WHERE id=?", (mid,)).fetchone()[0] is None
        assert db.execute("SELECT status FROM delivery_deferred_items").fetchone()[0] == "queued"
        unreviewed, _, _ = gate.watch_digest(db, "2026-01-02", now=at(8))
        assert not unreviewed["actionable"]
        card = {"status": "pending", "questions": [{"prompt": "Ready?"}]}
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), mid))
        _approval(db, "pending")
        _approval(db, "expired", expires=at(3))
        for sid in ("pending", "expired"):
            gate.evaluate(db, candidate(sid, source_kind="approval", subject_id=sid, event_type="approval.required"),
                          now=at(2))
        section, live, stale = gate.watch_digest(db, "2026-01-02", now=at(8))
        assert len(live) == 2 and len(stale) == 1
        task_item = next(item for item in section["actionable"] if item["source_kind"] == "subtask")
        assert task_item["target"] == {"kind": "message", "message_id": mid, "subtask_id": tid}
        assert task_item["title"] == "Review rollout" and task_item["summary"] == "Ready to ship?"
        legacy = {"kind": "watch_digest", "items": [{"source_kind": "plugin", "title": "Old notice"}]}
        plugin = {"kind": "plugin_sections", "items": [{"plugin_id": "fixture", "section_id": "test", "title": "Plugin"}]}
        briefing = _insert_briefing(db, section, legacy, plugin)
        assert all(item["live_status"] == "open" for item in
                   storage.fetch_turn(db, briefing)["morning_briefing"]["sections"][0]["actionable"])

        card["status"] = "resolved"
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), mid))
        db.notify_decision(mid)
        assert ("briefing", None) in db.notifications
        assert gate.evaluate(db, c, now=at(2)).reason == "silence_veto:stale_or_resolved"
        db.execute("UPDATE approvals SET status='approved' WHERE id='pending'")
        v2, v1, plugin_snapshot = storage.fetch_turn(db, briefing)["morning_briefing"]["sections"]
        assert [item["live_status"] for item in v2["actionable"]] == ["resolved", "resolved"]
        assert v1 == legacy and plugin_snapshot == plugin
        assert json.loads(db.execute("SELECT morning_briefing FROM messages WHERE id=?", (briefing,)).fetchone()[0]
                          )["sections"][0]["actionable"][0]["live_status"] == "open"
        section, live, stale = gate.watch_digest(db, "2026-01-02", now=at(8))
        assert not section["actionable"] and not live and len(stale) == 3
        assert section["overnight"]["completed_count"] == 1


@pytest.mark.parametrize(("status", "attempt", "expired"), [
    ("cancelled", 1, False), ("failed", 2, False), ("failed", 1, True),
])
def test_stale_dependency_chain_is_dropped_without_briefing_notification(db_root, status, attempt, expired):
    with storage.database() as db:
        root, _ = _subtask_callback(db, status=status)
        db.execute("UPDATE subtasks SET attempt=? WHERE id=?", (attempt, root))
        c = gate.from_channel(
            NotificationMessage("Child", ""),
            event="subtask.failed",
            data={"subtask_id": root + 1, "is_cascade_abort": True, "root_subtask_id": root,
                  "dependency_abort": {"root_attempt": 1}},
        )
        if expired:
            c = replace(c, expires_at=at(2).timestamp())
        assert gate.evaluate(db, c, now=at(2)).reason == "silence_veto:stale_or_resolved"
        assert not db.execute("SELECT 1 FROM delivery_deferred_items").fetchone()
        assert ("briefing", None) not in db.notifications


def test_partial_completion_dependency_chain_waits_for_async_decision(db_root):
    with storage.database() as db:
        root, mid = _subtask_callback(db)
        db.execute("UPDATE subtasks SET runner_meta=? WHERE id=?",
                   (json.dumps({"closeout": {"status": "partial"}}), root))
    for child in (root + 1, root + 2):
        c = gate.from_channel(
            NotificationMessage("Child", ""),
            event="subtask.failed",
            data={"subtask_id": child, "is_cascade_abort": True, "root_subtask_id": root,
                  "dependency_abort": {"root_attempt": 1}},
        )
        assert gate.admit(c, now=at(2)).reason == "dependency_chain"
    with storage.database() as db:
        card = {"status": "pending", "questions": [{"prompt": "Ready?"}]}
        db.execute("UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), mid))
        section, live, stale = gate.watch_digest(db, "2026-01-02", now=at(8))
        item, = section["actionable"]
        assert len(live) == 1 and not stale
        assert item["affected_count"] == 2
        assert item["target"] == {"kind": "message", "message_id": mid, "subtask_id": root}
        db.execute("UPDATE messages SET filed=1 WHERE id=?", (mid,))
        assert gate.evaluate(db, c, now=at(2)).reason == "silence_veto:stale_or_resolved"
        gate.reconcile_briefing_digests(db, [section])
        assert item["live_status"] == "resolved"


def test_running_stall_remains_actionable_until_task_leaves_running(db_root):
    with storage.database() as db:
        tid, _ = _subtask_callback(db, status="running")
        c = gate.from_channel(NotificationMessage("Stalled", ""), event="subtask.stalled",
                              data={"subtask_id": tid, "attempt": 1})
        assert gate.evaluate(db, c, now=at(2)).disposition == "defer_morning"
        section, live, stale = gate.watch_digest(db, "2026-01-02", now=at(8))
        assert len(live) == 1 and not stale
        item, = section["actionable"]
        assert item["target"] == {"kind": "subtask", "subtask_id": tid}
        db.execute("UPDATE subtasks SET status='failed' WHERE id=?", (tid,))
        gate.reconcile_briefing_digests(db, [section])
        assert item["live_status"] == "resolved"


def test_briefing_title_collapses_spaces_after_removing_task_reference():
    assert gate.clean_briefing_title("修复 #766 早报回归") == "修复 早报回归"


def test_failed_attempt_stales_on_retry_cancel_and_cascade(db_root):
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES ('work','',?,0)",
                         (at(1).isoformat(),)).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
               VALUES (?,'Task','','codex','test',?,'failed')""",
            (mid, at(1).isoformat()),
        ).lastrowid
        opts = {"event_type": "subtask.failed", "subject_attempt": 1}
        assert not gate._stale(db, "subtask", tid, **opts)
        assert not gate._stale(db, "subtask", tid)
        db.execute("UPDATE subtasks SET runner_meta='{\"dependency_abort\":{\"root_subtask_id\":99}}' WHERE id=?", (tid,))
        assert gate._stale(db, "subtask", tid, **opts)
        db.execute("UPDATE subtasks SET runner_meta=NULL,status='cancelled' WHERE id=?", (tid,))
        assert gate._stale(db, "subtask", tid, **opts)
        for status in ("queued", "running", "done", "failed"):
            db.execute("UPDATE subtasks SET attempt=2,status=? WHERE id=?", (status, tid))
            assert gate._stale(db, "subtask", tid, **opts)
        assert not gate._stale(db, "subtask", tid, event_type="subtask.failed", subject_attempt=2)


@pytest.mark.real_storage_init
def test_deferred_migration_preserves_existing_queue_and_can_repeat(db_root):
    gate.admit(candidate(), now=at(2))
    with storage.database() as db:
        for column in ("event_type", "subject_attempt", "root_subtask_id", "meta_json"):
            db.execute(f"ALTER TABLE delivery_deferred_items DROP COLUMN {column}")
    storage.init()
    storage.init()
    with storage.database() as db:
        row = db.execute("SELECT event_type,subject_attempt,root_subtask_id,meta_json FROM delivery_deferred_items").fetchone()
        assert tuple(row) == ("", None, None, "{}")
        section, live, stale = gate.watch_digest(db, "2026-01-02", now=at(8))
        assert len(live) == 1 and not stale
        assert section["overnight"]["items"][0]["title"] == "标题 1"


@pytest.mark.real_storage_init
def test_daily_push_defaults_and_explicit_overrides(db_root):
    settings = storage.get_settings()
    assert gate.daily_limit(settings) == 30
    assert gate.daily_limit({"delivery_daily_preset": "relaxed"}) == 60
    assert gate.daily_limit({"delivery_daily_preset": "strict"}) == 5
    assert settings["delivery_urgent_reserve"] == "9"
    storage.set_settings(
        {
            "delivery_daily_preset": "custom",
            "delivery_daily_limit": 10,
            "delivery_urgent_reserve": 3,
        }
    )
    storage.init()
    settings = storage.get_settings()
    assert gate.daily_limit(settings) == 10
    assert settings["delivery_urgent_reserve"] == "3"
