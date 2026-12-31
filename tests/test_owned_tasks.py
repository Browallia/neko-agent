import asyncio
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException

from backend.core import storage
from backend.runtime import (
    budget_guard,
    continuations,
    owned_tasks,
    runners,
    step_summary,
    subtask_workspaces,
    subtasks,
)
from backend.version import DB_SCHEMA_VERSION

A = "neko-plugin-dev-projects/a"
B = "neko-plugin-dev-projects/b"


@pytest.fixture(autouse=True)
def home(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)


def dispatch(key, owner=A, **args):
    return owned_tasks.dispatch(owner, key, {"target_provider": "ollama", "prompt": key, **args})["id"]


def wait_for(*ids, owner=A, key="wait", mode="all_done"):
    return owned_tasks.invoke(owner, key, "schedule_continuation", {
        "wait_for_subtask_ids": list(ids), "instruction": "核对检查结果", "trigger_mode": mode,
    })["plan"]


def outbox():
    with storage.database() as db:
        return [dict(row) for row in db.execute("SELECT * FROM owned_outbox ORDER BY id")]


def assert_no_chat():
    continuations.recover()
    assert not continuations.has_ready()
    assert not continuations.listing()
    assert continuations.next_turn() is None
    with storage.database() as db:
        assert not db.execute("SELECT 1 FROM messages").fetchone()
        assert not db.execute("SELECT 1 FROM friction_signals").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.real_storage_init
