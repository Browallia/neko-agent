import asyncio
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import app as web
from backend.agent import runtime_chat
from backend.api import messages
from backend.core import config, storage
from backend.knowledge import routines
from backend.runtime import aux_llm, continuations, runners, subtasks
from backend.runtime import budget_guard as budget
from backend.runtime.adapters.base import RuntimeEvent
from backend.runtime.adapters.openai_compat import OpenAICompatAdapter
from backend.runtime.local_tools import ToolRegistry, ToolSpec


@pytest.fixture
def source(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(continuations, "_budget_route", lambda: ("codex", "test"))
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)
    init_test_db()
    with storage.database() as db:
        return db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','任务','',?,0)",
            (subtasks.now(),),
        ).lastrowid


def enqueue(db, mid, *, provider="codex", deps=(), status="queued", pipeline=None):
    return db.execute(
        """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
           status,depends_on_json,pipeline_key,native_session_id,delivery_mode)
           VALUES(?,'检查','检查',?,'test',?,?,?,?, 'existing-session','callback')""",
        (mid, provider, subtasks.now(), status, json.dumps(deps), pipeline),
    ).lastrowid


def limits(**overrides):
    storage.set_settings({"budget_preset": "custom", **{f"budget_{key}": value for key, value in overrides.items()}})


def card_reply(card, option, *, revision=None):
    return web.DecisionReply(
        message_id=card["id"], mode="option",
        revision=card["decision"]["budget_pause"]["revision"] if revision is None else revision,
        answers=[web.DecisionAnswer(question_id="q1", option_id=option)],
    )


def only_card():
    with storage.database() as db:
        rows = db.execute("SELECT message_id FROM budget_pauses WHERE status='open'").fetchall()
        assert len(rows) == 1
        return storage.fetch_turn(db, rows[0]["message_id"])


def resolve(card, option):
    return web.respond(SimpleNamespace(headers={}), "用户选择", "auto", None, None,
                       decision_reply=card_reply(card, option))


@pytest.mark.parametrize(
    ("preset", "expected"),
    [
        ("strict", (2_000_000, 20, 200, 10_000_000, 100, 500_000, 15)),
        ("balanced", (8_000_000, 50, 500, 120_000_000, 900, 4_500_000, 90)),
        ("relaxed", (25_000_000, 150, 1_000, 360_000_000, 2_400, 15_000_000, 180)),
    ],
)
def test_budget_preset_limits(preset, expected):
    assert budget.configured_limits({"budget_preset": preset}) == dict(
        zip(budget.LIMIT_KEYS, expected, strict=True)
    )


def test_fresh_settings_use_balanced_budget(source):
    with storage.database() as db:
        saved = storage.get_settings(db)
        effective = budget.settings(db)
    assert saved["budget_preset"] == "balanced"
    assert effective == budget.configured_limits({"budget_preset": "balanced"})
    assert {key: int(saved[f"budget_{key}"]) for key in budget.LIMIT_KEYS} == effective


def test_billing_tiers_and_estimate_buffer(source):
    assert budget.classify_billing_tier("codex", "test") == "cli_subscription"
    assert budget.classify_billing_tier("ollama", "test") == "local_free"
    assert budget.classify_billing_tier("ollama", "test:cloud") == "metered_api"
    assert budget.classify_billing_tier("deepseek", "test") == "metered_api"
    local = OpenAICompatAdapter("http://127.0.0.1:8050/v1/chat/completions")
    assert budget.classify_billing_tier("custom", "test", adapter=local) == "local_free"
    limits(pipeline_tokens=100, daily_tokens=100, pipeline_runs=5)
    with storage.database() as db:
        budget.record(db, "subtask", "ollama", "local_free", pipeline="p", reported=5_000_000)
        budget.record(db, "subtask", "codex", "cli_subscription", pipeline="p", estimated=5_000_000)
        budget.record(db, "subtask", "deepseek", "metered_api", pipeline="p", estimated=124)
        assert budget.check(db, "metered_api", pipeline="p") is None
        budget.record(db, "subtask", "deepseek", "metered_api", pipeline="p", estimated=1)
        assert budget.check(db, "metered_api", pipeline="p").limit == 125
        budget.record(db, "subtask", "deepseek", "metered_api", pipeline="other", reported=100)
        assert budget.check(db, "metered_api", pipeline="other").limit == 100
        assert budget.check(db, "cli_subscription", pipeline="p").reason == "tokens"
        assert budget.check(db, "local_free", pipeline="p") is None
        assert [row[0] for row in db.execute("SELECT tokens FROM budget_ledger WHERE tier='cli_subscription'")] == [0]


