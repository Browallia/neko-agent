import asyncio
import json
import sys
import uuid

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import agent, harness
from backend.agent.tool_schemas import CORE_TOOLS
from backend.core import config, events, storage
from backend.runtime import adapters, runners, step_summary, subtasks
from backend.runtime.adapters.base import PendingMessage, TurnControl


def _init_temp_home(monkeypatch, tmp_path):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    storage.init()
    return root


def test_summarize_step_command_redaction_and_tail_output(tmp_path):
    workdir = str(tmp_path / "repo")
    cmd = (
        f"bash -lc 'curl -H \"Authorization: Bearer secret_abc123456\" "
        f"--token=tok_secret_999 https://alice:hunter2@api.example.com/v1?api_key=k_secret "
        f"&& pytest -q {workdir}/tests/test_subtask.py'"
    )
    step = step_summary.summarize_step(
        "command",
        {
            "id": "cmd-1",
            "command": cmd,
            "exit_code": 1,
            "stdout": "line1\nline2\nline3\nline4\n",
            "stderr": (
                f"ERROR in {workdir}/backend/foo.py\n"
                "API_KEY=sk-live-secret1234567890\n"
                "AssertionError: expected 200\n"
                "Failed at tests/test_subtask.py:42\n"
            ),
        },
        workdir=workdir,
        status="done",
        duration_ms=1500,
    )
    assert step["kind"] == "command"
    assert step["status"] == "failed"
    assert "bash -lc" not in step["title"]
    assert "secret_abc123456" not in step["title"]
    assert "tok_secret_999" not in step["title"]
    assert "hunter2" not in step["title"]
    assert "k_secret" not in step["title"]
    assert "[已隐藏]]" not in step["title"]
    step_rel = step_summary.summarize_step("command", {"id": "cmd-2", "command": f"bash -lc 'pytest -q {workdir}/tests/test_subtask.py'"}, workdir=workdir, status="running")
    assert step_rel["title"] == "pytest -q tests/test_subtask.py"
    assert "退出码 1" in step["summary"]
    assert "1.5s" in step["summary"]
    assert step["output_preview"] is not None
    # Non-zero exit prioritizes tail 3 lines of stderr and masks secrets
    preview_lines = step["output_preview"].splitlines()
    assert len(preview_lines) == 3
    assert "sk-live-secret1234567890" not in step["output_preview"]
    assert "AssertionError: expected 200" in step["output_preview"]


def test_summarize_step_files_search_mcp_and_thinking(tmp_path):
    workdir = str(tmp_path / "proj")
    file_step = step_summary.summarize_step(
        "file_edit",
        {
            "id": "edit-1",
            "changes": [
                {"path": f"{workdir}/backend/a.py", "diff": "+line1\n+line2\n-old1\n"},
                {"path": f"{workdir}/backend/b.py"},
                {"path": f"{workdir}/frontend/c.tsx"},
                {"path": f"{workdir}/frontend/d.css"},
            ],
        },
        workdir=workdir,
        status="done",
        duration_ms=320,
    )
    assert file_step["title"] == "编辑 backend/a.py, backend/b.py, frontend/c.tsx 等 4 个文件"
    assert "+2/-1" in file_step["summary"]

    search_step = step_summary.summarize_step(
        "search",
        {"id": "s-1", "query": "ActiveSubtaskHandle", "path": f"{workdir}/backend"},
        workdir=workdir,
        status="done",
    )
    assert '检索 "ActiveSubtaskHandle" · backend' == search_step["title"]

    mcp_step = step_summary.summarize_step(
        "mcp",
        {
            "id": "m-1",
            "server": "feishu",
            "tool": "get_doc",
            "arguments": {"doc_id": "abc", "token": "super_secret_token"},
        },
        workdir=workdir,
        status="done",
    )
    assert "feishu.get_doc" in mcp_step["title"]
    assert "super_secret_token" not in mcp_step["title"]

    think_with_summary = step_summary.summarize_step(
        "thinking",
        {"id": "t-1", "summary": "先检查数据库迁移逻辑。再检查前端抽屉。"},
        status="done",
        duration_ms=800,
    )
    assert think_with_summary["title"] == "先检查数据库迁移逻辑"

    think_plain = step_summary.summarize_step("thinking", {"id": "t-2"}, status="running")
    assert think_plain["title"] == "深度思考"
    assert think_plain["summary"] == ""


