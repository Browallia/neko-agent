import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agent import preferences, tools
from backend.api import memory, settings
from backend.core import storage
from backend.knowledge import dreaming, memory_review
from backend.runtime import subtasks


def _message(text):
    with storage.database() as db:
        return db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'',CURRENT_TIMESTAMP,0)",
            (text,),
        ).lastrowid


@pytest.fixture
def http(memory_trust_home):
    app = FastAPI()
    app.include_router(memory.router)
    app.include_router(settings.router)
    return TestClient(app)


def test_source_edit_forget_and_forward_undo(http):
    source = _message(
        "请记住我用 Python 写脚本。 token=sk-123456789012345678901234567890"
    )
    entry = "我用 Python 写脚本"
    turn = {"id": source}
    assert tools.execute_tool(
        "manage_profile", {"action": "add", "content": entry}, turn
    )[0]
    original = "# 个人画像\n- 我用 Python 写脚本\n"
    assert (storage.MEM / "profile.md").read_text() == original
    response = http.get("/api/memory/profile").json()
    [item] = response["entries"]
    assert item["source_type"] == "user_chat" and item["source_message_id"] == source
    assert item["message_available"] and item["created_at"] and item["updated_at"]
    assert "12345678901234567890" not in item["source_excerpt"]

    patch = {"kind": "profile", "old_text": entry, "new_text": "我用 Python 写小脚本"}
    result = http.patch("/api/memory/entry", json=patch).json()
    assert result["entry"]["source_type"] == "user_edit"
    assert result["entry"]["source_message_id"] == source
    assert result["undo_snapshot_id"] == response["latest_snapshot_id"]
    assert http.patch("/api/memory/entry", json=patch).status_code == 409

    forgotten = http.request(
        "DELETE",
        "/api/memory/entry",
        json={"kind": "profile", "text": patch["new_text"]},
    )
    assert forgotten.json()["undo_snapshot_id"] == result["snapshot_id"]
    assert http.get("/api/memory/profile").json()["entries"] == []
    assert (
        http.post(
            "/api/memory/behavior/rollback", json={"snapshot_id": result["snapshot_id"]}
        ).status_code
        == 404
    )
    restored = http.post("/api/memory/profile/rollback").json()
    assert restored["entries"][0]["source_message_id"] == source
    assert restored["snapshot_id"] > forgotten.json()["snapshot_id"]
    assert http.post("/api/memory/profile/rollback").json()["entries"] == []
    assert (
        http.get("/api/memory/profile/snapshots?limit=1").json()["snapshots"][0][
            "actor"
        ]
        == "rollback"
    )


def test_history_cap_dedup_and_independent_baselines(http):
    storage.write_profile("# 一\n- 保持这条\n")
    storage.write_behavior("# 二\n- 应先说明边界\n")
    versions = http.get("/api/memory/behavior/snapshots").json()["snapshots"]
    assert [r["actor"] for r in versions] == ["user", "baseline"]
    assert versions[0]["added_lines"] == ["# 二", "- 应先说明边界"]
    for i in range(60):
        storage.write_behavior(f"# 二\n- 版本 {i}\n")
    storage.write_behavior("# 二\n- 版本 59\n")
    with storage.database() as db:
        assert len(memory_review.snapshots(db, "behavior", 100)) == 50
        assert len(memory_review.snapshots(db, "profile")) == 2
        assert not memory_review.snapshots(db, "instructions")
    assert storage.read_profile() == "# 一\n- 保持这条\n"