def test_pipeline_continuation_pause_keeps_context_and_grant_is_cas(source, monkeypatch):
    limits(pipeline_runs=1)
    with storage.database() as db:
        first = enqueue(db, source, status="done")
        db.execute("UPDATE subtasks SET result='已记录成果' WHERE id=?", (first,))
        budget.record(db, "subtask", "codex", "cli_subscription", pipeline=f"subtask:{first}", runs=1)
    plan = continuations.schedule(source, continuations.Schedule(
        wait_for_subtask_ids=[first], instruction="使用已有成果接着做",
    ))
    assert plan["status"] == "paused_budget"
    continuations.recover()
    assert continuations.listing()[0]["status"] == "paused_budget"
    card = only_card()
    assert card["decision"]["budget_pause"]["scope"] == "pipeline"
    monkeypatch.setattr(web.runtime_registry, "main_selectable", lambda *_: pytest.fail("model selection"))
    barrier = threading.Barrier(2)

    def submit():
        barrier.wait()
        try:
            return resolve(card, "grant_once")["turn"]["decision"]["status"]
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(2) as executor:
        waiting = [executor.submit(submit) for _ in range(2)]
        assert {future.result() for future in waiting} == {"resolved", 409}
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM budget_grants").fetchone()[0] == 1
        resumed = db.execute("SELECT * FROM continuation_plans WHERE id=?", (plan["id"],)).fetchone()
        assert resumed["hop_count"] == 1 and "已记录成果" in resumed["dependency_context"]
    _, turn = continuations.next_turn()
    assert turn["_budget_pipeline"] == f"chain:{source}"


def test_daily_pause_deduplicates_preserves_dependencies_and_stop_releases_results(source, monkeypatch):
    limits(daily_runs=1)
    released = []
    original_release = subtasks.release_deferred_callbacks

    def release(db, ids, **kwargs):
        released.extend(ids)
        return original_release(db, ids, **kwargs)

    monkeypatch.setattr(subtasks, "release_deferred_callbacks", release)
    with storage.database() as db:
        completed = enqueue(db, source, status="done")
        db.execute("UPDATE subtasks SET result='前置工作已完成' WHERE id=?", (completed,))
        budget.record(db, "subtask", "codex", "cli_subscription", pipeline="unrelated", runs=1)
        tasks = [enqueue(db, source, deps=[completed]) for _ in range(4)]
        deferred = enqueue(db, source, deps=[tasks[0]])
        db.execute("UPDATE subtasks SET on_dep_fail='continue' WHERE id=?", (deferred,))
    assert subtasks._claim((), []) is None
    card = only_card()
    assert card["decision"]["budget_pause"]["paused_subtask_ids"] == tasks
    assert subtasks.detail(deferred)["status"] == "queued"
    subtasks.recover()
    assert subtasks.detail(tasks[0])["status"] == "paused_budget"
    assert subtasks.detail(tasks[0])["native_session_id"] == "existing-session"
    with pytest.raises(HTTPException) as stale:
        web.respond(SimpleNamespace(headers={}), "继续", "auto", None, None,
                    decision_reply=card_reply(card, "grant_once", revision=0))
    assert stale.value.status_code == 409
    assert stale.value.detail["code"] == "DECISION_CHANGED"
    assert card["decision"]["state_version"] == len(tasks)
    dismissal = messages.DismissDecision(
        revision=card["decision"]["budget_pause"]["revision"],
        item_uid=f"decision:{card['id']}:{card['decision']['card_id']}",
        expected_version=card["decision"]["state_version"],
        idempotency_key="stop-from-inbox",
    )
    result = messages.dismiss_decision(card["id"], dismissal)
    assert "已停下" in result["reply"] and "前置工作已完成" in result["reply"]
    assert result["decision"]["state_version"] == dismissal.expected_version + 1
    assert messages.dismiss_decision(card["id"], dismissal) == result
    assert all(subtasks.detail(tid)["status"] == "cancelled" for tid in [*tasks, deferred])
    assert completed in released