@pytest.mark.parametrize("previous_schema", [2, 3])
def test_upgrade_preserves_every_column_index_and_both_directions_of_foreign_keys(previous_schema):
    with storage.database() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name='subtasks'").fetchone()[0]
        ddl = ddl.replace("CREATE TABLE subtasks", "CREATE TABLE v2", 1)
        ddl = ddl.replace("message_id INTEGER REFERENCES", "message_id INTEGER NOT NULL REFERENCES", 1)
        ddl = ddl.replace("owner TEXT NOT NULL DEFAULT 'main',", "").replace("dispatch_key TEXT,", "")
        db.execute(ddl)
        db.execute("DROP TABLE subtasks")
        db.execute("ALTER TABLE v2 RENAME TO subtasks")
        db.execute("ALTER TABLE subtasks ADD COLUMN legacy TEXT DEFAULT 'preserved'")
        db.execute("CREATE INDEX legacy_partial ON subtasks(task_kind,legacy) WHERE local_analysis=1")
        db.execute(f"PRAGMA user_version={previous_schema}")
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('旧消息','回复','old',0)").lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,anchor_message_id,result_message_id,title,prompt,
               target_provider,target_model,created_at,attempt,local_analysis,runner_meta,
               quota_fallback_from,pipeline_key,native_session_id,retry_context,report_path)
               VALUES(?,?,?,'先前任务','旧要求','ollama','offline','old',4,1,'{}',
                      'codex','subtask:1','旧会话','{}','原报告')""", (mid, mid, mid),
        ).lastrowid
        db.execute("UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, mid))
        db.execute("INSERT INTO subtask_context VALUES(?, '[]')", (tid,))
        db.execute("INSERT INTO subtask_events(subtask_id,attempt,status,created_at) VALUES(?,4,'queued','old')", (tid,))
        old = dict(db.execute("SELECT * FROM subtasks").fetchone())
        fks = [tuple(r) for r in db.execute("PRAGMA foreign_key_list(subtasks)")]
    assert storage.schema_version() == previous_schema
    for _ in range(2):
        storage.init()
        assert storage.schema_version() == DB_SCHEMA_VERSION == 5
        with storage.database() as db:
            assert dict(db.execute("SELECT * FROM subtasks").fetchone()) == {
                **old, "owner": "main", "dispatch_key": None,
            }
            assert [tuple(r) for r in db.execute("PRAGMA foreign_key_list(subtasks)")] == fks
            assert db.execute("SELECT messages FROM subtask_context WHERE subtask_id=?", (tid,)).fetchone()[0] == "[]"
            assert db.execute("SELECT callback_subtask_id FROM messages").fetchone()[0] == tid
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert {"legacy_partial", "subtask_queue", "subtask_by_msg", "subtask_by_anchor",
                    "subtask_dispatch", "subtask_owner"} <= {r["name"] for r in db.execute("PRAGMA index_list(subtasks)")}
    assert subtasks.detail(dispatch("升级后"))["message_id"] is None


def test_idle_pump_is_read_only_and_dispatch_checks_arguments():
    other = "example-notebook/note"
    task = dispatch("first", other)
    with pytest.raises(ValueError, match="其他操作"):
        dispatch("first", other, title="changed")
    with pytest.raises(ValueError, match="其他操作"):
        owned_tasks.invoke(other, "first", "cancel_subtask", {"subtask_id": task})
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        assert owned_tasks._claim("example-notebook") is None
    subtasks.cancel(task)
    assert owned_tasks._claim("different-plugin") is None
    assert owned_tasks._claim("example-notebook")[0]["owner"] == other


@pytest.mark.real_storage_init
def test_response_retention_does_not_enable_replay():
    task = dispatch("dispatch")
    args = {"subtask_id": task}
    owned_tasks.invoke(A, "cancel", "cancel_subtask", args)
    with storage.database() as db:
        db.execute("UPDATE owned_calls SET created_at=1")
        db.execute("UPDATE owned_outbox SET status='done', updated_at='2000-01-01'")
    storage.init()
    assert not outbox()
    assert dispatch("dispatch") == task
    with pytest.raises(ValueError, match="过期"):
        owned_tasks.invoke(A, "cancel", "cancel_subtask", args)


def test_parallel_dispatch_and_nullable_event_projections(monkeypatch):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(dispatch, ["同一请求"] * 4))
    assert len(set(ids)) == 1
    tid = ids[0]
    other = dispatch("同一请求", B)
    assert other != tid
    monkeypatch.delenv("OLLAMA_FAST_MODEL")
    assert dispatch("同一请求") == tid
    assert [t["id"] for t in owned_tasks.list_tasks(A)] == [tid]
    assert [t["id"] for t in owned_tasks.list_tasks(B)] == [other]
    items = subtasks.listing(None, 10, include_result_turn=True)["items"]
    changes = subtasks.changes(0)
    assert len(items) == len(changes) == 2
    assert all(t["turn"] is None for t in changes)
    for task in [*items, *changes, subtasks.detail(tid), subtasks.execution(tid)]:
        assert task["message_id"] is None and task["owner"] in (A, B)
        assert "dispatch_key" not in task
    assert_no_chat()


def test_task_cards_are_compact_redacted_and_do_not_include_execution_material():
    tid = dispatch("只交给执行器的指令", title="核对文档")
    task = subtasks.claim()
    with storage.database() as db:
        db.execute(
            """UPDATE subtasks SET native_session_id='私有会话', retry_context=?,
               progress=? WHERE id=?""",
            (json.dumps({"previous_models": ["私有交接"]}),
             "检查 https://example.invalid/?token=private-test-value " + "进展" * 300, tid),
        )
    card, = owned_tasks.list_tasks(A)
    assert card["owner"] == A and card["message_id"] is None
    assert card["progress"].startswith("检查 ") and len(card["progress"]) <= 200
    assert "private-test-value" not in card["progress"]
    result = "任务完整报告" * 1000
    subtasks.finish(tid, task["attempt"], "done", result)
    card, = owned_tasks.list_tasks(A)
    assert card["title"] == "核对文档" and card["delivery_status"] == "done"
    assert card == owned_tasks.invoke(A, "查列表", "list_subtasks", {})["subtasks"][0]
    assert not card.keys() & {
        "prompt", "result", "error", "runner_meta", "retry_context", "model_fallback",
        "native_session_id", "dispatch_key", "report_path", "workdir", "pipeline_key",
    }
    encoded = json.dumps(card, ensure_ascii=False)
    for private in ("只交给执行器的指令", "任务完整报告", "私有会话", "私有交接"):
        assert private not in encoded
    assert len(encoded) < 1000
    detail = owned_tasks.invoke(A, "读结果", "get_subtask_result", {"subtask_id": tid})
    assert detail["subtask"]["result"] == result
    assert_no_chat()


def test_task_card_keeps_only_forge_workspace_coordinates(tmp_path):
    repo = tmp_path.resolve() / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "base"],
        cwd=repo, check=True,
    )
    tid = dispatch("工作树", workdir=str(repo), task_kind="code")
    task = subtasks.claim()
    binding = subtask_workspaces.activate(task, subtasks.event)
    (Path(binding["path"]) / "private.txt").write_text("任务材料")
    subtasks.finish(tid, 1, "done", "完成", workspace_snapshot=subtask_workspaces.capture(binding))
    card, = owned_tasks.list_tasks(A)
    # Pytest's temp root can itself be inside a redacted user directory.
    assert card["workspace"] == {
        k: step_summary.redact_sensitive(binding[k]) for k in ("repo", "path", "branch")
    }
    assert card["owner"] == A and binding["owner"] not in json.dumps(card)
    assert "private.txt" not in json.dumps(card)


def test_task_card_execution_state_wins_over_previous_attempt():
    tid = dispatch("等待登录")
    task = subtasks.claim()
    subtasks.finish(tid, task["attempt"], "done", "请先登录。")
    card, = owned_tasks.list_tasks(A)
    assert card["status"] == card["execution_status"] == "done"
    assert card["delivery_status"] == "waiting_auth" and "result" not in card
    owned_tasks.invoke(A, "继续", "send_subtask_message", {"subtask_id": tid, "message": "继续"})

    def check(status):
        item, = owned_tasks.list_tasks(A)
        assert item["owner"] == A and item["attempt"] == 2
        assert item["status"] == item["execution_status"] == item["delivery_status"] == status
        return item

    check("queued")
    assert subtasks.claim()["id"] == tid
    check("running")
    subtasks.enter_waiting_approval(tid, 2, "approval", "私有审批材料")
    try:
        assert check("waiting_approval")["progress"] == "等待安全确认"
    finally:
        subtasks.exit_waiting_approval(tid, 2, "approval", "approved", "已确认")
    check("running")
    subtasks.cancel(tid)
    check("cancelled")
    assert_no_chat()


@pytest.mark.parametrize("mode", ["execute", "research", "review", "design"])
def test_owned_worker_contract_is_shared_by_cli_api_and_fresh_followup(mode):
    tid = dispatch("核实范围", task_mode=mode)
    with storage.database() as db:
        task = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
        messages = subtasks.task_messages(db, task)
    cli = runners.build_cli_prompt(task, messages)
    followup = runners.build_followup_prompt(task, [], "继续")
    for text in [messages[0]["content"], cli, followup]:
        assert text.count("<closeout>\nstatus:") == 1
        assert "blocker_kind:" in text and "answer:" in text and "verified:" in text
        assert "Executive summary" not in text and "以 Neko 的口吻" not in text
        assert ("只读" in text) == (mode != "execute")
        assert text.count(runners.task_mode_contract(mode)) == 1
    assert "核实范围" in followup and "继续" in followup
    assert "Executive summary" in runners.build_cli_prompt({**task, "owner": "main"}, [])


def test_owned_resume_with_no_completed_reply_keeps_assignment_and_user_limits():
    task = dict(owner=A, title="核查", prompt="核对本地变更", task_mode="review",
                native_session_id="started", _followup_prompt="继续")
    prompt, _, _ = runners._native_worker_prompt(task, [])
    assert "核对本地变更" in prompt and "继续" in prompt and runners.task_mode_contract("review") in prompt
    task["_history_messages"] = [
        {"role": "assistant", "content": "结果" * 400 + "旧结果结尾"},
        {"role": "user", "content": "范围" * 400 + "不要提交"},
    ]
    prompt, fallback, _ = runners._native_worker_prompt(task, [])
    assert prompt == "继续"
    assert "不要提交" in fallback and "旧结果结尾" not in fallback


def test_owned_followup_restores_scope_once_on_fresh_session(monkeypatch):
    original = "不要向远端提交"
    assignment = "核实本地差异"
    extra = "补充复现步骤"
    task = owned_tasks.dispatch(A, "test", {
        "target_provider": "ollama", "title": "核查", "prompt": assignment, "task_mode": "review",
    }, instruction=original)
    seen = []

    async def run(current, context, *args, **kwargs):
        prompt, fallback, _ = runners._native_worker_prompt(current, context)
        seen.append((prompt, fallback, context))
        return runners.RunnerResult(
            text="找到一处冲突\n<closeout>\nstatus: done\nblocker_kind: none\nanswer: 找到一处冲突\n</closeout>"
        )

    monkeypatch.setattr(runners, "run_subtask", run)
    asyncio.run(subtasks.execute(subtasks.claim()))
    with storage.database() as db:
        db.execute("UPDATE subtasks SET native_session_id='prior' WHERE id=?", (task["id"],))
    owned_tasks.invoke(A, "more", "send_subtask_message", {"subtask_id": task["id"], "message": extra})
    asyncio.run(subtasks.execute(subtasks.claim()))
    first, resumed = seen
    assert resumed[0] == extra
    def contents(messages):
        return "\n".join(message["content"] for message in messages)

    for text in (first[0], resumed[1], contents(first[2]), contents(resumed[2])):
        assert text.count(original) == text.count(assignment) == 1
        assert runners.task_mode_contract("review") in text
    assert resumed[1].count(extra) == 1 and resumed[2][-1]["content"] == extra
    assert owned_tasks.list_tasks(A)[0]["delivery_status"] == "done"


def test_context_missing_snapshot_and_mutual_authorization():
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('私人记录','答复','old',0)").lastrowid
        local = subtasks.enqueue_local_analysis(db, ("ollama", "offline"), "隔离分析", "隔离证据")
    main = subtasks.enqueue_for_message(mid, None, "个人任务", target_provider="ollama")
    assert main["owner"] == "main"
    tid = dispatch("项目材料")
    another = dispatch("其他项目", B)
    with storage.database() as db:
        task = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
        snapshot = subtasks.task_messages(db, task)
        assert len(snapshot) == 2 and snapshot[-1] == {"role": "user", "content": "项目材料"}
        db.execute("DELETE FROM subtask_context WHERE subtask_id=?", (tid,))
        assert subtasks.task_messages(db, task) == snapshot
        personal = storage.context_messages(db, "system", "问题", None)
        assert not any(t in str(personal) for t in ("项目材料", "其他项目", "隔离证据"))
        assert not subtasks.dependency_delivery_rows(db, [tid, local])
    for bad in (main["id"], local, another):
        with pytest.raises(HTTPException):
            dispatch("跨来源", depends_on=[bad])
        with pytest.raises(HTTPException):
            wait_for(tid, bad)
        for name in ("get_subtask_result", "send_subtask_message", "cancel_subtask", "retry_subtask"):
            with pytest.raises(HTTPException) as exc:
                owned_tasks.invoke(A, "非法", name, {"subtask_id": bad, "message": "越权"})
            assert exc.value.status_code == 404
    for bad in (tid, local):
        with pytest.raises(ValueError):
            continuations.schedule(mid, continuations.Schedule(wait_for_subtask_ids=[bad], instruction="继续"))
        with pytest.raises(HTTPException):
            subtasks.enqueue_for_message(mid, None, "不应执行", target_provider="ollama", depends_on=[bad])
    with pytest.raises(HTTPException):
        subtasks.send_message(tid, "来自个人", anchor_message_id=mid)
    with pytest.raises(HTTPException):
        subtasks.retry_for_turn(tid, mid)
    with pytest.raises(ValueError):
        owned_tasks.invoke(A, "forged", "dispatch_subtask", {"prompt": "项目", "owner": B})
    for owner in ("main", "../a", A + "/b", A + ".."):
        with pytest.raises(PermissionError):
            dispatch("无效来源", owner)
    assert not outbox()


@pytest.mark.real_storage_init
def test_wait_combines_concurrent_results_once_and_survives_restart():
    a, b = dispatch("第一项"), dispatch("第二项")
    assert wait_for(b, a, a) == wait_for(b, a, a)
    assert [subtasks.claim()["id"] for _ in range(2)] == [a, b]
    subtasks.finish(a, 1, "done", "甲完成")
    assert owned_tasks._claim() is None
    storage.init()
    subtasks.recover()
    assert subtasks.claim()["attempt"] == 2
    subtasks.finish(b, 1, "done", "过期结果")
    assert owned_tasks._claim() is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: subtasks.finish(b, 2, "done", "乙完成"), range(2)))
    claim, payload = owned_tasks._claim()
    assert claim["owner"] == A and payload["kind"] == "continuation"
    assert payload["instruction"] == "核对检查结果"
    assert payload["items"] == [
        {"id": a, "attempt": 1, "status": "done"}, {"id": b, "attempt": 2, "status": "done"},
    ]
    assert "甲完成" in payload["summary"] and "乙完成" in payload["summary"]
    assert len(outbox()) == 1
    assert_no_chat()


def test_rollback_if_outbox_write_fails():
    tid = dispatch("必须共同提交")
    subtasks.claim()
    with storage.database() as db:
        db.execute("""CREATE TRIGGER reject_delivery BEFORE INSERT ON owned_outbox
                      BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="rollback"):
        subtasks.finish(tid, 1, "done", "结果")
    assert subtasks.detail(tid)["status"] == "running"
    assert not outbox()
    assert_no_chat()


