import json
import sqlite3

import pytest
from test_semantic_routing import client, env_home  # noqa: F401

from backend.agent import deepseek, tools
from backend.core import storage
from backend.knowledge import (
    organizer,
    semantic_router,
    wiki,
    wiki_engine,
    wiki_pipeline,
)
from backend.runtime import aux_llm, subtasks


def test_wiki_schema_migrates_existing_rows(env_home):  # noqa: F811
    db_path = env_home / "agent.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            """INSERT INTO wiki_pages(space_slug,slug,title,summary,conclusions,raw_refs_json)
               VALUES ('work','old','旧专页','摘要','知识','["295-abcd.md"]')"""
        )
        for column in ("schema_version", "page_type", "entities_json", "sources_json",
                       "as_of", "review_after", "edit_lock", "content_hash"):
            db.execute(f"ALTER TABLE wiki_pages DROP COLUMN {column}")
    storage.init()
    storage.init()
    with storage.database() as db:
        page = wiki.page(db, 1)
    assert page["schema_version"] == 2
    assert page["page_type"] == "knowledge"
    assert page["edit_lock"] == "none"
    assert page["content_hash"] == ""
    assert page["sources"] == [{
        "kind": "raw_note", "label": "295-abcd.md", "path": "memory/raw/295-abcd.md", "message_id": 295,
    }]


def test_subtask_reports_merge_dedupe_and_rollback(env_home, client, monkeypatch):  # noqa: F811
    reports = env_home / "reports"
    reports.mkdir(exist_ok=True)
    original = (
        "# 数据对比\n\n" + ("第一部分论据。\n" * 360)
        + "\n## 风险\n\n| 指标 | 值 |\n| --- | --- |\n| 中段风险 | 7 |\n"
        + ("非关键记录\n" * 500) + "\n## 总结\n\n结尾展望"
    )
    for version in range(1, 4):
        (reports / f"strategy-{version}.md").write_text(original + f" {version}")
    seen = []
    target_id = None

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        data = json.loads(messages[1]["content"])
        seen.append((timeout, data))
        if structured:
            return {"should_save": True, "target_page_id": target_id}
        assert "中段风险" in data["result_preview"]
        assert "结尾展望" in data["result_preview"]
        assert len(data["result_preview"]) < 8000
        meta = {
            "title": '策略 "正文"', "page_type": "analysis", "entities": ["风险指标"],
            "summary": "可独立阅读的速览", "as_of": "2026-Q4", "review_after": "2027-01-20",
            "evolution_delta": "调整了风险假设", "discipline_rule": "保持可验证性",
        }
        body = (
            '# 风险基准\n\n## 可比数据\n\n| 期 | 值 |\n| --- | --- |\n| Q4 | 7 |\n\n'
            + "保留完整论据。\n" * 150
            + '\n```md\n## 代码中的示例标题\n```\n\n最后一个证据。'
        )
        if "existing_page" in data:
            assert "最后一个证据" in data["existing_page"]["conclusions"]
            body += "\n\n### 最新变化\n\n更新风险区间。"
        return f"<wiki_meta>{json.dumps(meta)}</wiki_meta>\n<wiki_body>\n{body}\n</wiki_body>"

    monkeypatch.setattr(aux_llm, "complete", complete)

    def ingest(version):
        with storage.database() as db:
            return wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
                kind="subtask", space_slug="work", title='策略 "正文"',
                report_path=f"strategy-{version}.md", subtask_id=version,
            ))

    first = ingest(1)
    target_id = first["id"]
    assert len(first["conclusions"]) > 900
    assert first["conclusions"].startswith("### 风险基准\n\n#### 可比数据")
    assert first["timeline"][0]["delta"].startswith("建页")
    assert first["timeline"][0]["subtask_id"] == 1
    assert first["sources"][0]["path"] == "reports/strategy-1.md"
    assert not list((storage.MEM / "raw").glob("*.md"))
    previous = wiki_engine.WikiGitRepo().snapshots()[0]["sha"]

    updated = ingest(2)
    assert updated["id"] == target_id
    assert "最新变化" in updated["conclusions"]
    assert updated["timeline"][-1]["delta"] == "调整了风险假设"
    assert seen[-2][1]["existing_pages"][0]["id"] == target_id
    assert ingest(2) == updated
    assert len(seen) == 4

    manual = client.put(f"/api/wiki/{target_id}", json={
        "summary": "我写的摘要", "discipline_rule": "我写的纪律",
        "as_of": "2026-12-20", "review_after": "2027-02-01",
    }).json()
    locked = ingest(3)
    for key in ("summary", "conclusions", "discipline_rule", "as_of", "review_after", "content_hash", "source"):
        assert locked[key] == manual[key]
    assert locked["edit_lock"] == "manual_body"
    assert locked["timeline"][-1]["kind"] == "auto_append"
    assert len(locked["sources"]) == 3

    locked_commit = wiki_engine.WikiGitRepo().snapshots()[0]["sha"]
    assert client.delete(f"/api/wiki/{target_id}").status_code == 200
    assert client.post("/api/wiki/rollback", json={"sha": locked_commit}).status_code == 200
    assert client.get(f"/api/wiki/{target_id}").json() == locked
    assert client.post("/api/wiki/rollback", json={"sha": previous}).status_code == 200
    assert client.get(f"/api/wiki/{target_id}").json() == first


def test_wiki_mirror_reads_legacy_sections_and_refs():
    text = (
        '---\nid: 17\nspace: work\nslug: legacy\ntitle: "旧专页"\n'
        'raw_refs: ["12-abcd.md"]\n---\n\n# 旧专页\n\n## 摘要\n简述\n\n'
        '## 核心结论\n第一段\n## 内容子标题\n第二段\n\n## 观点演进\n'
        '- 2026-12-19 · 建页\n'
    )
    page = wiki_engine._parse_frontmatter_markdown(text)
    assert page["conclusions"] == "第一段\n## 内容子标题\n第二段"
    assert page["raw_refs"] == ["12-abcd.md"]
    assert page["timeline"] == [{"at": "2026-12-19", "text": "建页"}]


def test_turn_tool_and_echo_share_wiki_pipeline(env_home, client, monkeypatch):  # noqa: F811
    known = tools.knowledge_tool("save_to_wiki", {
        "title": "缓存架构", "summary": "约定两级缓存的边界", "conclusions": "### 分层\n\n以 L2 回源。",
    }, {"domain": "work"})
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES ('work','缓存架构取舍','约定延迟预算',?,1)""",
            (wiki.now(),),
        ).lastrowid

    monkeypatch.setattr(semantic_router, "classify_and_update_turn", lambda mid: None)
    monkeypatch.setattr(deepseek, "summarize", lambda *a, **k: {
        "wiki_worthy": True, "topic_hint": "缓存架构",
    })

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        payload = json.loads(messages[1]["content"])
        assert payload["existing_pages"][0]["id"] == known["id"]
        if structured:
            return {"should_save": True, "target_page_id": known["id"]}
        return json.dumps({
            "summary": "两级缓存约定",
            "conclusions": "### 分层\n\n以 L2 回源。\n\n### 延迟\n\n两层分别设定预算。",
            "evolution_delta": "增加延迟预算",
        })

    monkeypatch.setattr(aux_llm, "complete", complete)
    monkeypatch.setattr(organizer, "_submit_wiki", lambda fn, *args: fn(*args))
    organizer._organize(mid)
    detail = tools.knowledge_tool("read_wiki", {"page_id": known["id"]}, {})
    assert "### 延迟" in detail["conclusions"]
    assert detail["sources"][-1]["message_id"] == mid
    assert detail["timeline"][-1]["delta"] == "增加延迟预算"
    hits = tools.knowledge_tool("read_wiki", {"query": "缓存", "space_slug": "work"}, {})
    assert hits[0]["id"] == known["id"]
    assert hits[0]["body_chars"] == len(detail["conclusions"])
    assert "conclusions" not in hits[0] and "timeline" not in hits[0]
    assert len(wiki.dump(hits).encode()) < 2000
    assert "timeline" not in tools.knowledge_tool(
        "read_wiki", {"page_id": known["id"], "include_timeline": False}, {},
    )

    with storage.database() as db:
        automatic = wiki.compile_to_wiki(db, "独立工作专题", "work", "工作专题", source="subtask")
    echo = client.post("/api/echoes", json={
        "decision_quote": "检查缓存容量", "days": 1, "wiki_page_id": automatic["id"],
    }).json()
    response = client.patch(f"/api/echoes/{echo['id']}", json={
        "actual_outcome": "容量充足", "reflection": "每周检查一次", "write_to_wiki": True,
    })
    assert response.status_code == 200
    updated = wiki.read_page(automatic["id"])
    assert updated["source"] == "subtask"
    assert updated["timeline"][-1]["kind"] == "review"
    assert "### 决策复盘" in updated["conclusions"]
    assert "独立工作专题" in updated["conclusions"]


