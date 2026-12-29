"""Tests for Wiki real-time admission guard, source/pinned protection, Dreaming curate_wiki, and morning briefing Wiki section."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from test_semantic_routing import client, env_home  # noqa: F401
from test_topics_and_dreaming import add_turn

from backend.agent import deepseek
from backend.core import i18n, storage
from backend.knowledge import dreaming, organizer, routines, wiki
from backend.runtime import aux_llm, subtasks

NOW = datetime(2026, 12, 20, 8, 30, tzinfo=UTC)


@pytest.fixture
def codex_subtask_route(monkeypatch):
    monkeypatch.setattr(subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None))


def _seed_done_subtask(domain: str, title: str, closeout_body: str, *, result_prefix: str = "完成。"):
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES (?,?,'',?,1)",
            (domain, title, subtasks.now()),
        ).lastrowid
    task = subtasks.enqueue_for_message(mid, domain, title, title=title, target_provider="codex")
    subtasks.claim()
    with storage.database() as db:
        db.execute(
            "UPDATE subtasks SET status='done', result=?, finished_at=? WHERE id=?",
            (f"{result_prefix}\n\n<closeout>\n{closeout_body}\n</closeout>", subtasks.now(), task["id"]),
        )
    return task["id"]


def test_wiki_edit_compares_expected_fields_inside_write_transaction(env_home, client):  # noqa: F811
    created = client.post("/api/wiki/compile", json={
        "space_slug": "work", "title": "并发修订规范", "content": "保存并发检查的正文。",
    }).json()
    path = f"/api/wiki/{created['id']}"
    assert client.put(path, json={"conclusions": "其他终端的正文", "pinned": True}).status_code == 200

    conflicted = client.put(path, json={
        "conclusions": "当前草稿", "summary": "草稿摘要",
        "expected": {"conclusions": created["conclusions"], "summary": created["summary"]},
    })
    assert conflicted.status_code == 409
    server = client.get(path).json()
    assert server["conclusions"] == "其他终端的正文"
    assert server["summary"] == created["summary"]

    merged = client.put(path, json={
        "summary": "更新摘要", "expected": {"summary": created["summary"]},
    })
    assert merged.status_code == 200
    assert merged.json()["conclusions"] == server["conclusions"]
    assert merged.json()["pinned"] == 1
    unpinned = client.put(path, json={"pinned": False, "expected": {"pinned": True}})
    assert unpinned.status_code == 200
    assert unpinned.json()["pinned"] == 0


def test_wiki_schema_source_pinned_and_manual_protection(env_home, client):  # noqa: F811
    with storage.database() as db:
        cols = {r["name"] for r in db.execute("PRAGMA table_info(wiki_pages)")}
        assert {"source", "pinned"}.issubset(cols)

        # Subtask-sourced page
        p_sub = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="缓存架构设计",
            content="结论：采用本地 L1 + Redis L2 两级缓存。",
            source="subtask",
        )
        assert p_sub["source"] == "subtask"
        assert p_sub["pinned"] == 0

        # Offline-sourced page
        p_off = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="离线记录测试",
            content="结论：离线写入。",
            offline=True,
            source="offline",
        )
        assert p_off["source"] == "offline"

    # Manual edit upgrades source to 'manual' and supports pinning
    resp = client.put(
        f"/api/wiki/{p_sub['id']}",
        json={"summary": "修订后的缓存架构设计", "pinned": True},
    )
    assert resp.status_code == 200
    edited = resp.json()
    assert edited["source"] == "manual"
    assert edited["pinned"] == 1

    # Manual compile API marks page as manual
    r_man = client.post(
        "/api/wiki/compile",
        json={"space_slug": "work", "title": "手动沉淀规范", "content": "原则：核心接口必须向后兼容。"},
    )
    assert r_man.status_code == 200
    assert r_man.json()["source"] == "manual"

    # DELETE /api/wiki/{id} cleans SQLite, FTS5, wikilinks, Markdown mirror, notes/index.md, but preserves memory/raw/
    raw_refs = r_man.json()["raw_refs"]
    assert raw_refs
    md_path = storage.MEM / "wiki" / "work" / f"{r_man.json()['slug']}.md"
    assert md_path.exists()
    del_resp = client.delete(f"/api/wiki/{r_man.json()['id']}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": r_man.json()["id"]}
    assert not md_path.exists()
    assert (storage.MEM / "raw" / raw_refs[0]).exists()
    with storage.database() as db:
        assert db.execute("SELECT 1 FROM wiki_fts_v2 WHERE rowid=?", (r_man.json()["id"],)).fetchone() is None
    assert "手动沉淀规范" not in (storage.MEM / "notes" / "index.md").read_text(encoding="utf-8")


def test_subtask_wiki_admission_rejects_noise_and_merges_existing_target(env_home, monkeypatch, codex_subtask_route):  # noqa: F811
    with storage.database() as db:
        existing = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="SQLite 并发存储架构",
            content="结论：使用 WAL 模式降低读阻塞。",
            source="manual",
        )

    # 1. Bugfix / routine task rejected by should_save=false
    bug_tid = _seed_done_subtask(
        "work",
        "修复按钮对齐样式 Bug",
        "status: done\ndid: 修复移动端按钮偏移 2px\nverified: 手动检查通过\npitfalls: CSS flex gap 兼容",
    )
    captured_payloads = []

    def mock_reject(messages, **kwargs):
        captured_payloads.append(json.loads(messages[1]["content"]))
        return {"should_save": False}

    monkeypatch.setattr(aux_llm, "complete", mock_reject)
    assert organizer.compile_subtask_closeout_to_wiki(bug_tid) is None
    assert captured_payloads
    assert captured_payloads[0]["kind"] == "subtask"

    # 2. Architecture / research task accepted with target_page_id merges into existing page
    arch_tid = _seed_done_subtask(
        "work",
        "SQLite 并发写入锁优化调研",
        "status: done\ndid: 完成 SQLite BEGIN IMMEDIATE 锁竞争压测\nverified: P99 延迟下降 45%\nartifacts: bench.md",
    )
    monkeypatch.setattr(
        aux_llm,
        "complete",
        lambda *a, **kw: {
            "should_save": True,
            "target_page_id": existing["id"],
            "title": "SQLite 并发存储架构",
            "entities": ["SQLite", "WAL", "BEGIN IMMEDIATE"],
            "conclusion": "高并发写场景使用 BEGIN IMMEDIATE 搭配 15s timeout 可避免 SQLITE_BUSY 抖动。",
            "discipline_rule": "",
        },
    )
    merged_page = organizer.compile_subtask_closeout_to_wiki(arch_tid)
    assert merged_page is not None
    assert merged_page["id"] == existing["id"]
    # Existing manual page stays protected as manual after subtask merge
    assert merged_page["source"] == "manual"
    assert "BEGIN IMMEDIATE" in merged_page["conclusions"]


def test_subtask_wiki_passes_answer_risk_and_result_preview_for_research_report(env_home, monkeypatch, codex_subtask_route):  # noqa: F811
    """Research/earnings analysis subtasks with rich closeout.answer and result_preview (even without artifacts) must pass context to aux_llm and persist."""
    answer_text = (
        "美光 FY26Q2 营收 80.5 亿美元（YoY +38%），数据中心 HBM3E 占比提升至 22%，"
        "Non-GAAP 毛利率 37.9%；结合 12x-15x FY26E PE 给出 130-155 美元估值区间。"
    )
    risk_text = "DRAM 现货价格季节性波动可能影响下季度毛利率 1-2pct。"
    report_body = (
        "# 美光财报深度分析与估值测算\n\n"
        "## 核心结论\n"
        "HBM3E 产能爬坡驱动数据中心收入高增，资本开支上调至 140 亿美元。"
    )
    tid = _seed_done_subtask(
        "stock",
        "美光财报深度分析与估值测算",
        (
            "status: partial\n"
            f"answer: {answer_text}\n"
            "did: 用 search_web 定向核验财报数字\n"
            "artifacts: 无\n"
            f"risk: {risk_text}"
        ),
        result_prefix=report_body,
    )

    seen_messages = []
    seen_kwargs = []

    def mock_complete(messages, **kwargs):
        seen_messages.append(messages)
        seen_kwargs.append(kwargs)
        return {
            "should_save": True,
            "target_page_id": None,
            "title": "美光财报与估值分析框架",
            "entities": ["美光", "HBM3E", "财报估值"],
            "conclusion": "美光数据中心 HBM3E 成为核心增长引擎，毛利率修复至 37.9%，估值区间 130-155 美元。",
            "discipline_rule": "",
        }

    monkeypatch.setattr(aux_llm, "complete", mock_complete)
    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert page is not None
    assert page["title"] == "美光财报与估值分析框架"
    assert page["space_slug"] == "stock"
    assert page["source"] == "subtask"

    assert len(seen_messages) == 2
    assert seen_kwargs[:2] == [
        {"structured": True, "timeout": 20, "max_attempts": 1, "internal": True},
        {"structured": False, "timeout": 75, "max_attempts": 1, "internal": True},
    ]
    system_prompt = seen_messages[0][0]["content"]
    assert "财报/行业分析" in system_prompt
    payload = json.loads(seen_messages[1][1]["content"])
    assert payload["closeout"]["answer"] == answer_text
    assert payload["closeout"]["risk"] == risk_text
    assert "美光财报深度分析与估值测算" in payload["result_preview"]
    assert "HBM3E 产能爬坡" in payload["result_preview"]

    # Substance check accepts closeouts that only carry answer (no did/artifacts/pitfalls/verified)
    answer_only_tid = _seed_done_subtask(
        "stock",
        "半导体周期对比结论",
        "status: done\nanswer: 本轮存储周期由 AI HBM 需求拉动，与传统消费电子周期明显分化。",
    )
    seen_messages.clear()
    page2 = organizer.compile_subtask_closeout_to_wiki(answer_only_tid)
    assert page2 is not None
    assert len(seen_messages) == 2
    payload2 = json.loads(seen_messages[0][1]["content"])
    assert "AI HBM" in payload2["closeout"]["answer"]

    # Historical reports keep their substance when a credential is redacted.
    secret_tid = _seed_done_subtask(
        "work",
        "含密钥结果拦截测试",
        "status: done\nanswer: 核查完成。",
        result_prefix="调试输出 Authorization: Bearer dGhpcy1pcy1hLXJhbmRvbS10b2tlbg==",
    )
    seen_messages.clear()
    assert organizer.compile_subtask_closeout_to_wiki(secret_tid) is not None
    assert seen_messages
    preview = json.loads(seen_messages[0][1]["content"])["result_preview"]
    assert "调试输出 Authorization: Bearer [已脱敏]" in preview
    assert "dGhpcy1pcy1hLXJhbmRvbS10b2tlbg" not in preview


def test_subtask_wiki_background_failure_is_logged(monkeypatch, caplog):
    def fail(_tid):
        raise RuntimeError("wiki test failure")

    monkeypatch.setattr(organizer, "compile_subtask_closeout_to_wiki", fail)
    with caplog.at_level("WARNING", logger=organizer.__name__):
        organizer._compile_subtask_wiki_safe(81)

    assert "子任务 #81 Wiki 沉淀失败 (RuntimeError)" in caplog.text
    assert any(record.exc_info for record in caplog.records)


def test_subtask_wiki_overlong_model_conclusion_keeps_complete_report(env_home, monkeypatch, codex_subtask_route):  # noqa: F811
    marker = "完整报告末尾的风险指标"
    tid = _seed_done_subtask(
        "stock",
        "财报核验与估值报告",
        "status: done\nanswer: 财报与估值区间已核验。",
        result_prefix="财报正文。" + "财务数据。" * 450 + marker,
    )
    monkeypatch.setattr(
        aux_llm,
        "complete",
        lambda *a, **kw: {
            "should_save": True,
            "title": "财报核验与估值报告",
            "entities": ["财报"],
            "conclusion": "本季财报数据经交叉核验。" + "追加分析。" * 60,
        },
    )

    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert page is not None
    assert page["space_slug"] == "stock"
    assert page["summary"].endswith("。")
    assert len(page["summary"]) <= 180
    raw_path = storage.MEM / "raw" / page["raw_refs"][0]
    assert marker in raw_path.read_text(encoding="utf-8")


def test_deepseek_prompt_rejects_bugfix_and_ops_noise(monkeypatch):
    seen = []

    def fake_complete(messages, **kwargs):
        seen.append(messages[0]["content"])
        return {"domain": "work", "archived": True, "wiki_worthy": False}

    monkeypatch.setattr(aux_llm, "complete", fake_complete)
    deepseek.summarize(
        {"content": "帮我重启下服务修一下样式", "quoted_text": ""},
        "已重启服务并微调按钮边距。",
        spaces=[{"slug": "work", "name": "工作"}],
        recent=[],
    )
    assert seen
    assert "常规修 Bug" in seen[0]
    assert "wiki_worthy" in seen[0] and "topic_hint" in seen[0]


@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_curate_wiki_merge_prune_guardrails_and_rollback(env_home, client, monkeypatch, language):  # noqa: F811
    storage.set_settings({"reply_language": language})
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "v1")])
    with storage.database() as db:
        p_manual = wiki.compile_to_wiki(
            db, space_slug="work", title="核心架构总览", content="结论：系统采用三层记忆架构。", source="manual"
        )
        p_pinned = wiki.compile_to_wiki(
            db, space_slug="work", title="固定参考文档", content="结论：重要参考。", source="subtask"
        )
        db.execute("UPDATE wiki_pages SET pinned=1 WHERE id=?", (p_pinned["id"],))

        p_conflict = wiki.compile_to_wiki(
            db, space_slug="work", title="冲突待核对页", content="结论：待核对。", source="turn"
        )
        db.execute("UPDATE wiki_pages SET conflict_note='存在未解决冲突' WHERE id=?", (p_conflict["id"],))

        p_dup = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="记忆架构补充调研",
            content="结论：Layer-2 使用 Markdown 镜像，支持 [[work/core]]。",
            source="subtask",
        )
        source_body = "### 镜像\n\n" + "旧依据。" * 310 + "\n| 指标 | 8192 |\n[[work/core]]"
        p_ref = wiki.compile_to_wiki(
            db,
            space_slug="work",
            title="关联索引页",
            content=f"结论：详见 [[work/{p_dup['slug']}|记忆架构补充调研]]。",
            source="manual",
        )
        p_noise1 = wiki.compile_to_wiki(
            db, space_slug="work", title="修复按钮换行 Bug", content="结论：调整了 CSS padding。", source="subtask"
        )
        p_noise2 = wiki.compile_to_wiki(
            db, space_slug="work", title="重启 8000 服务记录", content="结论：执行了重启脚本。", source="turn"
        )
        p_keep = wiki.compile_to_wiki(
            db, space_slug="work", title="可观测性方案设计", content="结论：统一记录 Trace ID。", source="subtask"
        )
        target_body = "### 观测\n\n" + "新数据。" * 310 + "\n| 延迟 | 237.5% |"
        db.executemany(
            "UPDATE wiki_pages SET conclusions=? WHERE id=?",
            [(source_body, p_dup["id"]), (target_body, p_keep["id"])],
        )
        p_noise3 = wiki.compile_to_wiki(
            db, space_slug="work", title="发版流水日志", content="结论：合并 main 分支。", source="subtask"
        )
        # Old page outside 48h window should be skipped in scope="recent"
        p_old = wiki.compile_to_wiki(
            db, space_slug="work", title="历史旧碎片", content="结论：一个月前的杂项。", source="subtask"
        )
        old_stamp = (datetime.now().astimezone() - timedelta(days=10)).isoformat(timespec="seconds")
        db.execute("UPDATE wiki_pages SET updated_at=? WHERE id=?", (old_stamp, p_old["id"]))
        wiki.export(db, "seed pages")

    calls = []

    def fake_curate(messages, **kwargs):
        assert i18n.output_instruction(language) in messages[0]["content"]
        data = json.loads(messages[1]["content"])
        calls.append(kwargs["structured"])
        if not kwargs["structured"]:
            assert data["incoming_page"]["conclusions"] == source_body
            assert data["existing_page"]["conclusions"] == target_body
            return (
                '<wiki_meta>{"evolution_delta":"汇总镜像与观测数据"}</wiki_meta>'
                f"<wiki_body>{target_body}\n\n{source_body}</wiki_body>"
            )
        expected_fields = {"id", "title", "space_slug", "page_type", "summary", "entities", "updated_at", "body_chars"}
        assert all(set(item) == expected_fields for items in data.values() for item in items)
        assert all(p_manual["id"] != item["id"] for item in data["all_pages_index"])
        editable_ids = {p["id"] for p in data["editable_pages"]}
        assert p_manual["id"] not in editable_ids
        assert p_pinned["id"] not in editable_ids
        assert p_conflict["id"] not in editable_ids
        assert p_old["id"] not in editable_ids
        return {
            "keep": [p_keep["id"]],
            "merges": [
                {
                    "source_id": p_dup["id"],
                    "target_id": p_manual["id"],
                    "reason": "尝试修改手工目标页",
                },
                {
                    "source_id": p_dup["id"], "target_id": p_keep["id"],
                    "reason": "同属核心架构主题", "conclusions": "批量输出的截断正文",
                },
                # Illegal attempt to use manual page as source
                {
                    "source_id": p_manual["id"],
                    "target_id": p_keep["id"],
                    "reason": "非法合并受保护页",
                },
            ],
            "prunes": [
                {"page_id": p_manual["id"], "reason": "非法删除手动页"},
                {"page_id": p_pinned["id"], "reason": "非法删除置顶页"},
                {"page_id": p_conflict["id"], "reason": "非法删除冲突页"},
                {"page_id": p_old["id"], "reason": "非法删除窗口外旧页"},
                {"page_id": p_noise1["id"], "reason": "单点样式 Bug 修复"},
                {"page_id": p_noise2["id"], "reason": "单次服务重启记录"},
                {"page_id": p_noise3["id"], "reason": "分支发版流水"},
            ],
        }

    monkeypatch.setattr(aux_llm, "complete", fake_curate)
    from backend.knowledge import wiki_engine

    snapshot = wiki_engine.WikiGitRepo.snapshot
    checked = []

    def unlocked(repo, message):
        with storage.database() as other:
            other.execute("PRAGMA busy_timeout=0")
            other.execute("BEGIN IMMEDIATE")
        checked.append(message)
        return snapshot(repo, message)

    monkeypatch.setattr(wiki_engine.WikiGitRepo, "snapshot", unlocked)

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        summary = dreaming.curate_wiki(db, today=datetime.now().astimezone(), scope="recent")

    assert summary["rollback_sha"]
    assert len(summary["merged"]) == 1
    assert summary["merged"][0]["source_id"] == p_dup["id"]
    assert summary["merged"][0]["target_id"] == p_keep["id"]
    assert calls == [True, False]
    # Editable batch has 5 items (dup, noise1, noise2, keep, noise3) -> 50% ratio cap = 2 prunes max
    assert len(summary["pruned"]) == 2
    pruned_ids = {item["page_id"] for item in summary["pruned"]}
    assert pruned_ids == {p_noise1["id"], p_noise2["id"]}
    # Protected & old pages remain untouched
    with storage.database() as db:
        remaining = {r["id"] for r in db.execute("SELECT id FROM wiki_pages")}
        assert {p_manual["id"], p_pinned["id"], p_conflict["id"], p_keep["id"], p_old["id"], p_noise3["id"]}.issubset(remaining)
        assert p_dup["id"] not in remaining
        assert p_noise1["id"] not in remaining
        assert p_noise2["id"] not in remaining
        merged = wiki.page(db, p_keep["id"])
        assert merged["conclusions"] == target_body + "\n\n" + source_body
        assert merged["timeline"][-1]["delta"] == "汇总镜像与观测数据"
        assert wiki.page(db, p_manual["id"])["conclusions"] == p_manual["conclusions"]
        ref_page = wiki.page(db, p_ref["id"])
        assert f"[[work/{p_keep['slug']}|" in ref_page["conclusions"]
        # Raw files preserved
        for ref in p_noise1["raw_refs"]:
            assert (storage.MEM / "raw" / ref).exists()

    # Rollback via API restores deleted/merged pages
    rb = client.post("/api/dreaming/wiki/rollback", json={"sha": summary["rollback_sha"]})
    assert rb.status_code == 200
    assert rb.json()["rolled_back_to"] == summary["rollback_sha"]
    with storage.database() as db:
        assert len(checked) >= 4
        assert db.execute("SELECT git_sha FROM wiki_mirror_revisions ORDER BY revision DESC LIMIT 1").fetchone()[0] == rb.json()["head"]
        restored_ids = {r["id"] for r in db.execute("SELECT id FROM wiki_pages")}
        assert {p_dup["id"], p_noise1["id"], p_noise2["id"], p_manual["id"]}.issubset(restored_ids)
        assert wiki.page(db, p_dup["id"])["conclusions"] == source_body
        assert wiki.page(db, p_keep["id"])["conclusions"] == target_body


def test_morning_briefing_wiki_section_and_delete_sync(env_home, client, monkeypatch):  # noqa: F811
    now = datetime.now().astimezone().replace(microsecond=0)
    # Keep the seeded Wiki update inside the briefing's cutoff across clock ticks.
    monkeypatch.setattr(wiki, "now", lambda: now.isoformat(timespec="seconds"))
    with storage.database() as db:
        p1 = wiki.compile_to_wiki(
            db, space_slug="work", title="LLM Wiki 准入架构", content="结论：先判准入默认拒绝。", source="subtask"
        )
        p2 = wiki.compile_to_wiki(
            db, space_slug="stock", title="美债收益率框架", content="结论：关注实际利率与期限利差。", source="manual"
        )
        db.execute(
            "UPDATE wiki_pages SET review_after=?, as_of='2026-Q3', updated_at=? WHERE id=?",
            (now.date().isoformat(), (now - timedelta(days=60)).isoformat(), p2["id"]),
        )
        # Seed a recent dreaming curation summary
        state = dreaming.meta()
        state["last_wiki_curation"] = {
            "date": now.date().isoformat(),
            "timestamp": now.isoformat(timespec="seconds"),
            "rollback_sha": "abc1234",
            "merged": [{"source_title": "旧页", "target_id": p1["id"], "target_title": p1["title"], "reason": "同主题"}],
            "pruned": [{"title": "修样式", "reason": "单点样式微调"}],
            "kept_count": 2,
        }
        dreaming.save(state)
        add_turn(db, now, "早安测试")
        msg_id = routines._publish_morning_message(db, now)

    # Check hydrated message contains wiki section with items + curation
    msg = client.get(f"/api/messages/{msg_id}").json()
    wiki_sec = next((s for s in msg["morning_briefing"]["sections"] if s["kind"] == "wiki"), None)
    assert wiki_sec is not None
    assert {item["id"] for item in wiki_sec["items"]} == {p1["id"], p2["id"]}
    items = {item["id"]: item for item in wiki_sec["items"]}
    assert items[p1["id"]]["evolution_delta"] == p1["timeline"][-1]["delta"]
    assert items[p2["id"]]["review_after"] == now.date().isoformat()
    assert items[p2["id"]]["as_of"] == "2026-Q3"
    assert wiki_sec["curation"]["merged_count"] == 1
    assert wiki_sec["curation"]["pruned_count"] == 1
    assert wiki_sec["curation"]["rollback_sha"] == "abc1234"

    # Deleting p1 via API immediately filters p1 out when reloading the briefing message
    assert client.delete(f"/api/wiki/{p1['id']}").status_code == 200
    msg_after = client.get(f"/api/messages/{msg_id}").json()
    wiki_sec_after = next((s for s in msg_after["morning_briefing"]["sections"] if s["kind"] == "wiki"), None)
    assert [item["id"] for item in wiki_sec_after["items"]] == [p2["id"]]

    # Legacy briefing message without wiki section remains compatible
    with storage.database() as db:
        legacy_id = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,system_record,morning_briefing)
               VALUES ('','',?,0,1,?)""",
            (now.isoformat(timespec="seconds"), json.dumps({"date": now.date().isoformat(), "sections": []})),
        ).lastrowid
    legacy = client.get(f"/api/messages/{legacy_id}").json()
    assert legacy["morning_briefing"] == {"date": now.date().isoformat(), "sections": []}


