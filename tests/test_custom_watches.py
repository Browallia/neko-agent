import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend.core import delivery_gate, storage
from backend.knowledge import routines, watches
from backend.runtime import aux_llm, budget_guard, web_tools


@pytest.fixture
def db_root(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    monkeypatch.setattr(
        watches, "now_local", lambda: datetime(2026, 1, 2, 12, tzinfo=UTC)
    )
    return tmp_path


def spec(**patch):
    return {
        "name": "检查新闻",
        "instruction": "只有重要变化时才提示",
        "gate_config": {"url": "https://example.org/"},
        **patch,
    }


def create(**patch):
    return routines.create(
        routines.Schedule(kind="custom_watch", at="12:30", watch=spec(**patch))
    )["id"]


def last(sid):
    return dict(routines.watch_runs(sid)[0])


def state(sid):
    return next(job["watch"] for job in routines.schedules() if job["id"] == sid)


def test_upgrade_keeps_system_unique_and_legacy_data(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    with storage.database() as db:
        db.execute("""CREATE TABLE schedules(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,at TEXT NOT NULL,
                   enabled INTEGER DEFAULT 1,last_run TEXT,result TEXT,UNIQUE(kind,at))""")
        db.execute(
            "INSERT INTO schedules VALUES (77,'dreaming','03:00',0,'2026-01-01T03:10:00','ok')"
        )
    storage.init()
    legacy = dict(routines.schedules()[0])
    assert (
        legacy["id"],
        legacy["enabled"],
        legacy["result"],
        legacy["last_scheduled_day"],
    ) == (77, 0, "ok", "2026-01-01")
    ids = [create(), create()]
    assert ids[0] != ids[1]
    for item in (
        routines.Schedule(kind="dreaming", at="03:00"),
        routines.Schedule(kind="morning", at="08:30"),
        routines.Schedule(kind="weekly_briefing", at="08:45", weekday=1),
    ):
        if item.kind != "dreaming":
            routines.create(item)
        with pytest.raises(HTTPException) as exc:
            routines.create(item)
        assert exc.value.status_code == 409
    storage.init()  # Idempotence across process restarts, including watch FKs.
    assert state(ids[1])["name"] == "检查新闻"
    routines.delete_schedule(ids[0])
    with storage.database() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute(
            "SELECT 1 FROM watch_specs WHERE schedule_id=?", (ids[0],)
        ).fetchone()


def test_baseline_304_noise_hash_veto_and_delivery(db_root, monkeypatch):
    calls = []
    count = 0
    seen = []

    async def pin(url):
        return url, {"Host": url.host}, {}

    async def serve(request):
        nonlocal count
        count += 1
        seen.append(request.headers.get("If-None-Match"))
        if count in (2, 5):
            return httpx.Response(304)
        script = (
            f"<script>counter={count}</script><nav>Noisy {count}</nav><!-- {count} -->"
        )
        value = {
            1: "Original",
            3: "Original",
            4: "Original at 12:31",
            6: "New release",
        }[count]
        return httpx.Response(
            200,
            text=f'<html>{script}<main id="news"><p>{value}</p></main></html>',
            headers={"ETag": f'"{count}"', "Content-Type": "text/html"},
        )

    async def model(route, messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return json.dumps(
                {"meaningful_change": False, "veto_reason": "只有时间变化"}
            ), 55
        return json.dumps(
            {"meaningful_change": True, "title": "New release", "summary": "Released"}
        ), 66

    monkeypatch.setattr(web_tools, "_pinned_url", pin)
    monkeypatch.setattr(
        watches,
        "WebTools",
        lambda settings: web_tools.WebTools(
            settings, transport=httpx.MockTransport(serve)
        ),
    )
    monkeypatch.setattr(aux_llm, "untrusted_route", lambda: ("local", "test"))
    monkeypatch.setattr(aux_llm, "infer_once", model)
    sid = create(
        gate_type="web_selector",
        gate_config={"url": "https://example.org/", "selector": "#news"},
        notify_policy="feed_only",
    )
    results = [asyncio.run(watches.run(sid, manual=True)) for _ in range(6)]
    assert [r["result"] for r in results] == [
        "baseline_init",
        "gate_304",
        "gate_unchanged",
        "llm_vetoed",
        "gate_304",
        "changed_feed",
    ]
    assert seen == [None, '"1"', '"1"', '"3"', '"4"', '"4"']
    assert (
        len(calls) == 2
        and '<external_watch_data untrusted="true">' in calls[0][1]["content"]
    )
    with storage.database() as db:
        assert [
            r["tokens_used"]
            for r in db.execute("SELECT tokens_used FROM watch_runs ORDER BY id")
        ] == [0, 0, 0, 55, 0, 66]
        assert tuple(
            db.execute(
                "SELECT sum(calls),sum(tokens) FROM budget_ledger WHERE scope='watch'"
            ).fetchone()
        ) == (2, 121)
        msg = storage.fetch_turn(db, results[-1]["message_id"])
        assert msg["system_record"] and msg["delivery_event"]["source_id"] == str(sid)


def test_json_path_canonicalization_match_and_rejection(db_root, monkeypatch):
    async def pin(url):
        return url, {}, {}

    seq = iter(
        [
            b'{"item":{"a":1,"b":2},"time":1}',
            b'{"time":2,"item":{"b":2,"a":1}}',
            b'{"item":{"a":3}}',
            b'{"missing":true}',
        ]
    )
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200, content=next(seq), headers={"Content-Type": "application/json"}
        )
    )
    monkeypatch.setattr(web_tools, "_pinned_url", pin)
    monkeypatch.setattr(
        watches,
        "WebTools",
        lambda settings: web_tools.WebTools(settings, transport=transport),
    )
    sid = create(
        gate_type="json_field",
        gate_config={
            "url": "https://example.org/",
            "json_path": "/item",
            "match_op": "eq",
            "match_value": "never",
        },
    )
    for outcome in ("baseline_init", "gate_unchanged", "gate_filtered", "fetch_error"):
        assert asyncio.run(watches.run(sid, manual=True))["result"] == outcome
        assert last(sid)["tokens_used"] == 0


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1",
        "http://169.254.169.254",
        "http://192.168.1.22",
        "http://[::1]",
    ],
)
def test_watch_fetch_rejects_nonpublic_destination(db_root, url, monkeypatch):
    transport = httpx.MockTransport(
        lambda _: pytest.fail("nonpublic address reached HTTP transport")
    )
    monkeypatch.setattr(
        watches,
        "WebTools",
        lambda settings: web_tools.WebTools(settings, transport=transport),
    )
    sid = create(gate_type="json_field", gate_config={"url": url, "json_path": "$"})
    assert asyncio.run(watches.run(sid, manual=True))["result"] == "fetch_error"
    assert state(sid)["last_gate_hash"] is None


