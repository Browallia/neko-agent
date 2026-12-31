"""Blocker classification from closeout through persistence, routing, and read views."""

import json

import pytest

from backend.agent import tools
from backend.core import config, storage
from backend.runtime import aux_llm, closeout, subtask_review, subtasks


@pytest.fixture
def task_env(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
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


@pytest.fixture
def review_calls(monkeypatch):
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda _: None)
    calls = []
    payloads = []
    submit = subtask_review.submit

    def submit_for_test(*args, **kwargs):
        # Exercise the real submit() and review without pytest's guard or an async race.
        submit(*args, **kwargs, force=True)

    def run_inline(work, tid, mid, delivery):
        calls.append((tid, mid, delivery))
        work(tid, mid, delivery)

    def complete(messages, **kwargs):
        payloads.append(json.loads(messages[1]["content"]))
        return {}  # Use deterministic review options rather than calling a model.

    monkeypatch.setattr(subtask_review, "submit", submit_for_test)
    monkeypatch.setattr(subtask_review._pool, "submit", run_inline)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("test", "router")])
    monkeypatch.setattr(aux_llm, "complete", complete)
    return calls, payloads


def _record_denial(tid):
    subtasks.record_step(tid, 1, {
        "kind": "approval", "status": "failed", "title": "审批被拒",
    })


def _assert_read_views(mid, tid, *, outcome, blocker):
    ok, listed, _, _ = tools.execute_tool("list_subtasks", {}, {"id": mid})
    assert ok
    item = next(item for item in listed["subtasks"] if item["id"] == tid)
    ok, detail, _, _ = tools.execute_tool(
        "get_subtask_result", {"subtask_id": tid}, {"id": mid, "_known_tasks": {tid}}
    )
    assert ok
    for view in (item, detail["subtask"], subtasks.execution(tid)):
        assert view["delivery_status"] == outcome
        assert view["blocker_kind"] == blocker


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


@pytest.mark.parametrize("prefix", [[], [{"status": "partial", "did": "完成实现"}]])
def test_closeout_merge_keeps_explicit_blocker_when_verification_failed(prefix):
    merged = closeout.merge_closeouts([
        *prefix, {"status": "done", "blocker_kind": "env_sandbox", "verified": "pytest failed"},
    ])
    assert closeout.delivery_risk(merged) == "pytest failed"
    assert merged["blocker_kind"] == "env_sandbox"


def test_blocker_accepts_top_level_sandbox():
    row = {"status": "failed", "sandbox": "read-only"}
    assert subtasks.blocker_kind(row, data={"risk": "EPERM"}) == "env_sandbox"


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
    _record_denial(tid)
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
    _assert_read_views(mid, tid, outcome="failed", blocker="human_gate")
    assert subtasks.execution(tid)["closeout"]["blocker_kind"] == "code"

    resumed = subtasks.send_message(tid, "补充验证")
    assert (resumed["action"], resumed["subtask"]["attempt"]) == ("resumed", 2)
    assert "blocker_override" not in json.loads(resumed["subtask"]["runner_meta"])
    _assert_read_views(mid, tid, outcome="queued", blocker=None)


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
        "查看受限的验证步骤", "跳过受限验证并按现有结果收尾",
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


@pytest.mark.parametrize(
    ("kind", "closeout_fields", "meta", "expected_option"),
    [
        ("human_gate", "blocker_kind: code\nrisk: 操作待审批", {}, "补充授权后继续"),
        ("env_sandbox", "verified: pytest failed with EPERM", {"sandbox": "read-only"}, "查看受限的验证步骤"),
    ],
)
def test_failed_finish_reviews_actual_delivery(task_env, review_calls, kind, closeout_fields, meta, expected_option):
    _, add = task_env
    tid = add()
    if kind == "human_gate":
        _record_denial(tid)
    subtasks.finish(
        tid, 1, "failed", auto_fallback=False, meta=meta,
        result=f"<closeout>\nstatus: blocked\n{closeout_fields}\n</closeout>",
    )

    calls, payloads = review_calls
    [(submitted_tid, submitted_mid, delivery)] = calls
    assert submitted_tid == tid
    assert delivery["delivery_status"] == "failed"
    assert delivery["blocker_kind"] == kind
    assert delivery["runner_meta"].get("sandbox") == meta.get("sandbox")
    assert delivery["runner_meta"].get("blocker_override") == ("human_gate" if kind == "human_gate" else None)
    assert subtasks.blocker_kind(delivery, data=delivery["closeout"]) == kind
    if kind == "env_sandbox":
        assert payloads == []  # Sandbox diagnosis must not ask a model for actions.
    else:
        [payload] = payloads
        assert payload["blocker_kind"] == kind
        assert payload["sandbox"] == meta.get("sandbox")
        assert payload["closeout"]["blocker_kind"] == "code"
    with storage.database() as db:
        turn = storage.fetch_turn(db, submitted_mid)
    assert turn["callback_meta"]["blocker_kind"] == kind
    assert turn["callback_revision"] == 1  # The real review added the card, not finish().
    assert subtasks.FAILURE_QUESTION not in turn["reply"]
    assert turn["decision"]["allow_delegate"] is False
    labels = [option["label"] for option in turn["decision"]["questions"][0]["options"]]
    assert labels[0] == expected_option
    assert "指定其他模型" not in labels


