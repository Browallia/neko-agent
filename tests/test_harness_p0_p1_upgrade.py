"""Comprehensive tests for Neko Agent Harness P0 + P1 upgrades.

Covers:
- P0-1: static/dynamic prompt separation & <turn_context> cold header, storage double-injection removal,
        last_mid + callback_revision watermark for interleaved/polished callbacks,
        bounded native thread rotation via runtime_traces.input_tokens.
- P0-2: align_effort ladder & graceful fallback, semantic default effort mapping,
        config.toml [subtasks.default_effort] override, claude/agy effort passthrough,
        tool_schemas & harness catalog wording.
- P0-3: CORE_RULES design boundary & anti-anchoring brief, task_mode read-only physical sandbox,
        main-chat default read-only sandbox, agent.py direct heuristic fix.
- P1-1: Task-First Worker prompt layout, positive default local delivery boundary,
        concise design/review contracts.
- P1-2: Wiki compact_index pointer-only deduplication, design subtask_review polish & options.
"""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
from threading import Event, get_ident

import pytest

from backend.agent import (
    agent,
    cli_chat,
    compaction,
    harness,
    tool_schemas,
    tools,
)
from backend.core import config, storage, telemetry
from backend.knowledge import wiki_engine
from backend.runtime import (
    codex_catalog,
    runners,
    subtask_review,
    subtasks,
)
from backend.runtime.adapters import agy, claude, codex
from backend.runtime.adapters.base import RuntimeEvent, RuntimeTurn


def test_cli_effort_probe_uses_advertised_choices_and_caches(monkeypatch):
    outputs = {
        "claude-effort-test": "  --effort <level>  Reasoning (low, medium, high, xhigh, max)",
        "agy-effort-test": "  --effort <level>\n    Effort (none|low|medium|high)",
        "old-cli-effort-test": "  --model <name>  See the newer --effort option",
    }
    calls = []

    def probe(argv, **kwargs):
        assert argv[1:] == ["--help"]
        assert kwargs["timeout"] == 2
        assert not kwargs.get("shell")
        calls.append(argv[0])
        if argv[0] not in outputs:
            raise TimeoutExpired(argv, kwargs["timeout"])
        return CompletedProcess(argv, 0, "", outputs[argv[0]])

    monkeypatch.setattr(codex_catalog.subprocess, "run", probe)
    monkeypatch.setattr(config, "CLAUDE_BIN", "claude-effort-test")
    monkeypatch.setattr(config, "AGY_BIN", "agy-effort-test")
    assert codex_catalog.cli_effort_levels("claude") == ("low", "medium", "high", "xhigh", "max")
    assert codex_catalog.cli_effort_levels("agy") == ("low", "medium", "high")
    assert codex_catalog.cli_effort_levels("agy") == ("low", "medium", "high")
    assert calls == ["claude-effort-test", "agy-effort-test"]

    monkeypatch.setattr(config, "AGY_BIN", "old-cli-effort-test")
    assert codex_catalog.all_supported_efforts({"agy": ["default"]}) == {"agy": {"default": []}}
    monkeypatch.setattr(config, "CLAUDE_BIN", "timeout-effort-test")
    assert codex_catalog.cli_effort_levels("claude") == ()


@pytest.mark.parametrize("failure", [TimeoutExpired, CalledProcessError, OSError])
def test_effort_probe_retries_after_failure_and_reprobes_replaced_binary(
    monkeypatch, tmp_path, failure
):
    binary = tmp_path / "cli"
    binary.touch()
    monkeypatch.setattr(config, "CLAUDE_BIN", str(binary))
    clock = 100
    monkeypatch.setattr(codex_catalog, "monotonic", lambda: clock)
    calls = 0

    def probe(argv, *, timeout, check, **kwargs):
        nonlocal calls
        calls += 1
        assert check
        if calls == 1:
            if failure is TimeoutExpired:
                raise TimeoutExpired(argv, timeout)
            if failure is CalledProcessError:
                raise CalledProcessError(1, argv, stderr="  --effort (max)")
            raise OSError("temporarily unavailable")
        levels = "low|high" if calls == 2 else "medium|max"
        return CompletedProcess(argv, 0, f"  --effort ({levels})", "")

    monkeypatch.setattr(codex_catalog.subprocess, "run", probe)
    assert codex_catalog.cli_effort_levels("claude") == ()
    clock += codex_catalog._EFFORT_PROBE_RETRY_SECONDS - 1
    assert codex_catalog.cli_effort_levels("claude") == ()
    assert calls == 1
    clock += 1
    assert codex_catalog.cli_effort_levels("claude") == ("low", "high")
    clock += 3600
    assert codex_catalog.cli_effort_levels("claude") == ("low", "high")
    replacement = tmp_path / "replacement"
    replacement.touch()
    replacement.replace(binary)
    assert codex_catalog.cli_effort_levels("claude") == ("medium", "max")
    assert calls == 3


