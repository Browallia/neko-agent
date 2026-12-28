"""Transactional admission, restart race and recovery contract tests."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from backend import app as web
from backend.agent import decisions, delivery, proposals
from backend.api.events import replay
from backend.core import storage, telemetry
from backend.ops import server_ctl, update_gate
from backend.runtime import continuations, subtasks


def message(db, card=None, steer=None):
    return db.execute(
        """INSERT INTO messages(content,reply,created_at,archived,decision,steer_status)
        VALUES ('请发选项卡','',?,0,?,?)""",
        (subtasks.now(), json.dumps(card) if card else None, steer),
    ).lastrowid


def proposal(**fields):
    return decisions.normalize_decision(
        dict(question="请选择", options=[{"label": "A", "id": "a"}, "B"], **fields)
    )[0]


@pytest.mark.parametrize(
    "bad",
    [
        {"intent": "shell"},
        {"payload": {}},
        {"url": "file:///x"},
        {"resource_key": "repo:../x:main"},
        {"base_ref": "a..b"},
        {"base_ref": "-x"},
        {
            "questions": [
                {
                    "prompt": "ok",
                    "options": [{"label": "go", "action_id": "exec"}, "no"],
                }
            ]
        },
    ],
)
def test_host_contract(batch_a_home, bad):
    with pytest.raises(ValueError):
        proposal(**bad)


def test_outcome_and_repair(batch_a_home, monkeypatch):
    calls = []
    monkeypatch.setattr(
        web.agent.aux_llm, "routes", lambda **kw: [("codex", "default")]
    )

    def repair(*args, **kw):
        calls.append(kw["route"])
        return {"questions": [{"prompt": "哪个？", "options": ["甲", "乙"]}]}

    monkeypatch.setattr(web.agent.aux_llm, "complete", repair)
    monkeypatch.setattr(
        web.agent,
        "run_turn",
        lambda *a, **k: iter(
            [{"finish": {"reply": "请你选择：甲或乙", "tool_calls": []}}]
        ),
    )
    with storage.database() as db:
        mid = message(db)
        turn = storage.fetch_turn(db, mid)
    list(web.generate_events(turn, False, "codex"))
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
        assert (
            turn["turn_outcome"] == "needs_decision"
            and turn["decision"]["questions"][0]["prompt"] == "哪个？"
        )
        assert "proposal_missing" not in telemetry.event_summary(db)
    assert len(calls) == 1 and calls[0][0] == "codex"
    assert proposals.outcome(False, [], False) == "answered"
    assert proposals.from_closeout(
        "<closeout>\nnext_actions: 继续验证；暂停处理\n</closeout>"
    )


@pytest.mark.parametrize(("second", "count"), [("repo:a:main", 1), ("repo:b:main", 2)])
def test_two_concurrent_card_commits(batch_a_home, second, count):
    with storage.database() as db:
        mids = [
            message(db, proposal(resource_key=key)) for key in ("repo:a:main", second)
        ]

    def accept(mid):
        try:
            with storage.database() as db:
                db.execute("BEGIN IMMEDIATE")
                reply = web.DecisionReply(
                    message_id=mid,
                    expected_version=1,
                    mode="option",
                    answers=[{"option_id": "a"}],
                )
                web._commit_decision_reply(
                    db, reply, message(db, steer="queued"), "client"
                )
                return 1
        except HTTPException as e:
            assert (
                e.status_code == 409
                and e.detail["code"] == "RESOURCE_BUSY"
                and e.detail["node"].startswith("chat:")
            )
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(accept, mids)) == count
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM messages WHERE steer_status='queued'"
            ).fetchone()[0]
            == count
        )
        db.execute(
            "UPDATE messages SET steer_status='done' WHERE steer_status='queued'"
        )
        assert not db.execute("SELECT * FROM resource_locks").fetchall()


def test_supersede_and_replay(batch_a_home):
    with storage.database() as db:
        old = message(db, proposal(proposal_id="p", plan_id=1))
        new = message(db)
        for state in ("pending", "approved"):
            db.execute(
                """INSERT INTO approvals(id,scope_type,message_id,adapter,risk_level,category,tool_name,
                action_summary,rule_id,fingerprint,session_key,created_at,expires_at,status)
                VALUES(?,'main_chat',?,'local','L2','x','x','x','x','x','x','now','later',?)""",
                (state, old, state),
            )
    cursor, _ = replay(None)
    assert delivery.deliver(
        new, proposal(proposal_id="q", plan_id=1, supersedes="p"), ""
    )["ok"]
    with storage.database() as db:
        assert storage.fetch_turn(db, old)["decision"]["status"] == "superseded"
        assert (
            db.execute(
                "SELECT count(*) FROM approvals WHERE status='cancelled'"
            ).fetchone()[0]
            == 2
        )
    assert set(replay(cursor)[1]) == {old, new}


def task(db, mid, mode="execute", session=None):
    return db.execute(
        """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
        status,delivery_mode,task_mode,native_session_id) VALUES(?,'a','b','codex','default',?,'running','callback',?,?)""",
        (mid, subtasks.now(), mode, session),
    ).lastrowid


def test_semantic_dedup_and_edges(batch_a_home):
    with storage.database() as db:
        mid = message(db)
        tid = task(db, mid)

    def create(text):
        return continuations.schedule(
            mid,
            continuations.Schedule(
                instruction=text,
                normalized_action="report",
                resource_key="repo:a:main",
                wait_for_subtask_ids=[tid],
            ),
        )["id"]

    with ThreadPoolExecutor(3) as pool:
        ids = set(pool.map(create, ["汇报", "写总结", "汇总一下"]))
    assert len(ids) == 1
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM plan_edges").fetchone()[0] == 1
    assert continuations.cancel(ids.pop())["cancelled_at"]


def test_outbox_atomic_replay_and_recovery(batch_a_home):
    with storage.database() as db:
        mid = message(db)
        tid = task(db, mid)
        row = db.execute(
            "UPDATE subtasks SET status='done',result='ok' WHERE id=? RETURNING *",
            (tid,),
        ).fetchone()
        cb, _ = subtasks._write_callback(db, row, {}, "done", "ok")
        for mode, session in [
            ("review", None),
            ("execute", None),
            ("execute", "native"),
        ]:
            task(db, mid, mode, session)
    subtasks.recover()
    with storage.database() as db:
        assert subtasks._write_callback(db, row, {}, "done", "again")[0] == cb
        assert (
            db.execute(
                "SELECT count(*) FROM delivery_outbox WHERE task_id=?", (tid,)
            ).fetchone()[0]
            == 1
        )
        assert list(
            map(
                tuple,
                db.execute(
                    "SELECT recovery_mode,status FROM subtasks WHERE id>? ORDER BY id",
                    (tid,),
                ),
            )
        ) == [("safe_replay", "queued"), ("unknown", "failed"), ("resume", "queued")]


def test_one_shot_worker_deploy_and_duplicate_window(batch_a_home):
    path = batch_a_home / "runtime"
    with pytest.raises(ValueError):
        update_gate.change_lock(path, "bad", seconds=30, worker=1, proposal="p")
    with storage.database() as db:
        db.execute("INSERT INTO approved_changes VALUES('p',1,unixepoch()+120)")
    update_gate.change_lock(path, "a", seconds=30, worker=1, proposal="p")
    with pytest.raises(ValueError):
        update_gate.change_lock(path, "b", seconds=30)
    update_gate.change_lock(path, "a")
    with pytest.raises(ValueError):
        update_gate.change_lock(path, "c", seconds=30, worker=1, proposal="p")


@pytest.mark.parametrize(
    ("reason", "idle"),
    [("waiting_approval", True), ("dreaming", False), ("chat", False)],
)
def test_checkpoint_faults(batch_a_home, reason, idle):
    path = batch_a_home / "runtime"
    path.mkdir(exist_ok=True)
    state = {"id": "r", "old_pid": 1, "old_started_at": "s"}
    server_ctl.update(path, state, "restart_pending", busy_reasons=[reason])
    assert state["phase"] == "CHANGE_PENDING"
    assert (
        server_ctl.is_idle(
            {"busy_reasons": [reason], "active_subtasks": 0, "active_chat": False}
        )
        == idle
    )
    update_gate.pause_at_checkpoint(path, "r")
    assert update_gate.paused(path)
    server_ctl.cancel_restart(path, {"pid": 1, "started_at": "s"}, "r", "new_chat")
    assert not update_gate.paused(path)
    with pytest.raises(server_ctl.RestartCancelled):
        server_ctl.leave_cancellable_phase(path, state, "stopping")
    server_ctl.reconcile_status(path)
    assert server_ctl.restart_status(path)["phase"] == "IDLE"


def test_different_resources_allow_identical_text(batch_a_home):
    with storage.database() as db:
        mid = message(db)
        tid = task(db, mid)

    def schedule(key, text):
        return continuations.schedule(
            mid,
            continuations.Schedule(
                instruction=text, resource_key=key, wait_for_subtask_ids=[tid]
            ),
        )["id"]

    assert schedule("repo:a:main", "汇报") == schedule(
        "repo:a:main", "换一种措辞汇总进度"
    )
    assert schedule("repo:b:main", "汇报") != schedule("repo:a:main", "汇报")


def test_unverifiable_wake_base_stops_before_model(batch_a_home, monkeypatch):
    with storage.database() as db:
        mid = message(db)
        tid = task(db, mid)
        db.execute("UPDATE subtasks SET status='done' WHERE id=?", (tid,))
    continuations.schedule(
        mid,
        continuations.Schedule(
            instruction="检查",
            wait_for_subtask_ids=[tid],
            normalized_action="verify",
            resource_key="repo:a:main",
            desired_base_sha="0" * 40,
        ),
    )
    pid, turn = continuations.next_turn()
    monkeypatch.setattr(
        web, "generate_events", lambda *args: pytest.fail("unexpected model run")
    )
    [event] = list(web.continuation_reply(turn))
    assert event["decision"]["intent"] == "replan"
    continuations.finish_delivery(pid, turn["id"], turn["_continuation_error"])
    with storage.database() as db:
        assert not db.execute("SELECT * FROM resource_locks").fetchall()


def test_idle_chitchat_does_not_request_proposal(batch_a_home, monkeypatch):
    monkeypatch.setattr(
        web.agent,
        "recover_decision",
        lambda *a, **k: pytest.fail("unexpected proposal repair"),
    )
    monkeypatch.setattr(
        web.agent,
        "run_turn",
        lambda *a, **k: iter(
            [{"finish": {"reply": "你好，今天过得怎么样？", "tool_calls": []}}]
        ),
    )
    with storage.database() as db:
        mid = message(db)
        db.execute("UPDATE messages SET content='你好！' WHERE id=?", (mid,))
        turn = storage.fetch_turn(db, mid)
    list(web.generate_events(turn, False, "codex"))
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
        assert turn["turn_outcome"] == "answered" and not turn.get("decision")


@pytest.mark.parametrize("failure", ["helper_lost", "lease_expired", "new_chat"])
def test_restart_window_always_reopens_chat(batch_a_home, monkeypatch, failure):
    from backend.core import events

    path = batch_a_home / "runtime"
    path.mkdir(exist_ok=True)
    state = {
        "id": "test-window",
        "old_pid": 1,
        "old_started_at": "s",
        "change_lock": True,
    }
    server_ctl.update(path, state, "draining")
    update_gate.change_lock(path, state["id"], seconds=15)
    clock = [100.0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    try:
        assert events.set_draining(state["id"], True, ttl=15, reason="restart")
        if failure == "helper_lost":
            server_ctl.reconcile_status(path)
            assert server_ctl.restart_status(path)["phase"] == "FAILED"
        elif failure == "lease_expired":
            clock[0] += 16
        else:
            server_ctl.cancel_restart(
                path, {"pid": 1, "started_at": "s"}, state["id"], "new_chat"
            )
        assert not events.is_draining()
        with events.activity("chat", start_work=True) as admitted:
            assert admitted
    finally:
        events.set_draining(state["id"], False)
        update_gate.change_lock(path, state["id"])


def test_restart_checkpoint_phase_sequence(batch_a_home):
    path = batch_a_home / "runtime"
    path.mkdir(exist_ok=True)
    state = {"id": "test-change"}
    for status, phase in [
        ("scheduled", "CHANGE_PENDING"),
        ("draining", "CHECKPOINT_WAIT"),
        ("stopping", "SWITCHING"),
        ("verifying", "VERIFYING"),
        ("rolling_back", "ROLLING_BACK"),
        ("rolled_back", "FAILED"),
    ]:
        server_ctl.update(path, state, status)
        assert server_ctl.restart_status(path)["phase"] == phase


@pytest.mark.parametrize("committed", [False, True])
def test_process_loss_around_callback_commit(batch_a_home, committed):
    import os
    import signal
    import subprocess
    import sys

    if not hasattr(signal, "SIGKILL"):
        pytest.skip("requires POSIX abrupt exit")
    with storage.database() as db:
        tid = task(db, message(db))
        db.execute("UPDATE subtasks SET status='done',result='ok' WHERE id=?", (tid,))
    # Only the private child terminates. Crash either before SQLite commit or
    # after commit but before the caller can acknowledge delivery.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, signal, sys
from backend.core import storage
from backend.runtime import subtasks
with storage.database() as db:
    row = db.execute('SELECT * FROM subtasks WHERE id=?', (int(sys.argv[1]),)).fetchone()
    subtasks._write_callback(db, row, {}, 'done', 'ok')
    if sys.argv[2] == 'True':
        db.commit()
    os.kill(os.getpid(), signal.SIGKILL)
""",
            str(tid),
            str(committed),
        ],
        env={**os.environ, "PERSONAL_AGENT_HOME": str(batch_a_home)},
        timeout=30,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert bool(row["result_message_id"]) == committed
        mid, _ = subtasks._write_callback(db, row, {}, "done", "ok")
        assert [
            tuple(r)
            for r in db.execute(
                "SELECT id FROM messages WHERE callback_subtask_id=?", (tid,)
            )
        ] == [(mid,)]
        assert [
            tuple(r)
            for r in db.execute(
                "SELECT status,message_id FROM delivery_outbox WHERE task_id=?", (tid,)
            )
        ] == [("emitted", mid)]