@pytest.mark.real_storage_init
def test_expired_lease_replay_ack_fencing_and_archival():
    tid = dispatch("重投")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "完成")
    first, body = owned_tasks._claim()
    assert str(UUID(body["delivery_id"])) == first["delivery_id"]
    assert owned_tasks._claim() is None
    storage.init()
    for status in ("failed", "queued", "running", "archived"):
        with storage.database() as db:
            db.execute("UPDATE owned_outbox SET next_at=0")
        row, replay = owned_tasks._claim()
        assert body == replay and row["owner"] == A
        owned_tasks._ack(first, {"accepted": True, "status": "done"})
        owned_tasks._ack(row, {"accepted": status != "failed", "status": status})
        assert outbox()[0]["status"] == ("ready" if status == "failed" else status)
    with storage.database() as db:
        db.execute("UPDATE owned_outbox SET next_at=0")
    assert owned_tasks._claim() is None
    assert_no_chat()


def test_claim_rechecks_owner_and_ignores_expired_ack():
    tid = dispatch("重新核对归属")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "仅限原项目")
    row, _ = owned_tasks._claim()
    with storage.database() as db:
        db.execute("UPDATE owned_outbox SET next_at=0")
    owned_tasks._ack(row, {"accepted": True, "status": "done"})
    assert outbox()[0]["status"] == "ready"
    with storage.database() as db:
        db.execute("UPDATE owned_outbox SET owner=?", (B,))
    assert owned_tasks._claim() is None
    assert outbox()[0]["status"] == "expired"
    assert_no_chat()