@pytest.mark.parametrize("kind", ["profile", "behavior", "instructions"])
@pytest.mark.parametrize("single_snapshot", [True, False])
def test_default_rollback_restores_latest_snapshot_after_external_edit(
    http, kind, single_snapshot
):
    saved = "# 最近的已保存版本\n- 保留条目\n"
    manual = "# 外部手改\n- 手动输入\n"
    latest, _ = storage.write_preference(kind, saved)
    if single_snapshot:
        with storage.database() as db:
            db.execute(
                "DELETE FROM memory_snapshots WHERE kind=? AND id!=?", (kind, latest)
            )
    path = storage.MEM / f"{kind}.md"
    view_url = f"/api/memory/{kind}"
    assert http.get(view_url).json()["can_undo"] is not single_snapshot

    path.write_text(manual, encoding="utf8")
    assert http.get(view_url).json()["can_undo"] is True
    result = http.post(view_url + "/rollback")
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["content"] == path.read_text() == saved
    assert (
        data["snapshot_id"]
        == data["latest_snapshot_id"]
        > data["undo_snapshot_id"]
        > latest
    )
    assert http.post(view_url + "/rollback").json()["content"] == manual


def test_instructions_rollback_view_is_from_its_own_transaction(http, monkeypatch):
    restored = "- 主 Agent：local\n"
    concurrent = "- 主 Agent：local\n- 并发写入的规则\n"
    sid, _ = preferences.save(restored)
    latest, _ = preferences.save("- 主 Agent：auto\n")

    def finish_handoff():
        # Finish runs after the route and SQLite locks are released. Force the
        # next writer to commit before the rollback request returns.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(preferences.save, concurrent).result(timeout=3)

    monkeypatch.setattr(settings.compaction, "finish_handoff", finish_handoff)
    result = http.post("/api/memory/instructions/rollback", json={"snapshot_id": sid})
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["content"] == restored
    assert [entry["text"] for entry in data["entries"]] == ["主 Agent：local"]
    assert (
        data["snapshot_id"]
        == data["latest_snapshot_id"]
        > latest
        == data["undo_snapshot_id"]
    )
    view = http.get("/api/memory/instructions").json()
    assert (
        view["content"] == concurrent
        and view["latest_snapshot_id"] > data["snapshot_id"]
    )


def test_instructions_rollback_validates_inactive_provider_and_keeps_handoff(
    http, monkeypatch
):
    monkeypatch.setattr(settings.subtasks, "routes", lambda: {"codex": ["default"]})
    monkeypatch.setattr(settings.compaction, "finish_handoff", lambda: None)
    # A file left over from a now-uninstalled provider; hand editing stays supported.
    old = (
        "# 路由偏好\n- 主 Agent：uninstalled-gateway gone\n- 简单任务：codex default\n"
    )
    storage.write(storage.MEM / "instructions.md", old)
    response = http.put("/api/instructions", json={"content": "- 主 Agent：local\n"})
    assert response.status_code == 200
    baseline = http.get("/api/memory/instructions/snapshots").json()["snapshots"][-1][
        "id"
    ]
    initial_epoch = int(storage.get_settings()["main_context_epoch"])
    denied = http.post(
        "/api/memory/instructions/rollback", json={"snapshot_id": baseline}
    )
    assert denied.status_code == 409
    assert "uninstalled-gateway" in denied.json()["detail"]["invalid_routes"][0]["text"]
    assert preferences.parse(preferences.read()) == {"main": ("local", "")}
    assert int(storage.get_settings()["main_context_epoch"]) == initial_epoch
    allowed = http.post(
        "/api/memory/instructions/rollback",
        json={"snapshot_id": baseline, "skip_invalid_routes": True},
    )
    assert allowed.status_code == 200
    assert preferences.parse(preferences.read()) == {"simple": ("codex", "default")}
    assert int(storage.get_settings()["main_context_epoch"]) == initial_epoch + 1


def test_route_failure_restores_file_and_sql_side_tables(http, monkeypatch):
    first = "- 主 Agent：local\n"
    monkeypatch.setattr(settings.compaction, "finish_handoff", lambda: None)
    assert http.put("/api/instructions", json={"content": first}).status_code == 200
    before = memory.get_memory("instructions")

    def crash(*args):
        raise sqlite3.OperationalError("simulated handoff failure")

    monkeypatch.setattr(settings.compaction, "prepare_handoff", crash)
    with pytest.raises(sqlite3.OperationalError):
        settings.save_instructions("- 主 Agent：auto\n", {"main": ("auto", "")})
    assert memory.get_memory("instructions") == before
    assert preferences.read() == first