def test_offline_mode_only_ingests_explicit_intent_or_discipline(env_home):  # noqa: F811
    from backend.app import save

    for text in ("普通长对话。" * 100, "财报估值与股票代码 MU", "请记入 Wiki：下季度复核缓存预算"):
        save(text, "local", [], None, None)
    pages = wiki.pages()
    assert len(pages) == 1
    assert pages[0]["source"] == "offline"
    assert "缓存预算" in pages[0]["conclusions"]


def test_rollback_keeps_edited_sections_and_restores_legacy_sources_and_links(env_home, client):  # noqa: F811
    with storage.database() as db:
        target = wiki.compile_to_wiki(db, "目标正文", "work", "目标")
        legacy = wiki.compile_to_wiki(db, "原始正文", "work", "旧专页", summary="简述")
    echo = client.post("/api/echoes", json={
        "decision_quote": "核验旧资料", "days": 1, "wiki_page_id": legacy["id"],
    }).json()
    mirror = wiki.path(legacy)
    other = wiki.path(target)
    other.write_text(other.read_text().replace("待核对\n\n\n", "待核对\n新增待核对内容\n\n"))
    lines = [
        line for line in mirror.read_text().splitlines()
        if not line.startswith(("id:", "sources:", "relations:"))
    ]
    links = [None, {"id": []}, {"id": target["id"]}, {"id": target["id"], "relation": {"bad": True}},
             {"id": target["id"], "relation": "depends_on", "kind": [], "relation_label": []}]
    lines.insert(1, f"relations: {wiki.dump(links)}")
    mirror.write_text("\n".join(lines).replace("原始正文", "外部编辑后的正文") + "\n")
    repo = wiki_engine.WikiGitRepo()
    saved = repo.snapshot("legacy and externally edited")

    assert client.delete(f"/api/wiki/{target['id']}").status_code == 200
    response = client.post("/api/wiki/rollback", json={"sha": saved})
    assert response.status_code == 200
    assert response.json()["pages"] == 2
    assert response.json()["head"] == repo.snapshots()[0]["sha"]
    page = wiki.read_page(legacy["id"])
    assert page["conclusions"] == "外部编辑后的正文"
    assert page["content_hash"] == wiki.digest(page["conclusions"])
    assert page["sources"][0]["path"] == legacy["sources"][0]["path"]
    assert [(link["id"], link["relation"]) for link in page["links"]] == [(target["id"], "depends_on")]
    assert wiki.read_page(target["id"])["conflict_note"] == "新增待核对内容"
    with storage.database() as db:
        assert db.execute("SELECT wiki_page_id FROM decision_echoes WHERE id=?", (echo["id"],)).fetchone()[0] == legacy["id"]


