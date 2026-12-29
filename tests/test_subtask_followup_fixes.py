"""Regression tests for subtask follow-up output preservation, redaction, timeline ordering, and callback delivery."""

import asyncio
import json
import sys
import uuid

from fastapi.testclient import TestClient

from backend import app as web
from backend.core import config, delivery_gate, events, storage
from backend.plugins.sdk import NotificationMessage
from backend.runtime import adapters, step_summary, subtasks


def _init_env(monkeypatch, tmp_path, *, token: str = "followup-fix-token"):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "TOKEN", token)
    storage.init()
    return root


def test_drawer_resume_refreshes_briefing_after_commit(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    with storage.database() as db:
        stamp = subtasks.now()
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES ('work','',?,0)", (stamp,),
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status)
               VALUES (?,'Work','Start','codex','test',?,'failed')""", (mid, stamp),
        ).lastrowid
    notice = delivery_gate.from_channel(NotificationMessage("Failed", ""), event="subtask.failed",
                                        data={"subtask_id": tid, "attempt": 1})
    seen = []

    def publish(kind, _subject=None):
        if kind == "briefing":
            with storage.database() as db:
                seen.append(tuple(db.execute("SELECT status,attempt FROM subtasks WHERE id=?", (tid,)).fetchone()))
                assert delivery_gate._stale(db, "subtask", tid, event_type=notice.event_type,
                                            subject_attempt=notice.subject_attempt)

    monkeypatch.setattr(events, "publish", publish)
    assert subtasks.send_message(tid, "Try again", source="drawer")["action"] == "resumed"
    assert seen == [("queued", 2)]


# ---------------------------------------------------------------------------
# 1. [P0] Redaction: Markdown links, local paths, Git SHAs, real secrets
# ---------------------------------------------------------------------------


def test_redaction_preserves_markdown_links_and_git_sha_while_masking_secrets():
    sha40 = "3e7b508f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"
    sha64 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    ident = "test_callback_keeps_long_artifact_details_in_full_report"
    workdir = "/Users/alice/projects/my-app"

    md = (
        f"参考 [插件页面]({workdir}/frontend/src/plugin.tsx) 与 "
        f"[外部文档](/home/bob/notes/guide.md) 以及 "
        f"[API](https://example.com/v1/docs?token=supersecret99&page=2) 和 "
        f"[Wiki](https://en.wikipedia.org/wiki/Foo_(bar))。\n"
        f"提交 `{sha40}` / 校验 `{sha64}` / 标识 `{ident}`。\n"
        f"密钥 sk-live-1234567890abcdef / 随机串 aB3dE9fG2hJ5kL8mN1pQ4rS7tU0vW3xY6zA9bC2dE / "
        f"验证码 839201 / 手机 13812345678 / 邮箱 ops@example.com"
    )

    out_safe = subtasks.safe_detail(md, workdir)
    out_step = step_summary.redact_sensitive(md, workdir)
    assert out_safe == out_step

    # Markdown links stay syntactically intact; usernames/home roots are removed
    assert "[插件页面](frontend/src/plugin.tsx)" in out_safe
    assert "[外部文档](~/notes/guide.md)" in out_safe
    assert "[API](https://example.com/v1/docs?token=[已隐藏]&page=2)" in out_safe
    assert "[Wiki](https://en.wikipedia.org/wiki/Foo_(bar))" in out_safe
    assert "alice" not in out_safe
    assert "bob" not in out_safe
    assert "[插件页面]([已隐藏]" not in out_safe

    # Git SHAs & normal identifiers survive intact
    assert sha40 in out_safe
    assert sha64 in out_safe
    assert ident in out_safe

    # Real secrets & PII are redacted
    assert "supersecret99" not in out_safe
    assert "sk-live-1234567890abcdef" not in out_safe
    assert "aB3dE9fG2hJ5kL8mN1pQ4rS7tU0vW3xY6zA9bC2dE" not in out_safe
    assert "839201" not in out_safe
    assert "13812345678" not in out_safe
    assert "ops@example.com" not in out_safe


# ---------------------------------------------------------------------------
# 2. [P0] Mid-run turn_boundary aggregation + historical report preservation
# ---------------------------------------------------------------------------


def test_codex_midrun_followup_preserves_primary_report_and_avoids_duplicate_bubbles(
    monkeypatch, tmp_path
):
    root = _init_env(monkeypatch, tmp_path)
    tid_uuid = str(uuid.uuid4())
    long_body = "## 一、核心结论\n\n" + ("首轮完整交付分析正文，包含核心发现与证据。" * 100)
    script = tmp_path / "codex"
    script.write_text(
        f"""#!{sys.executable}
