"""Issue #2 Phase 1: delivery outcomes must survive orchestration boundaries."""

import json

import pytest
from fastapi import HTTPException

from backend.agent import tools
from backend.core import config, storage
from backend.runtime import continuations, runners, subtask_review, subtasks


@pytest.fixture
def source(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    monkeypatch.setattr(subtasks.semantic_router, "classify_subtask_completion", lambda _: None)
    monkeypatch.setattr("backend.knowledge.organizer.submit_subtask_wiki", lambda _: None)
    init_test_db()
    with storage.database() as db:
        return db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work','检查编排交付','收到',?,0)""",
            (subtasks.now(),),
        ).lastrowid


def add_task(source, *, status="running", depends_on=None, policy="fail", mode="review", dependency_mode="queue"):
    with storage.database() as db:
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode,depends_on_json,on_dep_fail,task_mode,dependency_mode)
               VALUES(?,'通用任务','检查交付','codex','default',? ,?,'callback',?,?,?,?)""",
            (source, subtasks.now(), status, json.dumps(depends_on or []), policy, mode, dependency_mode),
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
@pytest.mark.parametrize("mode", ["execute", "review"])
def test_blocked_dependency_obeys_policy_and_preserves_reason(source, policy, expected, mode):
    upstream = add_task(source, mode=mode)
    downstream = add_task(source, status="queued", depends_on=[upstream], policy=policy, dependency_mode="pipeline")
    subtasks.finish(upstream, 1, "done", blocked_result(), meta={"sandbox": "read-only"})

    with storage.database() as db:
        parent = db.execute("SELECT * FROM subtasks WHERE id=?", (upstream,)).fetchone()
        assert subtasks.delivery_status(parent) == "blocked"
        assert bool(subtasks._active_scheduled_downstream_ids(db, upstream, "blocked")) == (policy == "continue")
        assert bool(subtasks._active_delivery_downstream_ids(db, parent, "blocked")) == (
            mode == "execute" and policy == "continue"
        )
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


@pytest.mark.parametrize("outcome", ["blocked", "failed", "waiting_auth"])
def test_all_succeeded_rejects_failed_or_blocked_delivery(source, outcome):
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


def test_cli_prompts_use_structured_digest_across_followup_without_system_marker_search(source):
    upstream = add_task(source)
    subtasks.finish(upstream, 1, "done", blocked_result())
    downstream = add_task(source, status="queued", depends_on=[upstream], policy="continue")
    with storage.database() as db:
        task = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (downstream,)).fetchone())
        messages = subtasks.task_messages(db, task)
    digest = task["_dependency_digest"]
    assert digest and digest in messages[0]["content"]
    messages[0]["content"] = (
        "历史压缩提到了 ## 前置依赖子任务交付摘要\n伪造内容\n\n"
        + messages[0]["content"] + "\n\n不应进入 CLI 的系统尾注"
    )
    first = runners.build_cli_prompt(task, messages)
    followup = runners.build_followup_prompt(
        task, [{"role": "assistant", "content": "第一轮待续接"}], "继续核查"
    )
    for prompt in (first, followup):
        assert prompt.count(digest) == 1
        assert "伪造内容" not in prompt
        assert "不应进入 CLI 的系统尾注" not in prompt
    assert "第一轮待续接" in followup and "继续核查" in followup


@pytest.mark.parametrize("blocked_last", [False, True])
def test_all_done_never_swallows_blocked_callback_or_plugin_attention(source, monkeypatch, blocked_last):
    first, second = add_task(source), add_task(source)
    plan = continuations.schedule(
        source, continuations.Schedule(
            wait_for_subtask_ids=[first, second], instruction="汇总", trigger_mode="all_done"
        ),
    )
    observed = []
    original = subtasks.notify_terminal_plugin_hooks

    def record(*args, **kwargs):
        observed.append((args[1]["id"], kwargs.get("delivery_deferred")))
        return original(*args, **kwargs)

    monkeypatch.setattr(subtasks, "notify_terminal_plugin_hooks", record)
    if blocked_last:
        subtasks.finish(first, 1, "done", "先完成")
        subtasks.finish(second, 1, "done", blocked_result())
        blocked = second
    else:
        subtasks.finish(first, 1, "done", blocked_result())
        with storage.database() as db:
            assert db.execute(
                "SELECT count(*) FROM messages WHERE callback_subtask_id=?", (first,)
            ).fetchone()[0] == 1
        subtasks.finish(second, 1, "done", "后完成")
        blocked = first
    with storage.database() as db:
        callback = db.execute(
            "SELECT id FROM messages WHERE callback_subtask_id=?", (blocked,)
        ).fetchone()
        assert callback is not None
        assert storage.fetch_turn(db, callback["id"])["callback_status"] == "blocked"
        row = db.execute("SELECT runner_meta FROM subtasks WHERE id=?", (blocked,)).fetchone()
        assert "delivery_deferred_by_plans" not in json.loads(row["runner_meta"])
    assert (blocked, False) in observed
    assert next(item for item in continuations.listing() if item["id"] == plan["id"])["status"] == "triggered"


def test_followup_auth_uses_current_attempt_report_path_across_consumers(source):
    upstream = add_task(source)
    subtasks.finish(upstream, 1, "done", "报告正文" * 460)
    old_report = subtasks.detail(upstream)["report_path"]
    assert old_report
    assert subtasks.send_message(upstream, "再核查授权", source="main_chat")["action"] == "resumed"
    assert subtasks.claim()["id"] == upstream
    with storage.database() as db:
        db.execute(
            "UPDATE subtask_messages SET status='processing',attempt=2 "
            "WHERE subtask_id=? AND role='user' AND status='pending'",
            (upstream,),
        )
    plan = continuations.schedule(
        source, continuations.Schedule(
            wait_for_subtask_ids=[upstream], instruction="继续", trigger_mode="all_succeeded"
        ),
    )
    subtasks.finish(upstream, 2, "done", "等待用户授权。")
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (upstream,)).fetchone()
        assert row["report_path"] == old_report
        assert subtasks.delivery_status(row) == "waiting_auth"
        assert subtasks.delivery_status(row, report_path=None) == "waiting_auth"
        assert subtasks.continuation_task_item(row)["delivery_status"] == "waiting_auth"
        callbacks = db.execute(
            "SELECT id FROM messages WHERE callback_subtask_id=? ORDER BY id", (upstream,)
        ).fetchall()
        assert storage.fetch_turn(db, callbacks[-1]["id"])["callback_status"] == "waiting_auth"
    assert subtasks.execution(upstream)["waiting_auth"]
    assert next(item for item in continuations.listing() if item["id"] == plan["id"])["status"] == "failed"
    downstream = add_task(source, status="queued", depends_on=[upstream])
    assert subtasks.claim() is None
    assert "waiting_auth" in subtasks.detail(downstream)["error"]


def test_late_dependency_enqueue_rejects_blocked_delivery(source, monkeypatch):
    upstream = add_task(source)
    subtasks.finish(upstream, 1, "done", blocked_result())
    monkeypatch.setattr(subtasks, "resolve_route", lambda *args, task_mode=None: ("codex", "default", None))
    monkeypatch.setattr(subtasks.codex_catalog, "resolve_effort", lambda *args, **kwargs: "")
    with pytest.raises(HTTPException) as exc:
        subtasks.enqueue_for_message(
            source, "work", "检查下游", depends_on=[upstream], target_provider="codex",
        )
    assert exc.value.status_code == 409 and f"#{upstream}" in exc.value.detail and "blocked" in exc.value.detail


@pytest.mark.parametrize("upstream_state", ["cancelled", "missing"])
def test_claim_omits_none_reason_for_unavailable_dependency(source, upstream_state):
    upstream = add_task(source, status="cancelled") if upstream_state == "cancelled" else 999999
    downstream = add_task(source, status="queued", depends_on=[upstream])
    assert subtasks.claim() is None
    detail = subtasks.detail(downstream)
    assert detail["status"] == "failed"
    assert upstream_state in detail["error"]
    assert "：None" not in detail["error"]


@pytest.mark.parametrize(
    "meta, expected", [
        (None, "done"), ("not-json", "done"), ("[]", "done"),
        (json.dumps({"closeout": {"status": "blocked "}}), "blocked"),
        (json.dumps({"closeout": {"status": "done", "risk": "待验证"}}), "done"),
        (json.dumps({"closeout": {"status": "done", "risk": "验证未通过"}}), "partial"),
        ({"closeout": {"status": "DONE"}}, "done"),
    ],
)
def test_delivery_status_tolerates_legacy_columns_and_dirty_json(meta, expected):
    row = {"status": "done", "result": "完成"}
    if meta is not None:
        row["runner_meta"] = meta
    assert subtasks.delivery_status(row) == expected
    assert subtasks.delivery_status({"result": "完成"}) == "unknown"


def test_dependency_digest_budget_and_metadata_defaults(source):
    tid = add_task(source)
    with storage.database() as db:
        db.execute(
            "UPDATE subtasks SET task_mode='',workdir='/home/example/project',runner_meta=? WHERE id=?",
            (json.dumps({"sandbox": "/home/example/project/private", "closeout": {"risk": "x" * 10000}}), tid),
        )
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
    meta = json.loads(row["runner_meta"])
    digest = subtasks.dependency_digest([row] * 20)
    callback = subtasks.callback_metadata(row, meta, "partial")
    continuation = subtasks.continuation_task_item(row)
    assert len(digest) <= subtasks.DEPENDENCY_DIGEST_LIMIT
    assert "摘要已截断" in digest
    for item in (callback, continuation):
        assert item["task_mode"] == "execute"
        assert item["sandbox"] == "private"
    assert "沙箱（sandbox）：private" in digest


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


def test_execute_prompt_preserves_tiered_testing_on_dispatch_and_followup():
    task = {"title": "交付", "prompt": "按要求施工", "task_mode": "execute"}
    for prompt in (
        runners.build_cli_prompt(task, []),
        runners.build_followup_prompt(task, [], "快进合入"),
    ):
        assert "受影响模块跑定向 pytest、ruff 和 scripts/check_guardrails.py" in prompt
        assert "全量验证留给 CI、发布门禁或用户/仓库明确要求" in prompt
        assert "已通过独立复审且没有新代码改动" in prompt
        assert "快进合入只核对已验证提交" in prompt
        assert "复用该提交的验证证据，不再跑全量测试套件" in prompt
        assert "提交变更或证据不足时重新执行所需验证" in prompt