def test_failed_rollback_recovers_previous_mirror_and_database(env_home, client, monkeypatch):  # noqa: F811
    with storage.database() as db:
        page = wiki.compile_to_wiki(db, "原始正文", "work", "目标")
    repo = wiki_engine.WikiGitRepo()
    target = repo.snapshots()[0]["sha"]
    assert client.put(f"/api/wiki/{page['id']}", json={"summary": "新摘要"}).status_code == 200
    previous = wiki.path(page).read_bytes()

    def fail(db, restored=None):
        db.execute("DELETE FROM wiki_pages")
        raise sqlite3.IntegrityError("simulated restore failure")

    monkeypatch.setattr(wiki_engine, "restore_db_from_vault", fail)
    response = client.post("/api/wiki/rollback", json={"sha": target})
    assert response.status_code == 500
    assert "已恢复" in response.json()["detail"]
    assert wiki.path(page).read_bytes() == previous
    assert wiki.read_page(page["id"])["summary"] == "新摘要"


def test_targeted_manual_distillation_preserves_concurrent_edit(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        page = wiki.compile_to_wiki(db, "原始正文", "work", "缓存架构")

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        assert (structured, timeout, max_attempts) == (False, 75, 1)
        with storage.database() as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE wiki_pages SET conclusions=? WHERE id=?", ("并发写入", page["id"]))
        return {"body": "过期的融合结果"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    with storage.database() as db:
        result = wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
            kind="manual", wiki_page_id=page["id"], content="新增资料",
        ))
    assert result["conclusions"] == "并发写入"
    assert result["timeline"][-1]["kind"] == "auto_append"
    assert len(result["sources"]) == 2


def test_ingest_rollback_removes_new_raw_file_and_preserves_snapshot(env_home):  # noqa: F811
    with storage.database() as db:
        original = wiki.compile_to_wiki(db, "已提交原件", "work", "缓存设计")
    repo = wiki_engine.WikiGitRepo()
    before = repo.snapshots()
    mirror = wiki.path(original)
    old_markdown = mirror.read_bytes()
    raw = set((storage.MEM / "raw").iterdir())
    with pytest.raises(RuntimeError, match="abort outer transaction"):
        with storage.database() as db:
            wiki.compile_to_wiki(db, "本次新增原件", "work", wiki_page_id=original["id"])
            assert len(set((storage.MEM / "raw").iterdir()) - raw) == 1
            raise RuntimeError("abort outer transaction")
    assert set((storage.MEM / "raw").iterdir()) == raw
    assert repo.snapshots() == before
    assert mirror.read_bytes() == old_markdown
    assert wiki.read_page(original["id"]) == original


def test_wiki_tool_bounds_detail_and_preserves_full_ui_page(client):  # noqa: F811
    body = "缓存服务设计。" * 1200
    timeline = [{"delta": f"迭代 {index}"} for index in range(8)]
    with storage.database() as db:
        pid = db.execute(
            """INSERT INTO wiki_pages
               (space_slug,slug,title,conclusions,timeline_json,raw_refs_json,entities_json)
               VALUES('work','cache-design','缓存设计',?,?,?,?)""",
            (body, wiki.dump(timeline), '["123-abcd.md"]', '["缓存"]'),
        ).lastrowid

    ok, payload, _, _ = tools.execute_tool("read_wiki", {"page_id": pid}, {})
    assert ok, payload
    assert payload["wiki_page"] == {"id": pid, "title": "缓存设计"}
    preview = payload["result"]
    assert preview["conclusions"] == body[:6000]
    assert preview["body_truncated"] is True and preview["body_chars"] == len(body)
    assert preview["timeline"] == timeline[-5:]
    assert not preview["complete"] and preview["timeline_truncated"]
    assert preview["timeline_count"] == len(timeline) and not preview["timeline_omitted"]
    assert preview["read_full_hint"] == {"page_id": pid, "max_chars": len(body), "include_timeline": True}
    assert not {"timeline_json", "sources_json", "entities_json", "links_json", "raw_refs_json"} & preview.keys()

    detail = tools.knowledge_tool(
        "read_wiki", {"page_id": pid, "max_chars": len(body), "include_timeline": True}, {},
    )
    assert detail["conclusions"] == body and detail["timeline"] == timeline
    assert detail["complete"] and not detail["body_truncated"] and not detail["timeline_truncated"]
    assert "read_full_hint" not in detail
    short = tools.knowledge_tool(
        "read_wiki", {"page_id": pid, "max_chars": 20, "include_timeline": False}, {},
    )
    assert short["conclusions"] == body[:20] and "timeline" not in short
    assert short["timeline_omitted"] and short["timeline_truncated"] and not short["complete"]
    ok, error, _, _ = tools.execute_tool("read_wiki", {"page_id": pid, "max_chars": 0}, {})
    assert not ok and "max_chars" in error["error"]

    response = client.get(f"/api/wiki/{pid}")
    assert response.status_code == 200
    full = response.json()
    assert full["conclusions"] == body and full["timeline"] == timeline
    assert json.loads(full["timeline_json"]) == timeline
    for field in ("sources", "entities", "links", "backlinks", "raw_refs"):
        assert preview[field] == full[field]
    assert len(wiki.dump(preview).encode()) < len(wiki.dump(full).encode())