def test_step_upsert_and_thinking_coalescing(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    storage.init()  # idempotent repeated migration

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','hi','','2026-01-01',0)"
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,started_at,status,attempt) VALUES(?, '测试', 'p', 'codex', 'default',
               '2026-01-01T10:00:00+08:00', '2026-01-01T10:00:01+08:00', 'running', 1)""",
            (mid,),
        ).lastrowid

    # Same item_id start -> complete merges in place (1 row, not 2)
    subtasks.record_step(
        tid,
        1,
        step_summary.summarize_step(
            "command", {"id": "item_cmd", "command": "pytest -q"}, status="running"
        ),
    )
    subtasks.record_step(
        tid,
        1,
        step_summary.summarize_step(
            "command",
            {
                "id": "item_cmd",
                "command": "pytest -q",
                "exit_code": 0,
                "stdout": "12 passed in 1.2s",
            },
            status="done",
            duration_ms=1200,
        ),
    )

    # Consecutive no-summary thinking steps coalesce and sum duration_ms
    subtasks.record_step(
        tid,
        1,
        step_summary.summarize_step("thinking", {"id": "th-1"}, status="done", duration_ms=500),
    )
    subtasks.record_step(
        tid,
        1,
        step_summary.summarize_step("thinking", {"id": "th-2"}, status="done", duration_ms=700),
    )

    exec_data = subtasks.execution(tid)
    step_rows = [s for s in exec_data["steps"] if s["event_type"] == "step"]
    assert len(step_rows) == 2
    cmd_row = step_rows[0]
    assert cmd_row["item_id"] == "item_cmd"
    assert cmd_row["step_status"] == "done"
    assert cmd_row["duration_ms"] == 1200
    assert "12 passed" in (cmd_row["output_preview"] or "")

    th_row = step_rows[1]
    assert th_row["kind"] == "thinking"
    assert th_row["duration_ms"] == 1200
    assert exec_data["stats"]["step_counts"]["total"] == 2
    assert exec_data["stats"]["step_counts"]["command"] == 1
    assert exec_data["stats"]["step_counts"]["thinking"] == 1


def test_claude_adapter_steps_and_live_stdin_queue(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    script = tmp_path / "claude"
    script.write_text(f"""#!{sys.executable}
import json, sys

print(json.dumps({{"type": "system", "subtype": "init", "session_id": "{sid}"}}), flush=True)
turn1 = json.loads(sys.stdin.readline())
assert "first prompt" in turn1["message"]["content"]
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 0, "content_block": {{"type": "thinking", "thinking": "先定位目标文件。"}}}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_stop", "index": 0}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 1, "content_block": {{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {{}}}}}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 1, "delta": {{"type": "input_json_delta", "partial_json": '{{"command": "pytest -q"}}'}}}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_stop", "index": 1}}}}), flush=True)
print(json.dumps({{"type": "assistant", "message": {{"stop_reason": "tool_use", "content": [{{"type": "thinking", "thinking": "private"}}, {{"type": "text", "text": "Checking the test results."}}]}}}}), flush=True)
print(json.dumps({{"type": "user", "message": {{"role": "user", "content": [{{"type": "tool_result", "tool_use_id": "tu_1", "content": "3 passed", "is_error": False}}]}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 2, "delta": {{"type": "text_delta", "text": "turn1-ok"}}}}}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "usage": {{"input_tokens": 10, "output_tokens": 5}}}}), flush=True)

