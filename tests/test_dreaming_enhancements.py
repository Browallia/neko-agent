import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend import app as web
from backend.core import events, storage
from backend.knowledge import (
    dreaming,
    dreaming_health,
    dreaming_schedule,
    routines,
    skill_discovery,
    user_feedback,
    wiki,
    wiki_archive,
    wiki_engine,
)
from backend.runtime import aux_llm, budget_guard
from backend.runtime.adapters.base import RuntimeFailure
from backend.runtime.adapters.openai_compat import OpenAICompatAdapter

NOW = datetime(2026, 12, 30, 3, tzinfo=UTC)


def schedule_id():
    with storage.database() as db:
        return db.execute("SELECT id FROM schedules WHERE kind='dreaming'").fetchone()[
            0
        ]


def schedule_state(sid):
    with storage.database() as db:
        return dict(db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone())


def retry_state(sid, day=None):
    day = day or NOW.date()
    with storage.database() as db:
        return dreaming_schedule.get(
            db, dreaming_schedule.retry_key(sid, day.isoformat())
        )


def add_turn(db, *, stamp=NOW, kind="chat", system=0, capture=""):
    return db.execute(
        """INSERT INTO messages(content,reply,created_at,archived,context_kind,system_record,capture_source)
           VALUES ('User asks a question','Assistant response',?,0,?,?,?)""",
        (stamp.isoformat(), kind, system, capture),
    ).lastrowid


def add_subtask(db, status="done", stamp=NOW):
    return db.execute(
        """INSERT INTO subtasks(title,prompt,target_provider,target_model,status,created_at,finished_at)
                         VALUES ('Task','Prompt','p','m',?,?,?)""",
        (status, stamp.isoformat(), stamp.isoformat()),
    ).lastrowid


@pytest.fixture
def successful_dream(monkeypatch):
    calls = []

    def run(now, at, manual, **kwargs):
        calls.append((now, at, manual, kwargs))
        day = now.date().isoformat()
        report = {
            "version": 2,
            "day": day,
            "language": "en",
            "headline": "Dream complete",
            "topics": [],
            "todos": [],
            "insights": [],
            "proposals": [],
            "brief_note": "",
            "conflicts_text": "",
            "stats": dict(
                active_topics=0, open_todos=0, reclassified_turns=0, proposals=0
            ),
        }
        return report, "Dream complete", day, [], []

    monkeypatch.setattr(routines, "_dream", run)
    return calls


@pytest.mark.parametrize(
    "dimension",
    [
        "messages_id",
        "messages_time",
        "subtasks",
        "friction_signals",
        "user_feedback",
        "wiki",
        "plugin_facts",
    ],
)
def test_each_watermark_restarts_the_pipeline(
    memory_trust_home, successful_dream, monkeypatch, dimension
):
    sid = schedule_id()
    facts = [
        {"plugin_id": "provider", "facts": [{"fact_id": "signal", "text": "First"}]}
    ]
    monkeypatch.setattr(
        dreaming, "_collect_plugin_dreaming_facts_sync", lambda *_: facts
    )
    with storage.database() as db:
        mid = add_turn(db)
    routines.run(sid, now=NOW)
    with storage.database() as db:
        match dimension:
            case "messages_id":
                add_turn(db)
            case "messages_time":
                db.execute(
                    "UPDATE messages SET created_at=? WHERE id=?",
                    ((NOW + timedelta(hours=1)).isoformat(), mid),
                )
            case "subtasks":
                add_subtask(db)
            case "friction_signals":
                storage.friction(db, "route", "", "work", "")
            case "user_feedback":
                user_feedback.message_feedback(
                    mid, user_feedback.MessageFeedback(action="like")
                )
            case "wiki":
                db.execute(
                    "INSERT INTO wiki_mirror_revisions(created_at) VALUES(?)",
                    (NOW.isoformat(),),
                )
            case "plugin_facts":
                facts[0]["facts"][0]["text"] = "Changed"
    second = routines.run(sid, now=NOW + timedelta(days=1))
    assert second["dreaming"]["last_status"] == "done"
    assert len(successful_dream) == 2