import json, sys

long_body = {long_body!r}
turn_counter = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
    elif method == "thread/start":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "{tid_uuid}"}}}}}}), flush=True)
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn-{{turn_counter}}"
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": turn_id}}}}}}), flush=True)
        if turn_counter == 1:
            # Emit commentary before tool, then tool, then final_answer with <closeout>
            print(json.dumps({{"method": "item/started", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "m0", "type": "agentMessage", "phase": "commentary"}}}}}}), flush=True)
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "m0", "delta": "INTERNAL_COMMENTARY_SHOULD_NOT_LEAK"}}}}), flush=True)
            print(json.dumps({{"method": "item/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "c1", "type": "commandExecution", "command": "git status", "status": "completed", "exitCode": 0}}}}}}), flush=True)
            print(json.dumps({{"method": "item/started", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "m1", "type": "agentMessage", "phase": "final_answer"}}}}}}), flush=True)
            turn1_out = long_body + "\\n\\n<closeout>\\nstatus: done\\nanswer: 首轮已完成核心调研。\\nartifacts: backend/a.py\\n</closeout>"
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "m1", "delta": turn1_out}}}}), flush=True)
            print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "turn": {{"status": "completed"}}}}}}), flush=True)
        elif turn_counter == 2:
            turn2_out = "已确认版本为 v2.4.0。\\n\\n<closeout>\\nstatus: done\\nanswer: 已补充确认版本号 v2.4.0。\\nartifacts: backend/b.py\\n</closeout>"
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "m2", "delta": turn2_out}}}}), flush=True)
            print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "turn": {{"status": "completed"}}}}}}), flush=True)
        else:
            turn3_out = "第三轮确认完毕。"
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "m3", "delta": turn3_out}}}}), flush=True)
            print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "turn": {{"status": "completed"}}}}}}), flush=True)
            break