def test_dag_run_limit_pauses_one_pipeline_and_grant_resumes(source, monkeypatch):
    limits(pipeline_runs=1)
    monkeypatch.setattr(subtasks, "_stage_closeout_images", lambda *_: ())
    with storage.database() as db:
        first = enqueue(db, source, status="done")
        budget.record(db, "subtask", "codex", "cli_subscription", pipeline=f"subtask:{first}", runs=1)
        second = enqueue(db, source, deps=[first])
        unrelated = enqueue(db, source)
    assert subtasks._claim((), [])["id"] == unrelated
    assert subtasks.detail(second)["status"] == "paused_budget"
    resolve(only_card(), "grant_once")
    assert subtasks._claim((), [])["id"] == second


@pytest.mark.parametrize("dreaming_provider", ["ollama", "deepseek"])
def test_dreaming_and_local_tasks_leave_daily_runs_for_background_work(source, monkeypatch, dreaming_provider):
    limits(daily_runs=1, dreaming_calls=1)

    async def invoke(*_, **__):
        return "夜间整理", 42, {}

    monkeypatch.setattr(aux_llm, "_invoke", invoke)
    with budget.dreaming_run() as session:
        assert aux_llm.complete([], route=(dreaming_provider, "test")) == "夜间整理"
        assert aux_llm.complete([], route=(dreaming_provider, "test")) == ""
        assert (session.hit.scope, session.hit.reason) == ("dreaming", "calls")
    with storage.database() as db:
        # Existing installations may already have Dreaming rows with runs=1.
        current = db.execute("SELECT runs,calls FROM budget_ledger WHERE scope='dreaming'").fetchone()
        budget.record(db, "dreaming", "codex", "cli_subscription", runs=1, calls=1)
        local = enqueue(db, source, provider="ollama")
        midday = enqueue(db, source)
        excess = enqueue(db, source)
        assert budget.check(db, "metered_api", pipeline="midday") is None
    assert subtasks._claim((), [])["id"] == local
    assert subtasks._claim((), [])["id"] == midday
    assert tuple(current) == (0, 1)
    assert subtasks._claim((), []) is None
    pause = only_card()["decision"]["budget_pause"]
    assert (pause["scope"], pause["reason"], pause["used"]) == ("daily", "runs", 1)
    assert pause["paused_subtask_ids"] == [excess]


def test_completed_cli_steps_do_not_block_downstream_task_or_continuation(source):
    with storage.database() as db:
        first = enqueue(db, source, status="done")
        db.execute("UPDATE subtasks SET result='已记录成果' WHERE id=?", (first,))
        budget.record(db, "subtask", "codex", "cli_subscription", pipeline=f"subtask:{first}",
                      execution=f"subtask:{first}:1", runs=1, steps=80)
        downstream = enqueue(db, source, deps=[first])
    assert subtasks._claim((), [])["id"] == downstream
    plan = continuations.schedule(source, continuations.Schedule(
        wait_for_subtask_ids=[first], instruction="使用已有成果接着做",
    ))
    assert plan["status"] == "triggered"
    _, turn = continuations.next_turn()
    assert turn["_budget_pipeline"] == f"chain:{source}"


def test_paused_subtask_rejects_drawer_followup_without_changing_decision(source):
    limits(daily_runs=1)
    with storage.database() as db:
        budget.record(db, "subtask", "codex", "cli_subscription", runs=1)
        tid = enqueue(db, source)
    assert subtasks._claim((), []) is None
    card = only_card()
    before = subtasks.execution(tid)
    with pytest.raises(HTTPException) as rejected:
        subtasks.post_message(tid, subtasks.SubtaskMessageBody(content="继续一下"))
    assert rejected.value.status_code == 409
    assert "主聊天" in rejected.value.detail and "继续或停下" in rejected.value.detail
    assert subtasks._claim((), []) is None
    after = subtasks.execution(tid)
    assert after["status"] == "paused_budget"
    for key in ("attempt", "messages", "steps"):
        assert after[key] == before[key]
    assert only_card()["decision"]["budget_pause"] == card["decision"]["budget_pause"]
    resolve(card, "grant_once")
    assert subtasks._claim((), [])["id"] == tid


