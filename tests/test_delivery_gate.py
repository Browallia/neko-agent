import asyncio
from concurrent.futures import ThreadPoolExecutor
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
def db_root(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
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
            and len(section["items"]) == 8
            and section["overflow_count"] == 2
        )
        assert (
            section["items"][0]["occurrence_count"] == 2
            and section["items"][0]["summary"] == "latest"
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