def test_brief_keeps_decimal_and_version_periods_inside_sentences():
    assert wiki_pipeline._brief("The file weighs 49.8 KB, which is small.", 23) == "The file weighs 49.8 K…"
    assert wiki_pipeline._brief("The file weighs 49.8 KB, which is small.", 20) == "The file weighs 49…"
    assert wiki_pipeline._brief("A long update to v1.24.5 changes several things.", 30) == "A long update to v1.24.5 chan…"
    assert wiki_pipeline._brief("There is an update. Further details follow tomorrow.", 30) == "There is an update."


_STAMP = "2026-12-28T10:00:00"


def _routing_spaces(db):
    db.executemany(
        "INSERT INTO spaces(slug,name,description,keywords,sort_order,created_at) VALUES(?,?,?,?,?,?)",
        [
            ("general-notes", "通用笔记", "未归入专题的资料", "", -30, _STAMP),
            ("ocean", "海洋观测", "潮位长期变化与观测基准", "潮位站,验潮", -20, _STAMP),
            ("energy", "能源系统", "储能与能源系统设计", "负荷,储能", -10, _STAMP),
        ],
    )


def _routing_turn(db, domain=None, *, topic_id=None, reply_to=None):
    return db.execute(
        "INSERT INTO messages(domain,topic_id,reply_to,content,reply,created_at,archived) VALUES (?,?,?,'请继续','已委派',?,?)",
        (domain, topic_id, reply_to, _STAMP, bool(domain)),
    ).lastrowid


def _routing_task(db, mid, *, title="长期观测方法", deps=(), report_path=None, answer="整理测量基准"):
    return db.execute(
        """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,status,created_at,
                                depends_on_json,report_path,result)
           VALUES (?,?,'执行调研','mock','default','done',?,?,?,?)""",
        (mid, title, _STAMP, json.dumps(deps), report_path, f"<closeout>\nstatus: done\nanswer: {answer}\n</closeout>"),
    ).lastrowid