def test_dreaming_skips_paid_fallback_after_local_failure(source, monkeypatch):
    monkeypatch.setattr(aux_llm, "routes", lambda: [("ollama", "test"), ("deepseek", "test")])
    attempted = []

    async def invoke(provider, *_args, **_kwargs):
        attempted.append(provider)
        raise OSError("model unavailable")

    monkeypatch.setattr(aux_llm, "_invoke", invoke)
    with budget.dreaming_run():
        assert aux_llm.complete([], structured=True) == {}
        assert aux_llm.complete([], structured=True) == {}
    assert attempted == ["ollama", "ollama"]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM budget_ledger WHERE scope='dreaming'").fetchone()[0] == 2


def test_dreaming_budget_keeps_basic_report_and_suppresses_more_model_calls(source, monkeypatch):
    limits(dreaming_calls=1)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("ollama", "test")])
    attempted = []

    async def invoke(provider, *_args, **_kwargs):
        attempted.append(provider)
        return "{}", 42, {}

    monkeypatch.setattr(aux_llm, "_invoke", invoke)

    def backfill(*_, **__):
        assert aux_llm.complete([], structured=True) == {}
        assert aux_llm.complete([], structured=True) == {}
        return {"reclassified": []}

    monkeypatch.setattr(routines.topics, "backfill_topics", backfill)
    monkeypatch.setattr(routines.topics, "reconcile_open_topics", lambda **_: None)
    monkeypatch.setattr(routines.dreaming, "_collect_plugin_dreaming_facts_sync", lambda *_: ())
    monkeypatch.setattr(routines.dreaming, "curate_wiki", lambda *_, **__: pytest.fail("optional stage ran"))
    monkeypatch.setattr(routines.dreaming, "extract_wiki_relations", lambda *_, **__: pytest.fail("optional stage ran"))
    report, *_ = routines._dream(datetime.now().astimezone(), "03:00", True)
    assert report["headline"] and budget.PAUSE_NOTICE in report["brief_note"]
    assert attempted == ["ollama"]
    with storage.database() as db:
        assert not db.execute("SELECT 1 FROM budget_pauses").fetchone()
        assert db.execute("SELECT tokens FROM budget_ledger WHERE scope='dreaming'").fetchone()[0] == 42


def test_api_tool_round_budget_pauses_at_checkpoint_before_next_call(source, monkeypatch):
    limits(pipeline_runs=1)
    called = []
    registry = ToolRegistry(safety_enabled=False)
    registry.register(ToolSpec("fixture", "fixture", {}, lambda: "precise result"))

    async def stream(_self, turn, _cancel):
        called.append(turn)
        yield RuntimeEvent("tool_calls", [{"id": "c1", "function": {"name": "fixture", "arguments": "{}"}}])
        yield RuntimeEvent("usage", 80, {"input_tokens": 75, "cached_input_tokens": 61, "output_tokens": 5})
        yield RuntimeEvent("done", None, {"finish_reason": "tool_calls"})

    async def progress(_):
        pass

    monkeypatch.setattr(OpenAICompatAdapter, "stream", stream)
    storage.set_settings({"web_search_mode": "off"})
    with storage.database() as db:
        tid = enqueue(db, source, provider="deepseek")
    task = subtasks._claim((), [])
    endpoint = runners.OpenAICompatEndpoint("https://api.example.test/v1/chat/completions", {})
    with pytest.raises(budget.BudgetExceeded) as pause:
        asyncio.run(runners.run_api_model(
            task, [{"role": "user", "content": "检查"}], progress, asyncio.Event(),
            registry=registry, endpoint=endpoint,
        ))
    assert len(called) == 1 and pause.value.hit.reason == "calls"
    assert pause.value.checkpoint[-1]["content"] == "precise result"
    with storage.database() as db:
        row = db.execute("SELECT sum(tokens),sum(effective_tokens),sum(cached_tokens) FROM budget_ledger WHERE execution_key=?",
                         (f"subtask:{tid}:1",)).fetchone()
        assert tuple(row) == (80, 26, 61)