def test_concurrent_effort_probes_share_the_same_result(monkeypatch, tmp_path):
    binary = tmp_path / "cli"
    binary.touch()
    monkeypatch.setattr(config, "AGY_BIN", str(binary))
    probing, waiting, release = Event(), Event(), Event()
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        probing.set()
        assert release.wait(2)
        return CompletedProcess(argv, 0, "  --effort (low|high)", "")

    def second_lookup():
        waiting.set()
        return codex_catalog.cli_effort_levels("agy")

    monkeypatch.setattr(codex_catalog.subprocess, "run", probe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(codex_catalog.cli_effort_levels, "agy")
        try:
            assert probing.wait(2)
            second = pool.submit(second_lookup)
            assert waiting.wait(2)
        finally:
            release.set()
        assert first.result() == second.result() == ("low", "high")
    assert len(calls) == 1


@pytest.mark.parametrize("provider, adapter_module, adapter_cls", [
    ("agy", agy, agy.AgyAdapter),
    ("claude", claude, claude.ClaudeBareAdapter),
])
def test_adapter_stream_probes_effort_off_the_event_loop(
    provider, adapter_module, adapter_cls, monkeypatch, tmp_path
):
    class ProcessStarted(Exception):
        pass

    adapter = adapter_cls()
    binary = tmp_path / "cli"
    binary.touch()
    monkeypatch.setattr(config, provider.upper() + "_BIN", str(binary))
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    release = Event()

    def process(argv, *args, **kwargs):
        assert argv[argv.index("--effort") + 1] == "high"
        raise ProcessStarted

    monkeypatch.setattr(adapter_module, "managed_process", process)

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()

        def probe(argv, **kwargs):
            assert get_ident() != loop_thread
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
            return CompletedProcess(argv, 0, "  --effort (high)", "")

        monkeypatch.setattr(codex_catalog.subprocess, "run", probe)
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "hi"}],
            model="default",
            workdir=str(tmp_path),
            effort="high",
        )

        async def consume():
            async for _ in adapter.stream(turn):
                pass

        stream = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert not stream.done()
        finally:
            release.set()
            with pytest.raises(ProcessStarted):
                await asyncio.wait_for(stream, 2)

    asyncio.run(verify())


def test_resolve_main_effort_prefers_explicit_setting_and_aligns(monkeypatch):
    monkeypatch.setattr(codex_catalog, "choices", lambda: {"default": ("medium", "high")})
    monkeypatch.setattr(codex_catalog, "cli_effort_levels", lambda provider: (
        ("low", "high", "xhigh") if provider in ("agy", "claude") else ()
    ))
    legacy = {"codex_effort": "medium", "codex_effort_model": "default"}
    assert codex_catalog.resolve_main_effort(legacy, "codex", "default") == "medium"
    assert codex_catalog.resolve_main_effort(legacy, "claude", "default") == ""
    assert codex_catalog.resolve_main_effort({**legacy, "main_effort": ""}, "codex", "default") == ""
    preferred = {**legacy, "main_effort": "xhigh"}
    assert codex_catalog.resolve_main_effort(preferred, "codex", "default") == "high"
    assert codex_catalog.resolve_main_effort(preferred, "claude", "default") == "xhigh"
    assert codex_catalog.resolve_main_effort(preferred, "agy", "gemini-2.5-pro-high") == ""
    for provider in ("deepseek", "ollama", "local"):
        assert codex_catalog.resolve_main_effort(preferred, provider, "default") == ""