def test_route_update_and_behavior_write_do_not_deadlock(http, monkeypatch):
    monkeypatch.setattr(settings.compaction, "finish_handoff", lambda: None)
    mid = _message("记住技术总结要列验证命令")
    barrier = Barrier(2)

    def route():
        barrier.wait(timeout=2)
        return http.put(
            "/api/instructions", json={"content": "- 主 Agent：local\n"}
        ).status_code

    def behavior():
        barrier.wait(timeout=2)
        return tools.execute_tool(
            "manage_behavior",
            {"action": "add", "content": "技术总结要列验证命令"},
            {"id": mid},
        )[0]

    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = executor.submit(route), executor.submit(behavior)
        assert a.result(timeout=5) == 200 and b.result(timeout=5)
    assert memory.get_memory("behavior")["entries"][0]["source_message_id"] == mid


def test_routing_tool_and_dreaming_merge_preserve_source(
    memory_trust_home, monkeypatch
):
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["default"]})
    one = _message("请记住出行选高铁")
    two = _message("请记住出行提前订票")
    for mid, text in ((one, "出行选高铁"), (two, "出行提前订票")):
        assert tools.execute_tool(
            "manage_behavior", {"action": "add", "content": text}, {"id": mid}
        )[0]
    route = {"action": "upsert", "key": "code", "provider": "codex", "model": "default"}
    assert tools.execute_tool("manage_routing_rule", route, {"id": two})[0]
    assert memory.get_memory("instructions")["entries"][0]["source_message_id"] == two
    state = dreaming.meta()
    dreaming.propose_merge(
        state,
        storage.read_behavior(),
        {"lines": [2, 3], "replacement": "出行选高铁并提前订票"},
    )
    changes = state["pending_proposals"]
    dreaming.save(state)
    dreaming.resolve(changes[-1]["id"], dreaming.Resolve(action="accept"))
    [rule] = memory.get_memory("behavior")["entries"]
    assert rule["source_type"] == "dreaming" and rule["source_message_id"] == one
    with pytest.raises(HTTPException, match="不存在"):
        dreaming.resolve(changes[-1]["id"], dreaming.Resolve(action="accept"))


@pytest.mark.real_storage_init
def test_existing_confirmation_table_migrates_without_losing_source(memory_trust_home):
    mid = _message("既有原话")
    with storage.database() as db:
        db.execute("DROP TABLE memory_confirmations")
        db.execute("""CREATE TABLE memory_confirmations(kind TEXT NOT NULL,text TEXT NOT NULL,confirmed_on TEXT NOT NULL,
                      source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL, PRIMARY KEY(kind,text))""")
        db.execute(
            "INSERT INTO memory_confirmations VALUES('profile','旧条目','2025-05-05',?)",
            (mid,),
        )
    storage.init()
    storage.init()
    with storage.database() as db:
        row = memory_review.records(db, "profile")["旧条目"]
        assert row["source_type"] == "legacy" and row["source_message_id"] == mid
        assert row["confirmed_on"] == "2025-05-05"


def test_filesystem_failure_after_replace_rolls_back_file_and_history(
    http, monkeypatch
):
    storage.write_profile("# 原版本\n- 保留原规则\n")
    before = memory.get_memory("profile")
    write = storage.write

    def fail_after_write(path, text):
        write(path, text)
        if text == "# 新版本\n":
            raise OSError("simulated write failure")

    monkeypatch.setattr(storage, "write", fail_after_write)
    with pytest.raises(OSError):
        storage.write_profile("# 新版本\n")
    assert memory.get_memory("profile") == before