def test_cli_emergency_pause_retains_session_and_resumes_on_user_grant(source, monkeypatch):
    limits(task_steps=2)
    monkeypatch.setattr(subtasks, "resolve_route", lambda *_, **__: ("codex", "test", None))
    completed = []

    async def runner(task, msgs, progress, cancel, on_session, activity, *, on_step, **kwargs):
        if task["attempt"] == 1:
            await on_session("preserved-native-session")
            # A runner can finish delivering buffered steps after cancellation.
            for n in range(5):
                await on_step({"item_id": str(n), "kind": "command", "status": "done", "title": f"步骤 {n}"})
            assert cancel.is_set()
            raise asyncio.CancelledError
        assert task["native_session_id"] == "preserved-native-session"
        assert "步骤" in task["_handoff_prompt"]
        completed.append(task["id"])
        return runners.RunnerResult("已接着完成。", tokens=120,
                                    meta={"input_tokens": 110, "cached_input_tokens": 105, "output_tokens": 10})

    monkeypatch.setattr(runners, "run_subtask", runner)
    with storage.database() as db:
        tid = enqueue(db, source)
    asyncio.run(subtasks.execute(subtasks._claim((), [])))
    assert subtasks.detail(tid)["status"] == "paused_budget"
    assert only_card()["decision"]["budget_pause"]["reason"] == "steps"
    resolve(only_card(), "grant_once")
    asyncio.run(subtasks.execute(subtasks._claim((), [])))
    assert completed == [tid]
    with storage.database() as db:
        row = db.execute("SELECT sum(steps),sum(effective_tokens) FROM budget_ledger WHERE scope='subtask'")
        assert tuple(row.fetchone()) == (5, 26)


def test_dreaming_cloud_token_ceiling_is_independent_of_run_limit(source, monkeypatch):
    limits(dreaming_tokens=100, daily_tokens=1000, dreaming_calls=20)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("deepseek", "test")])
    attempts = []

    async def invoke(*_, **__):
        attempts.append(True)
        return "{}", 100, {}

    monkeypatch.setattr(aux_llm, "_invoke", invoke)
    with budget.dreaming_run() as session:
        aux_llm.complete([], structured=True)
        aux_llm.complete([], structured=True)
        assert session.hit.scope == "dreaming"
    assert len(attempts) == 1
    with storage.database() as db:
        assert tuple(db.execute("SELECT status,reason FROM budget_dreaming_runs").fetchone()) == ("paused_budget", "tokens")


def test_native_search_retry_respects_api_call_ceiling(source, monkeypatch):
    from backend.runtime.adapters.openai_compat import NativeSearchFailure

    limits(pipeline_runs=1)
    attempted = []

    async def stream(_self, turn, _cancel):
        attempted.append(turn.web_backend)
        raise NativeSearchFailure("search rejected")
        yield  # noqa: B901

    async def progress(_):
        pass

    monkeypatch.setattr(OpenAICompatAdapter, "stream", stream)
    monkeypatch.setattr(OpenAICompatAdapter, "native_web_capability", lambda *_: "yes")
    with storage.database() as db:
        enqueue(db, source, provider="deepseek")
    task = subtasks._claim((), [])
    endpoint = runners.OpenAICompatEndpoint("https://api.example.test/v1/chat/completions", {})
    with pytest.raises(budget.BudgetExceeded) as pause:
        asyncio.run(runners.run_api_model(task, [{"role": "user", "content": "检查"}], progress,
                                          asyncio.Event(), endpoint=endpoint))
    assert attempted == ["native"] and pause.value.hit.reason == "calls"


@pytest.mark.parametrize(("usage_count", "expected"), [(1, (1000, 235, 850)), (2, (1420, 340, 1200))])
def test_metered_continuation_discounts_accumulated_usage(source, monkeypatch, usage_count, expected):
    class Adapter:
        async def stream(self, _turn, _cancel):
            yield RuntimeEvent("delta", "完成")
            usage = [(900, 850, 100), (400, 350, 20)]
            for incoming, cached, outgoing in usage[:usage_count]:
                yield RuntimeEvent("usage", incoming + outgoing, {
                    "input_tokens": incoming, "cached_input_tokens": cached, "output_tokens": outgoing,
                })
            yield RuntimeEvent("done", meta={"finish_reason": "stop"})

    monkeypatch.setattr(runtime_chat, "get_adapter", lambda _: Adapter())
    monkeypatch.setattr(config, "DEEPSEEK_BASE_URL", "https://api.example.test/v1")
    events = list(runtime_chat.stream_round(
        "deepseek", "test", [{"role": "user", "content": "继续检查"}], None,
        budget_pipeline="p", budget_execution="continuation:test",
    ))
    assert events[-1]["round_end"]["content"] == "完成"
    with storage.database() as db:
        (row,) = db.execute(
            """SELECT tier,calls,tokens,effective_tokens,cached_tokens FROM budget_ledger
               WHERE scope='continuation' AND pipeline_key='p'"""
        ).fetchall()
    assert tuple(row) == ("metered_api", 1, *expected)