turn2 = json.loads(sys.stdin.readline())
assert "second queued" in turn2["message"]["content"]
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": "turn2-ok"}}}}}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "usage": {{"input_tokens": 12, "output_tokens": 6}}}}), flush=True)
""")
    script.chmod(0o700)
    monkeypatch.setattr(config, "CLAUDE_BIN", str(script))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "sk-ant-test")

    queued = [PendingMessage(id=2, content="second queued", mode="queue", source="drawer")]
    completed: list[tuple[int | None, str, str]] = []
    seen_steps: list[dict] = []

    async def pop_next():
        return queued.pop(0) if queued else None

    async def complete_turn(mid, text, st):
        completed.append((mid, text, st))

    async def on_step(step):
        seen_steps.append(step)

    async def ignore(_):
        pass

    async def run():
        control = TurnControl(
            steer_event=asyncio.Event(),
            pop_next=pop_next,
            complete_turn=complete_turn,
            initial_message_id=1,
        )
        return await runners.run_claude(
            {
                "id": 1,
                "title": "claude-test",
                "prompt": "first prompt",
                "target_provider": "claude",
                "target_model": "default",
                "workdir": str(tmp_path),
            },
            [],
            ignore,
            asyncio.Event(),
            on_step=on_step,
            control=control,
        )

    res = asyncio.run(run())
    assert res.error is None
    assert "turn1-ok" in res.text and "turn2-ok" in res.text
    assert completed == [(1, "turn1-ok", "done"), (2, "turn2-ok", "done")]
    assert [s["detail"] for s in seen_steps if s["kind"] == "milestone"] == ["Checking the test results."]
    assert any(s["kind"] == "thinking" and "先定位目标文件" in s["title"] for s in seen_steps)
    assert any(
        s["kind"] == "command"
        and s["item_id"] == "tu_1"
        and s["status"] == "done"
        and "pytest -q" in s["title"]
        and "3 passed" in (s["output_preview"] or "")
        for s in seen_steps
    )


def test_codex_adapter_steps_and_steer_same_thread(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    tid_uuid = str(uuid.uuid4())
    script = tmp_path / "codex"
    script.write_text(f"""#!{sys.executable}
import json, sys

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
            print(json.dumps({{"method": "item/started", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "c1", "type": "commandExecution", "command": "bash -lc 'git status'"}}}}}}), flush=True)
            print(json.dumps({{"method": "item/commandExecution/outputDelta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "c1", "delta": "On branch main\\n"}}}}), flush=True)
            print(json.dumps({{"method": "item/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "c1", "type": "commandExecution", "command": "bash -lc 'git status'", "status": "completed", "exitCode": 0}}}}}}), flush=True)
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "phase-1", "delta": "Checked the "}}}}), flush=True)
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "phase-1", "delta": "repository."}}}}), flush=True)
            print(json.dumps({{"method": "item/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "item": {{"id": "phase-1", "type": "agentMessage", "phase": "commentary"}}}}}}), flush=True)
            # Wait for turn/interrupt
        else:
            text = msg["params"]["input"][0]["text"]
            print(json.dumps({{"method": "item/agentMessage/delta", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "itemId": "a2", "delta": f"steered:{{text}}"}}}}), flush=True)
            print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "{tid_uuid}", "turnId": turn_id, "turn": {{"status": "completed"}}}}}}), flush=True)
            break
    elif method == "turn/interrupt":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "{tid_uuid}", "turnId": "turn-1", "turn": {{"status": "interrupted"}}}}}}), flush=True)
