"""Tests for v2 Backend Architecture: Runtime Adapters, Agent Harness, and LLM Wiki Engine."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import cli_chat, harness, preferences
from backend.core import config, storage
from backend.knowledge import (
    dreaming,
    organizer,
    routines,
    space_discovery,
    wiki_engine,
)
from backend.runtime import aux_llm, codex_catalog, quotas
from backend.runtime.adapters import (
    RuntimeEvent,
    RuntimeTurn,
    claude,
    codex,
    resolve_auto_provider,
)
from backend.runtime.adapters.process import managed_process, run_async_stream


@pytest.fixture
def env_home(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "pa_home"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", None)
    monkeypatch.setattr(preferences, "read", lambda: "")
    monkeypatch.setattr(organizer, "submit", lambda turn: None)
    init_test_db()
    return root


@pytest.fixture
def client(env_home):
    return TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))


# --- 1. Harness: Persona & Cache-Friendly Prompt Assembly ---


def test_harness_static_prefix_persona_and_cache_stability(env_home):
    with storage.database() as db:
        turn1 = {"id": 1, "domain": "daily", "content": "你好"}
        turn2 = {"id": 2, "domain": "work", "content": "帮我看下项目进度"}
        env1 = harness.assemble_prompt(
            db, domain="daily", turn=turn1, text_for_model="你好"
        )
        env2 = harness.assemble_prompt(
            db, domain="work", turn=turn2, text_for_model="帮我看下项目进度"
        )

    assert "like a quiet, clever, gentle cat" in env1.static_prefix
    assert "be professional and direct" in env1.static_prefix
    assert "always take precedence" in env1.static_prefix
    assert env1.prefix_hash == env2.prefix_hash
    assert env1.static_prefix == env2.static_prefix
    assert "Space: daily" in env1.dynamic_suffix
    assert "Space: work" in env2.dynamic_suffix

    storage.write_behavior("# 交互行为规则\n- 回复尽量简短\n")
    with storage.database() as db:
        env3 = harness.assemble_prompt(
            db, domain="daily", turn=turn1, text_for_model="你好"
        )
    assert env3.prefix_hash != env1.prefix_hash


# --- 2. LLM Wiki Engine: CJK FTS5, [[wikilink]] Graph, Git Snapshots & Rollback ---


def test_tokenizer_cjk_bigrams_and_english_stemming():
    tokens = wiki_engine.tokenize("新能源电池 CamelCase running studies")
    assert "新能" in tokens
    assert "能源" in tokens
    assert "电池" in tokens
    assert "camelcase" in tokens
    assert "camel" in tokens
    assert "case" in tokens
    assert "run" in tokens
    assert "study" in tokens


def test_wiki_three_layer_fts5_wikilinks_and_git_rollback(env_home, client):
    r1 = client.post(
        "/api/wiki/compile",
        json={
            "space_slug": "stock",
            "title": "宁德时代观察",
            "content": "结论：动力电池龙头估值回到合理区间。原则：绝不追高，回调分批布局。",
        },
    )
    assert r1.status_code == 200
    p1 = r1.json()
    p1_ref = f"{p1['space_slug']}/{p1['slug']}"

    r2 = client.post(
        "/api/wiki/compile",
        json={
            "space_slug": "work",
            "title": "供应链调研",
            "content": f"结论：上游锂电材料成本企稳，参考 [[{p1_ref}|宁德时代观察]] 的判断。",
        },
    )
    assert r2.status_code == 200
    p2 = r2.json()

    assert any((storage.MEM / "raw").glob("*.md"))
    md_path = storage.MEM / "wiki" / p2["space_slug"] / f"{p2['slug']}.md"
    md_text = md_path.read_text(encoding="utf8")
    assert md_text.startswith("---\n")
    assert "## 双向关联" in md_text
    assert f"[[{p1_ref}|宁德时代观察]]" in md_text

    detail_a = client.get(f"/api/wiki/{p1['id']}").json()
    assert any(b["id"] == p2["id"] for b in detail_a["backlinks"])

    search_hits = client.get("/api/wiki", params={"q": "动力电池"}).json()
    hit_ids = [h["id"] for h in search_hits]
    assert p1["id"] in hit_ids
    assert p2["id"] in hit_ids

    global_hits = client.get("/api/search", params={"q": "动力电池"}).json()
    assert any(item.get("wiki_page_id") == p1["id"] for item in global_hits["items"])

    snaps = client.get("/api/wiki/snapshots").json()["snapshots"]
    assert len(snaps) >= 2
    snap_before_delete = snaps[0]["sha"]

    del_resp = client.delete(f"/api/wiki/{p2['id']}")
    assert del_resp.status_code == 200
    assert client.get(f"/api/wiki/{p2['id']}").status_code == 404

    rb = client.post("/api/wiki/rollback", json={"sha": snap_before_delete})
    assert rb.status_code == 200
    assert rb.json()["pages"] == 2
    restored_b = client.get(f"/api/wiki/{p2['id']}")
    assert restored_b.status_code == 200
    assert restored_b.json()["title"] == "供应链调研"


# --- 3. Two-Stage Dreaming Lint ---


def test_dreaming_two_stage_lint_structural_and_semantic(env_home, client):
    client.post(
        "/api/wiki/compile",
        json={
            "space_slug": "work",
            "title": "项目架构评审",
            "content": "结论：统一后端适配器与记忆索引架构，参考 [[work/missing-page]]。",
        },
    )
    client.post(
        "/api/wiki/compile",
        json={
            "space_slug": "work",
            "title": "项目架构评审复核",
            "content": "结论：统一后端适配器与记忆索引架构方案确认。",
        },
    )
    client.post(
        "/api/wiki/compile",
        json={
            "space_slug": "life",
            "title": "独立生活随笔",
            "content": "结论：周末整理阳台绿植浇水频率。",
        },
    )

    with storage.database() as db:
        findings = dreaming.lint(db, date(2026, 12, 16))
        codes = {f.get("code") for f in findings}
        assert "broken_link" in codes
        assert "orphan_page" in codes
        assert "duplicate_candidate" in codes

        notes = dreaming.review(db, date(2026, 12, 16))
        assert "Wiki 与待办巡检" in notes
        assert not dreaming.meta().get("last_snapshot")
    assert not dreaming.meta().get("last_snapshot")


def test_wiki_structural_issues_are_only_shown_in_wiki_catalog(env_home, client):
    response = client.get("/api/wiki/lint")
    assert response.status_code == 200
    assert response.json() == {"issues": []}

    def compile_page(title, content, space="daily"):
        response = client.post(
            "/api/wiki/compile",
            json={"title": title, "content": content, "space_slug": space},
        )
        assert response.status_code == 200
        return response.json()["id"]

    source = compile_page("索引页", "请参考 [[daily/missing-page]]。")
    empty = compile_page("草稿", "初稿")
    edit = client.put(
        f"/api/wiki/{empty}",
        json={"summary": "", "conclusions": "", "conflict_note": "请核对版本"},
    )
    assert edit.status_code == 200
    expected = {("broken_link", source), ("empty_body", empty), ("conflict", empty)}
    assert {
        (item["code"], item["wiki_page_id"])
        for item in client.get("/api/wiki/lint").json()["issues"]
    } == expected

    stale = compile_page("项目记录", "初步交付", "stock")
    duplicate = compile_page("旧版摘要", "旧版摘要", "work")
    today = date.today()
    old = (today - timedelta(days=8)).isoformat()
    with storage.database() as db:
        db.execute("UPDATE wiki_pages SET review_after=? WHERE id=?", (today.isoformat(), stale))
        db.execute("UPDATE wiki_pages SET updated_at=?, conclusions=summary WHERE id=?", (old, duplicate))
        todo = add_space_turn(db, "提交周报", datetime.fromisoformat(old))
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES (?, 'todo')", (todo,))
        dreaming.queue_summary(
            db, today.isoformat(), "今晨进展", {"manual": True}, [], []
        )
    state = dreaming.meta()
    state["pending_proposals"].append({"id": "test-proposal", "text": "待确认偏好"})
    dreaming.save(state)

    expected.update({("stale_review", stale), ("empty_body", duplicate)})
    expected.update(("orphan_page", page_id) for page_id in (source, empty, stale, duplicate))
    issues = client.get("/api/wiki/lint").json()["issues"]
    assert {(item["code"], item["wiki_page_id"]) for item in issues} == expected
    assert all(item["stage"] == "structural" for item in issues)
    assert client.get(f"/api/wiki/{source}").json()["title"] == "索引页"

    def assert_briefing(*kinds):
        response = client.get("/api/briefing")
        assert response.status_code == 200
        cards = response.json()["cards"]
        assert {card["kind"] for card in cards} == set(kinds)
        assert all("wiki_page_id" not in card for card in cards)
        return {card["kind"]: card for card in cards}

    cards = assert_briefing("dreaming", "rhythm", "lint", "proposal")
    assert cards["lint"]["code"] == "overdue_todo"
    assert cards["proposal"]["id"] == "test-proposal"
    echo = client.post(
        "/api/echoes", json={"decision_quote": "核对进展", "due_date": old}
    )
    assert echo.status_code == 200
    cards = assert_briefing("dreaming", "rhythm", "echo", "proposal")
    assert cards["echo"]["echo_id"] == echo.json()["id"]

    compile_page("missing page", "补上链接目标")
    issues = client.get("/api/wiki/lint").json()["issues"]
    assert not any(issue["wiki_page_id"] == source for issue in issues)


# --- 4. Runtime Adapters: Auto-Routing, Cancel Safety, Catalog & Quota Graceful Degradation ---


def test_auto_routing_priority(monkeypatch):
    monkeypatch.setattr(config, "USE_DEEPSEEK", False)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(config, "CODEX_BIN", "/usr/bin/codex")
    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setattr(config, "CLAUDE_BIN", "")
    assert resolve_auto_provider(fast_ollama="", strong_ollama="") == "codex"
    assert resolve_auto_provider(fast_ollama="qwen2.5", strong_ollama="") == "ollama"

    monkeypatch.setattr(config, "USE_DEEPSEEK", True)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "sk-test-123456789012")
    assert resolve_auto_provider(fast_ollama="qwen2.5", strong_ollama="") == "deepseek"


def test_stream_bridge_cancellation_terminates_process_group():
    child_pid_holder: list[int] = []

    def factory(cancel_event: asyncio.Event):
        async def _gen():
            async with managed_process(
                [
                    sys.executable,
                    "-c",
                    "import time; print('ready', flush=True); time.sleep(30)",
                ],
                "/",
            ) as proc:
                child_pid_holder.append(proc.pid)
                assert proc.stdout is not None
                line = await proc.stdout.readline()
                yield line.decode().strip()
                await cancel_event.wait()

        return _gen()

    gen = run_async_stream(factory)
    assert next(gen) == "ready"
    pid = child_pid_holder[0]
    t0 = time.monotonic()
    gen.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_codex_catalog_reads_toml_model_catalog_and_slash_slugs(monkeypatch, tmp_path):
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    catalog = tmp_path / "models.json"
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.4-mini",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "high"},
                        ],
                    },
                    {"slug": "hidden-model", "visibility": "hide"},
                ]
            }
        ),
        encoding="utf8",
    )
    (codex_home / "config.toml").write_text(
        f'model_catalog_json = "{catalog}"\nmodel = "custom/proxy/gemini-2.5-pro"\nmodel_reasoning_effort = "medium"\n',
        encoding="utf8",
    )
    monkeypatch.setattr(config, "CODEX_BIN", "/usr/bin/codex")
    monkeypatch.setattr(config, "resolve_codex_home", lambda: codex_home)
    choices = codex_catalog.choices()
    assert "custom/proxy/gemini-2.5-pro" in choices
    assert "gpt-5.4-mini" in choices
    assert "hidden-model" not in choices
    assert codex_catalog.supports("codex", "gpt-5.4-mini", "high")


def test_codex_quota_graceful_degradation(monkeypatch):
    async def fake_limits():
        return {"custom_provider_ready": True, "account": {"requiresOpenaiAuth": False}}

    monkeypatch.setattr(quotas, "codex_limits", fake_limits)
    snap = quotas.codex()
    assert snap["rings"] == []
    assert "就绪" in snap["source"]


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_cli_chat_live_streaming_and_tool_json_detection(env_home, monkeypatch, provider):
    class FakeAdapter:
        def __init__(self, response):
            self.response = response

        async def stream(self, turn: RuntimeTurn, cancel_event=None):
            assert turn.allow_native_tools is True
            assert turn.sandbox == "read-only"
            assert turn.auxiliary is False
            yield RuntimeEvent("session", "00000000-0000-0000-0000-000000000001")
            yield RuntimeEvent("delta", "我先查一下。", {"message_id": "before-curl"})
            yield RuntimeEvent("progress", "执行中")
            yield RuntimeEvent("step", {"kind": "command", "output_preview": "curl output"})
            for chunk in self.response:
                yield RuntimeEvent("delta", chunk, {"message_id": "after-curl"})
                yield RuntimeEvent("step", {"kind": "thinking"})
            yield RuntimeEvent("usage", 42)
            yield RuntimeEvent("done")

    monkeypatch.setattr(
        cli_chat,
        "get_adapter",
        lambda p: FakeAdapter(["早安，", "今天也要", "照顾好自己。"]),
    )
    events = list(
        cli_chat.stream(
            provider,
            "default",
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "早安"}],
            [],
        )
    )
    deltas = [e["delta"] for e in events if "delta" in e]
    assert deltas == ["早安，今天也要照顾好自己。"]
    assert any("status" in e for e in events)
    assert events[-1]["round_end"]["tool_calls"] == []

    tool_names = ["assign_space", "dispatch_subtask", "send_subtask_message", "search_tools"]
    tool_schema = [{"type": "function", "function": {"name": name}} for name in tool_names]
    request = json.dumps({"calls": [{"name": name, "arguments": {}} for name in tool_names]})
    monkeypatch.setattr(
        cli_chat,
        "get_adapter",
        lambda p: FakeAdapter([request[:20], request[20:]]),
    )
    events2 = list(
        cli_chat.stream(
            provider,
            "default",
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "查待办"},
            ],
            tool_schema,
        )
    )
    assert [e["delta"] for e in events2 if "delta" in e] == []
    assert [call["function"]["name"] for call in events2[-1]["round_end"]["tool_calls"]] == tool_names


@pytest.mark.parametrize("auxiliary", [False, True])
def test_codex_thread_permissions(monkeypatch, auxiliary):
    commands = []
    thread_options = []

    @asynccontextmanager
    async def fake_process(argv, *_args, **_kwargs):
        commands.append(argv)
        yield None

    class FakeRpc:
        async def request(self, method, params, **_kwargs):
            if method == "thread/start":
                thread_options.append(params)
                return {"thread": {"id": "thread-1"}}
            if method == "turn/start":
                return {"turn": {"id": "turn-1"}}
            if method == "account/read":
                return {"requiresOpenaiAuth": False}
            assert method == "account/rateLimits/read"
            return {"rateLimits": {}}

        async def next_notification(self, _cancel):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    async def fake_initialize(*_args):
        return FakeRpc(), False

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(adapter, "_env", lambda: {})
    monkeypatch.setattr(adapter, "_initialize", fake_initialize)
    monkeypatch.setattr(codex, "managed_process", fake_process)

    async def run():
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "test"}],
            allow_native_tools=True,
            sandbox="danger-full-access",
            auxiliary=auxiliary,
        )
        assert [ev.kind async for ev in adapter.stream(turn)] == ["session", "progress", "done"]
        assert (await adapter.probe_health()).available
        assert (await adapter.rate_limits())["rateLimits"] == {}

    asyncio.run(run())
    assert thread_options[0]["approvalPolicy"] == "never"
    assert thread_options[0]["sandbox"] == ("read-only" if auxiliary else "danger-full-access")
    for argv, read_only in zip(commands, [auxiliary, True, True], strict=True):
        assert (("--disable", "shell_tool") in zip(argv, argv[1:], strict=False)) is read_only
        assert ('sandbox_mode="read-only"' in argv) is read_only
        assert ('web_search="disabled"' in argv) is read_only


def test_claude_main_and_auxiliary_permissions():
    main = RuntimeTurn(messages=[], allow_native_tools=True, sandbox="danger-full-access")
    auxiliary = RuntimeTurn(messages=[], allow_native_tools=True, sandbox="danger-full-access", auxiliary=True)
    assert claude.ClaudeBareAdapter._permission_args(main) == ["--permission-mode", "bypassPermissions"]
    assert claude.ClaudeBareAdapter._permission_args(auxiliary) == ["--tools", ""]


# --- 5. Full Original Frontend API Contract Smoke Check ---


def test_all_original_frontend_api_endpoints_ok(env_home, client, monkeypatch):
    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setattr(
        quotas,
        "snapshots",
        lambda: {
            "agy": {"source": "未配置"},
            "codex": {"source": "本地 Codex · 自定义通道就绪", "rings": []},
            "deepseek": {"source": "未配置"},
        },
    )
    for path in (
        "/api/messages",
        "/api/messages?view=history",
        "/api/messages?view=archive",
        "/api/board",
        "/api/spaces",
        "/api/wiki",
        "/api/wiki/snapshots",
        "/api/echoes",
        "/api/tasks",
        "/api/schedules",
        "/api/dreams",
        "/api/dreaming/status",
        "/api/briefing",
        "/api/profile",
        "/api/behavior",
        "/api/settings",
        "/api/instructions",
        "/api/skills",
        "/api/subtasks",
        "/api/context",
        "/api/search?q=test",
        "/api/quotas",
        "/api/providers/auth",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, (
            f"GET {path} failed with {resp.status_code}: {resp.text}"
        )


def add_space_turn(db, text, created_at, *, filed=0, callback=None):
    return db.execute(
        """INSERT INTO messages (domain,content,reply,created_at,archived,filed,callback_subtask_id)
           VALUES ('daily',?,'',?,0,?,?)""",
        (text, created_at.isoformat(), filed, callback),
    ).lastrowid


def test_space_create_archive_and_keep_last(client):
    space = {"slug": "reading", "name": "读书笔记"}
    assert client.post("/api/spaces", json=space).status_code == 200
    assert client.post("/api/spaces", json=space).status_code == 409
    assert client.delete("/api/spaces/reading").json()["archived"] == 1
    active = client.get("/api/spaces").json()
    assert "reading" not in {s["slug"] for s in active}
    for item in active[:-1]:
        assert client.delete("/api/spaces/" + item["slug"]).status_code == 200
    assert client.delete("/api/spaces/" + active[-1]["slug"]).status_code == 409
    assert len(client.get("/api/spaces").json()) == 1


def test_offline_space_suggestion_apply_and_route(client, env_home, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(aux_llm, "complete", unavailable)
    now = datetime.now().astimezone()
    with storage.database() as db:
        first = add_space_turn(db, "胶片摄影怎么测光", now)
        second = add_space_turn(db, "扫描的流程是什么", now)
        task = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at)
               VALUES (?,'胶片摄影扫描','确定扫描分辨率','codex','test',?)""",
            (second, now.isoformat()),
        ).lastrowid
        callback = add_space_turn(db, "扫描完成", now, callback=task)
        db.execute(
            "UPDATE subtasks SET result_message_id=? WHERE id=?", (callback, task)
        )
        add_space_turn(db, "胶片摄影很久以前的记录", now - timedelta(days=35))
        add_space_turn(db, "胶片摄影已经手工归档", now, filed=1)
        add_space_turn(db, "胶片摄影 token=Abc9xK2mP7q", now)

    first_response = client.post("/api/spaces/suggest")
    assert first_response.status_code == 200
    suggestions = first_response.json()["suggestions"]
    assert suggestions == client.post("/api/spaces/suggest").json()["suggestions"]
    (suggestion,) = suggestions
    assert suggestion["name"] == "胶片摄影"
    assert suggestion["matched_message_ids"] == [first, second]
    assert suggestion["count"] == 2

    repo = wiki_engine.WikiGitRepo()
    before = repo.snapshots()
    applied = client.post("/api/spaces/apply", json=suggestion)
    assert applied.status_code == 200
    slug = applied.json()["space"]["slug"]
    assert applied.json()["matched_message_ids"] == [first, second]
    assert len(repo.snapshots()) == len(before) + 1
    assert "采纳空间建议" in repo.snapshots()[0]["message"]
    with storage.database() as db:
        moved = {
            row["id"]: row["archived"]
            for row in db.execute(
                "SELECT id,archived FROM messages WHERE domain=?", (slug,)
            )
        }
        assert moved == {first: 1, second: 1, callback: 0}
    assert client.post("/api/spaces/apply", json=suggestion).status_code == 409
    assert len(repo.snapshots()) == len(before) + 1
    assert client.post("/api/spaces/suggest").json() == {"suggestions": []}
    with storage.database() as db:
        assert (
            "胶片摄影怎么测光"
            in (storage.MEM / "topics" / (storage.filename(slug) + ".md")).read_text()
        )
    response = client.post(
        "/api/chat/send", json={"text": "胶片摄影曝光设置", "provider": "local"}
    )
    assert response.status_code == 200
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT domain FROM messages ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            == slug
        )


