"""Context depth, staged summaries, and native prompt rotation contracts."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from backend.agent import cli_chat, compaction, harness
from backend.agent import tools as agent_tools
from backend.core import config, storage, telemetry
from backend.runtime import aux_llm, subtasks
from backend.runtime.adapters import claude, codex, dsh_acp, openai_compat
from backend.runtime.adapters.base import RuntimeEvent, RuntimeTurn


@pytest.fixture
def home(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.delenv("NEKO_CONTEXT_ROTATE_MAX_TOKENS", raising=False)
    monkeypatch.delenv("CODEX_CODE_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.delenv("NEKO_CONTEXT_V2", raising=False)
    monkeypatch.delenv("NEKO_ASYNC_PRECOMPUTE", raising=False)
    init_test_db()
    yield tmp_path


def _turns(count, *, content="讨论项目"):
    with storage.database() as db:
        ids = [db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) "
            "VALUES('work',?,'已经处理',datetime('now'),0)", (content,),
        ).lastrowid for _ in range(count)]
    return ids


def _trace(mid, depth, *, epoch=0, provider="codex"):
    trace = telemetry.Trace()
    trace.add_usage({"input_tokens": depth * 3, "context_tokens": depth})
    with storage.database() as db:
        trace.save(db, provider, "default", "ok", turn_id=mid, session_epoch=epoch)


def _native(mid):
    storage.set_settings({"codex_main_thread_id": "native-thread", "codex_main_thread_last_mid": str(mid)})


def test_profile_context_is_namespaced_and_fenced_by_epoch(home, monkeypatch):
    pid = "sample-profile"
    monkeypatch.setenv("SAMPLE-PROFILE_CONTEXT_WINDOW", "128000")
    monkeypatch.setattr(compaction.runtime_registry, "is_profile", lambda provider: provider == pid)
    monkeypatch.setenv("CODEX_CODE_AUTO_COMPACT_WINDOW", "12000")
    mid, = _turns(1)
    _trace(mid, 10500, provider=pid)
    cli_chat._save_native_session(pid, "route", "session", mid, context={"scope": "work"}, epoch=0)
    with storage.database() as db:
        waterline = compaction.turn_waterline(db, pid, "default")
        assert waterline["session_mode"] == "native_thread"
        assert waterline["context_tokens"] == 10500
        assert waterline["rotate_limit_tokens"] == 10800
        settings = storage.get_settings(db)
        assert settings[f"provider_thread:{pid}:scope"] == "work"
        assert not settings["codex_main_thread_id"]
        compaction._advance_epoch(db, 0)
    cli_chat._save_native_session(pid, "route", "stale", epoch=0)
    assert cli_chat._load_native_session(pid, "route") == ""
    assert not storage.get_settings()[f"provider_thread:{pid}:scope"]


def test_trace_uses_last_step_depth_and_legacy_rows_remain_readable(home):
    ids = _turns(2)
    _native(ids[-1])
    trace = telemetry.Trace()
    trace.add_usage({"input_tokens": 22000, "context_tokens": 22000})
    trace.add_usage({"input_tokens": 23000, "context_tokens": 23000})
    trace.add_usage({"input_tokens": 24000, "context_tokens": 24000})
    with storage.database() as db:
        trace.save(db, "codex", "default", "ok", turn_id=ids[-1], session_epoch=0)
        row = db.execute("SELECT input_tokens,context_tokens FROM runtime_traces ORDER BY id DESC LIMIT 1").fetchone()
        assert tuple(row) == (69000, 24000)
        assert compaction.latest_context_tokens(db, "codex", "default") == 24000
        db.execute("DELETE FROM runtime_traces")
        db.execute(
            "INSERT INTO runtime_traces(turn_id,provider,model,total_ms,input_tokens,tool_calls,tool_errors,tool_ms,outcome) "
            "VALUES(?,'codex','default',1,1234,0,0,0,'ok')", (ids[-1],),
        )
        assert compaction.latest_context_tokens(db, "codex", "default") == 1234


def test_stateless_and_acp_usage_report_prompt_depth():
    event = openai_compat._usage_event({"prompt_tokens": 2300, "completion_tokens": 100})
    assert event.meta["context_tokens"] == 2300
    assert event.meta["input_tokens"] == 2300
    projection = dsh_acp.Projection("/tmp")
    event = dsh_acp._update({
        "method": "session/update", "params": {"sessionId": "s", "update": {
            "sessionUpdate": "usage_update", "used": 7100,
            "usage": {"inputTokens": 22000, "outputTokens": 100},
        }},
    }, "s", projection)
    assert event.meta["context_tokens"] == 7100
    assert event.meta["input_tokens"] == 22000


def test_codex_multi_step_bill_does_not_inflate_depth(home, monkeypatch):
    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    monkeypatch.setattr(adapter, "_command", lambda **kw: ["codex"])
    monkeypatch.setattr(adapter, "_env", lambda: {})

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield None

    class Rpc:
        def __init__(self):
            self.frames = iter([
                {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {
                    "inputTokens": 22000, "outputTokens": 100,
                }}}},
                {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {
                    "inputTokens": 23000, "outputTokens": 100,
                }}}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ])

        async def request(self, method, params, **kwargs):
            return {"thread": {"id": "session"}} if method == "thread/start" else {"turn": {"id": "turn"}}

        async def next_notification(self, cancel_event):
            return next(self.frames)

    async def initialize(*args, **kwargs):
        return Rpc(), False

    monkeypatch.setattr(codex, "managed_process", process)
    monkeypatch.setattr(adapter, "_initialize", initialize)

    async def collect():
        return [event async for event in adapter.stream(RuntimeTurn(
            messages=[{"role": "user", "content": "继续"}], workdir=str(home),
        ))]

    usage = next(event for event in asyncio.run(collect()) if event.kind == "usage")
    assert usage.meta["input_tokens"] == 45000
    assert usage.meta["context_tokens"] == 23000


def test_claude_multi_step_result_keeps_last_assistant_depth(home, monkeypatch):
    adapter = claude.ClaudeBareAdapter()
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    frames = iter([
        {"type": "system", "subtype": "init", "session_id": "session"},
        {"type": "assistant", "message": {"usage": {
            "input_tokens": 10, "cache_read_input_tokens": 90,
        }, "content": []}},
        {"type": "assistant", "message": {"usage": {
            "input_tokens": 20, "cache_read_input_tokens": 110,
        }, "content": []}},
        {"type": "result", "subtype": "success", "is_error": False,
         "result": "完成", "usage": {"input_tokens": 200, "output_tokens": 10}},
    ])

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield None

    async def read(*args, **kwargs):
        return next(frames), False

    async def send(*args, **kwargs):
        pass

    monkeypatch.setattr(claude, "managed_process", process)
    monkeypatch.setattr(claude, "_read_frame_or_steer", read)
    monkeypatch.setattr(claude, "send_jsonl", send)

    async def collect():
        return [event async for event in adapter.stream(RuntimeTurn(
            messages=[{"role": "user", "content": "继续"}], workdir=str(home),
        ))]

    usage = next(event for event in asyncio.run(collect()) if event.kind == "usage")
    assert usage.meta["input_tokens"] == 200
    assert usage.meta["context_tokens"] == 130


@pytest.mark.parametrize("window,expected", [
    (8192, 5734), (32000, 22400), (128000, 89600),
    (200000, 140000), (272000, 190400), (983000, 688100), (1000000, 700000),
])
def test_shared_waterline_scales_and_caps(home, monkeypatch, window, expected):
    monkeypatch.setenv("CODEX_CONTEXT_WINDOW", str(window))
    assert compaction.effective_rotate_tokens("codex", "default", storage.get_settings()) == expected
    monkeypatch.setenv("CODEX_CODE_AUTO_COMPACT_WINDOW", "10000")
    assert compaction.effective_rotate_tokens("codex", "default", storage.get_settings()) == min(expected, 9000)


@pytest.mark.parametrize("saved,override,expected", [
    (None, "", 190400), ("0", "-1", 190400), ("bad", "0", 190400),
    (125000, "invalid", 125000), ("125000", "150000", 150000),
    (None, "80000", 80000), ("300000", "", 190400),
])
def test_explicit_rotation_caps(monkeypatch, saved, override, expected):
    monkeypatch.setattr(compaction, "context_window", lambda *_: 272000)
    monkeypatch.setenv("NEKO_CONTEXT_ROTATE_MAX_TOKENS", override)
    settings = {"context_rotate_max_tokens": saved}
    assert compaction.effective_rotate_tokens("example", "sample", settings) == expected


def test_rotation_cap_can_be_cleared_without_resetting_other_settings(home, monkeypatch):
    from backend.api import settings

    monkeypatch.setattr(compaction, "context_window", lambda *_: 1000000)
    settings.update_settings(settings.SettingsPatch(context_rotate_max_tokens=125000))
    settings.update_settings(settings.SettingsPatch(context_idle_rotate_hours=7))
    assert compaction.effective_rotate_tokens("example", "sample", storage.get_settings()) == 125000
    settings.update_settings(settings.SettingsPatch(context_rotate_max_tokens=None))
    saved = storage.get_settings()
    assert saved["context_idle_rotate_hours"] == "7"
    assert compaction.effective_rotate_tokens("example", "sample", saved) == 700000


def test_stateless_turn_limit_covers_every_dropped_turn(home):
    limit = compaction.prompt_budget("deepseek", "default")[0]
    assert limit == 40
    ids = _turns(limit)
    next_id = ids[-1] + 1
    result = compaction.prepare_turn_rotation(before_id=next_id, provider="deepseek", model="default")
    assert result and result["compaction"]["quality"] == "rule"
    with storage.database() as db:
        boundary = result["compaction"]["upto_message_id"]
        assert boundary == ids[-compaction.KEEP_RECENT_TURNS - 1]
        messages = storage.context_messages(db, "system", "新问题", None, next_id, recent_limit=limit)
        visible = "\n".join(str(message["content"]) for message in messages)
        assert len([m for m in messages if m["role"] == "assistant"]) == compaction.KEEP_RECENT_TURNS
        assert "Conversation summary" in visible
        assert compaction.turn_waterline(db, "deepseek", "default")["auto_compact_turns"] == limit


def test_native_bootstrap_and_delta_skip_unchanged_cold_content(home):
    env = harness.PromptEnvelope(
        "L0 static", "", "hash", scope="空间索引 " + "甲" * 700,
        directory="Wiki 目录 " + "乙" * 1600,
        ledger="## 当前未闭环账本（实时真值）\n- #1 任务",
        wiki_hits=(("7", "- page_id=7 · 重要摘要"),),
    )
    prompt = cli_chat.NativePrompt(env, "会话上下文摘要\n" + "丙" * 500)
    messages = [{"role": "system", "content": "L0 static"}, {"role": "user", "content": "继续"}]
    settings = {"codex_main_thread_scope": env.scope, "codex_main_thread_ledger_hash": ""}
    full, fallback, _, saved = cli_chat._native_payloads(
        messages, prompt, settings, "codex", [], "[ctx: 1k/160k]", resumed=False,
    )
    settings.update({f"codex_main_thread_{key}": value for key, value in saved.items()})
    delta, _, _, _ = cli_chat._native_payloads(
        messages, prompt, settings, "codex", [], "[ctx: 1k/160k]", resumed=True,
    )
    assert "<session_bootstrap>" in full and "会话上下文摘要" in full
    assert fallback == full
    assert len(full.split("</session_bootstrap>", 1)[0]) <= cli_chat._BOOTSTRAP_CHARS
    assert "<session_bootstrap>" not in delta
    assert "会话上下文摘要" not in delta and "Wiki 目录" not in delta
    assert "当前未闭环账本" not in delta
    assert len(delta.encode()) < len(full.encode()) * 0.2
    settings["codex_main_thread_ledger_hash"] = "changed"
    changed, _, _, _ = cli_chat._native_payloads(
        messages, prompt, settings, "codex", [], "", resumed=True,
    )
    assert "当前未闭环账本" in changed


def test_in_turn_native_followup_keeps_bootstrap_single_use(home, monkeypatch):
    captured = []

    class FakeCodex:
        supports_mcp = True

        async def stream(self, turn, cancel_event=None):
            captured.append(turn)
            yield RuntimeEvent("session", turn.session_id or "session", {"resumed": bool(turn.session_id)})
            yield RuntimeEvent("delta", "完成", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: FakeCodex())
    mid = _turns(1)[0]
    env = harness.PromptEnvelope("L0", "", "hash", directory="目录条目", ledger="账本条目")
    prompt = cli_chat.NativePrompt(env, "旧摘要", epoch=0)
    session_state = {}
    context = {"turn": {"id": mid}, "core_tools": [], "blocked_tools": []}
    for text in ("第一步", "第二步"):
        list(cli_chat.stream(
            "codex", "default", [{"role": "system", "content": "L0"}, {"role": "user", "content": text}],
            [], prefix_hash="hash", session_state=session_state, mcp_turn_ctx=context, native_prompt=prompt,
        ))
    assert len(captured) == 2
    assert "<session_bootstrap>" in captured[0].user_text
    assert "<session_bootstrap>" not in captured[1].user_text
    assert "<turn_delta>" in captured[1].user_text
    assert "<session_bootstrap>" in captured[1].fallback_prompt


def _stage(monkeypatch, ids):
    submitted = []
    monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda *a, **k: "### 当前目标与进行中话题\n- 高质量摘要")
    from backend.knowledge import organizer

    monkeypatch.setattr(organizer, "submit_context", lambda work, *args: submitted.append((work, args)) or True)
    assert compaction.maybe_schedule_precompute("codex", "default", 0, ids[-1])
    assert not compaction.maybe_schedule_precompute("codex", "default", 0, ids[-1])
    assert len(submitted) == 1
    return submitted


def test_soft_stage_is_async_deduplicated_and_hard_cut_reuses_summary(home, monkeypatch):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    submitted = _stage(monkeypatch, ids)
    assert storage.get_settings()["codex_main_thread_id"] == "native-thread"
    work, args = submitted[0]
    work(*args)
    with storage.database() as db:
        pending = compaction.context_state(db)["pending_summary"]
        assert pending and pending["quality"] == "llm"
        staged_id = db.execute("SELECT id FROM session_compactions WHERE status='staged'").fetchone()[0]
        assert db.execute("SELECT count(*) FROM session_compactions WHERE status='active'").fetchone()[0] == 0
    _trace(ids[-1], 95000)

    def unexpected_summary(*args, **kwargs):
        pytest.fail("hard cut must adopt the staged summary without recomputing it")

    monkeypatch.setattr(compaction, "_llm_summary", unexpected_summary)
    monkeypatch.setattr(compaction, "_deterministic_summary", unexpected_summary)
    result = compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="codex", model="default")
    assert result["compaction"]["id"] == staged_id
    assert result["compaction"]["quality"] == "llm"
    assert storage.get_settings()["codex_main_thread_id"] == ""
    with storage.database() as db:
        assert compaction.session_epoch(db) == 1
        assert db.execute("SELECT count(*) FROM session_compactions WHERE status='staged'").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["handoff", "manual"])
def test_old_background_job_cannot_write_after_context_change(home, monkeypatch, change):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    submitted = _stage(monkeypatch, ids)
    if change == "handoff":
        compaction.prepare_handoff("codex", "default", "claude", "default")
    else:
        assert compaction.compact_session(force=True, use_llm=False)["compacted"]
    work, args = submitted[0]
    work(*args)
    with storage.database() as db:
        assert compaction.session_epoch(db) == 1
        assert db.execute("SELECT count(*) FROM session_compactions WHERE status='staged'").fetchone()[0] == 0


def test_failed_prewrite_falls_back_then_repairs_in_background(home, monkeypatch):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    submitted = _stage(monkeypatch, ids)
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda *a, **k: "")
    work, args = submitted[0]
    work(*args)
    _trace(ids[-1], 95000)
    result = compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="codex", model="default")
    assert result["compaction"]["quality"] == "rule"
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda *a, **k: "### 当前目标与进行中话题\n- 修复摘要")
    new_id = _turns(1)[0]
    assert compaction.maybe_schedule_precompute("codex", "default", 1, new_id)
    assert len(submitted) == 2
    work, args = submitted[1]
    compaction._failures[(home, 1)] = (1, 0)
    work(*args)
    assert (home, 1) not in compaction._failures
    with storage.database() as db:
        assert db.execute("SELECT quality FROM session_compactions WHERE status='active'").fetchone()[0] == "llm"
    assert not compaction.maybe_schedule_precompute("codex", "default", 1, new_id)


def test_idle_uses_only_existing_llm_summary(home, monkeypatch):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    old = (datetime.now().astimezone() - timedelta(hours=5)).isoformat()
    storage.set_settings({"codex_main_thread_last_active_at": old})
    assert compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="codex", model="default") is None
    submitted = _stage(monkeypatch, ids)
    work, args = submitted[0]
    work(*args)
    result = compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="codex", model="default")
    assert result["compaction"]["trigger_reason"] == "idle"


def test_preference_choice_defers_native_rotation_until_safety_margin(home):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 95000)
    assert compaction.prepare_turn_rotation(
        before_id=ids[-1] + 1, provider="codex", model="default", preference_choice=True,
    ) is None
    assert storage.get_settings()["codex_main_thread_id"] == "native-thread"
    _trace(ids[-1], 105000)
    result = compaction.prepare_turn_rotation(
        before_id=ids[-1] + 1, provider="codex", model="default", preference_choice=True,
    )
    assert result and storage.get_settings()["codex_main_thread_id"] == ""


def test_subtask_report_defaults_to_small_pointer(home, monkeypatch):
    huge = "详情" * 5000
    row = {
        "id": 7, "title": "调查", "status": "done", "target_provider": "codex",
        "target_model": "default", "target_effort": "high", "result": huge,
        "report_path": "/tmp/report.md", "report_chars": len(huge),
        "created_at": "2026-01-01", "finished_at": "2026-01-02", "tokens": 100,
    }
    execution = {
        "delivery_status": "done", "blocker_kind": "none",
        "steps": [{"kind": "analysis", "output_preview": huge}],
        "stats": {}, "closeout": {"status": "done", "answer": "已完成", "did": "调查"},
        "live_output": huge,
    }
    monkeypatch.setattr(subtasks, "detail", lambda tid: row)
    monkeypatch.setattr(subtasks, "execution", lambda tid: execution)
    ok, payload, _, _ = agent_tools.execute_tool("get_subtask_result", {"subtask_id": 7},
                                                   {"id": 1, "_known_tasks": {7}})
    assert ok
    subtask = payload["subtask"]
    assert subtask["report_path"] == "/tmp/report.md"
    assert subtask["closeout"]["answer"] == "已完成"
    assert subtask["blocker_kind"] == "none"
    assert subtask["steps"] == [] and subtask["live_buffer"] == ""
    assert len(str(payload)) < 1500


def test_context_status_matches_waterline_and_staged_state(home, monkeypatch):
    from backend.api import settings as api_settings

    monkeypatch.setattr(api_settings, "selection", lambda: ("codex", "default"))
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    submitted = _stage(monkeypatch, ids)
    with storage.database() as db:
        state = compaction.context_state(db)
    assert state["session_mode"] == "native_thread"
    assert state["context_tokens"] == 70000
    assert state["rotate_limit_tokens"] == 89600
    assert state["rotation_state"] == "precomputing"
    work, args = submitted[0]
    work(*args)
    assert compaction.context_state()["rotation_state"] == "ready_to_rotate"


@pytest.mark.parametrize("source", ["instructions", "settings", "tool"])
def test_main_route_change_rolls_back_and_retries_once(home, monkeypatch, source):
    from backend.agent import preferences
    from backend.api import settings

    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["default", "other"]})
    monkeypatch.setattr(settings, "_effective_auto_provider", lambda: "codex")
    preferences.save("主 Agent：codex default\n")
    _native(_turns(2)[-1])

    def change():
        if source == "instructions":
            return settings.update_instructions(settings.Instructions(content="主 Agent：codex other"))
        if source == "tool":
            return preferences.manage({"action": "upsert", "key": "main", "provider": "codex", "model": "other"})
        return settings.update_settings(settings.SettingsPatch(codex_model="other"))

    prepare = compaction.prepare_handoff

    def fail(*args):
        prepare(*args)
        raise RuntimeError("handoff failed")

    with monkeypatch.context() as patch:
        patch.setattr(compaction, "prepare_handoff", fail)
        with pytest.raises(RuntimeError, match="handoff failed"):
            change()
    assert settings.selection() == ("codex", "default")
    assert not storage.get_settings()["codex_model"]
    assert storage.get_settings()["codex_main_thread_id"] == "native-thread"
    assert not (storage.MEM / "session_summary.md").exists()
    change()
    change()
    assert settings.selection() == ("codex", "other")
    with storage.database() as db:
        assert compaction.session_epoch(db) == 1
        assert compaction._latest_handoff(db)["to_model"] == "other"
        assert not storage.get_settings(db)["codex_main_thread_id"]


def test_auto_route_model_change_and_clear(home, monkeypatch):
    from backend.api import settings

    _turns(1)
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["default", "other"]})
    monkeypatch.setattr(settings, "_effective_auto_provider", lambda: "codex")
    for model, target in (("other", "other"), ("", "default")):
        result = settings.update_settings(settings.SettingsPatch(codex_model=model))
        assert result["handoff"]["to_model"] == target
        assert result["main_provider"] == "auto"


def test_repair_includes_merged_source_at_summary_boundary(home, monkeypatch):
    first, merged, target = _turns(3)
    with storage.database() as db:
        db.execute("UPDATE messages SET steer_status='merged', merged_into_id=?, content='补充条件', reply='' WHERE id=?",
                   (target, merged))
        assert [r["id"] for r in compaction._source_rows(db, 0, target)] == [first]
    _native(target)
    _trace(target, 95000)
    result = compaction.prepare_turn_rotation(target + 1, provider="codex", model="default")
    assert result["compaction"]["upto_message_id"] == merged
    inputs = []
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda prev, turns, *a, **kw: inputs.append(turns) or "修复摘要")
    compaction._precompute((home, 1), target, True)
    assert "补充条件" in inputs[0] and f"[#{target} " not in inputs[0]
    assert "修复摘要" in (storage.MEM / "session_summary.md").read_text()


@pytest.mark.parametrize("filtered", [False, True])
def test_single_hard_limit_retires_even_without_safe_rows(home, filtered):
    mid = _turns(1)[0]
    _native(mid)
    _trace(mid, 110000)
    if filtered:
        with storage.database() as db:
            db.execute("UPDATE messages SET system_record=1 WHERE id=?", (mid,))
    result = compaction.prepare_turn_rotation(mid + 1, provider="codex", model="default")
    assert not storage.get_settings()["codex_main_thread_id"]
    with storage.database() as db:
        assert compaction.session_epoch(db) == 1
        assert not compaction.latest_context_tokens(db, "codex", "default")
    if filtered:
        assert result["compaction"] is None
    else:
        assert result["compaction"]["upto_message_id"] == mid


def test_measured_depth_includes_current_input_once(home):
    mid = _turns(1)[0]
    _native(mid)
    _trace(mid, 89000)
    with storage.database() as db:
        assert not compaction.turn_waterline(db, "codex", "default")["needs_compact"]
        state = compaction.turn_waterline(db, "codex", "default", before_id=mid + 1, input_chars=1600)
        assert state["context_tokens"] == 90000 and state["needs_compact"]
        assert state["token_source"] == "measured"


def test_tool_free_final_round_switch_preserves_calls_and_mid(home, monkeypatch):
    import json

    captured = []

    class Adapter:
        supports_mcp = True

        async def stream(self, turn, cancel_event=None):
            captured.append(turn)
            yield RuntimeEvent("session", "fresh")
            yield RuntimeEvent("delta", "完成", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: Adapter())
    mid = _turns(2)[-1]
    env = harness.PromptEnvelope("L0", "", "hash", ledger="账本")
    prompt = cli_chat.NativePrompt(env, epoch=0, mid=mid, turn_start=3)
    messages = [
        {"role": "system", "content": "L0"}, {"role": "user", "content": "历史"},
        {"role": "assistant", "content": "旧回复"}, {"role": "user", "content": "本轮"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "tool_call_id": "a", "content": "结果一"},
        {"role": "tool", "tool_call_id": "b", "content": "结果二"},
    ]
    list(cli_chat.stream("codex", "default", messages, None, prefix_hash="hash", native_prompt=prompt,
                         session_state={"session_id": "old", "session_key": "mcp=1"}))
    assert not captured[0].session_id
    for text in (captured[0].user_text, captured[0].fallback_prompt):
        assert json.loads(text[text.index('{"tools"'):]) == {"tools": [], "messages": messages[3:]}
        assert text.count("历史") == 1
    assert storage.get_settings()["codex_main_thread_last_mid"] == str(mid)


def test_mirror_reads_only_committed_latest_summary(home, monkeypatch):
    _turns(8)
    published = []

    def observe(comp):
        with storage.database() as reader:
            published.append((comp, compaction._latest_compaction(reader)))

    monkeypatch.setattr(compaction, "_write_summary_mirror", observe)
    compaction.compact_session(force=True, use_llm=False)
    _turns(2)
    compaction.prepare_handoff("codex", "default", "claude", "default")
    mid = _turns(1)[0]
    _native(mid)
    _trace(mid, 95000, epoch=2)
    compaction.prepare_turn_rotation(provider="codex", model="default")
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda *a, **kw: "新摘要")
    compaction._precompute((home, 3), mid, True)
    assert len(published) == 4
    assert all(mirror == committed for mirror, committed in published)
    assert published[-1][0]["summary"] == "新摘要"


def test_handoff_chain_never_resurrects_older_pending_record(home):
    _turns(1)
    first = compaction.prepare_handoff("codex", "a", "auto", "b")
    last = compaction.prepare_handoff("auto", "b", "claude", "c")
    with storage.database() as db:
        assert db.execute("SELECT consumed FROM model_handoffs WHERE id=?", (first["id"],)).fetchone()[0]
    compaction.mark_handoff_consumed(first["id"])
    with storage.database() as db:
        assert compaction.pending_handoff_for_prompt(db, "claude")[0] == last["id"]
    compaction.mark_handoff_consumed(last["id"])
    compaction.mark_handoff_consumed(last["id"])
    with storage.database() as db:
        # Simulate legacy rows left pending by a previous release.
        db.execute("UPDATE model_handoffs SET consumed=0 WHERE id=?", (first["id"],))
        assert compaction.pending_handoff_for_prompt(db, "codex") == (None, None)


def test_final_native_prompt_tracks_steered_mid_without_enabling_tools(home, monkeypatch):
    from types import SimpleNamespace

    from backend.agent import agent

    old, latest = _turns(2)
    with storage.database() as db:
        turn = storage.fetch_turn(db, old)
    monkeypatch.setattr(agent, "MAX_TOOL_ROUNDS", 2)
    monkeypatch.setattr(agent, "execute_tool", lambda *a: (True, {"ok": True}, "完成", None))

    def stream(provider, model, messages, tools, effort, **kwargs):
        prompt = kwargs["native_prompt"]
        if tools is not None:
            assert prompt.mid == old
            assert any(tool["function"]["name"] == "search_memory" for tool in tools)
            yield {"steered": True}
            yield {"round_end": {"tool_calls": [
                {"id": "a", "function": {"name": "search_memory", "arguments": "{}"}},
            ]}}
            return
        assert kwargs["mcp_turn_ctx"] is None
        assert prompt.mid == latest
        assert [msg["role"] for msg in messages[prompt.turn_start:]] == ["user", "assistant", "tool"]
        yield {"round_end": {"content": "已核对", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    events = list(agent.run_turn(turn, "继续", "codex", "default", steer_hook=SimpleNamespace(reply_id=lambda: latest)))
    assert events[-1]["finish"]["reply"] == "已核对"


def test_instructions_provider_change_and_deepseek_override_clear(home, monkeypatch):
    from backend.agent import preferences
    from backend.api import settings

    _turns(1)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(config, "DEEPSEEK_MODEL", "default")
    monkeypatch.setattr(settings, "_effective_auto_provider", lambda: "codex")
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["other"], "deepseek": ["default", "other"]})
    preferences.save("主 Agent：codex other")
    settings.update_instructions(settings.Instructions(content="主 Agent：deepseek other"))
    with storage.database() as db:
        assert compaction._latest_handoff(db)["to_provider"] == "deepseek"
    result = settings.update_settings(settings.SettingsPatch(deepseek_model=""))
    assert result["handoff"]["to_model"] == "default"
    assert settings.selection() == ("deepseek", "")


def test_staged_refresh_waits_for_window_slack_and_rotates_without_rule_fallback(home, monkeypatch):
    monkeypatch.setattr(compaction, "KEEP_RECENT_TURNS", 4)
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    submitted = _stage(monkeypatch, ids)
    work, args = submitted[0]
    work(*args)

    for tail_len in (1, 2, 3):
        [mid] = _turns(1)
        _native(mid)
        _trace(mid, 70000)
        assert compaction.maybe_schedule_precompute("codex", "default", 0, mid) == (tail_len == 3)
    assert len(submitted) == 2

    # A hard limit before the new background job runs must still adopt the old draft.
    _trace(mid, 95000)
    result = compaction.prepare_turn_rotation(mid + 1, provider="codex", model="default")
    assert result["compaction"]["upto_message_id"] == ids[-1]
    assert result["compaction"]["quality"] == "llm"
    with storage.database() as db:
        counts = telemetry.event_summary(db)
    assert counts["summary_staged_adopted"] == 1 and not counts.get("summary_rule_fallback")


def test_repair_is_not_a_backoff_bypass(home, monkeypatch):
    ids = _turns(8)
    _native(ids[-1])
    _trace(ids[-1], 70000)
    jobs = _stage(monkeypatch, ids)
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda *a, **k: "")
    work, args = jobs.pop()
    work(*args)
    _trace(ids[-1], 95000)
    compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="codex", model="default")
    for stamp, eligible in [(1, True), (2, False), (40, True), (5000, False)]:
        monkeypatch.setattr(compaction, "monotonic", lambda now=stamp: now)
        assert compaction.maybe_schedule_precompute("codex", "default", 1, _turns(1)[0]) is eligible
        if eligible:
            work, args = jobs.pop()
            assert args[-1] is True
            work(*args)


def test_window_rollover_rehydrates_pending_and_decisions(home, monkeypatch):
    monkeypatch.setenv("CODEX_CONTEXT_WINDOW", "200000")
    ids = _turns(10)
    with storage.database() as db:
        db.execute(
            """UPDATE messages SET decision='{"status":"resolved","resolution":{"summary":"retain backups"}}' WHERE id=?""",
            (ids[0],),
        )
        db.execute(
            """INSERT INTO continuation_plans(source_message_id,root_message_id,wait_for_subtask_ids,
            trigger_mode,next_instruction,created_at,updated_at) VALUES(?,?, '[]','all_done','review rollout',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (ids[1], ids[1]),
        )
        db.execute("""INSERT INTO approvals(id,scope_type,adapter,risk_level,category,tool_name,
            action_summary,rule_id,fingerprint,session_key,created_at,expires_at)
            VALUES('approval-one','main_chat','test','L2','schedule_change','manage_schedule',
            'operation','test','test','main',CURRENT_TIMESTAMP,datetime('now','+1 hour'))""")
    _native(ids[-1])
    # A pending approval still defers rotation until 115% of the new threshold.
    _trace(ids[-1], 140001)
    assert compaction.prepare_turn_rotation(ids[-1] + 1, provider="codex", model="default") is None
    _trace(ids[-1], 161000)
    result = compaction.prepare_turn_rotation(
        ids[-1] + 1, provider="codex", model="default"
    )
    assert result["compaction"]["upto_message_id"] == ids[-5]
    with storage.database() as db:
        ledger = harness.active_ledger(db)
        for item in ("approval-one", "review rollout", "retain backups"):
            assert item in ledger
        assert (
            compaction.effective_rotate_tokens(
                "codex", "default", storage.get_settings(db)
            )
            == 140000
        )
        assert (
            compaction.effective_rotate_tokens(
                "codex", "default", {"context_rotate_max_tokens": "125000"}
            )
            == 125000
        )
