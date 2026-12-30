"""Regression checks for the context rotation backend review."""

import asyncio

import pytest

from backend.agent import cli_chat, compaction, deepseek, preferences
from backend.agent.harness import PromptEnvelope
from backend.core import config, storage
from backend.runtime import runners
from backend.runtime.adapters import RuntimeEvent, dsh_acp


@pytest.fixture
def agent_home(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(preferences, "read", lambda: "")
    monkeypatch.setenv("NEKO_CONTEXT_V2", "1")
    monkeypatch.setenv("NEKO_ASYNC_PRECOMPUTE", "1")
    init_test_db()
    return root


def add_turns(count):
    with storage.database() as db:
        return [db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('daily',?,?,?,0)",
            (f"用户消息 {i}", f"助手回复 {i}", "2026-01-01"),
        ).lastrowid for i in range(count)]


def staged_summary(upto, *, source_count=1):
    with storage.database() as db:
        return compaction._insert_summary(
            db, compaction.session_epoch(db),
            {"upto_message_id": upto, "source_count": source_count, "char_count_before": 10},
            "预写摘要", mode="auto", quality="llm", reason="soft_limit", status="staged",
        )


def force_rotation(monkeypatch):
    monkeypatch.setattr(compaction, "turn_waterline", lambda *args, **kwargs: {
        "needs_compact": True, "session_mode": "native_thread", "context_tokens": 100,
        "rotate_limit_tokens": 100, "auto_compact_turns": 4,
    })


def envelope(**kwargs):
    return PromptEnvelope("系统", "", "prefix", **kwargs)


def test_chinese_bootstrap_keeps_priority_fields_and_four_recent_turns():
    summary = "已确认的中文事实：" + "汉" * 760
    history = [
        {"role": role, "content": f"第{i}轮{'提问' if role == 'user' else '回答'}"}
        for i in range(6) for role in ("user", "assistant")
    ]
    prompt = cli_chat.NativePrompt(
        envelope(ledger="## 未闭环账本\n保留此事项", directory="目录项" * 1000),
        summary=summary, handoff_note="模型交接：继续处理当前目标",
        core_memory="核心记忆" * 400, profile="用户画像" * 400,
    )
    payload, _, _, _ = cli_chat._native_payloads(
        [{"role": "system", "content": "系统"}, *history, {"role": "user", "content": "本轮"}],
        prompt, {}, "codex", [], "", resumed=False,
    )
    bootstrap = payload.split("</session_bootstrap>", 1)[0]
    assert summary in bootstrap
    assert "模型交接：继续处理当前目标" in bootstrap
    assert "保留此事项" in bootstrap
    assert all(f"第{i}轮提问" in bootstrap for i in range(2, 6))
    assert "第1轮提问" not in bootstrap
    assert len(bootstrap) <= cli_chat._BOOTSTRAP_CHARS
    assert "核心记忆" not in payload


def test_context_messages_exposes_native_background_fields(agent_home):
    ids = add_turns(6)
    with storage.database() as db:
        compaction._insert_summary(
            db, 1, {"upto_message_id": ids[1], "source_count": 2, "char_count_before": 30},
            "中文摘要" * 150, mode="auto", quality="llm", reason="auto",
        )
        background = {}
        storage.context_messages(
            db, "系统", "当前消息", "daily", ids[-1] + 1,
            handoff_note="交接说明", cold_background=background,
        )
    assert "中文摘要" in background["summary"]
    assert background["handoff_note"] == "交接说明"
    assert "core_memory" not in background
    assert "profile" in background


@pytest.mark.parametrize("provider", ["codex", "claude", "dsh"])
def test_multi_turn_cli_usage_accumulates_without_done_overwrite(monkeypatch, tmp_path, provider):
    class Adapter:
        def is_configured(self):
            return True

    monkeypatch.setattr(runners.adapters, "get_adapter", lambda _: Adapter())
    monkeypatch.setattr(runners.storage, "web_search_settings", lambda: None)
    monkeypatch.setattr(config, "CODEX_BIN", "codex")

    async def events(*args, **kwargs):
        yield RuntimeEvent("delta", "第一轮")
        yield RuntimeEvent("usage", 17, {"input_tokens": 10, "output_tokens": 7, "cached_input_tokens": 3})
        yield RuntimeEvent("turn_boundary", 2, {"mode": "queue"})
        yield RuntimeEvent("delta", "第二轮")
        yield RuntimeEvent("usage", 46, {"input_tokens": 20, "output_tokens": 9, "cached_input_tokens": 5})
        yield RuntimeEvent("done", meta={"num_turns": 2, "cached_input_tokens": 5})

    monkeypatch.setattr(runners.subtask_provenance, "stream_with_web", events)

    async def ignore(_):
        pass

    task = {"id": 1, "title": "账单测试", "prompt": "任务", "workdir": str(tmp_path),
            "target_provider": provider, "target_model": "default"}
    runner = runners.run_codex if provider == "codex" else runners.run_claude
    result = asyncio.run(runner(task, [], ignore, asyncio.Event()))
    assert result.error is None
    assert result.tokens == 46
    assert result.meta["input_tokens"] == 30
    assert result.meta["output_tokens"] == 16
    assert result.meta["cached_input_tokens"] == 8
    assert result.meta["num_turns"] == 2