@pytest.mark.parametrize("queued_before_retry", [False, True])
def test_retry_after_failure_invalidates_old_delivery_and_keeps_owner(queued_before_retry):
    tid = dispatch("重试")
    subtasks.claim()
    subtasks.finish(tid, 1, "failed", error="失败", auto_fallback=False)
    previous = outbox()[0]["delivery_id"]
    if queued_before_retry:
        first, _ = owned_tasks._claim()
        owned_tasks._ack(first, {"accepted": True, "status": "queued"})
    assert not owned_tasks.result_seen(A, previous)
    args = {"subtask_id": tid, "fresh": True}
    queued = owned_tasks.invoke(A, "再试", "retry_subtask", args)
    assert owned_tasks.invoke(A, "再试", "retry_subtask", args) == queued
    assert queued["attempt"] == 2 and owned_tasks._claim() is None
    assert outbox()[0]["status"] == "expired"
    task = subtasks.claim()
    assert task["owner"] == A and task["message_id"] is task["anchor_message_id"] is None
    subtasks.finish(tid, 2, "done", "完成")
    claim, payload = owned_tasks._claim()
    assert claim["owner"] == A and payload["items"][0]["attempt"] == 2
    assert owned_tasks.result_seen(A, previous)
    assert not owned_tasks.result_seen(B, previous)
    assert not owned_tasks.result_seen(A, payload["delivery_id"])
    owned_tasks._ack(claim, {"accepted": True, "status": "done"})
    assert_no_chat()