def test_curate_wiki_scope_all_and_dreaming_pipeline_integration(env_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "v1")])
    with storage.database() as db:
        p_old = wiki.compile_to_wiki(
            db, space_slug="work", title="陈旧一次性排障记录", content="结论：清理了一个临时锁文件。", source="subtask"
        )
        old_stamp = (datetime.now().astimezone() - timedelta(days=20)).isoformat(timespec="seconds")
        db.execute("UPDATE wiki_pages SET updated_at=? WHERE id=?", (old_stamp, p_old["id"]))
        wiki.export(db, "seed old")

    # scope="all" picks up the 20-day-old non-protected page
    monkeypatch.setattr(
        aux_llm,
        "complete",
        lambda *a, **kw: {"keep": [], "merges": [], "prunes": [{"page_id": p_old["id"], "reason": "一次性排障"}]},
    )
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        summary = dreaming.curate_wiki(db, today=datetime.now().astimezone(), scope="all")
    assert [p["page_id"] for p in summary["pruned"]] == [p_old["id"]]

    # Verify routines._dream invokes dreaming.curate_wiki
    called = []
    monkeypatch.setattr(dreaming, "reclassify_unassigned_turns", lambda **kw: [])
    monkeypatch.setattr(dreaming, "cluster_all_spaces", lambda **kw: {})
    monkeypatch.setattr(dreaming, "discover_spaces", lambda *a, **kw: None)
    monkeypatch.setattr(dreaming, "discover_skills", lambda *a, **kw: ("", [], []))
    monkeypatch.setattr(dreaming, "verify_lint", lambda: [])
    monkeypatch.setattr(dreaming, "curate_wiki", lambda db, today=None, scope="recent": called.append(scope) or {})
    routines._dream(datetime.now().astimezone(), "03:00", manual=True)
    assert called == ["recent"]