@pytest.fixture()
def isolated_env(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "pa_p0p1"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    init_test_db()
    return root


# ===========================================================================
# P0-1: KV Cache Protection + last_mid Watermark + Bounded Native Rotation
# ===========================================================================


def test_p0_1_static_dynamic_separation_and_turn_context_in_mcp_mode(isolated_env, monkeypatch):
    captured: list[RuntimeTurn] = []

    class FakeCodex:
        name = "codex"
        supports_mcp = True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            captured.append(turn)
            tid = turn.session_id or "00000000-0000-0000-0000-000000000101"
            yield RuntimeEvent("session", tid, {"resumed": bool(turn.session_id)})
            yield RuntimeEvent("delta", "收到。", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda p: FakeCodex())
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','你好','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    sys_msg = "STATIC_PREFIX_CONTENT" + harness.DYNAMIC_SEP + "Date: 2026-12-20 | Space: work\n## Open items (live)\n- Subtasks: #1"
    mcp_ctx = {"turn": {"id": mid}, "core_tools": sorted(tool_schemas.CORE_TOOLS), "blocked_tools": []}

    list(
        cli_chat.stream(
            "codex",
            "default",
            [{"role": "system", "content": sys_msg}, {"role": "user", "content": "帮我看下进展"}],
            [],
            prefix_hash="hash_v1",
            mcp_turn_ctx=mcp_ctx,
        )
    )

    assert len(captured) == 1
    turn = captured[0]
    # Static prefix stays pure; volatile dynamic context never enters system_static / developerInstructions.
    assert "STATIC_PREFIX_CONTENT" in turn.system_static
    assert "Open items" not in turn.system_static
    assert turn.system_dynamic == ""
    assert turn.system_prompt == turn.system_static
    # Dynamic context + 1-line cold numeric header live inside <turn_context> prefix of user_text.
    assert "<turn_context>" in turn.user_text
    assert "</turn_context>" in turn.user_text
    assert "[ctx:" in turn.user_text
    assert "active_subtasks:" in turn.user_text
    assert f"turn:#{mid}" in turn.user_text
    assert "Open items" in turn.user_text
    assert turn.user_text.endswith("帮我看下进展")


def test_p0_1_codex_and_claude_adapters_lock_system_prompt_to_system_static(isolated_env, monkeypatch):
    # Verify CodexAppServerAdapter sends only system_static in developerInstructions even if system_dynamic is set.
    thread_opts_seen: list[dict] = []

    class FakeProc:
        returncode = 0
        stdin = None
        stdout = None
        stderr = None

    class FakeRpc:
        async def request(self, method, params=None, cancel_event=None):
            if method in ("thread/start", "thread/resume"):
                thread_opts_seen.append(dict(params or {}))
                return {"thread": {"id": "00000000-0000-0000-0000-000000000555"}}
            if method == "turn/start":
                return {"turn": {"id": "t1"}}
            return {}

        async def next_notification(self, cancel_event=None):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_proc(*a, **kw):
        yield FakeProc()

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(config, "CODEX_BIN", "codex-fake")
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    monkeypatch.setattr(codex, "managed_process", fake_proc)

    async def fake_init(*a, **kw):
        return FakeRpc(), False

    monkeypatch.setattr(adapter, "_initialize", fake_init)

    async def run_codex_once():
        t = RuntimeTurn(
            messages=[{"role": "user", "content": "hi"}],
            model="default",
            workdir=str(isolated_env),
            system_static="IMMUTABLE_PREFIX",
            system_dynamic="VOLATILE_STATE",
            allow_native_tools=True,
            sandbox="read-only",
        )
        return [ev async for ev in adapter.stream(t)]

    asyncio.run(run_codex_once())
    assert len(thread_opts_seen) == 1
    assert thread_opts_seen[0]["developerInstructions"] == "IMMUTABLE_PREFIX"
    assert "VOLATILE_STATE" not in thread_opts_seen[0]["developerInstructions"]

    # Verify ClaudeBareAdapter sends only system_static in --system-prompt.
    claude_argvs: list[list[str]] = []

    @asynccontextmanager
    async def fake_claude_proc(argv, *a, **kw):
        claude_argvs.append(list(argv))
        yield FakeProc()

    c_adapter = claude.ClaudeBareAdapter()
    monkeypatch.setattr(c_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(c_adapter, "_api_key", lambda: "test-key")
    monkeypatch.setattr(config, "CLAUDE_BIN", "/usr/bin/claude-fake")
    monkeypatch.setattr(claude, "managed_process", fake_claude_proc)

    async def fake_send_jsonl(*a, **kw):
        pass

    frames = iter(
        [
            {"type": "system", "subtype": "init", "session_id": "00000000-0000-0000-0000-000000000666"},
            {"type": "result", "subtype": "success", "result": "ok"},
        ]
    )

    async def fake_read_frame(*a, **kw):
        return next(frames), False

    monkeypatch.setattr(claude, "send_jsonl", fake_send_jsonl)
    monkeypatch.setattr(claude, "_read_frame_or_steer", fake_read_frame)
    monkeypatch.setattr(codex_catalog, "cli_effort_levels", lambda provider: ("low", "medium", "high", "xhigh", "max"))

    async def run_claude_once():
        t = RuntimeTurn(
            messages=[{"role": "user", "content": "hi"}],
            model="default",
            workdir=str(isolated_env),
            system_static="STATIC_CLAUDE",
            system_dynamic="DYNAMIC_CLAUDE",
            effort="xhigh",
            allow_native_tools=True,
            sandbox="read-only",
        )
        return [ev async for ev in c_adapter.stream(t)]

    asyncio.run(run_claude_once())
    assert len(claude_argvs) == 1
    argv = claude_argvs[0]
    sp_idx = argv.index("--system-prompt")
    assert argv[sp_idx + 1] == "STATIC_CLAUDE"
    assert "DYNAMIC_CLAUDE" not in argv[sp_idx + 1]
    eff_idx = argv.index("--effort")
    assert argv[eff_idx + 1] == "xhigh"


def test_p0_1_storage_context_messages_eliminates_double_injection_when_ledger_present(isolated_env):
    with storage.database() as db:
        now = subtasks.now()
        m_todo = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived,filed) VALUES ('work','提交季度报告','ok',?,1,1)",
            (now,),
        ).lastrowid
        db.execute("INSERT INTO tasks(source_msg_id, status) VALUES (?, 'todo')", (m_todo,))
        m_note = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived,filed) VALUES ('work','架构评审纪要','ok',?,1,1)",
            (now,),
        ).lastrowid
        # Insert one recent turn so cutoff is after m_note and m_todo
        db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','最近对话','收到',?,0)",
            (now,),
        )
        db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
               VALUES (?,'后台扫描','scan','codex','default',?,'running')""",
            (m_note, now),
        )
        m_cur = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','当前问题','',?,0)",
            (now,),
        ).lastrowid

        # With harness ledger active: include_subtasks=False, include_todos=False
        msgs = storage.context_messages(
            db,
            "SYS",
            "当前问题",
            "work",
            m_cur,
            include_subtasks=False,
            include_todos=False,
            recent_limit=1,
        )
        sys_text = msgs[0]["content"]
        assert "Recent background tasks" not in sys_text
        assert "提交季度报告" not in sys_text
        assert "架构评审纪要" not in sys_text


def test_p0_1_last_mid_watermark_catches_interleaved_and_polished_callbacks(isolated_env, monkeypatch):
    captured: list[RuntimeTurn] = []

    class FakeCodex:
        name = "codex"
        supports_mcp = True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            captured.append(turn)
            tid = turn.session_id or "00000000-0000-0000-0000-000000000303"
            yield RuntimeEvent("session", tid, {"resumed": bool(turn.session_id)})
            yield RuntimeEvent("delta", "好的。", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda p: FakeCodex())
    now = subtasks.now()
    with storage.database() as db:
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','第一轮','好的。',?,0)",
            (now,),
        ).lastrowid
        sub1 = db.execute(
            "INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status) VALUES (?,'任务A','p','codex','default',?,'done')",
            (m1, now),
        ).lastrowid
        sub2 = db.execute(
            "INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status) VALUES (?,'任务B','p','codex','default',?,'done')",
            (m1, now),
        ).lastrowid

    # Turn 1: establishes thread & last_mid = m1
    list(
        cli_chat.stream(
            "codex",
            "default",
            [{"role": "system", "content": "S"}, {"role": "user", "content": "第一轮"}],
            [],
            prefix_hash="ph1",
            mcp_turn_ctx={"turn": {"id": m1}, "core_tools": [], "blocked_tools": []},
        )
    )
    assert storage.get_settings()["codex_main_thread_last_mid"] == str(m1)

    # Interleaved messages arrive: Callback A (cb1) -> another user message (m_mid) -> Callback B (cb2) -> Turn 2 (m2)
    with storage.database() as db:
        cb1 = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,callback_subtask_id,quoted_text)
               VALUES ('work','','回调A原始结果',?,0,?,'任务A')""",
            (now, sub1),
        ).lastrowid
        db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','插话','收到',?,0)",
            (now,),
        )
        cb2 = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,callback_subtask_id,quoted_text)
               VALUES ('work','','回调B结果',?,0,?,'任务B')""",
            (now, sub2),
        ).lastrowid
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','汇总一下','',?,0)",
            (now,),
        ).lastrowid

    # Turn 2: incremental mode MUST include BOTH interleaved cb1 AND cb2 (not stop at '插话')!
    list(
        cli_chat.stream(
            "codex",
            "default",
            [
                {"role": "system", "content": "S"},
                {"role": "user", "content": "第一轮"},
                {"role": "assistant", "content": "好的。"},
                {"role": "assistant", "content": "【后台子任务回传 · 任务A】\n回调A原始结果"},
                {"role": "user", "content": "插话"},
                {"role": "assistant", "content": "收到"},
                {"role": "assistant", "content": "【后台子任务回传 · 任务B】\n回调B结果"},
                {"role": "user", "content": "汇总一下"},
            ],
            [],
            prefix_hash="ph1",
            mcp_turn_ctx={"turn": {"id": m2}, "core_tools": [], "blocked_tools": []},
        )
    )
    assert captured[1].session_id == "00000000-0000-0000-0000-000000000303"
    assert "回调A原始结果" in captured[1].user_text
    assert "回调B结果" in captured[1].user_text
    assert storage.get_settings()["codex_main_thread_last_mid"] == str(m2)

    # Now subtask_review asynchronously polishes cb1 (updating reply -> bumps callback_revision via SQLite trigger)
    with storage.database() as db:
        db.execute("UPDATE messages SET reply='回调A润色后精炼结论' WHERE id=?", (cb1,))
        m3 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','还有更新吗','',?,0)",
            (now,),
        ).lastrowid

    # Turn 3: incremental mode detects callback_revision bump on cb1 and re-injects polished update!
    list(
        cli_chat.stream(
            "codex",
            "default",
            [
                {"role": "system", "content": "S"},
                {"role": "user", "content": "汇总一下"},
                {"role": "assistant", "content": "好的。"},
                {"role": "user", "content": "还有更新吗"},
            ],
            [],
            prefix_hash="ph1",
            mcp_turn_ctx={"turn": {"id": m3}, "core_tools": [], "blocked_tools": []},
        )
    )
    assert "回调A润色后精炼结论" in captured[2].user_text
    assert "正文更新" in captured[2].user_text
    assert "回调B结果" not in captured[2].user_text
    assert cb2 > m1


def test_p0_1_compaction_triggers_on_real_input_tokens_and_rotates_native_thread(isolated_env):
    now = subtasks.now()
    with storage.database() as db:
        telemetry.ensure_schema(db)
        # Only 2 short turns in SQLite (well below SQL turn/char thresholds),
        # but native thread already accumulated 95,000 legacy input_tokens!
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','问题1','简短回答1',?,0)",
            (now,),
        ).lastrowid
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','问题2','简短回答2',?,0)",
            (now,),
        ).lastrowid
        m3 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','问题3','',?,0)",
            (now,),
        ).lastrowid
        db.execute(
            """INSERT INTO runtime_traces(
                 turn_id, subtask_id, provider, model, total_ms, input_tokens, tool_calls, tool_errors, tool_ms, outcome
               ) VALUES (?, NULL, 'codex', 'default', 5000, 95000, 2, 0, 100, 'ok')""",
            (m2,),
        )
    storage.set_settings(
        {
            "codex_main_thread_id": "00000000-0000-0000-0000-000000000999",
            "codex_main_thread_key": "k1",
            "codex_main_thread_last_mid": str(m2),
        }
    )

    assert compaction.effective_rotate_tokens("codex", "default", {}) == 89_600
    assert compaction.effective_rotate_tokens("claude", "default", {}) == 140_000

    res = compaction.maybe_auto_compact(before_id=m3, provider="codex", model="default")
    assert res is not None
    assert res["compacted"] is True
    # Native session must be cleared to rotate the thread cleanly.
    s = storage.get_settings()
    assert s["codex_main_thread_id"] == ""
    assert s["codex_main_thread_last_mid"] == ""
    assert m1 < m2


# ===========================================================================
# P0-2: Effort Semantic Defaults + Graceful Ladder Alignment + Passthrough
# ===========================================================================


def test_p0_2_align_effort_ladder_and_graceful_fallback():
    # Exact match
    assert codex_catalog.align_effort("high", ("low", "medium", "high")) == "high"
    # Step down along ultra -> max -> xhigh -> high -> medium -> low
    assert codex_catalog.align_effort("ultra", ("low", "medium", "high", "xhigh")) == "xhigh"
    assert codex_catalog.align_effort("ultra", ("low", "medium", "high")) == "high"
    assert codex_catalog.align_effort("max", ("low", "medium", "high")) == "high"
    assert codex_catalog.align_effort("xhigh", ("low", "medium", "high")) == "high"
    assert codex_catalog.align_effort("high", ("low", "medium")) == "medium"
    assert codex_catalog.align_effort("medium", ("low",)) == "low"
    # Unsupported / empty levels silently return "" (never raise)
    assert codex_catalog.align_effort("high", ()) == ""
    assert codex_catalog.align_effort("bogus_level", ("low", "medium", "high")) == ""
    assert codex_catalog.align_effort("", ("low", "medium", "high")) == ""


def test_p0_2_semantic_default_effort_mapping_and_toml_override(isolated_env, monkeypatch):
    monkeypatch.setattr(
        codex_catalog,
        "choices",
        lambda: {
            "default": ("low", "medium", "high", "xhigh"),
            "lite-model": ("low", "medium"),
            "no-medium-model": ("low", "high"),
            "no-high-model": ("medium", "xhigh"),
            "no-effort-model": (),
        },
    )
    # Semantic defaults
    assert codex_catalog.resolve_effort("codex", "default", task_kind="simple", task_mode="execute") == "low"
    assert codex_catalog.resolve_effort("codex", "default", task_mode="execute") == "medium"
    assert codex_catalog.resolve_effort("codex", "default", task_kind="code", task_mode="execute") == "medium"
    assert codex_catalog.resolve_effort("codex", "default", "high", task_kind="code", task_mode="execute") == "high"
    assert codex_catalog.resolve_effort("codex", "default", task_kind="complex", task_mode="execute") == "xhigh"
    assert codex_catalog.resolve_effort("codex", "default", task_mode="design") == "xhigh"
    for model, expected in (("default", "high"), ("no-medium-model", "high"),
                            ("no-high-model", "xhigh"), ("lite-model", "medium")):
        assert codex_catalog.resolve_effort("codex", model, task_kind="complex", task_mode="review") == expected
    assert codex_catalog.resolve_effort("codex", "default", task_kind="complex", task_mode="research") == "medium"
    assert codex_catalog.resolve_effort("codex", "no-medium-model", task_mode="research") == "high"
    for kind in (None, "code"):
        assert codex_catalog.resolve_effort("codex", "no-medium-model", task_kind=kind, task_mode="execute") == "low"
    # Graceful degradation when model only supports up to medium
    assert codex_catalog.resolve_effort("codex", "lite-model", task_mode="design") == "medium"
    # Silent fallback to "" when model/provider doesn't support effort
    assert codex_catalog.resolve_effort("codex", "no-effort-model", "xhigh", task_mode="design") == ""
    assert codex_catalog.resolve_effort("deepseek", "deepseek-chat", "high", task_mode="design") == ""

    # User override via config.toml [subtasks.default_effort]
    (isolated_env / "config.toml").write_text(
        '[subtasks.default_effort]\nsimple = "medium"\ndesign = "ultra"\nreview = "medium"\n',
        encoding="utf-8",
    )
    assert codex_catalog.resolve_effort("codex", "default", task_kind="simple", task_mode="execute") == "medium"
    assert codex_catalog.resolve_effort("codex", "default", task_mode="review") == "medium"
    # ultra gracefully aligns to xhigh on default model
    assert codex_catalog.resolve_effort("codex", "default", task_mode="design") == "xhigh"


def test_p0_2_subtasks_persist_task_kind_task_mode_and_auto_effort_without_400(isolated_env, monkeypatch):
    monkeypatch.setattr(
        subtasks,
        "routes",
        lambda: {"codex": ["m-xhigh", "m-no-effort"], "deepseek": ["deepseek-chat"]},
    )
    monkeypatch.setattr(
        codex_catalog,
        "choices",
        lambda: {"m-xhigh": ("low", "medium", "high", "xhigh"), "m-no-effort": ()},
    )
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda p: False)

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','设计一下索引','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    # 1. design mode auto-resolves xhigh and persists task_mode & task_kind
    t1 = subtasks.enqueue_for_message(
        message_id=mid,
        domain="work",
        prompt="设计方案",
        target_provider="codex",
        target_model="m-xhigh",
        task_kind="complex",
        task_mode="design",
    )
    assert t1["task_mode"] == "design"
    assert t1["task_kind"] == "complex"
    assert t1["target_effort"] == "xhigh"

    # 2. requesting unsupported effort on no-effort model never raises 400 -> gracefully falls back to ""
    t2 = subtasks.enqueue_for_message(
        message_id=mid,
        domain="work",
        prompt="分析一下",
        target_provider="codex",
        target_model="m-no-effort",
        task_mode="design",
        target_effort="ultra",
    )
    assert t2["target_effort"] == ""

    # 3. deepseek provider with explicit effort never raises 400 -> gracefully falls back to ""
    t3 = subtasks.enqueue_for_message(
        message_id=mid,
        domain="work",
        prompt="写摘要",
        target_provider="deepseek",
        target_model="deepseek-chat",
        target_effort="high",
    )
    assert t3["target_effort"] == ""


def test_p0_2_tool_schema_and_main_prompt_default_routine_dispatch_to_medium(isolated_env):
    dispatch = next(t for t in tool_schemas.TOOLS if t["function"]["name"] == "dispatch_subtask")
    props = dispatch["function"]["parameters"]["properties"]
    description = props["target_effort"]["description"]
    rules = harness.build_shared_rules(can_delegate=True, behavior="")
    assert "Routine execute/code" in description and "omit for medium" in description
    assert "Omit `target_effort` for routine execute/code" in rules
    for guidance in (description.lower(), rules.lower()):
        assert all(term in guidance for term in (
            "unit tests", "merge/push", "medium", "high", "complex architecture", "root",
        ))
    assert "target_effort" not in dispatch["function"]["parameters"]["required"]
    assert props["task_mode"]["enum"] == ["execute", "design", "review", "research"]


def test_p0_2_agy_adapter_passes_effort_when_supported_and_read_only_when_sandboxed(isolated_env, monkeypatch):
    seen_cmds: list[list[str]] = []

    class FakeStdin:
        def close(self):
            pass

    class FakeStdout:
        def __init__(self):
            self._lines = [
                json.dumps({"event": "result", "result": {"response": "分析完成"}}).encode("utf-8") + b"\n"
            ]

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeProc:
        stdin = FakeStdin()
        stdout = FakeStdout()
        stderr = None

        async def wait(self):
            return 0

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_proc(cmd, *a, **kw):
        seen_cmds.append(list(cmd))
        yield FakeProc()

    adapter = agy.AgyAdapter()
    monkeypatch.setattr(adapter, "is_configured", lambda: True)
    monkeypatch.setattr(config, "AGY_BIN", "/usr/bin/agy-fake")
    monkeypatch.setattr(agy, "managed_process", fake_proc)
    monkeypatch.setattr(codex_catalog, "cli_effort_levels", lambda provider: ("low", "medium", "high", "xhigh", "max"))

    async def run_once():
        t = RuntimeTurn(
            messages=[{"role": "user", "content": "诊断"}],
            model="default",
            workdir=str(isolated_env),
            effort="ultra",
            sandbox="read-only",
            allow_native_tools=True,
        )
        return [ev async for ev in adapter.stream(t)]

    asyncio.run(run_once())
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    assert "--effort" in cmd
    # ultra aligns to max for agy
    assert cmd[cmd.index("--effort") + 1] == "max"
    # sandbox=read-only forces --mode plan + --sandbox
    assert cmd[cmd.index("--mode") + 1] == "plan"
    assert "--sandbox" in cmd


# ===========================================================================
# P0-3: Design Boundary + Read-Only Physical Sandbox + Main-Chat Read-Only
# ===========================================================================


def test_p0_3_core_rules_and_task_mode_read_only_sandbox(isolated_env, monkeypatch):
    assert 'task_mode="design"' in harness.CORE_RULES
    assert "without proposing a patch" in harness.CORE_RULES
    assert "read-only" in harness.CORE_RULES

    assert runners.subtask_sandbox({"task_mode": "design"}) == "read-only"
    assert runners.subtask_sandbox({"task_mode": "review"}) == "read-only"
    assert runners.subtask_sandbox({"task_mode": "execute"}) == config.CODEX_SANDBOX
    assert runners.subtask_sandbox({}) == config.CODEX_SANDBOX

    # Verify run_codex and run_claude pass sandbox="read-only" for design/review tasks
    seen_codex: list[RuntimeTurn] = []
    seen_claude: list[RuntimeTurn] = []

    class CaptureCodex:
        name = "codex"
        native_web_search = False

        def is_configured(self):
            return True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            seen_codex.append(turn)
            yield RuntimeEvent("delta", "方案结论", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    class CaptureClaude:
        name = "claude"
        native_web_search = False

        def is_configured(self):
            return True

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            seen_claude.append(turn)
            yield RuntimeEvent("delta", "评审结论")
            yield RuntimeEvent("done")

    monkeypatch.setattr(config, "CODEX_BIN", "/usr/bin/codex-fake")
    monkeypatch.setattr(
        runners.adapters,
        "get_adapter",
        lambda name: CaptureCodex() if name == "codex" else CaptureClaude(),
    )

    async def ignore(_):
        pass

    asyncio.run(
        runners.run_codex(
            {
                "id": 1,
                "title": "根因设计",
                "prompt": "诊断索引误关联",
                "target_provider": "codex",
                "target_model": "default",
                "task_mode": "design",
                "workdir": str(isolated_env),
            },
            [],
            ignore,
            asyncio.Event(),
        )
    )
    assert seen_codex[0].sandbox == "read-only"

    asyncio.run(
        runners.run_claude(
            {
                "id": 2,
                "title": "代码评审",
                "prompt": "评审 PR",
                "target_provider": "claude",
                "target_model": "default",
                "task_mode": "review",
                "workdir": str(isolated_env),
            },
            [],
            ignore,
            asyncio.Event(),
        )
    )
    assert seen_claude[0].sandbox == "read-only"


def test_p0_3_agent_does_not_block_dispatch_subtask_on_generic_cha_query(isolated_env, monkeypatch):
    seen_tools: list[list[str]] = []

    def fake_stream_round(provider, model, messages, round_tools, effort="", **kw):
        seen_tools.append([t["function"]["name"] for t in (round_tools or [])])
        yield {"delta": "已派发。"}
        yield {"round_end": {"content": "已派发。", "tool_calls": [], "topic": None, "casual": False}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", fake_stream_round)
    monkeypatch.setattr(agent.checks, "configured", lambda: {})

    for q in ("查一下", "帮我查一下为啥美光财报和 plugin 有关系", "检查一下"):
        seen_tools.clear()
        with storage.database() as db:
            mid = db.execute(
                "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work',?,'',?,0)",
                (q, subtasks.now()),
            ).lastrowid
            turn = storage.fetch_turn(db, mid)
        list(agent.run_turn(turn, q, "codex", "default"))
        assert "dispatch_subtask" in seen_tools[0], f"dispatch_subtask wrongly blocked for: {q}"


# ===========================================================================
# P1-1: Task-First Worker Prompt + Default Local Boundary + Mode Contracts
# ===========================================================================


def test_p1_1_task_first_prompt_local_boundary_and_mode_contracts():
    exec_prompt = runners.build_cli_prompt(
        {"title": "实现缓存隔离", "prompt": "修复租户键冲突", "task_mode": "execute"},
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "背景消息"}, {"role": "user", "content": "修复"}],
    )
    # Task-First: task heading & prompt come before background and closeout protocol
    assert exec_prompt.startswith("## 子任务：实现缓存隔离\n\n修复租户键冲突")
    assert exec_prompt.index("修复租户键冲突") < exec_prompt.index("<closeout>")
    assert "默认交付边界" in exec_prompt
    assert "git push" in exec_prompt
    assert "只读方案设计契约" not in exec_prompt

    design_prompt = runners.build_cli_prompt(
        {"title": "索引架构设计", "prompt": "排查误关联并给出架构方案", "task_mode": "design"},
        [],
    )
    assert design_prompt.startswith("## 子任务：索引架构设计")
    assert "只读方案设计契约" in design_prompt
    assert "第一性原理" in design_prompt
    assert "二阶影响" in design_prompt
    assert "2 种方案" in design_prompt

    review_prompt = runners.build_cli_prompt(
        {"title": "PR评审", "prompt": "审查并发锁", "task_mode": "review"},
        [],
    )
    assert review_prompt.startswith("## 子任务：PR评审")
    assert "只读代码评审契约" in review_prompt
    assert "P0/P1/P2" in review_prompt


# ===========================================================================
# P1-2: Wiki Index Deduplication + Design Callback Review Polish
# ===========================================================================


def test_p1_2_wiki_index_omits_discipline_rule_while_relevant_context_expands_it(isolated_env):
    with storage.database() as db:
        db.execute(
            """INSERT INTO wiki_pages(space_slug, slug, title, summary, discipline_rule, conclusions)
               VALUES ('work', 'sqlite-lock', 'SQLite 并发锁规范', '避免写锁冲突的实践',
                       '所有写连接必须设置 timeout>=15s 且事务短小', '结论内容')"""
        )
        idx = wiki_engine.compact_index(db, limit=24)
        assert "[[work/sqlite-lock|SQLite 并发锁规范]]" in idx
        assert "timeout>=15s" not in idx

        # Assemble prompt with matching query: index stays pointer-only, relevant context expands discipline_rule once.
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','SQLite 并发锁怎么处理','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        env = harness.assemble_prompt(
            db,
            domain="work",
            turn={"id": mid, "domain": "work", "content": "SQLite 并发锁怎么处理"},
            text_for_model="SQLite 并发锁怎么处理",
        )
        assert "[[work/sqlite-lock|SQLite 并发锁规范]]" in env.dynamic_suffix
        # discipline_rule appears at most once (only in _relevant_wiki_context, never duplicated in index)
        assert env.dynamic_suffix.count("timeout>=15s") <= 1


def test_p1_2_subtask_review_design_mode_polish_and_default_options(isolated_env, monkeypatch):
    # 1. Default options for completed design subtask with no explicit closeout.next
    opts = subtask_review._default_options(
        {"status": "done", "task_mode": "design"},
        {"status": "done", "answer": "根因已定位并给出两种方案对比。"},
    )
    assert opts is not None
    q, choices = opts
    assert "方案设计" in q
    labels = [c["label"] for c in choices]
    assert "按推荐方案派发实现" in labels
    assert "调整方案范围" in labels
    assert "暂不改动" in labels

    # 2. LLM review receives design addendum highlighting root cause + recommended plan + trade-offs
    seen_systems: list[str] = []
    seen_payloads: list[dict] = []

    def fake_complete(messages, **kw):
        seen_systems.append(messages[0]["content"])
        seen_payloads.append(json.loads(messages[1]["content"]))
        return {
            "reply": "已完成根因诊断并推荐 IDF + 专有名词方案。\n\n- **根因**：通用词共现拉高边权。\n- **推荐方案**：引入 IDF 加权并封顶节点度。\n- **关键权衡**：改动面略大于停用词表，但可根治膨胀。",
            "options_prompt": "方案已就绪，希望如何推进？",
            "options": [
                {"label": "按推荐方案派发实现", "description": "直接落地 IDF + 封顶改造", "recommended": True},
                {"label": "调整方案范围", "description": "先只改停用词和阈值"},
            ],
        }

    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["mock"])
    monkeypatch.setattr(subtask_review.aux_llm, "complete", fake_complete)

    now = subtasks.now()
    with storage.database() as db:
        m_parent = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','为啥误关联','已派发设计子任务',?,0)",
            (now,),
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status,task_mode,result)
               VALUES (?,'索引根因设计','分析误关联','codex','default',?,'done','design','详细方案')""",
            (m_parent, now),
        ).lastrowid
        cb_mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,reply_to,callback_subtask_id)
               VALUES ('work','','详细方案',?,0,?,?)""",
            (now, m_parent, tid),
        ).lastrowid
        db.execute("UPDATE subtasks SET result_message_id=? WHERE id=?", (cb_mid, tid))

    res = subtask_review.review_subtask(
        tid,
        cb_mid,
        delivery={
            "id": tid,
            "title": "索引根因设计",
            "status": "done",
            "task_mode": "design",
            "result": "详细方案",
            "closeout": {"status": "done", "answer": "根因是高频通用词导致边权膨胀，推荐引入 IDF 加权。"},
        },
    )
    assert res is not None
    assert "根因 + 推荐方案 + 关键权衡" in seen_systems[0]
    assert seen_payloads[0]["task_mode"] == "design"
    assert res["decision"] is not None
    opt_labels = [o["label"] for o in res["decision"]["questions"][0]["options"]]
    assert "按推荐方案派发实现" in opt_labels


def test_p0_3_dispatch_subtask_tool_passes_task_mode_through(isolated_env, monkeypatch):
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["default"]})
    monkeypatch.setattr(codex_catalog, "choices", lambda: {"default": ("low", "medium", "high", "xhigh")})
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda p: False)

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','分析架构','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    ok, payload, _, row = tools.execute_tool(
        "dispatch_subtask",
        {
            "title": "架构诊断",
            "prompt": "只读排查检索误关联",
            "task_mode": "design",
            "task_kind": "complex",
            "target_provider": "codex",
        },
        {"id": mid, "domain": "work"},
    )
    assert ok is True
    assert payload["task_mode"] == "design"
    assert payload["task_kind"] == "complex"
    assert payload["target_effort"] == "xhigh"
    assert row["task_mode"] == "design"
    assert row["target_effort"] == "xhigh"


def test_wiki_index_pinned_then_recent_top_twelve(isolated_env):
    with storage.database() as db:
        for i in range(15):
            db.execute(
                "INSERT INTO wiki_pages(space_slug,slug,title,pinned,updated_at) VALUES ('work',?,?,?,?)",
                (f"page-{i:02}", f"标题{i}", i == 1, f"2026-01-{i+1:02}"),
            )
        expected = [f"- [[work/page-{i:02}|标题{i}]]" for i in [1, *range(14, 3, -1)]]
        assert wiki_engine.compact_index(db).splitlines() == expected
        env = harness.assemble_prompt(
            db, domain="work", turn={"id": 1, "domain": "work", "content": "你好"}, text_for_model="你好",
        )
        heading, *pointers = env.wiki_index.splitlines()
        assert "up to 12" in heading and "index.md" not in heading
        assert pointers == expected