def test_blocked_budget_no_chat_and_cancellation():
    tid = dispatch("额度暂停")
    wait_for(tid)
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        budget_guard.pause_task(db, row, budget_guard.LimitHit("daily", "today", "runs", 1, 1))
        assert not db.execute("SELECT 1 FROM budget_pauses").fetchone()
    card, = owned_tasks.list_tasks(A)
    assert card["status"] == card["execution_status"] == card["delivery_status"] == "paused_budget"
    assert card["progress"] == "已达到 Token 消耗保护上限"
    claim, body = owned_tasks._claim()
    assert body["kind"] == "blocked" and "instruction" not in body
    owned_tasks._ack(claim, {"accepted": True, "status": "done"})
    owned_tasks.invoke(A, "取消", "cancel_subtask", {"subtask_id": tid})
    assert owned_tasks._claim()[1]["items"][0]["status"] == "cancelled"
    assert_no_chat()


def test_recover_approval_failure_and_cancel_wait():
    tid = dispatch("待确认")
    task = subtasks.claim()
    subtasks.enter_waiting_approval(task["id"], 1, "approval", "确认操作")
    wait_for(tid, mode="all_succeeded")
    subtasks.recover()
    subtasks.recover()
    row, body = owned_tasks._claim()
    assert body["kind"] == "blocked" and "instruction" not in body
    owned_tasks._ack(row, {"accepted": True, "status": "failed"})
    assert len(outbox()) == 1 and outbox()[0]["status"] == "failed"
    a, b = dispatch("甲"), dispatch("乙")
    plan = wait_for(a, b, key="另一个计划")
    subtasks.claim()
    subtasks.finish(a, 1, "done", "早完成")
    with pytest.raises(HTTPException):
        owned_tasks.invoke(B, "取消", "cancel_continuation", {"plan_id": plan["id"]})
    owned_tasks.invoke(A, "取消", "cancel_continuation", {"plan_id": plan["id"]})
    assert owned_tasks._claim()[1]["kind"] == "task"
    assert_no_chat()