def test_restart_grant_http_and_checkpoint(batch_a_client, batch_a_home, monkeypatch):
    import asyncio

    from backend.api import updates
    from backend.runtime import resource_locks

    monkeypatch.setattr(updates, "readonly", lambda: False)
    monkeypatch.setitem(
        web.app.state._state, "server_launch", {"policy": ("standalone",)}
    )
    monkeypatch.setitem(web.app.state._state, "authorize_update", lambda request: True)
    monkeypatch.setitem(
        web.app.state._state, "authorize_restart", lambda request, **kw: True
    )
    card = decisions.normalize_decision(
        dict(
            question="Restart?",
            proposal_id="restart-one",
            intent="restart",
            resource_key="deploy:neko-agent",
            options=[dict(id="ok", label="Yes", action_id="confirm"), "No"],
        )
    )[0]
    with storage.database() as db:
        mid = message(db, card)
        reply = message(db, steer="queued")
        web._commit_decision_reply(
            db,
            web.DecisionReply(
                message_id=mid,
                expected_version=1,
                mode="option",
                answers=[{"option_id": "ok"}],
            ),
            reply,
            "client",
        )
        tid = task(db, reply)
        repo = resource_locks.repo_key(batch_a_home, "main")
        assert not resource_locks.acquire(db, f"task:{tid}", repo)

    async def verify():
        async with batch_a_client() as client:
            url = f"/api/system/restart/grant?task_id={tid}&proposal_id=restart-one"
            assert (await client.post(url)).status_code == 201
            assert (await client.post(url)).status_code == 409

    asyncio.run(verify())
    path = batch_a_home / "runtime"
    path.mkdir(exist_ok=True)
    update_gate.change_lock(
        path, "check", pending=True, seconds=60, worker=tid, proposal="restart-one"
    )
    with storage.database() as db:
        db.execute("UPDATE messages SET steer_status='merged' WHERE id=?", (reply,))
        db.execute("UPDATE subtasks SET status='done' WHERE id=?", (tid,))
    update_gate.change_lock(path, "check", repo=batch_a_home, seconds=60)
    state = dict(id="check", old_pid=1, old_started_at="a", change_lock=True)
    server_ctl.update(path, state, "draining")
    server_ctl.cancel_restart(path, dict(pid=1, started_at="a"), "check")
    with storage.database() as db:
        assert not db.execute("SELECT * FROM resource_locks").fetchall()


def test_unknown_settles_inbox_and_retry_clears_fence(batch_a_home, monkeypatch):
    notified = []
    monkeypatch.setattr(
        subtasks,
        "notify_terminal_plugin_hooks",
        lambda db, row, *a, **kw: notified.append(row["id"]),
    )
    with storage.database() as db:
        tid = task(db, message(db))
        db.execute(
            """INSERT INTO subtask_messages(subtask_id,turn_seq,role,source,mode,content,status,created_at)
                      VALUES(?,1,'user','main_chat','queue','hello','processing',CURRENT_TIMESTAMP)""",
            (tid,),
        )
    subtasks.recover()
    assert notified == [tid]
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT status FROM subtask_messages WHERE subtask_id=?", (tid,)
            ).fetchone()[0]
            == "failed"
        )
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert row["recovery_mode"] == "unknown"
        subtasks._queue_retry(db, row, row["target_provider"], row["target_model"])
        assert (
            db.execute(
                "SELECT recovery_mode FROM subtasks WHERE id=?", (tid,)
            ).fetchone()[0]
            is None
        )