def test_subtask_wiki_records_failed_distillation_and_retries(env_home, monkeypatch, codex_subtask_route):  # noqa: F811
    tid = _seed_done_subtask(
        "work", "缓存架构调研", "status: done\nanswer: 负载分层降低回源延迟。",
    )

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        if structured:
            return {"should_save": True}
        return '<wiki_meta>{"title":"缓存架构调研"}</wiki_meta><wiki_body>### 未写完'

    monkeypatch.setattr(aux_llm, "complete", complete)
    statements = []
    original_connect = storage.sqlite3.connect

    def traced(*args, **kwargs):
        db = original_connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(storage.sqlite3, "connect", traced)
        assert organizer.compile_subtask_closeout_to_wiki(tid) is None
    failure = next(i for i, sql in enumerate(statements) if "$.wiki_status','failed'" in sql)
    assert statements[failure - 1].lstrip().startswith("SELECT * FROM wiki_pages")
    assert "BEGIN IMMEDIATE" in statements[:failure]
    assert "COMMIT" in statements[failure + 1:]
    with storage.database() as db:
        meta = db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        assert json.loads(meta)["wiki_status"] == "failed"
        assert db.execute("SELECT count(*) FROM wiki_pages").fetchone()[0] == 0

    monkeypatch.setattr(aux_llm, "complete", lambda *a, **kw: {
        "should_save": True, "summary": "负载分层降低回源延迟", "body": "### 架构\n\n增加 L1 缓存。",
    })
    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert page["conclusions"].startswith("### 架构")
    with storage.database() as db:
        meta = db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        assert "wiki_status" not in json.loads(meta)