def test_successful_finish_takes_precedence_over_earlier_denial(task_env, review_calls):
    mid, add = task_env
    tid = add()
    _record_denial(tid)
    # Neither a historical approval step nor runner-supplied metadata can override success.
    subtasks.finish(
        tid, 1, "done", meta={"blocker_override": "human_gate"},
        result="<closeout>\nstatus: done\nanswer: 已用替代方案完成\n</closeout>",
    )

    _assert_read_views(mid, tid, outcome="done", blocker="none")
    calls, payloads = review_calls
    [(_, submitted_mid, delivery)] = calls
    assert delivery["blocker_kind"] == "none"
    [payload] = payloads
    assert payload["blocker_kind"] == "none"
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert "blocker_override" not in json.loads(row["runner_meta"])
        assert subtasks.blocker_kind({**dict(row), "runner_meta": {"blocker_override": "human_gate"}}) == "none"
        assert subtask_review.callback_attention_reason(db, row, delivery["closeout"], review_callback=True) == ""
        turn = storage.fetch_turn(db, submitted_mid)
    assert turn["callback_meta"]["blocker_kind"] == "none"
    assert turn["decision"] is None


def test_running_denial_is_not_a_delivery_blocker_until_finished(task_env):
    mid, add = task_env
    tid = add()
    _record_denial(tid)
    _assert_read_views(mid, tid, outcome="running", blocker=None)


def test_waiting_approval_blocker_survives_recovery(task_env):
    mid, add = task_env
    tid = add(status="waiting_approval")
    with storage.database() as db:
        db.execute("UPDATE subtasks SET runner_meta=? WHERE id=?", ('{"sandbox":"read-only"}', tid))
    # No lookup in approvals should be necessary in either state.
    _assert_read_views(mid, tid, outcome="waiting_approval", blocker="human_gate")
    subtasks.recover()
    _assert_read_views(mid, tid, outcome="failed", blocker="human_gate")
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = json.loads(row["runner_meta"])
        assert meta["blocker_override"] == "human_gate"
        assert meta["sandbox"] == "read-only"
        assert "阻塞分类（blocker_kind）：human_gate" in subtasks.dependency_digest([row])
        turn = storage.fetch_turn(db, row["result_message_id"])
    assert turn["callback_meta"]["blocker_kind"] == "human_gate"
    labels = [option["label"] for option in turn["decision"]["questions"][0]["options"]]
    assert labels[0] == "补充授权后继续"
    assert "指定其他模型" not in labels


def test_inline_requeue_clears_override_but_keeps_callback_snapshot(task_env):
    mid, add = task_env
    tid = add()
    _record_denial(tid)
    subtasks.send_message(tid, "补充验证")
    subtasks.finish(tid, 1, "done", result="<closeout>\nstatus: blocked\nrisk: 操作受阻\n</closeout>")

    _assert_read_views(mid, tid, outcome="queued", blocker=None)
    subtasks.cancel(tid)
    _assert_read_views(mid, tid, outcome="failed", blocker=None)
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert row["attempt"] == 2
        assert "blocker_override" not in json.loads(row["runner_meta"])
        assert storage.fetch_turn(db, row["result_message_id"])["callback_meta"]["blocker_kind"] == "human_gate"