""")
    script.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(script))

    steer_ev = asyncio.Event()
    queued = [PendingMessage(id=9, content="改查 frontend", mode="steer", source="drawer")]
    seen_steps: list[dict] = []

    async def pop_next():
        steer_ev.clear()
        return queued.pop(0) if queued else None

    async def complete_turn(mid, text, st):
        pass

    async def on_step(step):
        seen_steps.append(step)
        if step["kind"] == "milestone":
            steer_ev.set()

    async def ignore(_):
        pass

    async def run():
        control = TurnControl(
            steer_event=steer_ev,
            pop_next=pop_next,
            complete_turn=complete_turn,
            initial_message_id=1,
        )
        return await runners.run_codex(
            {
                "id": 1,
                "title": "codex-steer",
                "prompt": "查 backend",
                "target_provider": "codex",
                "target_model": "default",
                "workdir": str(tmp_path),
            },
            [],
            ignore,
            asyncio.Event(),
            on_step=on_step,
            control=control,
        )

    res = asyncio.run(run())
    assert res.error is None
    assert res.text == "steered:改查 frontend"
    assert [s["detail"] for s in seen_steps if s["kind"] == "milestone"] == ["Checked the repository."]
    assert res.meta["thread_id"] == tid_uuid
    assert any(
        s.get("item_id") == "c1" and s["status"] == "done" and "git status" in s["title"]
        and "On branch main" in (s["output_preview"] or "")
        for s in seen_steps
    )


def test_openai_compat_appends_inbox_message_at_tool_boundary(monkeypatch):
    bodies = []
    call = {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(200, json={
                "choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            })
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "merged-final"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 3},
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )

    class Registry:
        def sanitize(self, value):
            return value

        def schemas(self):
            return [{"type": "function", "function": {"name": "read_file"}}]

        async def execute(self, received, **_):
            return "file content"

    pending = [PendingMessage(id=5, content="顺便检查 b.py", mode="queue", source="main_chat")]
    seen_steps = []

    async def pop_next():
        return pending.pop(0) if pending else None

    async def complete_turn(mid, text, st):
        pass

    async def on_step(step):
        seen_steps.append(step)

    async def ignore(_):
        pass

    async def run():
        control = TurnControl(
            steer_event=asyncio.Event(),
            pop_next=pop_next,
            complete_turn=complete_turn,
            initial_message_id=1,
        )
        return await runners.run_api_model(
            {"target_provider": "test-api", "target_model": "model"},
            [{"role": "user", "content": "检查 a.py"}],
            ignore,
            asyncio.Event(),
            registry=Registry(),
            endpoint=runners.OpenAICompatEndpoint("https://example.invalid/v1/chat/completions"),
            on_step=on_step,
            control=control,
        )

    res = asyncio.run(run())
    assert res.text == "merged-final"
    # Second request contains the injected user message after the tool result
    assert any(m["role"] == "user" and m["content"] == "顺便检查 b.py" for m in bodies[1]["messages"])
    assert any(s["kind"] == "file_read" and s["status"] == "done" and "a.py" in s["title"] for s in seen_steps)


def test_drawer_resume_preserves_session_and_does_not_spam_main_chat(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda _: None)
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )
    sid = str(uuid.uuid4())
    seen_turns = []

    class FakeCodex:
        name = "codex"

        def is_configured(self):
            return True

        async def stream(self, turn, cancel_event=None):
            seen_turns.append((turn.session_id, turn.user_text))
            yield adapters.RuntimeEvent("session", sid)
            yield adapters.RuntimeEvent("delta", f"答复:{turn.user_text}")
            yield adapters.RuntimeEvent("done", None, {"num_turns": 1})

    monkeypatch.setattr(adapters, "get_adapter", lambda name: FakeCodex())

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','分析代码','已派发','2026-01-01',0)"
        ).lastrowid
    created = subtasks.enqueue_for_message(mid, "daily", "第一轮任务", title="分析代码", target_provider="codex")
    tid = created["id"]

    # Attempt 1 from main chat -> creates callback message in main chat
    task1 = subtasks.claim()
    asyncio.run(subtasks.execute(task1))
    with storage.database() as db:
        msg_count_after_1 = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert msg_count_after_1 == 2  # initial user turn + 1 callback message

    # Send follow-up via Drawer API -> wakes up terminal task, preserves native_session_id
    res = subtasks.send_message(tid, "补充看下 tests 目录", mode="queue", source="drawer")
    assert res["action"] == "resumed"
    assert res["subtask"]["status"] == "queued"
    assert res["subtask"]["attempt"] == 2
    assert res["subtask"]["native_session_id"] == sid

    # Attempt 2 executes with resumed native_session_id and DOES NOT insert another main-chat message
    task2 = subtasks.claim()
    asyncio.run(subtasks.execute(task2))
    assert seen_turns[1] == (sid, "补充看下 tests 目录")

    with storage.database() as db:
        msg_count_after_2 = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert msg_count_after_2 == 2  # Drawer direct chat did NOT spam main chat!

    exec_data = subtasks.execution(tid)
    assert len(exec_data["messages"]) >= 4
    assert exec_data["messages"][-2]["content"] == "补充看下 tests 目录"
    assert exec_data["messages"][-1]["content"] == "答复:补充看下 tests 目录"


@pytest.mark.parametrize("mode", ["queue", "steer"])
def test_main_chat_send_message_rejects_pending_approval(memory_trust_home, mode):
    with storage.database() as db:
        tid = db.execute(
            """INSERT INTO subtasks(owner,title,prompt,target_provider,target_model,created_at,status,attempt)
               VALUES ('main','Review','Review','codex','default',?,'waiting_approval',2)""",
            (subtasks.now(),),
        ).lastrowid

    with pytest.raises(HTTPException) as exc:
        subtasks.send_message(tid, "请补充核对范围", mode=mode, source="main_chat")
    assert exc.value.status_code == 409
    assert exc.value.detail == "任务正在等待安全确认。"
    with storage.database() as db:
        row = db.execute("SELECT status,attempt FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert tuple(row) == ("waiting_approval", 2)
        assert db.execute("SELECT 1 FROM subtask_messages WHERE subtask_id=?", (tid,)).fetchone() is None


def test_send_subtask_message_tool_http_api_and_context_pinning(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    monkeypatch.setattr(web, "TOKEN", "test-secret-token")
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None)
    )
    assert "send_subtask_message" in CORE_TOOLS
    assert "send_subtask_message" in harness.build_static_prefix()

    with storage.database() as db:
        m1 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','t1','r1','2026-01-01',0)"
        ).lastrowid
        m2 = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','t2','r2','2026-01-02',0)"
        ).lastrowid
        old_running = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,progress) VALUES(?, '老运行中任务', 'p1', 'codex', 'default',
               '2026-01-01', 'running', '▶ pytest -q')""",
            (m1,),
        ).lastrowid
        done_recent = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,result) VALUES(?, '新已完成任务', 'p2', 'codex', 'default',
               '2026-01-02', 'done', '已完成报告')""",
            (m2,),
        ).lastrowid
        # Context prompt pins running task ahead of newer done task
        ctx = storage.context_messages(db, "sys", "追问", "daily", m2 + 1, include_subtasks=True)
        sys_prompt = ctx[0]["content"]
        assert sys_prompt.index(f"#{old_running}") < sys_prompt.index(f"#{done_recent}")
        assert "▶ pytest -q" in sys_prompt

    # Tool rejects unknown task id when _known_tasks is set
    ok, _, _, _ = agent.execute_tool(
        "send_subtask_message",
        {"subtask_id": 99999, "message": "hello"},
        {"id": m2, "domain": "daily", "_known_tasks": {old_running, done_recent}},
    )
    assert not ok

    # Tool succeeds for known done task -> wakes up & sets anchor_message_id
    ok, payload, _, row = agent.execute_tool(
        "send_subtask_message",
        {"subtask_id": done_recent, "message": "请补充性能数据", "mode": "queue"},
        {"id": m2, "domain": "daily", "_known_tasks": {old_running, done_recent}},
    )
    assert ok and payload["action"] == "resumed"
    assert row["status"] == "queued"

    # LiveStreamBuffer + HTTP API POST /api/subtasks/{tid}/messages & GET /execution
    published = []
    monkeypatch.setattr(events, "publish", lambda kind, sid=None: published.append((kind, sid)))
    buf = subtasks.LiveStreamBuffer(old_running, throttle_sec=0.25)
    buf.append("正在生成结论...")
    assert buf.snapshot() == "正在生成结论..."
    assert ("subtask_delta", old_running) in published

    client = TestClient(web.app)
    headers = {"Authorization": "Bearer test-secret-token"}
    r = client.post(
        f"/api/subtasks/{old_running}/messages",
        json={"content": "顺便跑下 ruff", "mode": "steer"},
        headers=headers,
    )
    assert r.status_code == 201
    data = r.json()
    assert data["action"] == "steered"
    assert data["message"]["source"] == "drawer"

    r_exec = client.get(f"/api/subtasks/{old_running}/execution", headers=headers)
    assert r_exec.status_code == 200
    body = r_exec.json()
    assert "messages" in body and "stats" in body and "live_output" in body
    assert any(m["content"] == "顺便跑下 ruff" and m["mode"] == "steer" for m in body["messages"])

    # Secret rejected with 400
    r_bad = client.post(
        f"/api/subtasks/{old_running}/messages",
        json={"content": "token: sk-1234567890abcdefghijklmnop", "mode": "queue"},
        headers=headers,
    )
    assert r_bad.status_code == 400


def test_agy_adapter_emits_structured_step_events(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    script = tmp_path / "agy"
    script.write_text(f"""#!{sys.executable}
