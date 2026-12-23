"""Issue #2 Phase 1: delivery outcomes must survive orchestration boundaries."""

import json

import pytest

from backend.agent import tools
from backend.core import config, storage
from backend.runtime import continuations, runners, subtask_review, subtasks


@pytest.fixture
def source(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    monkeypatch.setattr(subtasks.semantic_router, "classify_subtask_completion", lambda _: None)
    monkeypatch.setattr("backend.knowledge.organizer.submit_subtask_wiki", lambda _: None)
    storage.init()
    with storage.database() as db:
        return db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work','检查编排交付','收到',?,0)""",
            (subtasks.now(),),
        ).lastrowid


def add_task(source, *, status="running", depends_on=None, policy="fail", mode="review"):
    with storage.database() as db:
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode,depends_on_json,on_dep_fail,task_mode)
               VALUES(?,'通用任务','检查交付','codex','default',? ,?,'callback',?,?,?)""",
            (source, subtasks.now(), status, json.dumps(depends_on or []), policy, mode),
        ).lastrowid


def blocked_result():
    return (
        "本轮验证被沙箱限制。\n<closeout>\nstatus: blocked\n"
        "answer: 沙箱限制了验证\nrisk: 只读沙箱无法绑定端口\n"
        "verified: 端口验证未通过\n</closeout>"
    )


@pytest.mark.parametrize(
    "policy, expected", [("fail", "failed"), ("skip", "cancelled"),
                         ("continue", "running"), ("unexpected", "failed")]
)
def test_blocked_dependency_obeys_policy_and_preserves_reason(source, policy, expected):
    upstream = add_task(source)
    downstream = add_task(source, status="queued", depends_on=[upstream], policy=policy)
    subtasks.finish(upstream, 1, "done", blocked_result(), meta={"sandbox": "read-only"})

    with storage.database() as db:
        parent = db.execute("SELECT * FROM subtasks WHERE id=?", (upstream,)).fetchone()
        assert subtasks.delivery_status(parent) == "blocked"
        assert bool(subtasks._active_downstream_ids(db, upstream, "blocked")) == (policy == "continue")
    claimed = subtasks.claim()
    assert (claimed["id"] if claimed else None) == (downstream if policy == "continue" else None)
    child = subtasks.detail(downstream)
    assert child["status"] == expected
    if policy != "continue":
        assert "blocked" in child["error"]
        assert "只读沙箱无法绑定端口" in child["error"]
        with storage.database() as db:
            assert db.execute(
                "SELECT count(*) FROM messages WHERE callback_subtask_id=?", (upstream,)
            ).fetchone()[0] == 1


@pytest.mark.parametrize("outcome", ["blocked", "partial", "failed", "waiting_auth"])
def test_all_succeeded_rejects_non_done_delivery(source, outcome):
    upstream = add_task(source)
    plan = continuations.schedule(
        source, continuations.Schedule(wait_for_subtask_ids=[upstream], instruction="继续", trigger_mode="all_succeeded")
    )
    if outcome == "failed":
        subtasks.finish(upstream, 1, "failed", error="执行失败", auto_fallback=False)
    elif outcome == "waiting_auth":
        subtasks.finish(upstream, 1, "done", "等待用户授权。")
    else:
        subtasks.finish(
            upstream, 1, "done", f"已有部分结果。\n<closeout>\nstatus: {outcome}\n"
            "answer: 仍需验证\n</closeout>"
        )
    stored = next(item for item in continuations.listing() if item["id"] == plan["id"])
    assert stored["status"] == "failed"
    assert outcome in stored["error"]
    assert not continuations.has_ready()
    with storage.database() as db:
        assert db.execute(
            "SELECT count(*) FROM messages WHERE callback_subtask_id=?", (upstream,)
        ).fetchone()[0] == 1


def test_all_succeeded_accepts_legacy_done_without_closeout(source):
    upstream = add_task(source)
    plan = continuations.schedule(
        source, continuations.Schedule(wait_for_subtask_ids=[upstream], instruction="继续", trigger_mode="all_succeeded")
    )
    subtasks.finish(upstream, 1, "done", "完成了旧版任务。")
    stored = next(item for item in continuations.listing() if item["id"] == plan["id"])
    assert stored["status"] == "triggered"


def test_cli_prompt_keeps_dependency_digest_once_without_changing_api_context(source):
    upstream = add_task(source)
    subtasks.finish(upstream, 1, "done", blocked_result(), meta={"sandbox": "read-only"})
    downstream = add_task(source, status="queued", depends_on=[upstream], policy="continue")
    with storage.database() as db:
        task = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (downstream,)).fetchone())
        messages = subtasks.task_messages(db, task)
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].count("## 前置依赖子任务交付摘要") == 1
    prompt = runners.build_cli_prompt(task, messages)
    assert prompt.count("## 前置依赖子任务交付摘要") == 1
    assert "交付状态（delivery_status）：blocked" in prompt
    assert "只读沙箱无法绑定端口" in prompt
    assert "沙箱（sandbox）：read-only" in prompt


def test_metadata_reaches_digest_callback_inspection_and_review(source):
    tid = add_task(source)
    subtasks.finish(tid, 1, "done", blocked_result(), meta={"sandbox": "read-only"})
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        digest = subtasks.dependency_digest([row])
        callback = subtasks.callback_metadata(row, json.loads(row["runner_meta"]), "blocked")
    for field in ("delivery_status", "closeout.status", "closeout.risk", "task_mode", "sandbox"):
        assert field in digest
    assert callback["delivery_status"] == "blocked"
    assert callback["closeout"] == {"status": "blocked", "risk": "只读沙箱无法绑定端口"}
    assert callback["task_mode"] == "review"
    assert callback["sandbox"] == "read-only"

    ok, payload, _, _ = tools.execute_tool(
        "get_subtask_result", {"subtask_id": tid}, {"id": source, "_known_tasks": {tid}}
    )
    assert ok
    item = payload["subtask"]
    assert item["delivery_status"] == "blocked"
    assert item["closeout"]["status"] == "blocked"
    assert item["closeout"]["risk"] == "只读沙箱无法绑定端口"
    assert item["task_mode"] == "review"
    assert item["sandbox"] == "read-only"

    review = subtask_review._review_payload(
        tid,
        {"workdir": None, "user_question": "检查编排", "dispatch_reply": "收到"},
        {**item, "steps": []}, item["closeout"], "验证受限",
    )
    assert review["delivery_status"] == "blocked"
    assert review["closeout"]["status"] == "blocked"
    assert review["closeout"]["risk"] == "只读沙箱无法绑定端口"
    assert review["task_mode"] == "review"
    assert review["sandbox"] == "read-only"


def test_legacy_callback_hydration_preserves_task_mode_and_sandbox(source):
    tid = add_task(source)
    subtasks.finish(tid, 1, "done", blocked_result(), meta={"sandbox": "read-only"})
    with storage.database() as db:
        row = db.execute("SELECT result_message_id,runner_meta FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = json.loads(row["runner_meta"])
        meta.pop("callback_deliveries", None)
        db.execute(
            "UPDATE subtasks SET result_message_id=NULL,runner_meta=? WHERE id=?",
            (json.dumps(meta), tid),
        )
        callback = storage.fetch_turn(db, row["result_message_id"])
    assert callback["callback_meta"]["task_mode"] == "review"
    assert callback["callback_meta"]["sandbox"] == "read-only"


def test_mode_contracts_explain_sandbox_and_worktree_boundaries():
    design = runners.task_mode_contract("design")
    review = runners.task_mode_contract("review")
    execute = runners.task_mode_contract("execute")
    for contract in (design, review):
        assert "read-only" in contract
        assert "Seatbelt" in contract
        assert "IPC" in contract
        assert "端口" in contract
        assert "环境受限" in contract
    assert "初审" in review and "增量门禁复审" in review
    assert "本轮 diff" in review and "P1" in review
    assert "workdir" in execute and "git worktree" in execute
    assert "/tmp" in execute and "node_modules" in execute and ".venv" in execute