def test_rotation_at_staged_boundary_preserves_draft_and_thread(agent_home, monkeypatch):
    ids = add_turns(2)
    staged = staged_summary(ids[1])
    storage.set_settings({"dsh_main_thread_id": "old-thread"})
    force_rotation(monkeypatch)
    retired = []
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: retired.append(True))

    assert compaction.prepare_turn_rotation(before_id=ids[1], provider="dsh") is None
    with storage.database() as db:
        assert compaction.session_epoch(db) == 0
        assert db.execute("SELECT status FROM session_compactions WHERE id=?", (staged["id"],)).fetchone()[0] == "staged"
    assert storage.get_settings()["dsh_main_thread_id"] == "old-thread"
    assert retired == []


def test_rotation_boundary_rebuilds_from_eligible_rows(agent_home, monkeypatch):
    ids = add_turns(7)
    staged = staged_summary(ids[5], source_count=99)
    force_rotation(monkeypatch)
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: None)

    result = compaction.prepare_turn_rotation(before_id=ids[5], provider="dsh")
    assert result["compacted"]
    assert result["compaction"]["upto_message_id"] < ids[5]
    assert result["compaction"]["source_count"] != 99
    with storage.database() as db:
        assert db.execute("SELECT status FROM session_compactions WHERE id=?", (staged["id"],)).fetchone()[0] == "superseded"
    assert (storage.MEM / "session_summary.md").exists()


def test_summary_input_has_bounded_turns(agent_home, monkeypatch):
    captured = []

    def complete(messages, **kwargs):
        captured.append(messages[1]["content"])
        return "摘要"

    monkeypatch.setattr(deepseek.aux_llm, "complete", complete)
    turns = "开" * 3000 + "中" * 30000 + "终" * 3000
    assert deepseek.summarize_context("旧摘要", turns, "偏好") == "摘要"
    body = captured[0].split("Earlier turns:\n", 1)[1]
    assert len(body) == 12000
    assert body.startswith("开") and body.endswith("终")
    assert "[Earlier turns omitted]" in body


@pytest.mark.parametrize("directives,ledger", [("遵循本轮指令", "账" * 1400), ("", "")])
def test_non_mcp_native_payload_keeps_delta_without_duplicate_history(
    agent_home, monkeypatch, directives, ledger,
):
    captured = []

    class Adapter:
        supports_mcp = False

        async def stream(self, turn, cancel):
            captured.append(turn.messages[0]["content"])
            yield RuntimeEvent("session", "new-session")
            yield RuntimeEvent("delta", "已完成", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: Adapter())
    monkeypatch.setattr(cli_chat, "count_tokens", lambda *args: None)
    prompt = cli_chat.NativePrompt(envelope(directives=directives, ledger=ledger))
    history = [{"role": "user", "content": "历史问题"}, {"role": "assistant", "content": "历史答复"}]
    messages = [{"role": "system", "content": "系统"}, *history, {"role": "user", "content": "当前消息"}]
    output = list(cli_chat.stream("codex", "default", messages, [], native_prompt=prompt))
    assert output[-1]["round_end"]["content"] == "已完成"
    payload = captured[0]
    assert payload.count("历史问题") == 1
    assert payload.count("<session_bootstrap>") == 1
    if directives:
        assert "<turn_delta>" in payload
        assert directives in payload
        assert payload.count("账") == len(ledger)


def test_rotation_and_handoff_refresh_mirror_and_retire_dsh(agent_home, monkeypatch):
    ids = add_turns(7)
    staged_summary(ids[2])
    force_rotation(monkeypatch)
    retired = []
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: retired.append(True))
    rotated = compaction.prepare_turn_rotation(before_id=ids[-1] + 1, provider="dsh")
    assert rotated["compacted"]
    assert "预写摘要" in (storage.MEM / "session_summary.md").read_text()
    assert retired == [True]

    staged_summary(ids[3])
    handoff = compaction.prepare_handoff("codex", "old", "dsh", "new")
    assert handoff["compaction_id"] is not None
    assert "预写摘要" in (storage.MEM / "session_summary.md").read_text()
    assert "触发方式：handoff" in (storage.MEM / "session_summary.md").read_text()
    assert retired == [True, True]