def test_unchanged_skip_is_durable_and_preserves_report(
    memory_trust_home, successful_dream, monkeypatch
):
    sid = schedule_id()
    facts = [{"plugin_id": "provider", "facts": [{"fact_id": "b"}, {"fact_id": "a"}]}]
    monkeypatch.setattr(
        dreaming, "_collect_plugin_dreaming_facts_sync", lambda *_: facts
    )
    routines.run(sid, now=NOW)
    before = schedule_state(sid)
    # Self-generated morning output must not keep the night pipeline busy.
    with storage.database() as db:
        db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,morning_briefing)
                      VALUES ('','',?,0,'{}')""",
            (NOW.isoformat(),),
        )
    facts[0]["facts"].reverse()
    tomorrow = NOW + timedelta(days=1)
    assert routines.run(sid, now=tomorrow)["reason"] == "no_new_signals"
    assert schedule_state(sid)["last_scheduled_day"] == tomorrow.date().isoformat()
    assert schedule_state(sid)["last_run"] == before["last_run"]
    assert schedule_state(sid)["result"] == before["result"]
    assert [
        row["day"] for row in dreaming.recent_reports(storage.MEM / "dreams", tomorrow)
    ] == [NOW.date().isoformat()]
    assert len(successful_dream) == 1
    monkeypatch.setattr(dreaming, "_run_state", dreaming._empty_run_state())
    status = dreaming.dreaming_status()
    assert status["last_status"] == "skipped"
    assert status["skip_reason"] == "no_new_signals"
    assert status["last_skipped_at"] == tomorrow.isoformat()
    assert status["last_run"] == before["last_run"]
    assert routines.recent_runs()[0]["status"] == "skipped"
    routines.run(sid, manual=True, now=tomorrow)
    assert len(successful_dream) == 2
    assert dreaming.status()["last_status"] == "done"
    assert dreaming.status()["last_skipped_at"] == tomorrow.isoformat()


@pytest.mark.parametrize("busy_kind", ["chat", "stream", "draining", "subtask"])
def test_busy_defers_without_creating_a_failure(
    memory_trust_home, successful_dream, monkeypatch, busy_kind
):
    sid = schedule_id()
    chat_busy = lambda: False  # noqa: E731
    if busy_kind == "chat":
        chat_busy = lambda: True  # noqa: E731
    elif busy_kind == "subtask":
        with storage.database() as db:
            tid = add_subtask(db, status="running")
    else:
        flag = "is_draining" if busy_kind == "draining" else "has_active_streams"
        monkeypatch.setattr(events, flag, lambda: True)
    assert routines.run(sid, now=NOW, chat_busy=chat_busy) is None
    assert retry_state(sid)["reason"] == "busy"
    assert retry_state(sid)["failures"] == 0
    assert datetime.fromisoformat(retry_state(sid)["next_at"]) == NOW + timedelta(
        minutes=10
    )
    assert schedule_state(sid)["last_scheduled_day"] is None
    assert routines.recent_runs() == []
    assert routines.run(sid, now=NOW + timedelta(seconds=30)) is None
    if busy_kind == "subtask":
        with storage.database() as db:
            db.execute("UPDATE subtasks SET status='done' WHERE id=?", (tid,))
    if busy_kind in ("stream", "draining"):
        monkeypatch.setattr(events, flag, lambda: False)
    assert (
        routines.run(sid, now=NOW + timedelta(minutes=10))["dreaming"]["last_status"]
        == "done"
    )
    assert retry_state(sid) is None


def provider_error(status):
    response = httpx.Response(
        status, request=httpx.Request("POST", "https://example.test")
    )
    return httpx.HTTPStatusError(
        "raw provider error body", request=response.request, response=response
    )


def test_http_429_survives_auxiliary_fallback_and_retries_inside_window(
    memory_trust_home, monkeypatch
):
    sid = schedule_id()
    storage.write_behavior("- Rule A\n- Rule B\n")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock-provider", "m")])

    async def fail(*args, **kwargs):
        raise provider_error(429)

    monkeypatch.setattr(aux_llm, "_invoke", fail)
    with pytest.raises(httpx.HTTPStatusError):
        routines.run(sid, now=NOW)
    first = retry_state(sid)
    assert first["failures"] == 1
    retry = datetime.fromisoformat(first["next_at"])
    assert NOW + timedelta(minutes=5) <= retry < NOW + timedelta(minutes=6)
    assert schedule_state(sid)["last_scheduled_day"] is None
    assert routines.run(sid, now=NOW + timedelta(seconds=30)) is None
    with pytest.raises(httpx.HTTPStatusError):
        routines.run(sid, now=retry)
    second = retry_state(sid)
    assert second["failures"] == 2
    assert (
        timedelta(minutes=10)
        <= datetime.fromisoformat(second["next_at"]) - retry
        < timedelta(minutes=11)
    )
    assert "raw provider" not in json.dumps(dreaming.status())
    assert routines.run(sid, now=NOW + timedelta(hours=3)) is None
    assert schedule_state(sid)["last_scheduled_day"] == NOW.date().isoformat()
    assert retry_state(sid) is None


@pytest.mark.parametrize("response", ["", "no JSON object", '{"unclosed":'])
def test_optional_auxiliary_output_errors_publish_a_report(
    memory_trust_home, monkeypatch, response
):
    sid = schedule_id()
    storage.write_behavior("- Rule A\n- Rule B\n")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock-provider", "m")])
    calls = []

    async def reply(_provider, _model, messages, _structured, **_kwargs):
        if "memory" in json.loads(messages[-1]["content"]):
            calls.append(response)
            return response, 7, {}
        return "{}", None, {}

    monkeypatch.setattr(aux_llm, "_invoke", reply)
    result = routines.run(sid, now=NOW)
    assert calls == [response]
    assert result["dreaming"]["last_status"] == "done"
    assert result["last_scheduled_day"] == NOW.date().isoformat()
    assert dreaming.recent_reports(storage.MEM / "dreams", NOW)[0]["report"]["headline"]
    assert retry_state(sid) is None


class SkillOutput(BaseModel):
    evidence_id: int


@pytest.mark.parametrize("output_failure", ["validation", "adapter"])
def test_optional_stage_output_errors_use_stage_fallback(
    memory_trust_home, monkeypatch, output_failure
):
    sid = schedule_id()
    monkeypatch.setattr(aux_llm, "routes", lambda: [])

    def skills(*args, **kwargs):
        if output_failure == "validation":
            SkillOutput.model_validate({"evidence_id": "not an id"})
        raise RuntimeFailure("provider stream ended before it produced a result")

    monkeypatch.setattr(dreaming, "discover_skills", skills)
    result = routines.run(sid, now=NOW)
    assert result["dreaming"]["last_status"] == "done"
    assert result["last_scheduled_day"] == NOW.date().isoformat()
    run = routines.recent_runs()[0]
    assert run["status"] == "partial"
    assert {stage["stage"]: stage["status"] for stage in run["stages"]}[
        "skills"
    ] == "failed"
    assert retry_state(sid) is None


def test_required_stage_output_error_can_retry(memory_trust_home, monkeypatch):
    sid = schedule_id()
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    collect = dreaming.collect_review_delta

    def invalid_output(*args):
        return json.loads('{"unclosed":')

    monkeypatch.setattr(dreaming, "collect_review_delta", invalid_output)
    with pytest.raises(json.JSONDecodeError):
        routines.run(sid, now=NOW)
    pending = retry_state(sid)
    assert pending["failures"] == 1
    assert schedule_state(sid)["last_scheduled_day"] is None
    assert routines.run(sid, now=NOW + timedelta(seconds=30)) is None
    monkeypatch.setattr(dreaming, "collect_review_delta", collect)
    result = routines.run(sid, now=datetime.fromisoformat(pending["next_at"]))
    assert result["dreaming"]["last_status"] == "done"
    assert retry_state(sid) is None


@pytest.mark.parametrize(
    "error", [provider_error(403), ValueError("Invalid provider configuration")]
)
def test_auxiliary_request_failure_still_closes_slot(
    memory_trust_home, monkeypatch, error
):
    sid = schedule_id()
    storage.write_behavior("- Rule A\n- Rule B\n")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock-provider", "m")])

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(aux_llm, "_invoke", fail)
    with pytest.raises(type(error)):
        routines.run(sid, now=NOW)
    assert schedule_state(sid)["last_scheduled_day"] == NOW.date().isoformat()
    assert retry_state(sid) is None


@pytest.mark.parametrize("pause_at", ["topics", "loose_ends", "route_fallback"])
def test_scheduled_budget_pause_publishes_report_and_completes_slot(
    memory_trust_home, monkeypatch, pause_at
):
    sid = schedule_id()
    storage.set_settings(
        {
            "budget_enabled": "true",
            "budget_preset": "custom",
            "budget_dreaming_calls": "1",
            "reply_language": "zh-CN",
        }
    )
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    attention = [{"code": "service_log_errors", "errors": 1, "critical": 0}]
    monkeypatch.setattr(dreaming_health, "check", lambda: attention)
    calls = []
    received_report = []

    async def reply(provider, *args, **kwargs):
        calls.append(provider)
        if pause_at == "route_fallback":
            raise provider_error(429)
        return "{}", 7, {}

    def complete():
        return aux_llm.complete([], structured=True, route=("mock-provider", "m"))

    def backfill(*args, **kwargs):
        if pause_at == "route_fallback":
            with monkeypatch.context() as patch:
                patch.setattr(
                    aux_llm,
                    "routes",
                    lambda: [("mock-provider", "m"), ("fallback-provider", "m")],
                )
                assert aux_llm.complete([], structured=True) == {}
        else:
            assert complete() == {}
            if pause_at == "topics":
                assert complete() == {}
        if pause_at != "loose_ends":
            assert budget_guard.dreaming_budget.get().paused
        return {"reclassified": []}

    def loose_ends_scan(now, report):
        assert pause_at == "loose_ends"
        received_report.append(report)
        assert complete() == {}
        assert budget_guard.dreaming_budget.get().paused

    monkeypatch.setattr(aux_llm, "_invoke", reply)
    monkeypatch.setattr(routines.topics, "backfill_topics", backfill)
    monkeypatch.setattr(routines.loose_ends, "scan", loose_ends_scan)

    # A prior busy retry must be cleared when the degraded report is published.
    routines.run(sid, now=NOW, chat_busy=lambda: True)
    start = NOW + timedelta(minutes=10)
    result = routines.run(sid, now=start)
    assert calls == ["mock-provider"]
    assert result["dreaming"]["last_status"] == "done"
    assert result["last_run"] == start.isoformat()
    assert result["last_scheduled_day"] == start.date().isoformat()
    assert retry_state(sid) is None
    assert routines.run(sid, now=start + timedelta(seconds=30)) is None

    saved = dreaming.recent_reports(storage.MEM / "dreams", start)[0]["report"]
    assert saved["headline"] and budget_guard.PAUSE_NOTICE in saved["brief_note"]
    assert saved["attention"] == attention
    with storage.database() as db:
        snapshot = db.execute("SELECT highlights_json FROM dream_briefings").fetchone()
        assert json.loads(snapshot[0])["attention"] == attention
        assert dreaming_schedule.get(db, dreaming_schedule.WATERMARK_KEY) is None
    run = routines.recent_runs()[0]
    assert run["status"] == "partial"
    stage_status = {stage["stage"]: stage["status"] for stage in run["stages"]}
    assert (
        stage_status["review"]
        == stage_status["report"]
        == stage_status["publish"]
        == "success"
    )
    if pause_at == "loose_ends":
        assert stage_status["loose_ends"] == "partial"
        assert saved["wiki_audit"] == received_report[0]["wiki_audit"]
        assert json.loads(snapshot[0])["wiki_audit"] == saved["wiki_audit"]
    else:
        assert stage_status["loose_ends"] == "skipped" and not received_report


@pytest.mark.parametrize(
    "error",
    [
        provider_error(401),
        provider_error(403),
        ValueError("invalid"),
        RuntimeError("budget paused"),
    ],
)
def test_permanent_failure_closes_slot(memory_trust_home, monkeypatch, error):
    sid = schedule_id()

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(routines, "_dream", fail)
    with pytest.raises(type(error)):
        routines.run(sid, now=NOW)
    assert retry_state(sid) is None
    assert schedule_state(sid)["last_scheduled_day"] == NOW.date().isoformat()
    assert routines.run(sid, now=NOW + timedelta(seconds=30)) is None


def test_pending_retry_bypasses_no_change_and_keeps_original_day_at_midnight(
    memory_trust_home,
    successful_dream,
    monkeypatch,
):
    sid = schedule_id()
    routines.run(sid, now=NOW)
    run = routines._dream
    routines.update_schedule(sid, routines.SchedulePatch(at="23:55"))
    tomorrow = (NOW + timedelta(days=1)).replace(hour=23, minute=59)
    routines.run(sid, now=tomorrow, chat_busy=lambda: True)
    assert retry_state(sid, tomorrow.date())["reason"] == "busy"
    retry = tomorrow + timedelta(minutes=10)
    assert retry.date() != tomorrow.date()
    monkeypatch.setattr(routines, "_dream", run)
    routines.run(sid, now=retry)
    assert len(successful_dream) == 2
    assert successful_dream[1][3]["scheduled_start"].date() == tomorrow.date()
    assert schedule_state(sid)["last_scheduled_day"] == tomorrow.date().isoformat()


def insert_wiki(
    db,
    slug,
    *,
    updated=NOW - timedelta(days=120),
    source="offline",
    pinned=0,
    conflict="",
    body="Reusable reference",
    timeline="[]",
):
    return db.execute(
        """INSERT INTO wiki_pages(space_slug,slug,title,summary,conclusions,updated_at,source,pinned,conflict_note,timeline_json)
           VALUES ('daily',?,?, 'Summary',?,?,?,?,?,?)""",
        (slug, slug, body, updated.isoformat(), source, pinned, conflict, timeline),
    ).lastrowid


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_audit_archives_exact_markdown_and_existing_rollback_restores_both_indexes(
    memory_trust_home, monkeypatch
):
    monkeypatch.setattr(wiki, "now", lambda: NOW.isoformat())
    with storage.database() as db:
        cold = insert_wiki(db, "cold", body="雪" * wiki_archive.PAGE_BYTES)
        protected = {
            insert_wiki(db, "pinned", pinned=1),
            insert_wiki(db, "manual", source="manual"),
            insert_wiki(db, "conflict", conflict="Unresolved"),
            insert_wiki(db, "marked", timeline=json.dumps([{"delta": "私密内容"}])),
            insert_wiki(db, "new", updated=NOW, body="[[daily/linked]]"),
            insert_wiki(db, "linked"),
        }
        hot = insert_wiki(db, "recently-viewed")
        protected.add(hot)
        wiki.export(db, "Initial audit test")
    wiki.read_page(hot)
    root = storage.MEM / "wiki"
    live = root / "daily" / "cold.md"
    original = live.read_bytes()
    audit = wiki_archive.maintain(NOW)
    assert audit["documents"] == 8 and audit["bytes"] >= len(original)
    assert audit["oversized"] == 1
    assert audit["cold_candidates"] == audit["archived"] == 1
    assert audit["rollback_sha"]
    archived = root / "archive" / "daily" / "cold.md"
    assert not live.exists() and archived.read_bytes() == original
    assert (
        subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, check=True, capture_output=True
        ).stdout
        == b""
    )
    archived_head = wiki_engine.WikiGitRepo(root).snapshots()[0]["sha"]
    with storage.database() as db:
        assert {row[0] for row in db.execute("SELECT id FROM wiki_pages")} == protected
        assert db.execute("SELECT count(*) FROM wiki_archives").fetchone()[0] == 1
    dreaming.rollback_dreaming_wiki()
    assert live.is_file() and not archived.exists()
    with storage.database() as db:
        restored = wiki.page(db, cold)
        assert (
            restored["slug"] == "cold"
            and restored["conclusions"] == "雪" * wiki_archive.PAGE_BYTES
        )
        assert not db.execute("SELECT * FROM wiki_archives").fetchall()
        assert db.execute(
            "SELECT 1 FROM wiki_page_hits WHERE page_id=?", (hot,)
        ).fetchone()
    wiki.rollback_wiki(wiki.RollbackBody(sha=archived_head))
    assert archived.read_bytes() == original and not live.exists()


def test_missing_git_disables_archive_but_preserves_audit(
    memory_trust_home, monkeypatch
):
    with storage.database() as db:
        insert_wiki(db, "cold")
    monkeypatch.setattr(wiki_engine.shutil, "which", lambda _: None)
    audit = wiki_archive.maintain(NOW)
    assert (
        audit["cold_candidates"] == 1
        and audit["archived"] == 0
        and audit["rollback_sha"] is None
    )
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM wiki_pages").fetchone()[0] == 1


def test_feedback_api_and_prompt_isolation(batch_a_home, monkeypatch):
    with storage.database() as db:
        mid = add_turn(db)
        fake = [
            add_turn(db, kind="plugin_event"),
            add_turn(db, system=1),
            add_turn(db, capture="drop"),
        ]
    client = TestClient(web.app)
    master = {"Authorization": "Bearer batch-test-master"}
    path = f"/api/messages/{mid}/feedback"
    assert client.post(path, json={"action": "like"}).status_code == 401
    assert (
        client.post(
            path, headers=master, json={"action": "like", "source": "plugin"}
        ).status_code
        == 422
    )
    for denied in fake:
        assert (
            client.post(
                f"/api/messages/{denied}/feedback",
                headers=master,
                json={"action": "like"},
            ).status_code
            == 404
        )
    for bad in ("> External PR", "https://example.test/data", "Assistant response"):
        assert (
            client.post(
                path, headers=master, json={"action": "correction", "correction": bad}
            ).status_code
            == 422
        )
    correction = "Use metric units for future measurements"
    item = client.post(
        path, headers=master, json={"action": "correction", "correction": correction}
    ).json()
    assert item["correction"] == correction
    state = dreaming.meta()
    state["pending_proposals"] = [
        {"id": "sample", "kind": "preference", "text": "EXTERNAL PR BODY"}
    ]
    dreaming.save(state)
    assert (
        client.post(
            "/api/proposals/sample/resolve", headers=master, json={"action": "ignore"}
        ).status_code
        == 200
    )
    for action in ("like", "like", "dislike", "like"):
        assert (
            client.post(path, headers=master, json={"action": action}).status_code
            == 200
        )
    rows = client.get("/api/dreaming/feedback", headers=master).json()
    assert [r["action"] for r in rows] == [
        "like",
        "dislike",
        "like",
        "ignored",
        "correction",
    ]
    assert "EXTERNAL PR BODY" not in json.dumps(rows)
    assert "Assistant response" not in json.dumps(rows)

    content = storage.read_behavior()

    def complete(prompt, **kwargs):
        assert "不得调用工具" in prompt[0]["content"]
        data = json.loads(prompt[-1]["content"])
        evidence = data["explicit_user_feedback"]
        assert correction in json.dumps(evidence)
        assert "EXTERNAL PR BODY" not in json.dumps(evidence)
        assert "Assistant response" not in json.dumps(evidence)
        assert correction not in json.dumps(kwargs["cloud_messages"])
        if "memory" in data:
            return {
                "conflicts": [],
                "behavior_proposal": {"feedback_id": item["id"], "text": "overwrite"},
            }
        return {"skills": []}

    monkeypatch.setattr(aux_llm, "complete", complete)
    dreaming.review_shared_memory()
    assert storage.read_behavior() == content
    (proposal,) = dreaming.meta()["pending_proposals"]
    assert proposal["text"] == correction and proposal["kind"] == "behavior"
    monkeypatch.setattr(skill_discovery, "_prompt_episodes", lambda *_: [{"id": mid}])
    dreaming.discover_skills(now=NOW)
    assert (
        client.post(
            f"/api/proposals/{proposal['id']}/resolve",
            headers=master,
            json={"action": "accept"},
        ).status_code
        == 200
    )
    assert storage.read_behavior().endswith("- " + correction + "\n")


def test_private_correction_is_never_forwarded_on_cloud_fallback(
    memory_trust_home, monkeypatch
):
    calls = []
    local_adapter = OpenAICompatAdapter("http://127.0.0.1/v1/chat/completions", {})
    cloud_adapter = OpenAICompatAdapter("https://example.test/v1/chat/completions", {})
    monkeypatch.setattr(
        aux_llm, "routes", lambda: [("local-test", "m"), ("cloud-test", "m")]
    )
    monkeypatch.setattr(
        aux_llm.adapters,
        "get_adapter",
        {"local-test": local_adapter, "cloud-test": cloud_adapter}.get,
    )

    async def infer(provider, model, messages, structured, **kwargs):
        calls.append((provider, messages))
        if provider == "local-test":
            assert kwargs["adapter"].url == local_adapter.url
            raise TimeoutError
        return "{}", None, {}

    monkeypatch.setattr(aux_llm, "_invoke", infer)
    prompt = [
        {
            "role": "user",
            "content": json.dumps(
                {"explicit_user_feedback": [{"id": 1, "correction": "local only"}]}
            ),
        }
    ]
    assert (
        aux_llm.complete(
            prompt, structured=True, cloud_messages=user_feedback.cloud_safe(prompt)
        )
        == {}
    )
    assert (
        "local only" in calls[0][1][0]["content"]
        and "local only" not in calls[1][1][0]["content"]
    )


def test_read_only_health_and_morning_attention(memory_trust_home, monkeypatch):
    root = memory_trust_home
    assert dreaming_health.check(NOW) == []
    log = root / "server.log"
    log.write_text(
        "2026-12-28 23:00:00 ERROR old\nERROR: private log content\nCRITICAL test\nINFO: ERROR string\n",
        encoding="utf-8",
    )
    os.utime(log, (NOW.timestamp(), NOW.timestamp()))
    tmp = root / "tmp"
    tmp.mkdir()
    huge = tmp / "large"
    with huge.open("wb") as fd:
        fd.truncate(dreaming_health.MAX_TMP_BYTES + 1)
    scratch = storage.MEM / ".wiki-worktrees"
    scratch.mkdir()
    admin = storage.MEM / "wiki" / ".git" / "worktrees" / "rollback-orphan"
    admin.mkdir(parents=True)
    (admin / "gitdir").write_text(
        str(scratch / "rollback-orphan" / ".git"), encoding="utf-8"
    )
    grown = root / "task_workspaces" / "neko-task-123"
    grown.mkdir(parents=True)
    (grown / ".git").write_text("gitdir: /outside/allowlist\n", encoding="utf-8")
    for path in (admin, grown):
        os.utime(path, (NOW.timestamp() - 90000,) * 2)
    outside = root / "other"
    outside.mkdir()
    (tmp / "link").symlink_to(outside, target_is_directory=True)
    before = sorted(p.relative_to(root) for p in root.rglob("*"))
    with monkeypatch.context() as patch:
        patch.setattr(
            subprocess,
            "run",
            lambda *_a, **_k: pytest.fail("self-check called subprocess"),
        )
        attention = dreaming_health.check(NOW)
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    assert {(a["code"], a.get("count")) for a in attention} == {
        ("service_log_errors", None),
        ("large_tmp", None),
        ("orphan_worktrees", 1),
        ("orphan_task_worktrees", 1),
    }
    assert next(a for a in attention if a["code"] == "service_log_errors") == {
        "code": "service_log_errors",
        "errors": 1,
        "critical": 1,
    }
    (root / "agent.sqlite3").write_bytes(b"corrupt fixture")
    assert [
        a for a in dreaming_health.check(NOW) if a["code"].startswith("sqlite")
    ] == [
        {"code": "sqlite_unavailable", "bytes": 15},
    ]


def test_real_pipeline_publishes_attention_and_audit_to_next_morning(
    memory_trust_home, monkeypatch
):
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    monkeypatch.setattr(
        dreaming_health,
        "check",
        lambda: [{"code": "service_log_errors", "errors": 2, "critical": 1}],
    )
    sid = schedule_id()
    routines.update_schedule(sid, routines.SchedulePatch(at="23:00"))
    start = NOW.replace(hour=23)
    result = routines.run(sid, now=start)
    report = dreaming.recent_reports(storage.MEM / "dreams", start)[0]["report"]
    assert (
        report["wiki_audit"]["documents"] == 0 and report["attention"][0]["errors"] == 2
    )
    assert "CRITICAL 1" in dreaming.render_dream_markdown(report)
    assert "CRITICAL 1" not in result["result"]
    tomorrow = start + timedelta(hours=10)
    with storage.database() as db:
        card = dreaming.morning_message(db, tomorrow)
    kinds = {section["kind"]: section for section in card["sections"]}
    assert kinds["wiki_audit"]["audit"] == report["wiki_audit"]
    assert kinds["dream_attention"]["items"] == report["attention"]


def test_retry_that_started_in_window_can_publish_after_expiry(
    memory_trust_home, successful_dream, monkeypatch
):
    sid = schedule_id()
    routines.run(sid, now=NOW, chat_busy=lambda: True)
    write_report = routines._dream

    def finish(*args, **kwargs):
        # The schedule worker owns this slot while the 06:00 tick runs.
        with routines._worker_lock:
            routines._workers.add(sid)
        try:
            monkeypatch.setattr(routines, "_dispatch", lambda *_args, **_kwargs: None)
            routines.tick(NOW + timedelta(hours=3))
            assert retry_state(sid)
        finally:
            with routines._worker_lock:
                routines._workers.discard(sid)
        return write_report(*args, **kwargs)

    monkeypatch.setattr(routines, "_dream", finish)
    result = routines.run(sid, now=NOW + timedelta(hours=2, minutes=59))
    assert result["dreaming"]["last_status"] == "done"
    assert retry_state(sid) is None


def test_wiki_changes_during_run_are_not_consumed(memory_trust_home, monkeypatch):
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    sid = schedule_id()
    original = wiki_archive.maintain

    def concurrent_edit(now):
        audit = original(now)
        with storage.database() as db:
            db.execute(
                "INSERT INTO wiki_mirror_revisions(created_at) VALUES(?)",
                (now.isoformat(),),
            )
        return audit

    monkeypatch.setattr(wiki_archive, "maintain", concurrent_edit)
    routines.run(sid, now=NOW)
    monkeypatch.setattr(wiki_archive, "maintain", original)
    next_run = routines.run(sid, now=NOW + timedelta(days=1))
    assert next_run["dreaming"]["last_status"] == "done"
    assert routines.run(sid, now=NOW + timedelta(days=2))["status"] == "skipped"


@pytest.mark.skipif(not shutil.which("git"), reason="Git unavailable")
def test_snapshot_disables_git_hooks_and_ignores_inherited_git_dir(
    memory_trust_home, monkeypatch
):
    root = storage.MEM / "wiki"
    with storage.database() as db:
        insert_wiki(db, "cold")
        wiki.export(db, "Initialize Wiki snapshot")
    hooks = root / ".git" / "hooks"
    marker = memory_trust_home / "hook-ran"
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    hook.chmod(0o700)
    monkeypatch.setenv("GIT_DIR", str(memory_trust_home / "inherited.git"))
    assert wiki_archive.maintain(NOW)["archived"] == 1
    assert not marker.exists()


def test_symbolic_link_targets_are_outside_health_allowlist(memory_trust_home):
    root = memory_trust_home
    outside = root / "not-standard"
    outside.mkdir()
    (outside / "service.txt").write_text("CRITICAL private message\n")
    with (outside / "large").open("wb") as stream:
        stream.truncate(dreaming_health.MAX_TMP_BYTES + 1)
    (root / "server.log").symlink_to(outside / "service.txt")
    (root / "tmp").symlink_to(outside, target_is_directory=True)
    (storage.MEM / ".wiki-worktrees").symlink_to(outside, target_is_directory=True)
    assert dreaming_health.check(NOW) == []