def test_space_suggestions_skip_equivalent_topics_and_validate_model_evidence(
    client, env_home, monkeypatch
):
    client.post("/api/spaces", json={"name": "旅行"})
    now = datetime.now().astimezone()
    with storage.database() as db:
        add_space_turn(db, "旅游路线", now)
        add_space_turn(db, "旅游开销", now)
        first = add_space_turn(db, "昨晚看极光", now)
        second = add_space_turn(db, "明天看 aurora", now)
    monkeypatch.setattr(
        aux_llm,
        "complete",
        lambda *args, **kwargs: {
            "suggestions": [
                {"name": "旅游", "keywords": ["旅游"], "reason": "近期出游"},
                {"name": "越野", "keywords": ["越野"], "reason": "没有证据"},
                {
                    "name": "观测极光",
                    "keywords": ["极光", "aurora"],
                    "reason": "近期多次关注",
                },
            ]
        },
    )
    suggestions = client.post("/api/spaces/suggest").json()["suggestions"]
    (suggestion,) = suggestions
    assert suggestion["name"] == "观测极光"
    assert suggestion["matched_message_ids"] == [first, second]
    tampered = {**suggestion, "keywords": ["极光", "aurora", "旅行测试"]}
    assert client.post("/api/spaces/apply", json=tampered).status_code == 409
    with storage.database() as db:
        db.execute("UPDATE messages SET filed=1 WHERE id=?", (second,))
    assert client.post("/api/spaces/apply", json=suggestion).status_code == 409


