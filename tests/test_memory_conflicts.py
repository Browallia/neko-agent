from datetime import timedelta

import pytest
from test_morning_briefing import NOW, freeze_briefing
from test_semantic_routing import client as client
from test_semantic_routing import env_home as env_home

from backend.core import events, storage
from backend.knowledge import (
    dreaming,
    dreaming_briefing,
    memory_conflicts,
    routines,
    wiki,
)
from backend.runtime import aux_llm

BEHAVIOR = "- 回复长度：优先简洁（task_kind=code）\n- 详细解释：始终说明细节\n- 总结方式：只有一句\n- 日期格式：按本地时区\n"
PROFILE = "- 住处：隐私地点甲\n- 常住地：隐私地点乙\n"


def scope(content, pairs):
    return memory_conflicts.capture_scope(
        wiki.digest(content), pairs, memory_conflicts.memory_lines(content)
    )


def record(day, data):
    report = {
        "version": 2,
        "day": day,
        "headline": "整理完成",
        "topics": [],
        "todos": [],
        "insights": [],
        "stats": {
            "active_topics": 0,
            "open_todos": 0,
            "reclassified_turns": 0,
            "proposals": 0,
        },
        "proposals": [],
        "brief_note": "",
        "conflict_data": data,
        "conflicts_text": '第2行和第4行，behavior.md / profile.md / task_kind="code"',
    }
    dreaming.write_report(report)
    with storage.database() as db:
        dreaming_briefing.queue_summary(db, day, "", {"report_day": day}, [], [])


def test_briefing_and_reports_reconcile_preference_edits_and_dismissals(
    client,
    monkeypatch,
):
    now = NOW.replace(hour=9)
    day = now.date().isoformat()
    freeze_briefing(monkeypatch, now)
    storage.write_preference("behavior", BEHAVIOR)
    storage.write_preference("profile", PROFILE)
    record(
        day,
        {
            "version": 2,
            "scopes": {
                "behavior": scope(BEHAVIOR, [[1, 2], [1, 3]]),
                "profile": scope(PROFILE, [[1, 2]]),
            },
        },
    )
    job = routines.create(routines.Schedule(kind="morning", at="09:00"))
    mid = routines.run(job["id"], now=now)["message_id"]

    def assert_surfaces(expected):
        feed = client.get(f"/api/messages/{mid}").json()["morning_briefing"]["sections"]
        feed_items = next(
            (s["items"] for s in feed if s["kind"] == "memory_conflicts"), []
        )
        brief = client.get(f"/api/briefing?date={day}").json()["morning_briefing"]
        entry = client.get(f"/api/dreams?day={day}").json()[0]
        report = entry["report"]
        assert feed_items == brief.get("memory_conflicts", [])
        assert {item["kind"]: item["count"] for item in feed_items} == expected
        assert sum(expected.values()) == len(report.get("memory_conflicts", []))
        assert bool(report["conflicts_text"]) == bool(expected)
        for raw in ("behavior.md", "profile.md", "task_kind", "第2行"):
            assert raw not in repr([item["summary"] for item in feed_items])
            assert raw not in entry["memory"]
        assert "隐私地点" not in repr(feed_items)
        return report.get("memory_conflicts", [])

    assert_surfaces({"behavior": 2, "profile": 1})
    with storage.database() as db:
        saved = storage.get_briefing_snapshot(db, "daily", day)["core"]
        assert [item["count"] for item in saved["memory_conflicts"]] == [2, 1]
    published = []
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))
    freeze_briefing(monkeypatch, now + timedelta(days=1))
    storage.write_preference(
        "behavior", "- 新增备注\n" + BEHAVIOR.replace("本地时区", "跟随系统")
    )
    assert_surfaces({"behavior": 2, "profile": 1})
    assert (
        client.patch(
            "/api/memory/entry",
            json={
                "kind": "behavior",
                "old_text": "详细解释：始终说明细节",
                "new_text": "详细解释：仅在用户要求时",
            },
        ).status_code
        == 200
    )
    remaining = assert_surfaces({"behavior": 1, "profile": 1})
    dismiss = {"kind": "behavior", "pair_hash": remaining[0]["pair_hash"][::-1]}
    assert client.post("/api/memory/conflicts/dismiss", json=dismiss).status_code == 200
    assert client.post("/api/memory/conflicts/dismiss", json=dismiss).status_code == 200
    assert_surfaces({"profile": 1})
    response = client.request(
        "DELETE",
        "/api/memory/entry",
        json={"kind": "profile", "text": "住处：隐私地点甲"},
    )
    assert response.status_code == 200
    assert_surfaces({})
    assert published == [("briefing", None)] * 4