def test_codex_deepseek_bridge_counts_paid_requests_at_upstream_boundary(source, monkeypatch):
    from backend.runtime import codex_deepseek

    assert budget.classify_billing_tier("codex", "deepseek-reasoner") == "metered_api"
    limits(pipeline_runs=1)
    requests = []

    async def upstream(data, _key):
        requests.append(data)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": "完成"}}],
            "usage": {"prompt_tokens": 10, "prompt_cache_hit_tokens": 9, "completion_tokens": 2, "total_tokens": 12},
        }

    async def metered(messages):
        return budget.reserve_api_call("subtask", "codex", "deepseek-reasoner", messages,
                                       pipeline="p", execution="test")

    def reader():
        body = json.dumps({"model": "deepseek-reasoner", "input": [
            {"role": "user", "content": "test"},
        ]}).encode()
        stream = asyncio.StreamReader()
        stream.feed_data(b"POST /v1/responses HTTP/1.1\r\nAuthorization: Bearer synthetic\r\n"
                         + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        stream.feed_eof()
        return stream

    async def run():
        settings = ("deepseek-reasoner", "synthetic", "fixture-key", True)
        assert (await codex_deepseek.respond(reader(), *settings, metered_request=metered)).startswith(b"HTTP/1.1 200")
        with pytest.raises(budget.BudgetExceeded):
            await codex_deepseek.respond(reader(), *settings, metered_request=metered)

    monkeypatch.setattr(codex_deepseek, "upstream", upstream)
    asyncio.run(run())
    assert len(requests) == 1
    with storage.database() as db:
        row = db.execute("SELECT tier,tokens,calls,effective_tokens,cached_tokens FROM budget_ledger").fetchone()
        assert tuple(row) == ("metered_api", 12, 1, 4, 9)


@pytest.mark.real_storage_init
def test_upgrade_preserves_existing_tasks_messages_and_plans(source):
    with storage.database() as db:
        first = enqueue(db, source)
    plan = continuations.schedule(source, continuations.Schedule(
        wait_for_subtask_ids=[first], instruction="保留计划",
    ))
    with storage.database() as db:
        db.execute(
            """INSERT INTO subtask_messages(subtask_id, turn_seq, role, source, mode, content, status, created_at)
               VALUES(?,1,'user','main_chat','queue','原始进度','pending',?)""", (first, subtasks.now()),
        )
    with storage.database() as db:
        # Recreate the previous table definitions with their data and dependent references intact.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP INDEX continuation_event")
        db.execute("ALTER TABLE continuation_plans DROP COLUMN wait_for_event")
        for name, new_column in (("subtasks", "pipeline_key"), ("continuation_plans", "budget_checkpoint")):
            definition = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
            definition = definition.replace(f"CREATE TABLE {name}", f"CREATE TABLE {name}_old", 1)
            definition = definition.replace(",'paused_budget'", "")
            # SQLite may append additional v5 columns after the removed field.
            definition = re.sub(rf",\s*{new_column} TEXT\b", "", definition)
            columns = ", ".join(r["name"] for r in db.execute(f"PRAGMA table_info({name})")
                                if r["name"] != new_column)
            db.execute(definition)
            db.execute(f"INSERT INTO {name}_old({columns}) SELECT {columns} FROM {name}")
            db.execute(f"DROP TABLE {name}")
            db.execute(f"ALTER TABLE {name}_old RENAME TO {name}")
    storage.init()
    storage.init()
    with storage.database() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT content FROM subtask_messages WHERE subtask_id=?", (first,)).fetchone()[0] == "原始进度"
        assert db.execute("SELECT next_instruction FROM continuation_plans WHERE id=?", (plan["id"],)).fetchone()[0] == "保留计划"
        db.execute("UPDATE subtasks SET status='paused_budget' WHERE id=?", (first,))
        db.execute("UPDATE continuation_plans SET status='paused_budget' WHERE id=?", (plan["id"],))


@pytest.mark.parametrize("scope", ["pipeline", "daily", "dreaming"])
def test_effective_tokens_discounts_cached_input_and_enforces_cli_subscription(source, scope):
    limits(pipeline_tokens=101 if scope == "pipeline" else 1_000,
           daily_tokens=101 if scope == "daily" else 1_000,
           dreaming_tokens=101 if scope == "dreaming" else 1_000)
    dreaming = "d" if scope == "dreaming" else None
    pipeline = None if dreaming else "p"
    ledger_scope = "dreaming" if dreaming else "subtask"
    usage = {"input_tokens": 960, "cached_input_tokens": 951, "output_tokens": 6}
    assert budget.effective_tokens(usage, reported=15) == 111
    assert budget.effective_tokens({"input_tokens": 80, "output_tokens": 10}, reported=75) == 75
    with storage.database() as db:
        for provider, tier in (("agy", "cli_subscription"), ("ollama", "local_free")):
            budget.record(db, ledger_scope, provider, tier, pipeline=pipeline, execution=dreaming,
                          estimated=2_000_000)
        assert budget.check(db, "cli_subscription", pipeline=pipeline, dreaming=dreaming) is None
        entry = budget.record(db, ledger_scope, "claude", "cli_subscription", pipeline=pipeline, execution=dreaming,
                              reported=15, usage=usage)
        row = db.execute("SELECT tokens,effective_tokens,cached_tokens,estimated FROM budget_ledger WHERE id=?",
                         (entry,)).fetchone()
        assert tuple(row) == (15, 111, 951, 0)
        hit = budget.check(db, "cli_subscription", pipeline=pipeline, dreaming=dreaming)
        assert (hit.scope, hit.reason, hit.used, hit.limit) == (scope, "tokens", 111, 101)
        assert budget.check(db, "local_free", pipeline=pipeline, dreaming=dreaming) is None


@pytest.mark.real_storage_init
def test_legacy_gross_cli_ledger_rows_do_not_trigger_pause_on_upgrade(source):
    with storage.database() as db:
        for column in ("effective_tokens", "cached_tokens"):
            db.execute(f"ALTER TABLE budget_ledger DROP COLUMN {column}")
        db.executemany(
            """INSERT INTO budget_ledger(day,scope,pipeline_key,provider,tier,tokens)
               VALUES(?,'subtask','p',?,?,?)""",
            [(budget.local_day(), "codex", "cli_subscription", 197_000_000),
             (budget.local_day(), "deepseek", "metered_api", 250)],
        )
        budget.ensure_schema(db)
        budget.ensure_schema(db)
        assert budget.check(db, "cli_subscription", pipeline="p") is None
        assert tuple(db.execute("SELECT effective_tokens,cached_tokens FROM budget_ledger LIMIT 1").fetchone()) == (None, 0)
        storage.write_settings(db, {"budget_preset": "custom", "budget_pipeline_tokens": 250})
        hit = budget.check(db, "cli_subscription", pipeline="p")
        assert (hit.reason, hit.used) == ("tokens", 250)


@pytest.mark.real_storage_init
def test_custom_legacy_preset_token_migration_preserves_manual_values(source):
    limits(daily_tokens=1_500_000, pipeline_tokens=250_000, dreaming_tokens=300_000, daily_runs=120)
    with storage.database() as db:
        db.execute("DELETE FROM settings WHERE key='budget_limits_version'")
        budget.ensure_schema(db)
        saved = storage.get_settings(db)
        assert saved["budget_limits_version"] == "3"
        assert saved["budget_daily_tokens"] == "1500000"
        assert saved["budget_pipeline_tokens"] == "250000"
        assert saved["budget_dreaming_tokens"] == "300000"
        assert saved["budget_daily_runs"] == "120"
        storage.write_settings(db, {"budget_daily_tokens": 1_500_000})
        budget.ensure_schema(db)
        assert storage.get_settings(db)["budget_daily_tokens"] == "1500000"


def test_pause_card_copy_distinguishes_daily_vs_pipeline_and_settings_accepts_relaxed_custom(batch_a_client):
    async def verify():
        async with batch_a_client() as client:
            endpoint = "/api/settings"
            response = await client.put(endpoint, json={"budget_preset": "relaxed"})
            assert response.status_code == 200 and response.json()["budget_daily_tokens"] == "360000000"
            response = await client.put(endpoint, json={"budget_preset": "custom"})
            assert response.status_code == 200 and response.json()["budget_daily_tokens"] == "360000000"
            response = await client.put(endpoint, json={"budget_daily_tokens": 125_000_000,
                                                         "budget_pipeline_tokens": 500_000_000})
            assert response.status_code == 200 and response.json()["budget_daily_tokens"] == "125000000"
            for name, cap in (("daily", 1_000_000_000), ("pipeline", 500_000_000), ("dreaming", 100_000_000)):
                assert (await client.put(endpoint, json={f"budget_{name}_tokens": cap + 1})).status_code == 422

    asyncio.run(verify())
    with storage.database() as db:
        for wid, (scope, subject, title, amount, shown, label) in enumerate((
            ("daily", "今日全部后台任务", "今日后台任务已暂停", 120_000_000, "1.2 亿", "今日追加"),
            ("pipeline", "当前任务链", "当前任务链已暂停", 40_000_000, "4,000 万", "为本条任务追加"),
        ), start=1):
            hit = budget.LimitHit(scope, str(wid), "tokens", amount, amount)
            mid = budget._publish_pause(db, hit, "subtask", wid)
            turn = storage.fetch_turn(db, mid)
            assert f"约 {shown} Token" in turn["reply"] and subject in turn["reply"]
            assert turn["decision"]["title"] == title
            assert turn["decision"]["questions"][0]["options"][0]["label"].startswith(label)
            assert turn["decision"]["budget_pause"]["used"] == amount
            assert db.execute("SELECT context_kind FROM messages WHERE id=?", (mid,)).fetchone()[0] == "system_notice"


def test_dreaming_subscription_usage_is_settled_and_can_fall_back_to_local(source, monkeypatch):
    limits(dreaming_tokens=100, daily_tokens=1000)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("codex", "test"), ("ollama", "test")])
    attempted = []

    async def stream(turn, cancel):
        yield RuntimeEvent("delta", "夜间整理")
        yield RuntimeEvent("usage", 966, {"input_tokens": 960, "cached_input_tokens": 951, "output_tokens": 6})

    async def invoke(provider, *args, **kwargs):
        attempted.append(provider)
        if provider == "codex":
            return await aux_llm._collect_adapter(SimpleNamespace(stream=stream), None, deadline=2)
        return "本机整理", None, {}

    monkeypatch.setattr(aux_llm, "_invoke", invoke)
    with budget.dreaming_run() as session:
        assert aux_llm.complete([]) == "夜间整理"
        assert aux_llm.complete([]) == "本机整理"
        assert session.cloud_limit_hit and (session.hit.scope, session.hit.used) == ("dreaming", 111)
    assert attempted == ["codex", "ollama"]
    with storage.database() as db:
        row = db.execute("SELECT tokens,effective_tokens,cached_tokens FROM budget_ledger WHERE provider='codex'")
        assert tuple(row.fetchone()) == (966, 111, 951)