def test_dream_report_reads_current_proposal_states(client):
    day = "2026-12-17"
    accepted = {"id": "preference", "kind": "profile", "text": "喜欢无糖咖啡"}
    rejected = {"id": "ignored", "kind": "profile", "text": "喜欢热茶"}
    items = [
        accepted,
        rejected,
        {"id": "lint-0", "kind": "lint", "text": "待核对：工作记录"},
        {"id": "missing", "kind": "profile", "text": "历史建议"},
    ]
    state = dreaming.meta()
    state["pending_proposals"] = [accepted, rejected]
    dreaming.save(state)
    report = {
        "day": day,
        "version": 2,
        "headline": "每日整理",
        "stats": {
            "proposals": len(items),
            "active_topics": 0,
            "open_todos": 0,
            "reclassified_turns": 0,
        },
        "proposals": items,
        "todos": [],
        "topics": [],
        "insights": [],
        "conflicts_text": "",
        "brief_note": "",
    }
    dreaming.write_report(report, dreaming.render_dream_markdown(report))
    original = client.get("/api/dreams").json()[0]
    assert original["report"]["stats"]["proposals"] == 2

    response = client.post(
        "/api/proposals/preference/resolve", json={"action": "accept"}
    )
    assert response.status_code == 200
    mixed = client.get("/api/dreams").json()[0]
    assert mixed["report"]["stats"]["proposals"] == 1
    assert [p["status"] for p in mixed["report"]["proposals"]] == [
        "accepted",
        "pending",
        "review",
        "unavailable",
    ]
    assert "喜欢无糖咖啡" in client.get("/api/profile").json()["profile"]

    response = client.post("/api/proposals/ignored/resolve", json={"action": "ignore"})
    assert response.status_code == 200
    completed = client.get("/api/dreams").json()[0]
    assert completed["report"]["stats"]["proposals"] == 0
    assert "## 待确认提案" not in completed["memory"]
    assert "## 提案记录" in completed["memory"]
    assert "喜欢无糖咖啡（已接受）" in completed["memory"]
    assert "喜欢热茶（已忽略）" in completed["memory"]
    assert "## 待核对事项" in completed["memory"]
    saved = json.loads(
        (storage.MEM / "dreams" / f"{day}.json").read_text(encoding="utf8")
    )
    assert saved == report