def test_handoff_rule_summary_refreshes_mirror_and_retires_dsh(agent_home, monkeypatch):
    add_turns(7)
    retired = []
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: retired.append(True))

    handoff = compaction.prepare_handoff("codex", "old", "dsh", "new")
    assert handoff["compaction_id"] is not None
    mirror = (storage.MEM / "session_summary.md").read_text()
    assert "触发方式：handoff" in mirror
    assert "用户消息" in mirror
    assert retired == [True]


def test_archived_notes_stay_in_database_not_prompts(agent_home):
    first = add_turns(6)[0]
    with storage.database() as db:
        db.execute("UPDATE messages SET archived=1, filed=1 WHERE id=?", (first,))
        for background in (None, {}):
            messages = storage.context_messages(
                db, "系统", "当前消息", "daily", recent_limit=4, cold_background=background,
            )
            assert "用户消息 0" not in str((messages, background))
        assert db.execute("SELECT content FROM messages WHERE id=?", (first,)).fetchone()[0] == "用户消息 0"


def test_whole_summary_lines_survive_llm_and_bootstrap(agent_home, monkeypatch):
    kept = "### 关键事实与已确认信息\n" + "- 已确认完整事实。\n" * 175 + "- 最后一项。"
    long = kept + "\n- 不应出现" + "长" * 500
    assert 1500 < len(kept) < compaction.MAX_SUMMARY_CHARS < len(long)

    def complete(messages):
        assert "behavior.md" in messages[0]["content"] and "global routing rules" in messages[0]["content"]
        assert messages[1]["content"].startswith("Previous summary:\n" + kept + "\n\n")
        return long

    monkeypatch.setattr(deepseek.aux_llm, "complete", complete)
    assert deepseek.summarize_context(long, "继续") == kept
    prompt = cli_chat.NativePrompt(envelope(), summary=long)
    bootstrap, overflow, _ = cli_chat._native_bootstrap(prompt, [], "")
    assert kept in bootstrap and "不应出现" not in bootstrap and not overflow


def test_rule_summary_does_not_copy_l0_routes(agent_home):
    with storage.database() as db:
        result = compaction._deterministic_summary(
            db, "### 已做决策与偏好约定\n- 路由规则：旧规则\n- 本次决定", [], "- 新规则",
        )
    assert "本次决定" in result and "规则" not in result


def test_recent_dialogue_keeps_whole_turns_without_delta_spill():
    history = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧答" * 1300},
        {"role": "user", "content": "完整问题"},
        {"role": "assistant", "content": "答" * 1800 + "完整结尾"},
        {"role": "user", "content": "最后问题"},
        {"role": "assistant", "content": "最后回复"},
    ]
    payload, *_ = cli_chat._native_payloads(
        [{"role": "system"}, *history, {"role": "user", "content": "本轮"}],
        cli_chat.NativePrompt(envelope()), {}, "codex", [], "", resumed=False,
    )
    assert "旧问题" not in payload and "旧答" not in payload
    assert payload.count(cli_chat._format_dialogue_transcript(history[2:])) == 1
    assert payload.count("最后回复") == 1 and "<turn_delta>" not in payload
    last = "[Assistant]\n最后回复"
    assert cli_chat._recent_dialogue(history[-2:], len(last)) == last
    history[-1]["content"] = "过长" * 200 + "\n完整末行。"
    tail = cli_chat._recent_dialogue(history, 60)
    assert tail.endswith("完整末行。") and "过长过长" not in tail and len(tail) <= 60
    history[-1]["content"] = "超长" * 200 + "。保留这句话。"
    assert cli_chat._recent_dialogue(history, 60).endswith("\n保留这句话。")


def test_native_storage_and_bootstrap_use_body_budget_without_preclipping(agent_home):
    ids = add_turns(5)
    body = "- " + "甲" * (compaction.MAX_SUMMARY_CHARS - 2)
    with storage.database() as db:
        compaction._insert_summary(
            db, 1, {"upto_message_id": ids[0], "source_count": 1, "char_count_before": 3000},
            body + "\n- 超出预算", mode="manual", quality="llm", reason="manual",
        )
        background = {}
        messages = storage.context_messages(
            db, "系统", "本轮", "daily", max_turn_chars=2, cold_background=background,
        )
    prompt = cli_chat.NativePrompt(envelope(), **background)
    payload, *_ = cli_chat._native_payloads(messages, prompt, {}, "codex", [], "", resumed=False)
    assert body in payload and "超出预算" not in payload
    assert "用户消息 4" in payload and "助手回复 4" in payload
    assert len(payload) <= cli_chat._BOOTSTRAP_CHARS + len("本轮")