def test_dependency_failure_cancellation_and_followup_idempotence():
    a = dispatch("预检")
    b = dispatch("执行", depends_on=[a])
    wait_for(a, b, mode="all_succeeded")
    args = {"subtask_id": a, "message": "请补充说明"}
    sent = owned_tasks.invoke(A, "补充", "send_subtask_message", args)
    assert owned_tasks.invoke(A, "补充", "send_subtask_message", args) == sent
    assert len(subtasks.execution(a)["messages"]) == 2
    subtasks.cancel(a)
    assert subtasks.claim() is None
    assert subtasks.detail(b)["status"] == "failed"
    _, body = owned_tasks._claim()
    assert body["kind"] == "blocked" and [i["status"] for i in body["items"]] == ["cancelled", "failed"]
    assert len(outbox()) == 1
    assert_no_chat()


def test_late_wait_takes_unclaimed_receipt():
    tid = dispatch("先结束")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "核对完毕")
    wait_for(tid)
    row, body = owned_tasks._claim()
    assert body["kind"] == "continuation"
    assert owned_tasks._claim() is None
    owned_tasks._ack(row, {"accepted": True, "status": "done"})
    with pytest.raises(ValueError):
        wait_for(tid, key="防止重复唤醒")
    assert_no_chat()


def test_pipeline_context_and_single_delivery():
    upstream = dispatch("上游")
    downstream = dispatch("下游", depends_on=[upstream], dependency_mode="pipeline")
    assert subtasks.claim()["id"] == upstream
    subtasks.finish(upstream, 1, "done", "上游核对依据")
    assert outbox()[0]["status"] == "held" and owned_tasks._claim() is None
    task = subtasks.claim()
    assert task["id"] == downstream
    with storage.database() as db:
        assert "上游核对依据" in subtasks.task_messages(db, task)[0]["content"]
    subtasks.finish(downstream, 1, "done", "下游完成")
    row, payload = owned_tasks._claim()
    assert {item["id"] for item in payload["items"]} == {upstream, downstream}
    assert "上游核对依据" in payload["summary"] and "下游完成" in payload["summary"]
    owned_tasks._ack(row, {"accepted": True, "status": "done"})
    assert owned_tasks._claim() is None
    assert_no_chat()


def test_blocked_closeout_not_verification_evidence_and_no_instruction():
    request = {"prompt": "核实权限", "target_provider": "ollama"}
    task = owned_tasks.invoke(A, "派发", "dispatch_subtask", request)
    tid = task["subtask_id"]
    assert task["ok"] and owned_tasks.invoke(A, "派发", "dispatch_subtask", request) == task
    wait_for(tid)
    assert owned_tasks.invoke(A, "查询", "list_continuations", {})["plans"][0]["status"] == "pending"
    assert not owned_tasks.invoke(B, "查询", "list_continuations", {})["plans"]
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "缺少权限\n<closeout>\nstatus: blocked\nblocker_kind: human_gate\n"
                                   "answer: 缺少权限\nrisk: 需要授权\n</closeout>")
    task = owned_tasks.invoke(A, "结果", "get_subtask_result", {"subtask_id": tid})["subtask"]
    assert task["status"] == "blocked" and task["execution_status"] == "done"
    card, = owned_tasks.list_tasks(A)
    assert card["status"] == card["execution_status"] == "done"
    assert card["delivery_status"] == "blocked"
    assert "native_session_id" not in task
    row, body = owned_tasks._claim()
    assert body["kind"] == "blocked" and "instruction" not in body
    owned_tasks._ack(row, {"accepted": True, "status": "done"})
    assert owned_tasks.invoke(A, "进展", "list_continuations", {})["plans"][0]["status"] == "done"
    assert_no_chat()