def test_dreaming_queues_space_for_morning_and_accepts(client, env_home, monkeypatch):
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: {})
    now = datetime.now().astimezone().replace(hour=3, minute=30)
    with storage.database() as db:
        ids = [
            add_space_turn(db, text, now)
            for text in ["陶艺课程", "陶艺烧制温度", "陶艺釉色"]
        ]
        sid = db.execute("SELECT id FROM schedules WHERE kind='dreaming'").fetchone()[0]
    routines.run(sid, now=now)
    assert not any(p.get("kind") == "space" for p in dreaming.meta()["pending_proposals"])
    dreaming.discover_spaces(now.date().isoformat(), now=now)

    with storage.database() as db:
        assert all(
            c.get("proposal_kind") != "space" for c in dreaming.hub_cards(db, now)
        )
        morning = now.replace(hour=9)
        (card,) = [
            c
            for c in dreaming.hub_cards(db, morning)
            if c.get("proposal_kind") == "space"
        ]
    assert card["name"] == "陶艺"
    assert card["matched_message_ids"] == ids
    dreaming.discover_spaces(now=now)
    assert sum(p["kind"] == "space" for p in dreaming.meta()["pending_proposals"]) == 1
    assert dreaming.meta()["pending_proposals"][0]["kind"] == "space"

    adopted = client.post(
        "/api/proposals/" + card["id"] + "/resolve", json={"action": "accept"}
    )
    assert adopted.status_code == 200
    assert adopted.json()["matched_message_ids"] == ids
    with storage.database() as db:
        assert space_discovery.suggest(now=now) == []
        assert all(
            c.get("proposal_kind") != "space" for c in dreaming.hub_cards(db, morning)
        )


