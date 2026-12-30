import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import config, storage
from backend.runtime import runners, subtask_fallback, subtask_review, subtasks

GEMINI = "gemini-2.5-pro"
GEMINI_PEER = "custom/proxy/gemini-2.5-pro"
GPT = "gpt-5.4"
GPT_PEER = "custom/proxy/gpt-5.4"
RULES = (
    "# 交互行为规则\n"
    "- 后台子任务失败时按互备规则自动重试："
    f"Gemini 系 {GEMINI} ⇄ {GEMINI_PEER}；GPT 系 {GPT} ⇄ {GPT_PEER}。"
)


def test_parse_shared_rules():
    rules = subtask_fallback.parse_rules(
        RULES + "\n- `family/model:v2` -> **provider/other-model**"
        "\n- LOCAL <-> remote/v3"
        "\n- A->B, A -> B, A -> C"
        "\n- dangling ->\n- -> missing\n- cycle -> cycle\n- One -> Two -> Three"
    )
    assert rules[GEMINI] == (GEMINI_PEER,)
    assert rules[GEMINI_PEER] == (GEMINI,)
    assert rules[GPT] == (GPT_PEER,)
    assert rules[GPT_PEER] == (GPT,)
    assert rules["family/model:v2"] == ("provider/other-model",)
    assert rules["LOCAL"] == ("remote/v3",)
    assert rules["remote/v3"] == ("LOCAL",)
    assert rules["A"] == ("B", "C")
    assert not rules.keys() & {"provider/other-model", "B", "dangling", "cycle", "One"}
    assert subtask_fallback.parse_rules("# 行为规则\n暂无模型互备规则") == {}


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(config, "ROOT", home)
    monkeypatch.setattr(storage, "ROOT", home)
    monkeypatch.setattr(storage, "MEM", home / "memory")
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": [GEMINI, GEMINI_PEER, GPT, GPT_PEER]})
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: False)
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    monkeypatch.setattr(subtasks.semantic_router, "classify_subtask_completion", lambda _: None)
    monkeypatch.setattr("backend.knowledge.organizer.submit_subtask_wiki", lambda _: None)
    storage.init()
    storage.init()
    storage.write_behavior(RULES)
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    (workdir / "docs").mkdir()
    return workdir


def create_task(workspace: Path, *, model=GEMINI, provider="codex", mode="callback", prompt="推进连通性调研"):
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('任务','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        return db.execute(
            """INSERT INTO subtasks(
                message_id,title,prompt,target_provider,target_model,created_at,workdir,delivery_mode
            ) VALUES(?,'调研',?,?,?,?,?,?)""",
            (mid, prompt, provider, model, subtasks.now(), str(workspace), mode),
        ).lastrowid


def test_quota_failure_preserves_route_and_attempt(workspace, monkeypatch):
    tid = create_task(workspace)
    subst = subtasks.claim()
    assert subst["id"] == tid
    subtasks.finish(tid, 1, "failed", error="unexpected status 402: exceeded your monthly quota, url: private")
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        assert row["status"] == "failed" and row["attempt"] == 1 and row["target_model"] == GEMINI
        assert "额度已用完" in row["error"] and "private" not in row["error"]
        assert json.loads(row["runner_meta"])["failure_kind"] == "quota_exhausted"
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda provider: provider == "codex")
    monkeypatch.setattr(subtasks.codex_catalog, "provider_for", lambda model: model == GPT_PEER)
    assert not subtasks.route_exhausted("codex", GPT_PEER)
    assert subtasks.route_exhausted("codex", GPT)
    monkeypatch.setattr(subtasks, "routes", lambda: {"codex": [GPT], "ollama": ["local"]})
    with pytest.raises(subtasks.HTTPException) as rejected:
        subtasks.resolve_route("codex", GPT)
    assert rejected.value.status_code == 429
    assert subtasks.resolve_route("codex") == ("ollama", "local", "codex")