def test_local_analysis_budget_never_posts_a_decision():
    with storage.database() as db:
        tid = subtasks.enqueue_local_analysis(db, ("ollama", "offline"), "本机", "仅此分析")
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        budget_guard.pause_task(db, task, budget_guard.LimitHit("daily", "today", "runs", 1, 1))
        assert [tuple(r) for r in db.execute("SELECT system_record,decision FROM messages")] == [(1, None)]
    assert subtasks.detail(tid)["status"] == "failed"
    assert not outbox() and not owned_tasks.list_tasks(A)


def test_pump_unavailable_recipient_does_not_ack_or_fallback():
    tid = dispatch("只能回到原项目")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "核对完毕")

    async def run():
        seen = []
        attempted = asyncio.Event()

        async def unavailable(owner, payload):
            seen.append((owner, payload))
            attempted.set()
            raise ConnectionError

        worker = asyncio.create_task(owned_tasks.pump(unavailable, A.split("/")[0]))
        try:
            await asyncio.wait_for(attempted.wait(), 4)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        assert seen == [(A, json.loads(outbox()[0]["payload"]))]

    asyncio.run(run())
    assert outbox()[0]["status"] == "ready"
    assert_no_chat()


def test_completed_worker_retires_pending_approval_before_late_click():
    from backend.safety.broker import get_approval_broker
    from backend.safety.policy import SafetyContext, get_policy_engine

    tid = dispatch("审批后任务已结束")
    task = subtasks.claim()
    broker = get_approval_broker()
    ctx = SafetyContext(scope_type="subtask", subtask_id=tid, subtask_attempt=task["attempt"],
                        session_key=f"subtask:{tid}")
    decision = get_policy_engine().evaluate("mcp_external_send", {}, source="mcp", risk_hint="L2")
    approval = broker._create_pending_record(ctx, "mcp_external_send", decision, 600)
    subtasks.finish(tid, task["attempt"], "done", result="已自行核对")
    assert broker.get_approval(approval["id"])["status"] == "cancelled"
    assert not broker.list_approvals(status="pending", subtask_id=tid)
    with pytest.raises(ValueError, match="已结束"):
        broker._create_pending_record(ctx, "mcp_external_send", decision, 600)


def test_legacy_read_marker_does_not_acknowledge_pending_receipt():
    tid = dispatch("升级时仍在等待投递")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "完成")
    row, payload = owned_tasks._claim()
    delivery = payload["delivery_id"]
    with storage.database() as db:
        db.execute("""INSERT INTO owned_calls(owner,request_id,fingerprint,response,created_at)
                      VALUES (?,?,'result','1',strftime('%s','now'))""", (A, "seen:" + delivery))
    assert not owned_tasks.result_seen(A, delivery)
    owned_tasks._ack(row, {"accepted": True, "status": "done"})
    assert owned_tasks.result_seen(A, delivery)
    assert not owned_tasks.result_seen(B, delivery)


def test_superseded_blocked_receipt_is_retired():
    tid = dispatch("等待权限")
    subtasks.claim()
    subtasks.finish(tid, 1, "done", "等待授权\n<closeout>\nstatus: blocked\nblocker_kind: human_gate\n"
                    "answer: 等待授权\n</closeout>")
    row, body = owned_tasks._claim()
    assert body["kind"] == "blocked"
    owned_tasks._ack(row, {"accepted": True, "status": "queued"})
    assert not owned_tasks.result_seen(A, body["delivery_id"])
    with storage.database() as db:
        owned_tasks.on_requeue(db, dict(owner=A, id=tid, attempt=2))
    assert owned_tasks.result_seen(A, body["delivery_id"])