def test_redirect_revalidates_address_and_does_not_forward_validator(
    db_root, monkeypatch
):
    requests = []

    async def pin(url):
        if url.host == "example.org":
            return url, {}, {}
        return await real_pin(url)

    def transport(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/"})

    real_pin = web_tools._pinned_url
    monkeypatch.setattr(web_tools, "_pinned_url", pin)
    client = web_tools.WebTools(
        storage.web_search_settings(), transport=httpx.MockTransport(transport)
    )
    with pytest.raises(web_tools.WebToolError, match="内网"):
        asyncio.run(client.fetch_watch("https://example.org", etag='"valid"'))
    assert len(requests) == 1 and requests[0].headers["If-None-Match"] == '"valid"'


def test_declarative_validation_and_no_shell(db_root):
    for patch in (
        {"gate_config": {"url": "https://example.org/", "command": "arbitrary"}},
        {
            "gate_type": "web_selector",
            "gate_config": {"url": "https://example.org/", "selector": ":has(.a)"},
        },
        {"schedule_mode": "interval", "interval_minutes": 14},
        {
            "gate_type": "json_field",
            "gate_config": {"url": "https://example.org/", "json_path": "$.aa[*]"},
        },
    ):
        with pytest.raises(ValidationError):
            create(**patch)
    with pytest.raises(HTTPException) as exc:
        create(
            gate_type="approved_probe",
            gate_config={"program": "no-such-probe", "probe": "help"},
        )
    assert exc.value.status_code == 422
    sid = create()
    with storage.database() as db:
        db.execute(
            "UPDATE watch_specs SET gate_type=?,gate_config_json=? WHERE schedule_id=?",
            ("approved_probe", '{"program":"/bin/sh", "probe":"arbitrary"}', sid),
        )
    assert asyncio.run(watches.run(sid, manual=True))["result"] == "fetch_error"


def test_lease_recovery_and_fenced_snapshot(db_root):
    sid = create()
    s, r1, now = watches._claim(sid, True)
    with pytest.raises(HTTPException) as exc:
        watches._claim(sid, True)
    assert exc.value.status_code == 409
    watches.recover()
    assert last(sid)["status"] == "interrupted" and state(sid)["last_gate_hash"] is None
    _, r2, _ = watches._claim(sid, True)
    assert r2 != r1
    assert watches._finish(
        s,
        r1,
        now,
        "baseline_init",
        observed=watches.Snapshot("old", "old"),
        commit_snapshot=True,
    ) == (None, None)
    assert last(sid)["id"] == r2 and last(sid)["status"] == "running"
    routines.update_schedule(sid, routines.SchedulePatch(enabled=False))
    assert last(sid)["outcome"] == "interrupted"
    assert watches._finish(
        s,
        r2,
        now,
        "baseline_init",
        observed=watches.Snapshot("new", "new"),
        commit_snapshot=True,
    ) == (None, None)


def test_budget_and_llm_failure_retry_then_daily_noise_brake(db_root, monkeypatch):
    sid = create(max_llm_runs_per_day=1)
    snap = iter(
        [watches.Snapshot("first", "first")] + [watches.Snapshot("next", "next")] * 4
    )

    async def snapshot(_):
        return next(snap)

    async def model(*_args, **_kwargs):
        return '{"meaningful_change":"true"}', 12

    monkeypatch.setattr(watches, "snapshot", snapshot)
    monkeypatch.setattr(aux_llm, "infer_once", model)
    monkeypatch.setattr(aux_llm, "untrusted_route", lambda: ("test-api", "test"))
    for outcome in (
        "baseline_init",
        "budget_skipped",
        "llm_error",
        "noisy_paused",
        "noisy_paused",
    ):
        with monkeypatch.context() as patch:
            if outcome == "budget_skipped":
                patch.setattr(budget_guard, "check", lambda *_: object())
            assert asyncio.run(watches.run(sid, manual=True))["result"] == outcome
        assert state(sid)["last_gate_hash"] == "first"
    with storage.database() as db:
        assert (
            db.execute("SELECT count(*) FROM delivery_deferred_items").fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT calls FROM budget_ledger WHERE scope='watch'"
            ).fetchone()[0]
            == 1
        )