"""
    )
    script.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(script))
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','做深度调研','已派发','2026-12-18',0)"
        ).lastrowid
    created = subtasks.enqueue_for_message(
        mid, "work", "做深度调研", title="深度调研", target_provider="codex", workdir=str(tmp_path)
    )
    tid = created["id"]
    task = subtasks.claim()

    # Queue TWO follow-up messages from the drawer while Turn 1 is running
    res_q1 = subtasks.send_message(tid, "顺便确认版本号", mode="queue", source="drawer")
    res_q2 = subtasks.send_message(tid, "再给一句确认", mode="queue", source="drawer")
    assert res_q1["action"] == "queued_live"
    assert res_q2["action"] == "queued_live"

    asyncio.run(subtasks.execute(task))

    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        cb_rows = db.execute(
            "SELECT * FROM messages WHERE callback_subtask_id=? ORDER BY id ASC", (tid,)
        ).fetchall()

    # [P0] Report was NOT lost even though Turn 2 & Turn 3 were short!
    assert row["status"] == "done"
    assert row["report_path"] is not None
    report_text = (root / "reports" / row["report_path"]).read_text(encoding="utf8")
    assert "首轮完整交付分析正文" in report_text
    assert "已确认版本为 v2.4.0" in report_text
    assert "第三轮确认完毕" in report_text
    assert "<closeout>" not in report_text
    assert "INTERNAL_COMMENTARY_SHOULD_NOT_LEAK" not in report_text

    # Merged closeout retains artifacts from both Turn 1 and Turn 2
    meta = json.loads(row["runner_meta"])
    assert "backend/a.py" in meta["closeout"]["artifacts"]
    assert "backend/b.py" in meta["closeout"]["artifacts"]

    # [P1] Main-chat completion callback was NOT swallowed despite mid-run drawer follow-ups!
    assert len(cb_rows) == 1
    assert row["result_message_id"] == cb_rows[0]["id"]

    # [P1] Thread timeline is strictly alternating [U1, A1, U2, A2, U3, A3] with ZERO duplicates,
    # ZERO commentary leaks, and ZERO raw <closeout> tags!
    exec_data = subtasks.execution(tid)
    msgs = exec_data["messages"]
    assert [(m["role"], m["content"][:8]) for m in msgs] == [
        ("user", "做深度调研"),
        ("assistant", "## 一、核心结"),
        ("user", "顺便确认版本号"),
        ("assistant", "已确认版本为 v"),
        ("user", "再给一句确认"),
        ("assistant", "第三轮确认完毕。"),
    ]
    for m in msgs:
        assert "<closeout>" not in m["content"]
        assert "INTERNAL_COMMENTARY_SHOULD_NOT_LEAK" not in m["content"]


def test_completed_subtask_resume_preserves_attempt1_report_and_old_callback_chip(
    monkeypatch, tmp_path
):
    root = _init_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )

    with storage.database() as db:
        mid1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','首轮调研','已派发','2026-12-18',0)"
        ).lastrowid
        mid2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','继续补充','已追加','2026-12-18',0)"
        ).lastrowid
    created = subtasks.enqueue_for_message(
        mid1, "work", "首轮调研", title="调研报告", target_provider="codex", workdir=str(tmp_path)
    )
    tid = created["id"]

    # Attempt 1 finishes with a long report
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))
    report1 = "## 核心结论\n\n第一轮核心结论明确。\n\n## 详细依据\n\n" + ("第一轮详细分析正文。" * 200)
    subtasks.finish(tid, 1, "done", result=report1)

    with storage.database() as db:
        t1 = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        cb1_id = t1["result_message_id"]
        turn1 = storage.fetch_turn(db, cb1_id)

    attempt1_file = t1["report_path"]
    assert attempt1_file == f"subtask-{tid}-attempt-1-report.md"
    assert turn1["subtask_report_path"] == attempt1_file

    # Resume with a SHORT follow-up (Attempt 2 ≤ 1800 chars) from main chat
    subtasks.send_message(tid, "确认一下结论 A", mode="queue", source="main_chat", anchor_message_id=mid2)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))
    subtasks.finish(tid, 2, "done", result="已确认，结论 A 成立。")

    with storage.database() as db:
        t2 = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        cb2_id = t2["result_message_id"]
        turn1_after_short = storage.fetch_turn(db, cb1_id)
        turn2_short = storage.fetch_turn(db, cb2_id)

    # Attempt 1's report file & subtask report_path & old callback chip MUST all survive!
    assert (root / "reports" / attempt1_file).read_text(encoding="utf8") == report1
    assert t2["report_path"] == attempt1_file
    assert turn1_after_short["subtask_report_path"] == attempt1_file
    assert turn2_short["subtask_report_path"] is None

    # Resume AGAIN with a LONG follow-up (Attempt 3 > 1800 chars)
    subtasks.send_message(tid, "写一份第二版长报告", mode="queue", source="main_chat", anchor_message_id=mid2)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET status='running' WHERE id=?", (tid,))
    report3 = "## 核心结论\n\n第三轮新报告结论。\n\n## 详细依据\n\n" + ("第三轮完整分析内容。" * 200)
    subtasks.finish(tid, 3, "done", result=report3)

    with storage.database() as db:
        t3 = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        cb3_id = t3["result_message_id"]
        turn1_after_long = storage.fetch_turn(db, cb1_id)
        turn3_long = storage.fetch_turn(db, cb3_id)

    attempt3_file = t3["report_path"]
    assert attempt3_file == f"subtask-{tid}-attempt-3-report.md"
    # Old callback STILL points to attempt 1, new callback points to attempt 3!
    assert turn1_after_long["subtask_report_path"] == attempt1_file
    assert turn3_long["subtask_report_path"] == attempt3_file

    # HTTP /report?file=... reads BOTH historical attempt 1 and latest attempt 3 safely
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    headers = {"Authorization": "Bearer followup-fix-token"}
    r1 = client.get(f"/api/subtasks/{tid}/report", params={"file": attempt1_file}, headers=headers)
    r3 = client.get(f"/api/subtasks/{tid}/report", params={"file": attempt3_file}, headers=headers)
    r_bad = client.get(f"/api/subtasks/{tid}/report", params={"file": "../secrets.json"}, headers=headers)
    assert r1.status_code == 200 and r1.json()["content"] == report1
    assert r3.status_code == 200 and r3.json()["content"] == report3
    assert r_bad.status_code == 404


# ---------------------------------------------------------------------------
# 3. [P1] Steer priority timeline ordering
# ---------------------------------------------------------------------------


def test_steer_message_timeline_places_steered_turn_before_queued_turn(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','任务1','','2026-12-18',0)"
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,attempt) VALUES(?, 't', '任务1', 'codex', 'default',
               '2026-12-18', 'running', 1)""",
            (mid,),
        ).lastrowid
        subtasks._ensure_initial_messages(db, db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
        u1 = db.execute("SELECT id FROM subtask_messages WHERE subtask_id=? AND turn_seq=1", (tid,)).fetchone()["id"]
        db.execute("UPDATE subtask_messages SET status='processing', attempt=1 WHERE id=?", (u1,))

    # Queue Q1 first, then Steer S1 second while U1 is still running
    subtasks.send_message(tid, "排队问题 Q1", mode="queue", source="drawer")
    subtasks.send_message(tid, "立即纠偏 S1", mode="steer", source="drawer")

    # Turn 1 finishes
    subtasks._complete_subtask_turn(tid, u1, "回复 1", "done", attempt=1)
    # Claim next -> must be S1 (steer priority)
    m_steer = subtasks._claim_next_pending_message(tid, attempt=1)
    assert m_steer is not None and m_steer.content == "立即纠偏 S1"
    subtasks._complete_subtask_turn(tid, m_steer.id, "纠偏回复 S1", "done", attempt=1)
    # Claim next -> Q1
    m_queue = subtasks._claim_next_pending_message(tid, attempt=1)
    assert m_queue is not None and m_queue.content == "排队问题 Q1"
    subtasks._complete_subtask_turn(tid, m_queue.id, "排队回复 Q1", "done", attempt=1)

    exec_data = subtasks.execution(tid)
    assert [(m["role"], m["content"]) for m in exec_data["messages"]] == [
        ("user", "任务1"),
        ("assistant", "回复 1"),
        ("user", "立即纠偏 S1"),
        ("assistant", "纠偏回复 S1"),
        ("user", "排队问题 Q1"),
        ("assistant", "排队回复 Q1"),
    ]


# ---------------------------------------------------------------------------
# 4. [P1] Unified 4-surface redaction + artifacts >120 chars + drawer follow-up isolation
# ---------------------------------------------------------------------------


def test_four_surfaces_share_unified_redaction_and_preserve_long_artifacts(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    workdir = "/Users/alice/workspace/demo"
    sha = "3e7b508f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"
    long_artifacts = (
        f"[插件页面]({workdir}/frontend/src/plugin.tsx)、"
        "backend/runtime/subtasks.py、backend/runtime/runners.py、"
        "backend/runtime/step_summary.py、backend/runtime/closeout.py、"
        f"提交 {sha}"
    )
    assert len(long_artifacts) > 120

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','核对交付','已派发','2026-12-18',0)"
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode,workdir)
               VALUES(?, '核对交付', '核对交付', 'codex', 'default', '2026-12-18', 'running', 'callback', ?)""",
            (mid, workdir),
        ).lastrowid

    raw_output = (
        f"已检查 [插件页面]({workdir}/frontend/src/plugin.tsx) 与提交 {sha}，并移除 sk-secret1234567890abcd。\n\n"
        "<closeout>\n"
        "status: done\n"
        f"answer: 已核对 [插件页面]({workdir}/frontend/src/plugin.tsx) 与提交 {sha}。\n"
        f"artifacts: {long_artifacts}\n"
        "verified: pytest -q (all passed)\n"
        "</closeout>"
    )
    subtasks.finish(tid, 1, "done", result=raw_output)

    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    headers = {"Authorization": "Bearer followup-fix-token"}

    # Surface 1: Execution drawer (result, closeout, thread messages)
    r_exec = client.get(f"/api/subtasks/{tid}/execution", headers=headers)
    assert r_exec.status_code == 200
    exec_body = r_exec.json()
    assert "[插件页面](frontend/src/plugin.tsx)" in exec_body["result"]
    assert sha in exec_body["result"]
    assert "sk-secret1234567890abcd" not in exec_body["result"]
    assert "alice" not in exec_body["result"]
    assert sha in exec_body["closeout"]["artifacts"]
    assert "[插件页面](frontend/src/plugin.tsx)" in exec_body["closeout"]["artifacts"]

    # Surface 2: Thread messages
    asst_msgs = [m for m in exec_body["messages"] if m["role"] == "assistant"]
    assert len(asst_msgs) == 1
    assert asst_msgs[0]["content"] == exec_body["result"]

    # Surface 3: Subtasks listing & detail
    r_list = client.get("/api/subtasks", headers=headers)
    assert r_list.status_code == 200
    listed = next(it for it in r_list.json()["items"] if it["id"] == tid)
    assert listed["result"] == exec_body["result"]
    assert "sk-secret1234567890abcd" not in listed["result"]
    assert "alice" not in listed["result"]

    # The chat exposes artifact details separately from the receipt.
    with storage.database() as db:
        cb_id = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        turn = storage.fetch_turn(db, cb_id)
    artifacts = " ".join(turn["callback_meta"]["artifacts"])
    assert "[插件页面](frontend/src/plugin.tsx)" in artifacts
    assert sha in artifacts
    assert "backend/runtime/closeout.py" in artifacts
    assert "**产物**" not in turn["reply"]
    assert "alice" not in artifacts
    assert "sk-secret1234567890abcd" not in artifacts


def test_drawer_followup_on_running_main_chat_task_keeps_callback_while_terminal_drawer_resume_stays_isolated(
    monkeypatch, tmp_path
):
    _init_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )
    sid = str(uuid.uuid4())

    class FakeAdapter:
        name = "codex"

        def is_configured(self):
            return True

        async def stream(self, turn, cancel_event=None):
            yield adapters.RuntimeEvent("session", sid)
            if turn.control is not None:
                yield adapters.RuntimeEvent("delta", f"首轮:{turn.user_text}")
                await turn.control.complete_turn(turn.control.initial_message_id, f"首轮:{turn.user_text}", "done")
                nxt = await turn.control.pop_next()
                if nxt is not None:
                    yield adapters.RuntimeEvent("turn_boundary", nxt.id, {"mode": nxt.mode})
                    yield adapters.RuntimeEvent("delta", f"追加:{nxt.content}")
                    await turn.control.complete_turn(nxt.id, f"追加:{nxt.content}", "done")
            else:
                yield adapters.RuntimeEvent("delta", f"回复:{turn.user_text}")
            yield adapters.RuntimeEvent("done", None, {"num_turns": 1})

    monkeypatch.setattr(adapters, "get_adapter", lambda name: FakeAdapter())

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','主聊任务','已派发','2026-12-18',0)"
        ).lastrowid
    created = subtasks.enqueue_for_message(
        mid, "work", "主聊任务", title="主聊任务", target_provider="codex", workdir=str(tmp_path)
    )
    tid = created["id"]
    task1 = subtasks.claim()

    # Append a drawer follow-up while the main-chat task is STILL running
    subtasks.send_message(tid, "抽屉运行中追加", mode="queue", source="drawer")
    asyncio.run(subtasks.execute(task1))

    with storage.database() as db:
        cb_count_after_1 = db.execute(
            "SELECT count(*) FROM messages WHERE callback_subtask_id=?", (tid,)
        ).fetchone()[0]
    assert cb_count_after_1 == 1  # Main-chat callback MUST be delivered!

    # Now task is terminal (done). Sending a pure drawer follow-up resumes Attempt 2
    # and MUST stay isolated in the drawer without adding another main-chat callback!
    res2 = subtasks.send_message(tid, "完成后纯抽屉追问", mode="queue", source="drawer")
    assert res2["action"] == "resumed"
    task2 = subtasks.claim()
    asyncio.run(subtasks.execute(task2))

    with storage.database() as db:
        cb_count_after_2 = db.execute(
            "SELECT count(*) FROM messages WHERE callback_subtask_id=?", (tid,)
        ).fetchone()[0]
    assert cb_count_after_2 == 1  # Pure drawer resume did NOT spam main chat!
