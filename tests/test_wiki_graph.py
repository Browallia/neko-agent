"""Tests for Wiki knowledge graph endpoint, semantic relation schema/persistence, and Dreaming relation extraction."""

import json
from datetime import datetime

import pytest

from backend.core import i18n, storage
from backend.knowledge import dreaming, routines, wiki, wiki_engine
from backend.runtime import aux_llm
from tests.test_v2_harness_wiki import client, env_home  # noqa: F401


def _compile(http_client, title: str, content: str, space: str = "work") -> dict:
    resp = http_client.post(
        "/api/wiki/compile",
        json={"space_slug": space, "title": title, "content": content},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.real_storage_init
def test_wiki_links_schema_migration_idempotent(env_home):  # noqa: F811
    """Legacy wiki_links tables without relation columns migrate cleanly and idempotently."""
    with storage.database() as db:
        db.execute("DROP TABLE IF EXISTS wiki_links")
        db.execute(
            """CREATE TABLE wiki_links(
                 source_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                 target_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                 kind TEXT NOT NULL DEFAULT 'explicit',
                 PRIMARY KEY(source_id, target_id)
               )"""
        )
        wiki_engine.ensure_schema(db)
        # Running twice remains idempotent
        wiki_engine.ensure_schema(db)
        cols = {r[1] for r in db.execute("PRAGMA table_info(wiki_links)")}
        assert "relation" in cols
        assert "relation_label" in cols


def test_wiki_graph_endpoint_structure_space_filter_and_edge_kinds(env_home, client):  # noqa: F811
    # Empty graph
    empty = client.get("/api/wiki/graph")
    assert empty.status_code == 200
    assert empty.json() == {
        "nodes": [],
        "edges": [],
        "spaces": [],
        "stats": {"node_count": 0, "edge_count": 0, "orphan_count": 0},
    }

    # Seed pages across spaces:
    # - p1 (work) & p2 (work): explicit [[wikilink]]
    # - p3 (stock) shares two independent entities with p1.
    # - p4 (life): completely isolated orphan node
    p1 = _compile(client, "量子电池架构", "量子电池固态电解质研发结论与架构设计。", space="work")
    p2 = _compile(
        client,
        "电解质实验",
        f"结论：参考 [[work/{p1['slug']}|量子电池架构]] 的基准方案推进中试。",
        space="work",
    )
    p3 = _compile(
        client,
        "新能源标的跟踪",
        "观察量子电池产业链估值与量产节奏，切忌追高。",
        space="stock",
    )
    p4 = _compile(client, "周末露营清单", "带天幕、睡袋和手冲咖啡器具。", space="life")

    # Add a conflict note on p3 and pin p1
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE wiki_pages SET pinned=1 WHERE id=?", (p1["id"],))
        db.executemany(
            "UPDATE wiki_pages SET entities_json=?, as_of='2026-Q3' WHERE id=?",
            [(wiki.dump(["量子电池", "固态电解质"]), item["id"]) for item in (p1, p3)],
        )
        wiki.export(db)
        db.execute("UPDATE wiki_pages SET conflict_note='估值判断存在分歧' WHERE id=?", (p3["id"],))

    resp = client.get("/api/wiki/graph")
    assert resp.status_code == 200
    payload = resp.json()

    assert payload["stats"]["node_count"] == 4
    assert payload["stats"]["orphan_count"] == 1
    assert payload["stats"]["edge_count"] >= 2

    nodes_by_id = {n["id"]: n for n in payload["nodes"]}
    assert set(nodes_by_id.keys()) == {p1["id"], p2["id"], p3["id"], p4["id"]}
    assert nodes_by_id[p1["id"]]["pinned"] is True
    assert nodes_by_id[p1["id"]]["space_slug"] == "work"
    assert nodes_by_id[p1["id"]]["space_name"]
    assert nodes_by_id[p3["id"]]["has_conflict"] is True
    assert nodes_by_id[p3["id"]]["entities"] == ["量子电池", "固态电解质"]
    assert nodes_by_id[p3["id"]]["as_of"] == "2026-Q3"
    assert nodes_by_id[p4["id"]]["degree"] == 0
    assert nodes_by_id[p1["id"]]["degree"] >= 2

    # Check edge kinds distinguish explicit wikilink vs cross-space semantic co-occurrence
    wikilink_edges = [e for e in payload["edges"] if e["kind"] == "wikilink"]
    semantic_edges = [e for e in payload["edges"] if e["kind"] == "semantic"]
    assert any(e["source"] == p2["id"] and e["target"] == p1["id"] for e in wikilink_edges)
    assert any(
        {e["source"], e["target"]} == {p1["id"], p3["id"]} for e in semantic_edges
    )

    # Space counts cover all spaces with nodes
    spaces_by_slug = {s["slug"]: s["count"] for s in payload["spaces"]}
    assert spaces_by_slug == {"work": 2, "stock": 1, "life": 1}

    # Space filter narrows nodes/edges/stats cleanly
    work_only = client.get("/api/wiki/graph", params={"space": "work"}).json()
    assert work_only["stats"]["node_count"] == 2
    assert work_only["stats"]["orphan_count"] == 0
    assert work_only["stats"]["edge_count"] == 1
    assert work_only["edges"][0]["kind"] == "wikilink"
    assert work_only["edges"][0]["source"] == p2["id"]
    assert work_only["edges"][0]["target"] == p1["id"]


def test_relation_edges_survive_sync_and_export(env_home, client):  # noqa: F811
    """Semantic relation edges and annotations persist across wiki.export / sync_graph_and_fts rebuilds."""
    p1 = _compile(client, "系统设计V1", "初版架构方案。", space="work")
    p2 = _compile(client, "系统设计V2", "第二代架构方案，引入异步队列。", space="work")
    p3 = _compile(client, "核心队列模块", f"属于 [[work/{p2['slug']}]] 的底层组件。", space="work")

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        saved = wiki_engine.upsert_relation_edges(
            db,
            [
                {
                    "source_id": p2["id"],
                    "target_id": p1["id"],
                    "relation": "evolves",
                    "relation_label": "演进自",
                },
                {
                    "source_id": p3["id"],
                    "target_id": p2["id"],
                    "relation": "part_of",
                    "relation_label": "属于",
                },
            ],
        )
        assert len(saved) == 2
        # Trigger full rebuild via wiki.export() -> sync_graph_and_fts()
        wiki.export(db, "test rebuild")

    graph = client.get("/api/wiki/graph").json()
    rel_edges = [e for e in graph["edges"] if e["relation"]]
    by_pair = {(e["source"], e["target"]): e for e in rel_edges}

    assert (p2["id"], p1["id"]) in by_pair
    assert by_pair[(p2["id"], p1["id"])]["kind"] == "relation"
    assert by_pair[(p2["id"], p1["id"])]["relation"] == "evolves"
    assert by_pair[(p2["id"], p1["id"])]["relation_label"] == "演进自"

    # Explicit wikilink retains its kind while preserving the semantic relation annotation
    assert (p3["id"], p2["id"]) in by_pair
    assert by_pair[(p3["id"], p2["id"])]["kind"] == "wikilink"
    assert by_pair[(p3["id"], p2["id"])]["relation"] == "part_of"
    assert by_pair[(p3["id"], p2["id"])]["relation_label"] == "属于"


@pytest.mark.parametrize(("language", "label"), [("zh-CN", "依赖"), ("en", "Depends on")])
def test_dreaming_extract_wiki_relations_and_pipeline(env_home, client, monkeypatch, language, label):  # noqa: F811
    storage.set_settings({"reply_language": language})
    p1 = _compile(client, "投资纪律", "原则：严格分散仓位，不追高。", space="stock")
    p2 = _compile(client, "半导体复盘", "结论：满仓追涨导致回撤扩大。", space="stock")
    p3 = _compile(client, "风控模型", "依赖投资纪律定义的仓位上限参数。", space="work")

    # 1. No aux_llm routes -> graceful no-op
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    with storage.database() as db:
        empty_res = dreaming.extract_wiki_relations(db)
        assert empty_res["count"] == 0

    # 2. Mock aux_llm response with valid + invalid + self-loop + over-cap entries
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "m")])

    def fake_complete(messages, **kwargs):
        assert "as_of" in messages[0]["content"]
        assert i18n.output_instruction(language) in messages[0]["content"]
        pages = json.loads(messages[1]["content"])["pages"]
        assert all({"entities", "as_of"} <= page.keys() for page in pages)
        return {
            "relations": [
                {
                    "source_id": p2["id"],
                    "target_id": p1["id"],
                    "relation": "conflicts",
                    "label": "冲突",
                    "reason": "违背不追高纪律",
                },
                {
                    "source_id": p3["id"],
                    "target_id": p1["id"],
                    "relation": "depends_on",  # No custom label: use the job language.
                },
                # Invalid entries should be ignored safely
                {"source_id": p1["id"], "target_id": p1["id"], "relation": "relates"},
                {"source_id": 99999, "target_id": p1["id"], "relation": "evolves"},
                {"source_id": p1["id"], "target_id": p2["id"], "relation": "unknown_kind"},
            ]
        }

    monkeypatch.setattr(aux_llm, "complete", fake_complete)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        res = dreaming.extract_wiki_relations(db)
        assert res["count"] == 2

    graph = client.get("/api/wiki/graph").json()
    rel_map = {
        (e["source"], e["target"]): (e["relation"], e["relation_label"])
        for e in graph["edges"]
        if e["relation"]
    }
    assert rel_map[(p2["id"], p1["id"])] == ("conflicts", "冲突")
    assert rel_map[(p3["id"], p1["id"])] == ("depends_on", label)

    # 3. Verify routines._dream no longer extracts relations as part of the daily run
    order: list[str] = []
    monkeypatch.setattr(dreaming, "reclassify_unassigned_turns", lambda **kwargs: [])
    monkeypatch.setattr(dreaming, "cluster_all_spaces", lambda **kwargs: None)
    monkeypatch.setattr(dreaming, "discover_spaces", lambda *a, **k: None)
    monkeypatch.setattr(dreaming, "discover_skills", lambda *a, **k: ("", [], []))
    monkeypatch.setattr(dreaming, "verify_lint", lambda: [])
    monkeypatch.setattr(
        dreaming,
        "curate_wiki",
        lambda db, today=None, scope="recent": order.append("curate") or {},
    )
    monkeypatch.setattr(
        dreaming,
        "extract_wiki_relations",
        lambda db: order.append("relations") or {},
    )
    monkeypatch.setattr(
        dreaming,
        "build_dream_report",
        lambda *a, **k: {
            "day": "2026-12-20",
            "headline": "ok",
            "topics": [],
            "todos": [],
            "insights": [],
            "proposals": [],
            "stats": {},
            "brief_note": "",
            "conflicts_text": "",
        },
    )
    routines._dream(datetime.now().astimezone(), "03:00", manual=True)
    assert order == ["curate"]