@pytest.mark.real_storage_init
def test_weighted_wiki_fts_rebuild_and_graph_expansion(env_home, client):
    from backend.knowledge import wiki

    with storage.database() as db:
        db.execute("DROP TABLE wiki_fts_v2")
        db.execute("CREATE VIRTUAL TABLE wiki_fts USING fts5(content)")
        pages = []
        for i in range(100):
            term = f"specimen{i:03d}"
            other = f"specimen{(i + 1) % 100:03d}"
            title = f"Guide {term}" if i % 2 else f"Guide entry{i:03d}"
            body = ("Independent background facts. " * 42) + f" Incidental reference {other}."
            cursor = db.execute(
                """INSERT INTO wiki_pages(space_slug,slug,title,conclusions,entities_json,timeline_json)
                   VALUES ('work',?,?,?,?,?)""",
                (f"guide-{i}", title, body, wiki.dump([term] if i % 2 == 0 else []),
                 wiki.dump([{"delta": "retiredlexeme " + other}])),
            )
            pages.append(cursor.lastrowid)
        wiki_engine.ensure_schema(db)
        wiki_engine.ensure_schema(db)
        assert db.execute("SELECT count(*) FROM wiki_fts_v2").fetchone()[0] == 100
        assert db.execute("SELECT count(*) FROM wiki_fts_v2 WHERE wiki_fts_v2 MATCH 'retiredlexeme'").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_fts'").fetchone()
        for i, pid in enumerate(pages):
            hits = wiki_engine.search_wiki(db, f"specimen{i:03d}", semantic=False)
            assert hits[0]["id"] == pid
        db.execute("INSERT INTO wiki_links(source_id,target_id) VALUES (?,?)", (pages[0], pages[42]))
        db.execute("INSERT INTO wiki_links(source_id,target_id) VALUES (?,?)", (pages[42], pages[43]))

    hits = client.get("/api/wiki", params={"q": "specimen000", "space": "work"}).json()
    assert [page["id"] for page in hits] == [pages[0], pages[99], pages[42]]