def test_legacy_requires_exact_file_digest_and_never_reuses_raw_summary(client):
    day = NOW.date().isoformat()
    storage.write_preference("behavior", BEHAVIOR)
    record(day, [wiki.digest(BEHAVIOR), [[1, 2]]])
    report = client.get("/api/dreams").json()[0]["report"]
    assert report["memory_conflicts"][0]["a_text"] == "回复长度：优先简洁"
    storage.write_preference("behavior", BEHAVIOR + "- 无关改动\n")
    report = client.get("/api/dreams").json()[0]["report"]
    assert "memory_conflicts" not in report and report["conflicts_text"] == ""


def test_profile_capture_respects_local_guard_and_retains_both_scopes(
    env_home,
    monkeypatch,
):
    storage.write_preference("behavior", BEHAVIOR)
    storage.write_preference("profile", PROFILE)
    calls = []

    def complete(prompt, **options):
        calls.append((prompt, options))
        return {"conflicts": [{"lines": [1, 2]}]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    monkeypatch.setattr(aux_llm, "internal_routes", lambda: [])
    _, data = dreaming.review_preferences(NOW)
    assert set(data["scopes"]) == {"behavior"}
    assert len(calls) == 1
    monkeypatch.setattr(aux_llm, "internal_routes", lambda: ["local-test"])
    monkeypatch.setattr(aux_llm, "route_is_local", lambda route: True)
    _, data = dreaming.review_preferences(NOW)
    assert set(data["scopes"]) == {"behavior", "profile"}
    assert (
        data["scopes"]["profile"]["entry_hashes"]
        == scope(PROFILE, [[1, 2]])["entry_hashes"]
    )
    assert calls[-1][1]["require_local"] is True


def test_dismissal_retention_stale_validation_and_hash_format(client):
    source = "".join(f"- Preference {i}\n" for i in range(33))
    storage.write_preference("behavior", source)
    hashes = [
        wiki.digest(text) for text in memory_conflicts.memory_lines(source).values()
    ]
    for other in hashes[1:]:
        assert (
            client.post(
                "/api/memory/conflicts/dismiss",
                json={
                    "kind": "behavior",
                    "pair_hash": [hashes[0], other],
                },
            ).status_code
            == 200
        )
    state = dreaming.meta()["dismissed_conflicts"]
    assert len(state) == 30
    assert hashes[1] not in repr(state) and hashes[-1] in repr(state)
    for value, status in (("line 2", 422), ("0000000000000000", 409)):
        assert (
            client.post(
                "/api/memory/conflicts/dismiss",
                json={
                    "kind": "behavior",
                    "pair_hash": [hashes[0], value],
                },
            ).status_code
            == status
        )


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
def test_summary_drops_unsafe_annotations_before_deriving_labels(env_home, lang):
    content = "- 简洁程度：优先简洁（task_mode=execute）\n- 详细说明：始终解释\n- 对照第 2 行或打开profile.md查看digest\n"
    storage.write_preference("behavior", content)
    data = {"version": 2, "scopes": {"behavior": scope(content, [[1, 2], [1, 3]])}}
    items = memory_conflicts.briefing_items(data, NOW.date().isoformat(), {}, lang)
    summary = items[0]["summary"]
    assert "简洁程度" in summary
    assert ("other rules" in summary) == (lang == "en")
    assert all(
        value not in summary
        for value in ("execute", "task_mode", "profile.md", "digest", "第 2 行")
    )


def test_dreams_can_load_a_conflict_older_than_the_recent_report_window(client):
    day = NOW.date().isoformat()
    storage.write_preference("behavior", BEHAVIOR)
    record(day, [wiki.digest(BEHAVIOR), [[1, 2]]])
    for delta in range(1, 15):
        record((NOW.date() + timedelta(days=delta)).isoformat(), [])
    assert day not in {entry["day"] for entry in client.get("/api/dreams").json()}
    selected = client.get(f"/api/dreams?day={day}").json()[-1]
    assert selected["day"] == day
    assert len(selected["report"]["memory_conflicts"]) == 1