def test_graph_rebuild_filters_common_words_and_caps_undirected_links(env_home):  # noqa: F811
    with storage.database() as db:
        def add(title, space, entities=(), body=""):
            return db.execute(
                """INSERT INTO wiki_pages(space_slug,slug,title,entities_json,conclusions)
                   VALUES (?,?,?,?,?)""",
                (space, title.lower().replace(" ", "-"), title, wiki.dump(entities), body),
            ).lastrowid

        with db:
            source = add("Overview work", "work", ["Acme", "gateway", "QX-173"])
            ordinary = add("Overview stock", "stock", body="QX-173; Acme gateway")
            distinct = add("Rare", "stock", ["qx-173"])
            filler = add("Generic", "life")
            others = [
                add(f"Wiki peer{idx}", "stock", ["ＡＣＭＥ", "Gateway", f"Topic{idx}"])
                for idx in range(8)
            ]
            db.executemany("INSERT INTO wiki_links VALUES (?,?,'semantic',?,NULL)", [
                (source, ordinary, None), (ordinary, source, None), (ordinary, filler, "evolves"),
            ])
            wiki.export(db)
            graph = wiki_engine.build_wiki_graph(db)
        auto = [edge for edge in graph["edges"] if edge["kind"] == "semantic"]
        pairs = [{edge["source"], edge["target"]} for edge in auto]
        assert {source, distinct} in pairs
        assert {source, ordinary} not in pairs
        assert sum(source in pair for pair in pairs) == 5
        assert sum(source in pair and bool(pair.intersection(others)) for pair in pairs) == 4
        assert any(
            (edge["source"], edge["target"], edge["kind"], edge["relation"])
            == (ordinary, filler, "relation", "evolves")
            for edge in graph["edges"]
        )