def test_harness_wiki_context_budget_excludes_body(monkeypatch):
    monkeypatch.setattr(wiki_engine, "search_wiki", lambda *args, **kwargs: [
        {"id": pid, "title": "UNNEEDED_TITLE", "as_of": "2026-Q3",
         "summary": "可" * 200 if pid != 1 else "", "discipline_rule": "查" * 150,
         "conclusions": "PRIVATE_BODY"} for pid in range(12)
    ])
    context = harness._relevant_wiki_context(None, "搜索", None)
    assert len(context) <= 1200
    assert "read_wiki(page_id=...)" in context
    assert "page_id=1 · As of 2026-Q3" in context
    assert "PRIVATE_BODY" not in context and "UNNEEDED_TITLE" not in context
    assert "可" * 161 not in context


def test_wiki_embedding_uses_entities_and_caps_body(env_home, monkeypatch):
    from array import array

    from backend.core import embeddings

    body = "x" * 2000 + " OMITTED_TAIL"
    with storage.database() as db:
        pid = db.execute(
            """INSERT INTO wiki_pages(space_slug,slug,title,summary,entities_json,discipline_rule,conclusions)
               VALUES ('work','index','Index','Summary','["FTS5","BM25"]','Rule',?)""",
            (body,),
        ).lastrowid
        db.execute("DROP TRIGGER embeddings_wiki_UPDATE")
        db.execute("""CREATE TRIGGER embeddings_wiki_UPDATE AFTER UPDATE OF summary ON wiki_pages
            BEGIN DELETE FROM search_embeddings WHERE kind='wiki' AND source_id=old.id; END""")
        db.execute("INSERT INTO search_embeddings VALUES ('wiki',?,'embedder',NULL)", (pid,))
        embeddings.ensure_schema(db)
        assert not db.execute("SELECT 1 FROM search_embeddings WHERE kind='wiki'").fetchone()

    captured = []

    def embed(model, texts, *, timeout):
        captured.extend(texts)
        return [array("f", [1]) for _ in texts]

    monkeypatch.setattr(embeddings, "embed", embed)
    assert embeddings.refresh_batch("embedder") == 1
    assert captured == ["Index\nFTS5, BM25\nSummary\nRule\n" + body[:2000]]
    with storage.database() as db:
        assert db.execute("SELECT 1 FROM search_embeddings WHERE kind='wiki'").fetchone()
        db.execute("UPDATE wiki_pages SET entities_json='[\"SQLite\"]' WHERE id=?", (pid,))
        assert not db.execute("SELECT 1 FROM search_embeddings WHERE kind='wiki'").fetchone()