def callback(tid):
    with storage.database() as db:
        row = db.execute(
            "SELECT * FROM messages WHERE callback_subtask_id=? ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        return dict(row) if row else None


def retry_client():
    app = FastAPI()
    app.include_router(subtasks.api)
    return TestClient(app, base_url="http://127.0.0.1")


def test_watchdog_queues_peer_and_hands_off_with_fresh_session(monkeypatch, workspace):
    from backend.runtime.adapters import RuntimeEvent
    from backend.runtime.adapters.process import managed_process, read_jsonl

    tid = create_task(workspace, prompt="输出 docs/from-goal.md 并补齐连通性调研")
    for path in ("from-goal.md", "from-output.md", "from-steps.md", "with spaces.md", "unrelated.md"):
        (workspace / "docs" / path).write_text("原产物", encoding="utf8")
    (workspace / "docs" / "outside.md").symlink_to(workspace / ".." / "outside.md")
    (workspace / ".." / "outside.md").write_text("无关", encoding="utf8")
    seen = []

    class Adapter:
        async def stream(self, turn, cancel_event=None):
            seen.append(turn)
            if turn.model == GEMINI_PEER:
                yield RuntimeEvent("delta", "备用模型已核查原产物并补齐结果。")
                yield RuntimeEvent("done")
                return
            yield RuntimeEvent("session", "old-native-session")
            yield RuntimeEvent("step", {
                "kind": "file_edit", "status": "done", "item_id": "edit-1",
                "title": "编辑 docs/from-steps.md", "summary": "初稿已落盘",
                "files": ["docs/from-steps.md", "docs/with spaces.md", "docs/outside.md"],
            })
            yield RuntimeEvent("delta", "也生成了 docs/from-output.md")
            async with managed_process(
                [sys.executable, "-c", "import time; time.sleep(10)"], str(workspace)
            ) as proc:
                await read_jsonl(proc, cancel_event, idle_timeout=0.05)

    def stream(adapter, turn, settings, cancel):
        return adapter.stream(turn, cancel)

    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(runners.adapters, "get_adapter", lambda _: Adapter())
    monkeypatch.setattr(runners, "stream_with_web", stream)
    assert subtasks.claim()["id"] == tid
    with storage.database() as db:
        first = dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
    asyncio.run(subtasks.execute(first))
    queued = subtasks.detail(tid)
    assert (queued["status"], queued["target_model"], queued["attempt"]) == ("queued", GEMINI_PEER, 2)
    assert queued["native_session_id"] is None
    assert queued["model_fallback"]["trigger"] == "automatic"
    assert "retry_context" not in queued
    assert callback(tid) is None
    assert subtasks.claim((tid,)) is None
    subtasks.finish(tid, 1, "failed", error="过期通知")
    assert subtasks.detail(tid)["attempt"] == 2
    asyncio.run(subtasks.execute(subtasks.claim()))
    assert seen[1].session_id == ""
    prompt = seen[1].user_text
    for fragment in (
        "连通性调研", "长时间无响应", "上一轮触及的文件", "最近关键步骤", "初稿已落盘",
        "先核查已有产物完整性", "已完成部分无需重写", "补齐", "输出最终总结",
    ):
        assert fragment in prompt
    verified_paths = prompt.split("已核实存在的产物路径\n", 1)[1].split("\n\n", 1)[0]
    for path in ("from-goal.md", "from-output.md", "from-steps.md", "with spaces.md"):
        assert f"docs/{path}" in verified_paths
    assert "unrelated.md" not in prompt
    assert "outside.md" not in verified_paths
    execution = subtasks.execution(tid)
    assert execution["status"] == "done"
    assert any(step["status"] == "failed" and step["attempt"] == 1 for step in execution["steps"])
    assert any(
        step["kind"] == "model_fallback" and step["attempt"] == 2 and "长时间无响应" in step["summary"]
        for step in execution["steps"]
    )
    assert f"{GEMINI} → {GEMINI_PEER}" in callback(tid)["reply"]
    assert subtasks.claim() is None


@pytest.mark.parametrize("mode", ["callback", "inline"])
def test_bidirectional_rule_used_once_even_if_manually_retried(workspace, mode):
    tid = create_task(workspace, mode=mode)
    subtasks.claim()
    subtasks.finish(tid, 1, "failed", error="模型请求超时")
    subtasks.claim()
    subtasks.finish(tid, 2, "failed", error="HTTP 503")
    assert subtasks.claim() is None
    task = subtasks.detail(tid)
    assert (task["status"], task["attempt"], task["target_model"]) == ("failed", 2, GEMINI_PEER)
    if mode == "callback":
        receipt = callback(tid)
        decision = json.loads(receipt["decision"])
        assert "自动接力" in receipt["reply"]
        assert [opt["label"] for opt in decision["questions"][0]["options"]] == [
            f"用当前模型重试任务 #{tid}", "指定其他模型", "暂不处理",
        ]
        assert decision["questions"][0]["options"][2]["action"] == "dismiss"
        assert decision["allow_delegate"] is False
    else:
        with storage.database() as db:
            reply = db.execute("SELECT reply FROM messages WHERE id=?", (task["message_id"],)).fetchone()[0]
        assert "接下来希望怎么处理" in reply
        assert "自动接力" in reply
    assert subtasks.retry(tid)["target_model"] == GEMINI_PEER
    subtasks.claim()
    subtasks.finish(tid, 3, "failed", error="再次超时")
    assert subtasks.claim() is None
    assert subtasks.detail(tid)["model_fallback"]["to_attempt"] == 2


@pytest.mark.parametrize("failure", ["no-rule", "unavailable", "cancel", "denied", "audit-denied", "auth"])
def test_no_automatic_switch_without_eligible_rule_or_failure(workspace, failure):
    tid = create_task(workspace)
    task = subtasks.claim()
    if failure == "no-rule":
        storage.write_behavior("# 暂无互备规则")
    if failure == "unavailable":
        storage.write_behavior(f"{GEMINI} -> unconfigured/model")
    if failure == "denied":
        subtasks.exit_waiting_approval(tid, 1, "id", "denied", "拒绝执行")
    if failure == "audit-denied":
        with storage.database() as db:
            db.execute(
                """INSERT INTO safety_audit_log(
                   created_at,scope_type,subtask_id,adapter,tool_name,risk_level,category,
                   rule_id,fingerprint,action_summary,outcome
                ) VALUES(?,'subtask',?,'codex','tool','L3','cat','rule','key','summary','hard_denied')""",
                (task["started_at"], tid),
            )
    if failure == "cancel":
        subtasks.cancel(tid)
    error = "请登录以完成授权" if failure == "auth" else "模型请求超时"
    subtasks.finish(tid, 1, "failed", error=error)
    task = subtasks.detail(tid)
    assert task["status"] == ("cancelled" if failure == "cancel" else "failed")
    assert task["target_model"] == GEMINI
    assert task["attempt"] == 1
    assert "model_fallback" not in task
    assert subtasks.claim() is None
    if failure in ("no-rule", "unavailable"):
        assert subtasks.FAILURE_QUESTION in callback(tid)["reply"]
        assert callback(tid)["decision"]
    assert subtasks.retry(tid)["target_model"] == GEMINI


@pytest.mark.parametrize("request_path, body, expected, used_rule, has_session", [
    ("", {}, GEMINI_PEER, True, False),
    ("?fresh=true", {}, GEMINI, False, False),
    ("", {"fresh": True}, GEMINI, False, False),
    ("", {"target_model": GEMINI}, GEMINI, False, True),
    ("", {"target_model": GPT_PEER, "target_provider": "codex"}, GPT_PEER, False, False),
    (f"?target_model={GPT}", {}, GPT, False, False),
])
def test_retry_api_reloads_behavior_and_honors_overrides(
    workspace, request_path, body, expected, used_rule, has_session,
):
    tid = create_task(workspace)
    subtasks.claim()
    subtasks.save_native_session(tid, 1, "session")
    storage.write_behavior("# 暂无备用")
    (workspace / "docs" / "existing.md").write_text("原产物", encoding="utf8")
    subtasks.finish(tid, 1, "failed", error="首次超时", live_output="已生成 docs/existing.md")
    storage.write_behavior(RULES)
    with retry_client() as client:
        response = client.post(f"/api/subtasks/{tid}/retry{request_path}", json=body)
        repeat = client.post(f"/api/subtasks/{tid}/retry", json={})
    assert response.status_code == 200, response.text
    assert repeat.status_code == 409
    task = response.json()
    assert task["target_model"] == expected
    assert (task["native_session_id"] == "session") is has_session
    assert ("model_fallback" in task) is used_rule
    assert "retry_context" not in task
    data = json.loads(subtasks.claim()["retry_context"])
    if used_rule:
        assert task["model_fallback"]["trigger"] == "manual"
        assert "首次超时" in data["handoff_prompt"]
        assert "- docs/existing.md" in data["handoff_prompt"]
    if expected == GEMINI:
        assert "handoff_prompt" not in data


def test_retry_rejects_unconfigured_explicit_model_and_does_not_route_by_quota(monkeypatch, workspace):
    tid = create_task(workspace)
    subtasks.claim()
    storage.write_behavior("# 暂无备用")
    subtasks.finish(tid, 1, "failed", error="超时")
    with retry_client() as client:
        response = client.post(f"/api/subtasks/{tid}/retry", json={"target_model": "bad"})
        assert response.status_code == 400
        monkeypatch.setattr(subtasks, "routes", lambda: {"codex": [GEMINI], "agy": ["some-other-model"]})
        monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda provider: provider == "codex")
        response = client.post(f"/api/subtasks/{tid}/retry", json={})
        assert response.status_code == 429
    assert subtasks.detail(tid)["status"] == "failed"