@pytest.mark.real_storage_init
def test_legacy_preset_migration_refreshes_stored_limits(source):
    storage.set_settings({"budget_preset": "relaxed", "budget_daily_tokens": 5_000_000, "budget_pipeline_runs": 60})
    with storage.database() as db:
        db.execute("DELETE FROM settings WHERE key='budget_limits_version'")
        budget.ensure_schema(db)
        saved = storage.get_settings(db)
        assert saved["budget_limits_version"] == "3"
        assert saved["budget_daily_tokens"] == "360000000"
        assert saved["budget_pipeline_runs"] == "150"


@pytest.mark.real_storage_init
@pytest.mark.parametrize("preset", ["balanced", "custom"])
def test_v2_daily_upgrade_preserves_explicit_old_defaults(source, preset):
    old = dict(
        daily_tokens=40_000_000,
        daily_runs=300,
        dreaming_tokens=1_500_000,
        dreaming_calls=30,
    )
    limits(**old)
    storage.set_settings({"budget_preset": preset})
    with storage.database() as db:
        db.execute("UPDATE settings SET value='2' WHERE key='budget_limits_version'")
        budget.ensure_schema(db)
        budget.ensure_schema(db)
        saved = storage.get_settings(db)
        assert saved["budget_limits_version"] == "3"
        expected = (
            old
            if preset == "custom"
            else dict(
                daily_tokens=120_000_000,
                daily_runs=900,
                dreaming_tokens=4_500_000,
                dreaming_calls=90,
            )
        )
        for key, value in expected.items():
            assert budget.settings(db)[key] == value == int(saved[f"budget_{key}"])