def test_curate_skips_incomplete_structured_merge(env_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "v1")])
    with storage.database() as db:
        source = wiki.compile_to_wiki(
            db, space_slug="work", title="压测补充", content="尾部数据 94672 件。", source="subtask"
        )
        target = wiki.compile_to_wiki(
            db, space_slug="work", title="压测总览", content="总延迟 321.75 ms。", source="subtask"
        )

    def respond(_messages, *, structured, **_kwargs):
        if structured:
            return {"merges": [{"source_id": source["id"], "target_id": target["id"]}]}
        return '<wiki_meta>{}</wiki_meta><wiki_body>总延迟 321.75 ms。</wiki_body>'

    monkeypatch.setattr(aux_llm, "complete", respond)
    with storage.database() as db:
        assert dreaming.curate_wiki(db, scope="all")["merged"] == []
        assert wiki.page(db, source["id"])["conclusions"] == source["conclusions"]
        assert wiki.page(db, target["id"])["conclusions"] == target["conclusions"]


def test_organizer_redacts_batch_items_before_summarizing(env_home, monkeypatch):  # noqa: F811
    credential = "Abc!9xK2mP7q"
    with storage.database() as db:
        add_turn(db, NOW, f"密码是 {credential}。历史保留。", filed=0, archived=1)
        mid = add_turn(db, NOW, "应用密码是什么？", reply="1. 应用密码：打开设置。")
    monkeypatch.setattr(organizer.semantic_router, "classify_and_update_turn", lambda mid: None)
    monkeypatch.setattr(organizer.semantic_router, "active_spaces", lambda db: [
        {"slug": "daily", "name": "日常", "description": "secret manager"},
        {"slug": "work", "name": "工作", "description": f"密码是 {credential}。"},
    ])
    payloads = []

    def summarize(turn, answer, **kwargs):
        payloads.append((turn, answer, kwargs))

    monkeypatch.setattr(deepseek, "summarize", summarize)
    organizer._organize(mid)
    [(turn, answer, payload)] = payloads
    assert turn["content"] == "应用密码是什么？"
    assert answer == "1. 应用密码：打开设置。"
    assert [s["description"] for s in payload["spaces"]] == ["secret manager", "密码是 [已脱敏]。"]
    assert payload["recent"][0]["title"] == "密码是 [已脱敏]。历史保留。"
    assert credential not in str(payloads)