import json
print(json.dumps({{"event": "init", "conversation_id": "conv-1"}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"step_id": "s1", "step_type": "tool_call", "tool_name": "run_command", "status": "running", "command": "pytest -q"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"step_id": "s1", "step_type": "tool_call", "tool_name": "run_command", "status": "completed", "command": "pytest -q", "exit_code": 0, "output": "5 passed"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "agent_response", "phase": "commentary", "status": "completed", "text": "Tests are passing."}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"response": "agy-done", "usage": {{"total_tokens": 11}}}}}}), flush=True)
""")
    script.chmod(0o700)
    monkeypatch.setattr(config, "AGY_BIN", str(script))

    seen_steps = []

    async def on_step(step):
        seen_steps.append(step)

    async def ignore(_):
        pass

    async def run():
        return await runners.run_agy(
            {
                "id": 1,
                "title": "agy-step-test",
                "prompt": "run tests",
                "target_provider": "agy",
                "target_model": "default",
                "workdir": str(tmp_path),
            },
            [],
            ignore,
            asyncio.Event(),
            on_step=on_step,
        )

    res = asyncio.run(run())
    assert res.error is None
    assert res.text == "agy-done"
    assert [s["detail"] for s in seen_steps if s["kind"] == "milestone"] == ["Tests are passing."]
    assert any(
        s.get("item_id") == "s1" and s["kind"] == "command" and s["status"] == "done" and "5 passed" in (s["output_preview"] or "")
        for s in seen_steps
    )


def test_main_dispatch_race(batch_a_home, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(subtasks, "routes", lambda: {"ollama": ["model"]})
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES('test','','now',0)").lastrowid

    def dispatch(key):
        return subtasks.enqueue_for_message(mid, None, "test", target_provider="ollama",
                                            _dispatch_key=f"main:{mid}:{key}")["id"]

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(dispatch, ["one", "one"])
    assert a == b != dispatch("two")


def test_http_dispatch_key_owns_one_receipt(batch_a_client, monkeypatch):
    monkeypatch.setattr(subtasks, "routes", lambda: {"ollama": ["model"]})

    async def check():
        async with batch_a_client() as client:
            replies = [await client.post("/api/subtasks", headers={"Idempotency-Key": key},
                                         json={"target_provider": "ollama", "prompt": "test"})
                       for key in ("first", "first", "again")]
            assert all(reply.status_code == 201 for reply in replies)
            a, b, c = (reply.json()["id"] for reply in replies)
            assert a == b != c
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM messages WHERE context_kind='subtask_receipt'").fetchone()[0] == 2

    asyncio.run(check())


def test_claude_full_assistant_frames_emit_each_tool_round_milestone(monkeypatch, tmp_path):
    _init_temp_home(monkeypatch, tmp_path)
    script = tmp_path / "claude"
    frames = [{"type": "system", "subtype": "init", "session_id": str(uuid.uuid4())}]
    for index, text in enumerate(("Inspecting the workspace.", "Checking the test output.", "Comparing the results.")):
        tool_id = f"tool-{index}"
        assistant = {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "thinking", "thinking": "not public"}, {"type": "text", "text": text},
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": "git status"}},
        ]}}
        result = {"type": "tool_result", "tool_use_id": tool_id, "content": "tool output"}
        frames.extend([assistant, {
            "type": "user", "message": {"role": "user", "content": [result]},
        } if index == 0 else result])
    frames.extend([
        {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Final answer."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Final answer."},
    ])
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.readline()\nprint({chr(10).join(map(json.dumps, frames))!r}, flush=True)\n")
    script.chmod(0o700)
    monkeypatch.setattr(config, "CLAUDE_BIN", str(script))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "sk-ant-test")
    seen = []

    async def on_step(step):
        if step["kind"] == "milestone":
            seen.append(step["detail"])

    async def ignore(_):
        pass

    result = asyncio.run(runners.run_claude(
        {"id": 1, "title": "Test", "prompt": "Check the workspace", "target_provider": "claude",
         "target_model": "default", "workdir": str(tmp_path)},
        [], ignore, asyncio.Event(), on_step=on_step,
    ))
    assert result.error is None
    assert result.text == "Final answer."
    assert seen == ["Inspecting the workspace.", "Checking the test output.", "Comparing the results."]