def test_meaningful_hash_and_gate_are_atomic_on_failure(db_root, monkeypatch):
    sid = create(notify_on_init=True)

    async def snapshot(_):
        return watches.Snapshot("new", "evidence")

    async def inference(*_args, **_kwargs):
        return (
            '{"meaningful_change":true,"title":"Release","summary":"New version"}',
            12,
        )

    real_eval = delivery_gate.evaluate

    def fail_after_writing(*args, **kwargs):
        real_eval(*args, **kwargs)
        raise RuntimeError("simulated interruption before commit")

    monkeypatch.setattr(watches, "snapshot", snapshot)
    monkeypatch.setattr(aux_llm, "infer_once", inference)
    monkeypatch.setattr(aux_llm, "untrusted_route", lambda: ("local", "test"))
    monkeypatch.setattr(delivery_gate, "evaluate", fail_after_writing)
    with pytest.raises(RuntimeError, match="interruption"):
        asyncio.run(watches.run(sid, manual=True))
    assert state(sid)["last_gate_hash"] is None
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM delivery_gate_log").fetchone()[0] == 0
    watches.recover()
    monkeypatch.setattr(delivery_gate, "evaluate", real_eval)
    receipt = asyncio.run(watches.run(sid, manual=True))
    assert (
        receipt["result"] == "changed_feed"
    )  # No push channel: stored without consuming quota.
    assert state(sid)["last_gate_hash"] == "new"


def test_capacity_interval_weekday_and_backoff(db_root, monkeypatch):
    now = datetime(2026, 1, 2, 12, tzinfo=UTC)  # Friday
    sid = create(
        schedule_mode="interval",
        interval_minutes=15,
        weekdays=[0],
        active_window_start="09:00",
        active_window_end="10:00",
    )
    assert state(sid)["next_run_at"] == "2026-01-05T09:00:00+00:00"
    for _ in range(19):
        create()
    with pytest.raises(HTTPException) as exc:
        create()
    assert exc.value.status_code == 409

    async def bad_fetch(_):
        raise ValueError("bad")

    monkeypatch.setattr(watches, "snapshot", bad_fetch)
    for _ in range(3):
        assert asyncio.run(watches.run(sid, manual=True))["result"] == "fetch_error"
    assert state(sid)["cooldown_until"] == (now + timedelta(minutes=15)).isoformat()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(watches.run(sid, manual=True))
    assert exc.value.status_code == 409


def test_approved_probe_runs_fixed_argv_without_shell(db_root, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from backend.agent import checks

    class Output:
        def __init__(self):
            self.chunks = iter((b"v1\n", b""))

        async def read(self, _size):
            return next(self.chunks)

    async def wait():
        return 0

    @asynccontextmanager
    async def process(argv, cwd, env, **kwargs):
        assert argv == [
            "sandbox",
            "--chdir",
            cwd,
            "--",
            "/usr/bin/approved-probe",
            "--version",
        ]
        assert "AGENT_TOKEN" not in env
        yield SimpleNamespace(
            stdout=Output(), stdin=SimpleNamespace(close=lambda: None), wait=wait
        )

    monkeypatch.setattr(
        checks,
        "configured",
        lambda: {("approved-probe", "version"): "/usr/bin/approved-probe"},
    )
    monkeypatch.setattr(checks, "managed_process", process)
    monkeypatch.setattr(checks.LocalTools, "_command_sandbox", lambda self: ["sandbox"])
    sid = create(
        gate_type="approved_probe",
        gate_config={"program": "approved-probe", "probe": "version"},
    )
    assert asyncio.run(watches.run(sid, manual=True))["result"] == "baseline_init"
    assert asyncio.run(watches.run(sid, manual=True))["result"] == "gate_unchanged"
    assert last(sid)["tokens_used"] == 0
