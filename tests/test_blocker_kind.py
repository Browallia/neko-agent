"""Blocker classification from closeout through persistence, routing, and read views."""

import json

import pytest

from backend.agent import tools
from backend.core import config, storage
from backend.runtime import closeout, subtask_review, subtasks


@pytest.fixture
def task_env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    storage.init()
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work','检查阻塞','收到',?,0)""",
            (subtasks.now(),),
        ).lastrowid

    def add(*, status="running", depends_on=None):
        with storage.database() as db:
            return db.execute(
                """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
                   created_at,status,delivery_mode,workdir,depends_on_json)
                   VALUES(?,'检查阻塞','检查阻塞','codex','primary',?,?,'callback',?,?)""",
                (mid, subtasks.now(), status, str(tmp_path), json.dumps(depends_on or [])),
            ).lastrowid

    return mid, add


@pytest.mark.parametrize(
    ("alias", "value", "expected"),
    [
        ("blocker_kind", "none", "none"),
        ("blocker_type", "bug", "code"),
        ("block_kind", "approval", "human_gate"),
        ("阻塞类型", "环境受限", "env_sandbox"),
        ("阻塞分类", "无", "none"),
    ],
)
def test_closeout_blocker_aliases_and_canonical_format(alias, value, expected):
    data, _ = closeout.extract_closeout(
        f"<closeout>\nstatus: blocked\n{alias}: {value}\n</closeout>"
    )
    assert data["blocker_kind"] == expected
    assert closeout.format_closeout_block(data).splitlines()[2] == f"blocker_kind: {expected}"


def test_closeout_blocker_rejects_unknown_and_merges_latest_valid_value():
    invalid, _ = closeout.extract_closeout(
        "<closeout>\nstatus: blocked\nblocker_kind: runtime\n</closeout>"
    )
    assert "blocker_kind" not in invalid
    assert closeout.merge_closeouts([
        {"status": "blocked", "blocker_kind": "code"},
        {"status": "blocked", "blocker_kind": "human_gate"},
        {"status": "blocked", "blocker_kind": "runtime"},
    ])["blocker_kind"] == "human_gate"
    assert closeout.merge_closeouts([
        {"status": "blocked", "blocker_kind": "code"},
        {"status": "done"},
    ])["blocker_kind"] == "none"


@pytest.mark.parametrize(
    ("status", "result", "error", "data", "sandbox", "expected"),
    [
        ("done", "完成", None, {"status": "done", "blocker_kind": "code"}, None, "none"),
        ("failed", "等待用户授权。", None, {"status": "blocked", "blocker_kind": "code"}, None, "human_gate"),
        ("failed", "失败", None, {"status": "blocked", "blocker_kind": "none", "risk": "pytest 失败"}, None, "code"),
        ("done", "部分完成", None, {"status": "blocked", "risk": "只读沙箱无法绑定端口"}, "read-only", "env_sandbox"),
        ("failed", None, "进程退出", {}, None, None),
    ],
)
def test_blocker_truth_order_and_legacy_fallback(status, result, error, data, sandbox, expected):
    row = {
        "status": status, "result": result, "error": error, "report_path": None,
        "runner_meta": json.dumps({"closeout": data, "sandbox": sandbox}),
    }
    assert subtasks.blocker_kind(row) == expected


def test_approval_override_persists_and_reaches_all_views(task_env):
    mid, add = task_env
    tid = add()
    subtasks.record_step(tid, 1, {
        "kind": "approval", "status": "failed", "title": "审批被拒",
    })
    subtasks.finish(
        tid, 1, "failed", auto_fallback=False,
        result="<closeout>\nstatus: blocked\nblocker_kind: code\nrisk: 操作待审批\n</closeout>",
    )
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = json.loads(row["runner_meta"])
        assert meta["blocker_override"] == "human_gate"
        assert subtasks.blocker_kind(row, db=db) == "human_gate"
        digest = subtasks.dependency_digest([row])
        callback = subtasks.callback_metadata(row, meta, "failed")
        continuation = subtasks.continuation_task_item(row)
        cb_mid = row["result_message_id"]
        assert storage.fetch_turn(db, cb_mid)["callback_meta"]["blocker_kind"] == "human_gate"

    assert "阻塞分类（blocker_kind）：human_gate" in digest
    assert callback["blocker_kind"] == "human_gate"
    assert continuation["blocker_kind"] == "human_gate"
    execution = subtasks.execution(tid)
    assert execution["blocker_kind"] == "human_gate"
    assert execution["closeout"]["blocker_kind"] == "code"

    ok, listed, _, _ = tools.execute_tool("list_subtasks", {}, {"id": mid})
    assert ok and listed["subtasks"][0]["blocker_kind"] == "human_gate"
    ok, detail, _, _ = tools.execute_tool(
        "get_subtask_result", {"subtask_id": tid}, {"id": mid, "_known_tasks": {tid}}
    )
    assert ok and detail["subtask"]["blocker_kind"] == "human_gate"
    payload = subtask_review._review_payload(
        tid,
        {"workdir": row["workdir"], "user_question": "检查阻塞", "dispatch_reply": "收到"},
        execution, execution["closeout"], "",
    )
    assert payload["blocker_kind"] == "human_gate"
    assert payload["closeout"]["blocker_kind"] == "code"


def test_fallback_blocks_human_and_sandbox_but_allows_code_and_crash(task_env, monkeypatch):
    _, add = task_env
    monkeypatch.setattr(subtasks.storage, "read_behavior", lambda: "")
    monkeypatch.setattr(subtasks.subtask_fallback, "parse_rules", lambda _: {"primary": ["backup"]})
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": ["primary", "backup"]})

    cases = [
        ("env_sandbox", None),
        ("human_gate", None),
        ("code", ("codex", "backup")),
        (None, ("codex", "backup")),
    ]
    for declared, expected in cases:
        tid = add()
        result = (
            f"<closeout>\nstatus: blocked\nblocker_kind: {declared}\n</closeout>"
            if declared else None
        )
        subtasks.finish(tid, 1, "failed", result=result, error="执行中断", auto_fallback=False)
        with storage.database() as db:
            row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
            assert subtasks._fallback_route(db, row, row["error"], row["result"]) == expected


def test_dependency_claim_mentions_blocker_kind(task_env):
    _, add = task_env
    upstream = add()
    downstream = add(status="queued", depends_on=[upstream])
    subtasks.finish(
        upstream, 1, "done",
        result="<closeout>\nstatus: blocked\nblocker_kind: env_sandbox\nrisk: 沙箱限制验证\n</closeout>",
    )
    assert subtasks.claim() is None
    assert "blocked / env_sandbox" in subtasks.detail(downstream)["error"]


def test_review_options_follow_derived_blocker_category():
    env = subtask_review._default_options(
        {"status": "failed", "blocker_kind": "env_sandbox"}, {"status": "blocked"}
    )
    assert [option["label"] for option in env[1]] == [
        "放开沙箱后重跑", "跳过受限验证并按现有结果收尾", "查看执行步骤",
    ]
    human = subtask_review._default_options(
        {"status": "failed", "blocker_kind": "human_gate"},
        {"status": "blocked", "next": "补充审批后继续"},
    )
    assert human[1][0]["label"] == "补充审批后继续"
    assert all(option["label"] != "换执行器重跑" for option in human[1])
    for bk in ("code", None):
        fallback = subtask_review._default_options(
            {"status": "failed", "blocker_kind": bk}, {"status": "blocked"}
        )
        assert fallback[1][0]["label"] == "重试该子任务"