def test_finished_task_wiki_organizes_anchor_before_queued_classifier(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        mid = _routing_turn(db)
        tid = _routing_task(db, mid)
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))

    queued = []
    monkeypatch.setattr(organizer, "submit", lambda turn: queued.append(turn["id"]))
    submit = organizer.submit_subtask_wiki
    monkeypatch.setattr(organizer, "submit_subtask_wiki", lambda tid: submit(tid, force=True))
    monkeypatch.setattr(organizer, "_submit_wiki", lambda fn, *args: fn(*args))
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "default")])
    calls = []

    def complete(messages, *, structured, timeout, **kwargs):
        calls.append(timeout)
        if timeout == 30:
            return {"domain": "energy", "archived": True, "domain_confidence": "high"}
        assert timeout in (20, 75), "Wiki must not guess a space before anchor organization"
        assert json.loads(messages[1]["content"])["space"] == "energy"
        return {"should_save": True} if structured else {"body": "保留观测基线。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    subtasks.finish(tid, 1, "done", result="<closeout>\nstatus: done\nanswer: 保留观测基线。\n</closeout>")
    assert queued == [mid]
    assert calls == [30, 20, 75]
    with storage.database() as db:
        assert db.execute("SELECT domain FROM messages WHERE id=?", (mid,)).fetchone()[0] == "energy"
        saved = db.execute("SELECT id,space_slug FROM wiki_pages").fetchone()
        assert saved["space_slug"] == "energy"
    assert organizer.compile_subtask_closeout_to_wiki(tid)["id"] == saved["id"]
    assert calls == [30, 20, 75]


def test_move_page_updates_markdown_indexes_and_explicit_links(env_home):  # noqa: F811
    with storage.database() as db:
        source = wiki.compile_to_wiki(db, space_slug="work", title="Tide baseline", content="Stable benchmark.")
        backlink = wiki.compile_to_wiki(
            db, space_slug="work", title="Tide overview",
            content=f"See [[work/{source['slug']}|benchmark]].", source="subtask",
        )
    moved = wiki.move_page(source["id"], "daily", expected_space="work")
    ref = f"daily/{source['slug']}"
    assert moved["space_slug"] == "daily" and moved["conclusions"] == source["conclusions"]
    assert not wiki.path(source).exists()
    assert wiki.path(moved).is_file()
    assert ref in (storage.MEM / "wiki" / "index.md").read_text()
    assert f"../wiki/{ref}.md" in (storage.MEM / "notes" / "index.md").read_text()
    with storage.database() as db:
        assert db.execute("SELECT rowid FROM wiki_fts_v2 WHERE rowid=?", (source["id"],)).fetchone()
        assert db.execute("SELECT 1 FROM wiki_links WHERE source_id=? AND target_id=? AND kind='explicit'",
                          (backlink["id"], source["id"])).fetchone()
    assert wiki.move_page(source["id"], "daily", expected_space="work") == moved


@pytest.mark.parametrize("signal", [
    "anchor", "topic", "dependency", "quote", "redirect", "topic_parent", "decision_source", "continuation",
])
def test_subtask_wiki_inherits_persisted_context_before_using_the_model(env_home, monkeypatch, signal):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        topic_id = db.execute(
            """INSERT INTO space_topics(space_slug,slug,title,created_at,updated_at,last_activity_at)
               VALUES ('energy','grid','电网',?,?,?)""",
            (_STAMP, _STAMP, _STAMP),
        ).lastrowid
        dep_mid = _routing_turn(db, "ocean" if signal == "topic" else "energy")
        dep = _routing_task(db, dep_mid)
        if signal == "redirect":
            db.execute("INSERT INTO space_redirects VALUES('old-energy','energy')")
        domain = {"anchor": "ocean", "redirect": "old-energy", "dependency": "unknown"}.get(signal)
        mid = _routing_turn(
            db, domain, topic_id=topic_id if signal in ("anchor", "topic") else None,
            reply_to=dep_mid if signal == "quote" else None,
        )
        tid = _routing_task(db, mid, deps=(dep,) if signal == "dependency" else ())
        if signal == "topic_parent":
            db.execute("UPDATE messages SET topic_parent=? WHERE id=?", (dep_mid, mid))
        if signal == "decision_source":
            db.execute("UPDATE messages SET decision=? WHERE id=?", (
                json.dumps({"resolution": {"reply_message_id": mid}}), dep_mid,
            ))
        if signal == "continuation":
            db.execute(
                """INSERT INTO continuation_plans(source_message_id,root_message_id,message_id,
                                                  wait_for_subtask_ids,trigger_mode,next_instruction,created_at,updated_at)
                   VALUES(?,?,?,?,'all_done','继续复核',?,?)""",
                (dep_mid, dep_mid, mid, json.dumps([dep]), _STAMP, _STAMP),
            )
        if signal == "redirect":
            db.execute("UPDATE subtasks SET depends_on_json='malformed' WHERE id=?", (tid,))

    expected = "ocean" if signal == "anchor" else "energy"

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        data = json.loads(messages[1]["content"])
        assert data["space"] == expected  # No separate classification request.
        return {"should_save": True} if structured else {"body": "### 原则\n\n保留基线。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert organizer.compile_subtask_closeout_to_wiki(tid)["space_slug"] == expected
    with storage.database() as db:
        assert db.execute("SELECT domain FROM messages WHERE id=?", (mid,)).fetchone()[0] == domain


@pytest.mark.parametrize(
    ("decision", "body", "expected"),
    [
        ({"domain": "ocean", "confidence": "medium"}, "以长期水位波动重估观测基准", "ocean"),
        (None, "根据潮位站校准结果重估水位基准", "ocean"),
        ({"domain": "energy", "confidence": "low"}, "以长期水位波动重估观测基准", "general-notes"),
        ({"domain": "invented", "confidence": "high"}, "以长期水位波动重估观测基准", "general-notes"),
    ],
)
def test_subtask_wiki_matches_report_before_defaulting(env_home, monkeypatch, decision, body, expected):  # noqa: F811
    reports = env_home / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "observations.md").write_text(body)
    with storage.database() as db:
        _routing_spaces(db)
        _routing_turn(db, "energy")  # Unrelated recent turn, not a routing signal.
        mid = _routing_turn(db)
        tid = _routing_task(db, mid, report_path="observations.md")
    calls = []

    def complete(messages, *, structured, timeout, max_attempts, adapter=None, internal=False):
        calls.append(timeout)
        data = json.loads(messages[1]["content"])
        if "spaces" in data:
            assert data["subtask"]["title"] == "长期观测方法"
            assert "整理测量基准" in data["subtask"]["summary"]
            assert body in data["subtask"]["summary"]
            assert any(s["description"] and s["keywords"] for s in data["spaces"])
            assert structured and max_attempts == 1
            return decision
        assert data["space"] == expected
        return {"should_save": True} if structured else {"body": "### 原则\n\n保留基线。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert calls == [15, 20, 75]
    assert page["space_slug"] == expected
    assert page["sources"][0]["path"] == "reports/observations.md"
    with storage.database() as db:
        assert db.execute("SELECT domain FROM messages WHERE id=?", (mid,)).fetchone()[0] is None


@pytest.mark.parametrize("classified_during", [15, 75])
def test_subtask_wiki_rechecks_anchor_when_classified_during_inference(env_home, monkeypatch, classified_during):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        mid = _routing_turn(db)
        tid = _routing_task(db, mid)
    calls = []

    def complete(messages, *, structured, timeout, max_attempts, adapter=None, internal=False):
        data = json.loads(messages[1]["content"])
        calls.append((timeout, data.get("space")))
        if timeout == classified_during and len(calls) == (1 if timeout == 15 else 3):
            with storage.database() as db:
                db.execute("UPDATE messages SET domain='energy' WHERE id=?", (mid,))
        if timeout == 15:
            return {"domain": "ocean", "confidence": "high"}
        return {"should_save": True} if structured else {"body": "### 原则\n\n保留基线。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert organizer.compile_subtask_closeout_to_wiki(tid)["space_slug"] == "energy"
    provisional = [(20, "ocean"), (75, "ocean")] if classified_during == 75 else []
    assert calls == [(15, None), *provisional, (20, "energy"), (75, "energy")]
    with storage.database() as db:
        assert [r[0] for r in db.execute("SELECT space_slug FROM wiki_pages")] == ["energy"]


def test_subtask_wiki_aligns_cross_space_and_dedupes_after_anchor_is_classified(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        existing = wiki.compile_to_wiki(
            db, space_slug="ocean", title="水位基准及验潮", content="结论：保留验潮与水位基准。", source="manual",
        )
        mid = _routing_turn(db)
        tid = _routing_task(db, mid, title="更新验潮方法", answer="复核水位基准")
    calls = []

    def complete(messages, *, structured, timeout, max_attempts, adapter=None, internal=False):
        data = json.loads(messages[1]["content"])
        calls.append(timeout)
        if timeout == 15:
            return {"domain": "energy", "confidence": "medium"}
        if structured:
            assert data["space"] == "energy"
            assert any(p["id"] == existing["id"] and p["space_slug"] == "ocean" for p in data["existing_pages"])
            return {"should_save": True, "target_page_id": existing["id"]}
        assert data["space"] == "ocean"
        assert data["existing_page"]["conclusions"] == existing["conclusions"]
        return {"body": "### 复核\n\n验潮数据需保留观测时段。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert page["id"] == existing["id"]
    assert "验潮数据" in page["conclusions"]
    assert page["sources"][-1]["subtask_id"] == tid
    with storage.database() as db:
        db.execute("UPDATE messages SET domain='energy' WHERE id=?", (mid,))
    assert organizer.compile_subtask_closeout_to_wiki(tid) == page
    assert calls == [15, 20, 75]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM wiki_pages").fetchone()[0] == 1
    assert f"../wiki/ocean/{page['slug']}.md" in (storage.MEM / "notes" / "index.md").read_text()


def test_subtask_wiki_does_not_override_assigned_space_with_cross_space_candidate(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        existing = wiki.compile_to_wiki(
            db, space_slug="ocean", title="水位基准及验潮", content="结论：保留验潮与水位基准。", source="manual",
        )
        mid = _routing_turn(db, "energy")
        tid = _routing_task(db, mid, title="更新验潮方法", answer="复核水位基准")

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        data = json.loads(messages[1]["content"])
        assert data["space"] == "energy"
        assert all(p["id"] != existing["id"] for p in data["existing_pages"])
        if structured:
            return {"should_save": True, "target_page_id": existing["id"]}
        assert "existing_page" not in data
        return {"body": "### 原则\n\n保留基线。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    page = organizer.compile_subtask_closeout_to_wiki(tid)
    assert page["space_slug"] == "energy" and page["id"] != existing["id"]


def test_subtask_wiki_skips_ingest_without_active_spaces(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        db.execute("UPDATE spaces SET archived=1")
        tid = _routing_task(db, _routing_turn(db, "work"))
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: pytest.fail("no active space"))
    assert organizer.compile_subtask_closeout_to_wiki(tid) is None
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM wiki_pages").fetchone()[0] == 0


@pytest.mark.parametrize("source", ["report", "inline"])
def test_subtask_wiki_redacts_long_pem_before_sampling(env_home, monkeypatch, source):  # noqa: F811
    # A synthetic PEM starts before the last-1500 window; its body and footer straddle that cut.
    fake_line = "SyntheticPemFixtureNotARealKey0123456789"
    fake_pem = "-----BEGIN PRIVATE KEY-----\n" + (fake_line + "\n") * 20 + "-----END PRIVATE KEY-----"
    body = "# 观测基准\n\n" + "观测记录\n" * 1100 + fake_pem + "\n" + "保留校准结论\n" * 150
    assert len(body) > 6000
    assert fake_line in wiki_pipeline.redact_secrets(wiki_pipeline.sample_markdown(body))
    report_path = None
    if source == "report":
        (env_home / "reports").mkdir(exist_ok=True)
        report_path = "long.md"
        (env_home / "reports" / report_path).write_text(body)

    sampled = []
    sample_markdown = wiki_pipeline.sample_markdown

    def sample(text):
        sampled.append(text)
        return sample_markdown(text)

    seen = []

    def complete(messages, *, structured, timeout, max_attempts, adapter=None, internal=False):
        payload = json.loads(messages[1]["content"])
        seen.append(timeout)
        assert fake_line not in messages[1]["content"]
        if timeout == 15:
            assert payload["subtask"]["summary"].startswith("复核结果\n[已脱敏]\n# 观测基准")
            return {"domain": "ocean", "confidence": "high"}
        return {"should_save": True} if structured else {"body": "保留校准结论。"}

    monkeypatch.setattr(wiki_pipeline, "sample_markdown", sample)
    monkeypatch.setattr(aux_llm, "complete", complete)
    with storage.database() as db:
        _routing_spaces(db)
    with storage.database() as db:
        page = wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
            kind="subtask", title="校准基准", report_path=report_path,
            content=body if source == "inline" else "", closeout={"answer": "复核结果\n" + fake_pem},
        ))
    assert page["space_slug"] == "ocean"
    assert seen == [15, 20, 75]
    assert len(sampled) == 2
    assert all("[已脱敏]" in text and fake_line not in text for text in sampled)


@pytest.mark.parametrize(("text", "decision", "expected"), [
    ("在独立工作树复核", None, None),
    ("完成日常巡检", None, None),
    ("核对生活资料", None, None),
    ("核对股票资料", None, None),
    ("工作树记录：分布式调度", None, "work"),
    ("调度笔记", None, "work"),
    ("复核海洋观测基准", None, "ocean"),
    ("潮位站与储能同步验收", None, None),
    ("潮位站复核", {"domain": None, "confidence": "high"}, None),
])
def test_subtask_keyword_fallback_requires_specific_unambiguous_evidence(env_home, monkeypatch, text, decision, expected):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        db.execute("UPDATE spaces SET keywords='分布式调度' WHERE slug='work'")
        if text == "调度笔记":
            db.execute("UPDATE spaces SET name=? WHERE slug='work'", (text,))
        spaces = storage.spaces(db, active=True)
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: decision)
    assert semantic_router.match_subtask_wiki_space(text, "", spaces) == expected


def test_subtask_wiki_conflicting_dependencies_do_not_inherit_or_scan_recent_turns(env_home):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        unrelated = _routing_turn(db, "energy")
        deps = [_routing_task(db, _routing_turn(db, slug)) for slug in ("ocean", "energy")]
        quote = _routing_turn(db)
        mid = _routing_turn(db, reply_to=quote)
        tid = _routing_task(db, mid, deps=deps)
    with storage.database() as db:
        trace = []
        db.set_trace_callback(trace.append)
        page = wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
            kind="subtask", message_id=mid, subtask_id=tid, content="校准记录", use_model=False,
        ))
        locked = trace[trace.index("BEGIN IMMEDIATE") + 1:]
    assert page["space_slug"] == "general-notes"
    assert not any("-30 minutes" in sql for sql in locked)
    assert locked.count(f"SELECT * FROM messages WHERE id={quote}") == 1
    assert f"SELECT * FROM messages WHERE id={unrelated}" not in locked


@pytest.mark.parametrize("change", ["delete", "move"])
@pytest.mark.parametrize("change_at", [20, 75])
def test_subtask_wiki_does_not_replace_cross_space_target_that_disappears(env_home, monkeypatch, change, change_at):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        existing = wiki.compile_to_wiki(
            db, space_slug="ocean", title="验潮基准", content="结论：保留原基线。", source="manual",
        )
        tid = _routing_task(db, _routing_turn(db), title="验潮基准", answer="复核验潮基准")
    calls = []

    def complete(messages, *, structured, timeout, max_attempts, adapter=None, internal=False):
        data = json.loads(messages[1]["content"])
        calls.append(timeout)
        if timeout == 15:
            return {"domain": "energy", "confidence": "high"}
        if timeout == 20:
            assert data["space"] == "energy"
            assert any(p["id"] == existing["id"] and p["space_slug"] == "ocean" for p in data["existing_pages"])
        if timeout == change_at:
            with storage.database() as db:
                if change == "delete":
                    db.execute("DELETE FROM wiki_pages WHERE id=?", (existing["id"],))
                else:
                    db.execute("UPDATE wiki_pages SET space_slug='general-notes' WHERE id=?", (existing["id"],))
        if structured:
            return {"should_save": True, "target_page_id": existing["id"]}
        assert data["space"] == "ocean"
        return {"body": "本次新增的结论。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert organizer.compile_subtask_closeout_to_wiki(tid) is None
    assert calls == ([15, 20] if change_at == 20 else [15, 20, 75])
    with storage.database() as db:
        pages = [tuple(row) for row in db.execute("SELECT id,space_slug,conclusions FROM wiki_pages")]
    assert pages == ([] if change == "delete" else [(existing["id"], "general-notes", existing["conclusions"])])


def test_subtask_wiki_stops_after_one_reroute(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        _routing_spaces(db)
        mid = _routing_turn(db, "general-notes")
        tid = _routing_task(db, mid)
    calls = []

    def complete(messages, *, structured, timeout, max_attempts, internal=False):
        space = json.loads(messages[1]["content"])["space"]
        calls.append((timeout, space))
        if structured:
            return {"should_save": True}
        with storage.database() as db:
            db.execute("UPDATE messages SET domain=? WHERE id=?", ({"general-notes": "ocean", "ocean": "energy"}[space], mid))
        return {"body": "保留校准结论。"}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert organizer.compile_subtask_closeout_to_wiki(tid) is None
    assert calls == [(20, "general-notes"), (75, "general-notes"), (20, "ocean"), (75, "ocean")]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM wiki_pages").fetchone()[0] == 0


def test_git_failure_after_restore_leaves_recoverable_revision(env_home, client, monkeypatch):  # noqa: F811
    with storage.database() as db:
        page = wiki.compile_to_wiki(db, "保留内容", "work", "保留")
    target = wiki_engine.WikiGitRepo().snapshots()[0]["sha"]
    with storage.database() as db:
        obsolete = wiki.compile_to_wiki(db, "新内容", "work", "回滚时移除")

    def fail(*_args):
        raise OSError("test checkout unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(wiki_engine.WikiGitRepo, "rollback", fail)
        response = client.post("/api/wiki/rollback", json={"sha": target})
        assert response.status_code == 500 and "待对账" in response.json()["detail"]
    with storage.database() as db:
        assert db.execute("SELECT state FROM wiki_mirror_revisions ORDER BY revision DESC LIMIT 1").fetchone()[0] == "pending"
        assert wiki.reconcile_mirror(db)
        assert wiki.page(db, page["id"])["conclusions"] == page["conclusions"]
    assert not wiki.path(obsolete).exists()


def test_guardian_requires_action_and_relevant_page_and_reserves_once(env_home):  # noqa: F811
    from backend.knowledge.guardian import evaluate_guardian

    with storage.database() as db:
        page = wiki.compile_to_wiki(db, "原则：不要追高", "stock", "星河科技")
        pid = page["id"]
        db.execute("UPDATE wiki_pages SET conflict_note=?,entities_json=? WHERE id=?",
                   ("仓位上限从两成调整到三成", '["北辰基金"]', pid))
        for text in ("星河科技今天有消息", "星河科技追高是什么意思？", "星河科技仓位上限发布记录", "请总结星河科技仓位上限",
                     "星河科技我决定改用蓝色封面", "星河科技我不会追高", "另一家公司我要追高"):
            assert evaluate_guardian(db, text, "stock") is None
        first = evaluate_guardian(db, "我决定调整星河科技仓位上限", None)
        assert first["kind"] == "conflict" and "两成" in first["message"]
        assert evaluate_guardian(db, "北辰基金我要追高", "stock") is None
    with storage.database() as db:
        db.execute("UPDATE wiki_guardian_state SET shown_at=unixepoch()-86400")
        warning = evaluate_guardian(db, "北辰基金我要追高", "work")
        assert warning["kind"] == "rule" and "不要追高" in warning["message"]
        assert warning["fingerprint"] == first["fingerprint"]
        db.execute("UPDATE wiki_pages SET discipline_rule='不要满仓' WHERE id=?", (pid,))
        changed = evaluate_guardian(db, "星河科技我要满仓", "stock")
        assert changed["fingerprint"] != warning["fingerprint"]


@pytest.mark.parametrize("lock", ["none", "manual_body"])
def test_ack_conflict_is_guarded_idempotent_and_preserves_lock(client, lock):  # noqa: F811
    from backend.knowledge.guardian import evaluate_guardian

    with storage.database() as db:
        pid = wiki.compile_to_wiki(db, "原则：不要追高", "stock", "星河科技")["id"]
        db.execute("UPDATE wiki_pages SET conflict_note='仓位上限变化',edit_lock=? WHERE id=?", (lock, pid))
        before = wiki.page(db, pid)
        guard = evaluate_guardian(db, "星河科技我决定修改仓位上限", "stock")
        mid = db.execute("""INSERT INTO messages(content,reply,created_at,guardian,archived) VALUES('test','',?,?,0)""",
                         (wiki.now(), wiki.dump(guard))).lastrowid
    path = f"/api/wiki/{pid}/resolve-conflict"
    assert client.post(path, json={"fingerprint": "0" * 16}).status_code == 409
    assert wiki.read_page(pid)["conflict_note"]
    for _ in range(2):
        response = client.post(path, json={"fingerprint": guard["fingerprint"]})
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["conflict_note"] == ""
        for field in ("edit_lock", "conclusions", "content_hash", "discipline_rule", "source", "timeline"):
            assert saved[field] == before[field]
    with storage.database() as db:
        assert db.execute("SELECT guardian FROM messages WHERE id=?", (mid,)).fetchone()[0] is None
        assert not wiki.active_conflict(db, pid, saved["discipline_rule"], before["conflict_note"])
        assert wiki.active_conflict(db, pid, saved["discipline_rule"], "新的冲突")
        assert not any(x["code"] == "conflict" for x in client.get("/api/wiki/lint").json()["issues"])


def test_guardian_rule_only_ack_and_english(client):  # noqa: F811
    from backend.knowledge.guardian import evaluate_guardian

    storage.set_settings({"ui_locale": "en"})
    with storage.database() as db:
        pid = wiki.compile_to_wiki(db, "rule: Never deploy directly", "work", "Atlas")["id"]
        assert evaluate_guardian(db, "Explain how to deploy directly on Atlas", None) is None
        guard = evaluate_guardian(db, "I will deploy directly on Atlas", None)
        assert "Principle" in guard["message"]
    result = client.post(f"/api/wiki/{pid}/resolve-conflict", json={"fingerprint": guard["fingerprint"]})
    assert result.json()["edit_lock"] == "none"
    storage.init()
    with storage.database() as db:
        db.execute("UPDATE wiki_guardian_state SET shown_at=unixepoch()-90000")
        assert evaluate_guardian(db, "I will deploy directly on Atlas", None) is None


def test_incremental_and_structured_merge_drop_old_conflict(env_home):  # noqa: F811
    with storage.database() as db:
        pid = wiki.compile_to_wiki(db, "原则：不要追高", "stock", "星河科技")["id"]
    with storage.database() as db:
        db.execute("UPDATE wiki_pages SET conflict_note='旧冲突' WHERE id=?", (pid,))
        merged = wiki.compile_to_wiki(db, "新资料无反转", "stock", "星河科技", wiki_page_id=pid,
                                      conclusions="新的结论")
        assert merged["conflict_note"] == ""
        changed = wiki.compile_to_wiki(db, "我决定追高", "stock", "星河科技", wiki_page_id=pid)
        assert changed["conflict_note"] and "旧冲突" not in changed["conflict_note"]
        source = wiki.compile_to_wiki(db, "补充资料", "stock", "补充")
        result = wiki.merge_wiki_pages(db, source["id"], pid, merged={**merged, "evolution_delta": "新资料"})
        assert not result["conflict_note"]


def test_guardian_concurrent_chat_reservation_and_rule_opt_out(client):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    from backend import app as web

    with storage.database() as db:
        pid = wiki.compile_to_wiki(db, "原则：不要追高", "stock", "星河科技")["id"]
        db.execute("UPDATE wiki_pages SET conflict_note='仓位上限变化' WHERE id=?", (pid,))

    def send(_):
        return web.save("我决定买入星河科技", "test", [], None, None)[0]["guardian"]

    with ThreadPoolExecutor(2) as pool:
        guards = [g for g in pool.map(send, range(2)) if g]
    assert len(guards) == 1 and guards[0]["kind"] == "rule"
    result = client.post(f"/api/wiki/{pid}/resolve-conflict", json={
        "fingerprint": guards[0]["fingerprint"], "mute_rule": True,
    })
    assert result.json()["conflict_note"] == ""
    assert send(None) is None