def test_fallback_skips_models_already_tried_by_explicit_retry(workspace):
    tid = create_task(workspace)
    subtasks.claim()
    subtasks.finish(tid, 1, "failed", error="模型故障", auto_fallback=False)
    subtasks.retry(tid, target_model=GEMINI_PEER)
    subtasks.claim()
    subtasks.finish(tid, 2, "failed", error="模型请求超时")
    assert subtasks.claim() is None
    assert subtasks.detail(tid)["target_model"] == GEMINI_PEER
    assert subtasks.retry(tid)["target_model"] == GEMINI_PEER


def test_review_preserves_fallback_and_user_question(monkeypatch, workspace):
    tid = create_task(workspace)
    subtasks.claim()
    subtasks.finish(tid, 1, "failed", error="超时")
    subtasks.claim()
    subtasks.finish(tid, 2, "failed", error="HTTP 503")
    mid = callback(tid)["id"]
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: ["test"])
    monkeypatch.setattr(subtask_review.aux_llm, "complete", lambda *a, **kw: {
        "reply": "备用模型返回 HTTP 503，连通性报告尚无法提交。",
        "options": [{"label": "再换个执行器"}],
    })
    subtask_review.review_subtask(tid, mid)
    receipt = callback(tid)
    assert "连通性报告尚无法提交" in receipt["reply"]
    assert f"{GEMINI} → {GEMINI_PEER}" in receipt["reply"]
    assert subtasks.FAILURE_QUESTION in receipt["reply"]
    assert "再换个执行器" not in receipt["decision"]


