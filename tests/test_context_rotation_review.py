"""Regression checks for the context rotation backend review."""

import asyncio

import pytest

from backend.agent import cli_chat, compaction, deepseek, preferences
from backend.agent.harness import PromptEnvelope
from backend.core import config, storage
from backend.runtime import runners
from backend.runtime.adapters import RuntimeEvent, dsh_acp


@pytest.fixture
def agent_home(monkeypatch, tmp_path):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(preferences, "read", lambda: "")
    monkeypatch.setenv("NEKO_CONTEXT_V2", "1")
    monkeypatch.setenv("NEKO_ASYNC_PRECOMPUTE", "1")
    storage.init()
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
    assert "核心记忆" in bootstrap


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
    assert "核心记忆摘要" in background["core_memory"]
    assert "profile" in background


@pytest.mark.parametrize("provider", ["codex", "claude", "dsh"])
def test_multi_turn_cli_usage_accumulates_without_done_overwrite(monkeypatch, tmp_path, provider):
    class Adapter:
        def is_configured(self):
            return True

    monkeypatch.setattr(runners.adapters, "get_adapter", lambda _: Adapter())
    monkeypatch.setattr(runners.storage, "web_search_settings", lambda: None)
    monkeypatch.setattr(config, "CODEX_BIN", "codex")

    async def events(*args):
        yield RuntimeEvent("delta", "第一轮")
        yield RuntimeEvent("usage", 17, {"input_tokens": 10, "output_tokens": 7, "cached_input_tokens": 3})
        yield RuntimeEvent("turn_boundary", 2, {"mode": "queue"})
        yield RuntimeEvent("delta", "第二轮")
        yield RuntimeEvent("usage", 46, {"input_tokens": 20, "output_tokens": 9, "cached_input_tokens": 5})
        yield RuntimeEvent("done", meta={"num_turns": 2, "cached_input_tokens": 5})

    monkeypatch.setattr(runners, "stream_with_web", events)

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


def test_summary_input_has_bounded_turns(monkeypatch):
    captured = []

    def complete(messages, **kwargs):
        captured.append(messages[1]["content"])
        return "摘要"

    monkeypatch.setattr(deepseek.aux_llm, "complete", complete)
    turns = "开" * 3000 + "中" * 30000 + "终" * 3000
    assert deepseek.summarize_context("旧摘要", turns, "偏好") == "摘要"
    body = captured[0].split("【待压缩对话记录】\n", 1)[1]
    assert 12000 <= len(body) <= 16000
    assert body.startswith("开") and body.endswith("终")
    assert "省略中间较早记录" in body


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