def test_dreaming_curation_keeps_clean_pages_in_a_mixed_batch(env_home, monkeypatch):  # noqa: F811
    credential = "Abc!9xK2mP7q"
    with storage.database() as db:
        clean = wiki.compile_to_wiki(db, space_slug="work", title="应用密码管理", content="打开设置。", source="turn")
        dirty = wiki.compile_to_wiki(db, space_slug="work", title="密钥管理", content="保留文档。", source="turn")
        db.execute("UPDATE wiki_pages SET entities_json=? WHERE id=?", (json.dumps([f"密码是 {credential}"]), dirty["id"]))
    payloads = []
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])

    def complete(messages, **kwargs):
        payloads.append(json.loads(messages[1]["content"]))
        return {}

    monkeypatch.setattr(aux_llm, "complete", complete)
    with storage.database() as db:
        assert dreaming.curate_wiki(db, NOW, scope="all")["kept_count"] == 2
    [payload] = payloads
    for records in payload.values():
        pages = {item["id"]: item for item in records}
        assert pages[clean["id"]]["title"] == "应用密码管理"
        assert pages[dirty["id"]]["entities"] == ["密码是 [已脱敏]"]
    assert credential not in str(payloads)


def test_pending_mirror_reconciles_after_git_failure(env_home, monkeypatch):  # noqa: F811
    from backend.knowledge import wiki_engine

    with monkeypatch.context() as patch:
        patch.setattr(wiki_engine.WikiGitRepo, "snapshot", lambda *_: None)
        with storage.database() as db:
            wiki.compile_to_wiki(db, "可重建的正文", "work", "对账")
    with storage.database() as db:
        rev = wiki.revision(db)
        query = "SELECT state,git_sha FROM wiki_mirror_revisions WHERE revision=?"
        assert tuple(db.execute(query, (rev,)).fetchone()) == ("pending", None)
        sha = wiki.reconcile_mirror(db)
        assert sha and tuple(db.execute(query, (rev,)).fetchone()) == ("published", sha)