def test_specialized_failure_card_is_available_with_review_off(task_env, review_calls):
    _, add = task_env
    tid = add()
    storage.set_settings({"post_subtask_review": "off"})
    subtasks.finish(
        tid, 1, "failed", auto_fallback=False,
        result="<closeout>\nstatus: blocked\nblocker_kind: env_sandbox\n</closeout>",
    )
    assert review_calls == ([], [])
    with storage.database() as db:
        turn = storage.fetch_turn(db, subtasks.detail(tid)["result_message_id"])
    assert turn["callback_revision"] == 0
    assert subtasks.FAILURE_QUESTION not in turn["reply"]
    assert turn["decision"]["allow_delegate"] is False
    assert turn["decision"]["questions"][0]["options"][0]["label"] == "查看受限的验证步骤"


def test_compact_long_report_keeps_closeout_blocker(task_env):
    mid, add = task_env
    tid = add()
    subtasks.finish(
        tid, 1, "done",
        result=("记录核验结果。" * 270 + "\n\n"
                "<closeout>\nstatus: done\nblocker_kind: env_sandbox\nverified: pytest failed\n</closeout>"),
    )
    ok, detail, _, _ = tools.execute_tool(
        "get_subtask_result", {"subtask_id": tid}, {"id": mid, "_known_tasks": {tid}},
    )
    assert ok
    item = detail["subtask"]
    assert item["report_path"]
    assert item["delivery_status"] == "partial"
    assert item["blocker_kind"] == item["closeout"]["blocker_kind"] == "env_sandbox"


@pytest.mark.parametrize("mode", ["review", "design", "research"])
def test_only_explicit_done_analysis_ignores_findings_as_delivery_risk(mode):
    row = {"status": "done", "task_mode": mode, "sandbox": "read-only"}
    findings = {"risk": "存在 2 项 P1 待修"}
    assert subtasks.delivery_status(row, data={**findings, "status": "done"}) == "done"
    for stated in ("", "status: invalid\n"):
        data, _ = closeout.extract_closeout(f"<closeout>\n{stated}risk: 存在 2 项 P1 待修\n</closeout>")
        assert subtasks.delivery_status(row, data=data) == "partial"
    merged = closeout.merge_closeouts([findings, {"verified": "ruff 通过"}])
    assert subtasks.delivery_status(row, data=merged) == "partial"


@pytest.mark.parametrize("latest_blocker", [{}, {"blocker_kind": "none"}, {"blocker_kind": "env_sandbox"}])
def test_merge_done_resets_stale_blocker_but_retains_findings_and_new_blockers(latest_blocker):
    merged = closeout.merge_closeouts([
        {"status": "blocked", "blocker_kind": "code", "verified": "pytest failed", "artifacts": "检查清单"},
        {"status": "done", "risk": "发现 2 项 P1", **latest_blocker},
        {"did": "补充了建议"},
    ])
    assert merged["status"] == "done"
    assert merged["blocker_kind"] == latest_blocker.get("blocker_kind", "none")
    assert (merged["risk"], merged["verified"], merged["artifacts"]) == ("发现 2 项 P1", "pytest failed", "检查清单")
    expected = "partial" if latest_blocker.get("blocker_kind") == "env_sandbox" else "done"
    assert subtasks.delivery_status({"status": "done", "task_mode": "execute"}, data=merged) == expected


@pytest.mark.parametrize(("verified", "summary"), [
    ("基线复现 4 failed；全量 2408 passed、0 failed", "验证通过"),
    ("ruff 通过；pytest 2403 passed、4 failed", "验证未通过"),
])
def test_explicit_execute_done_separates_delivery_from_verification(task_env, verified, summary):
    mid, add = task_env
    tid = add()
    subtasks.finish(tid, 1, "done", result=closeout.format_closeout_block({
        "status": "done", "blocker_kind": "none", "verified": verified,
        "pitfalls": "WebKit 缺少系统库，未能启动",
    }))
    _assert_read_views(mid, tid, outcome="done", blocker="none")
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        meta = storage.fetch_turn(db, row["result_message_id"])["callback_meta"]
    assert meta["verification_summary"] == summary


@pytest.mark.parametrize(("risk", "error", "expected"), [
    ("沙箱无法运行 gh", None, "env_sandbox"),
    ("pytest 未通过", None, "code"),
    (None, "沙箱无法运行 gh", "env_sandbox"),
])
def test_blocker_prioritizes_current_risk_or_error_over_prose(risk, error, expected):
    data = {"status": "partial", "risk": risk, "next": "需要人工确认方案"}
    assert subtasks.blocker_kind({"status": "done", "error": error}, data=data) == expected