def test_agy_idle_timeout_can_hand_off_to_another_executor(monkeypatch, workspace):
    script = workspace / "agy"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(10)\n", encoding="utf8")
    script.chmod(0o700)
    monkeypatch.setattr(config, "AGY_BIN", str(script))
    monkeypatch.setattr(config, "SUBTASK_IDLE_TIMEOUT", 0.05)
    monkeypatch.setattr(subtasks, "routes", lambda: {"agy": ["old"], "codex": [GPT_PEER]})
    storage.write_behavior(f"old -> {GPT_PEER}")
    tid = create_task(workspace, model="old", provider="agy")

    asyncio.run(subtasks.execute(subtasks.claim()))

    task = subtasks.detail(tid)
    assert task["status"] == "queued"
    assert task["target_provider"] == "codex"
    assert task["target_model"] == GPT_PEER
    record = subtasks.claim()
    assert "已静默 0.05 秒" in json.loads(record["retry_context"])["handoff_prompt"]


def test_recovery_retains_handoff_and_queued_followup(workspace):
    tid = create_task(workspace)
    subtasks.claim()
    followup = subtasks.send_message(tid, "核查现有报告附录。", source="drawer")
    msg_id = followup["message"]["id"]
    initial = subtasks._claim_next_pending_message(tid, 1)
    subtasks._complete_subtask_turn(tid, initial.id, "", attempt=1)
    assert subtasks._claim_next_pending_message(tid, 1).id == msg_id
    subtasks.finish(tid, 1, "failed", error="请求超时")
    queued = subtasks.claim()

    # Simulate the backup runner starting the follow-up before a service interruption.
    assert subtasks._claim_next_pending_message(tid, 2).id == msg_id
    subtasks.recover()
    recovered = subtasks.claim()
    assert (recovered["attempt"], recovered["target_model"]) == (3, GEMINI_PEER)
    assert recovered["retry_context"] == queued["retry_context"]
    assert subtasks._claim_next_pending_message(tid, 3).id == msg_id
    subtasks.finish(tid, 3, "failed", error="再次失败")
    assert subtasks.claim() is None
