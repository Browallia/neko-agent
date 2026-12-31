"""P0 context seams and P1 common executor contracts."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace

import pytest

from backend.agent import tools
from backend.core import storage
from backend.core.web_search_config import WebSearchConfig
from backend.runtime import closeout, runners, subtask_review, subtasks
from backend.runtime.adapters import agy, codex, dsh_config
from backend.runtime.adapters.base import RuntimeTurn
from backend.runtime.adapters.claude import ClaudeBareAdapter

from .harness import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
    closeout_text,
    metadata,
)

P0 = pytest.mark.orchestration_p0
P1 = pytest.mark.orchestration_p1
PROVIDERS = ["codex", "claude", "agy", "dsh", "deepseek"]


def tool(harness, name, args):
    with storage.database() as db:
        turn = storage.fetch_turn(db, harness.source)
    ok, payload, _, _ = tools.execute_tool(name, args, turn)
    assert ok, payload
    return payload


@P0
@pytest.mark.parametrize("provider", PROVIDERS)
def test_p0_04_context_survives_worker_runner_and_main_chat(harness, provider):
    parent = harness.dispatch(task_mode="review")
    child = harness.dispatch(
        target_provider=provider, task_mode="review", depends_on=[parent],
        on_dep_fail="continue",
    )
    plan = harness.plan(parent, child)
    harness.adapters["codex"].queue(
        RuntimeEvent("delta", closeout_text("blocked", "只读验证受限")),
        RuntimeEvent("done", meta={"finish_reason": "stop"}),
    )
    asyncio.run(harness.step_subtask())
    assert subtasks.delivery_status(harness.row(parent)) == "blocked"
    assert harness.callbacks(parent)
    asyncio.run(harness.step_subtask())
    child_row = harness.row(child)
    assert child_row["status"] == "done"
    assert metadata(child_row)["sandbox"] == "read-only"
    seen = harness.adapters[provider].turns[-1]
    prompt = seen.user_text if provider != "deepseek" else seen.system_prompt
    assert prompt.count("## 前置依赖子任务交付摘要") == 1
    for fragment in ("delivery_status）：blocked", "closeout.status）：blocked",
                     "closeout.risk）：只读验证受限", "task_mode）：review", "sandbox）：read-only"):
        assert fragment in prompt
    assert harness.plan_row(plan)["status"] == "triggered"
    if provider == "codex":
        harness.main.actions.append(("dispatch_subtask", {
            "title": "续跑下游", "prompt": "根据前置成果完成后续核查",
            "target_provider": "claude", "target_model": "test", "depends_on": [child],
        }))
    asyncio.run(harness.step_continuation())
    assert "只读验证受限" in harness.main.prompts[-1]
    assert "read-only" in harness.main.prompts[-1]
    assert harness.plan_row(plan)["completed_at"]
    if provider == "codex":
        with storage.database() as db:
            downstream = db.execute(
                "SELECT id FROM subtasks WHERE title='续跑下游'"
            ).fetchone()["id"]
        asyncio.run(harness.step_subtask())
        assert harness.row(downstream)["status"] == "done"

    result = tool(harness, "get_subtask_result", {"subtask_id": parent})["subtask"]
    listed = tool(harness, "list_subtasks", {"limit": 4})["subtasks"]
    listed_parent = next(item for item in listed if item["id"] == parent)
    for item in (result, listed_parent):
        assert item["delivery_status"] == "blocked"
        assert item["task_mode"] == "review"
        assert item["sandbox"] == "read-only"
    cb = harness.callbacks(parent)[0]
    assert metadata(harness.row(parent))["callback_deliveries"][str(cb["id"])]["meta"]["sandbox"] == "read-only"
    review = subtask_review._review_payload(parent, {
        "workdir": str(harness.root), "user_question": "核查", "dispatch_reply": "已派发"
    }, {
        "status": "done", "delivery_status": "blocked", "task_mode": "review",
        "sandbox": "read-only", "result": "受限", "attempt": 1,
    }, {"status": "blocked", "risk": "只读验证受限"}, "受限")
    assert (review["delivery_status"], review["task_mode"], review["sandbox"]) == (
        "blocked", "review", "read-only"
    )


@P0
def test_p0_04_followup_and_resume_fallback_keep_digest(harness):
    for provider in ("codex", "claude", "agy", "dsh"):
        parent = harness.dispatch()
        child = harness.dispatch(target_provider=provider, depends_on=[parent], on_dep_fail="continue")
        first = subtasks.claim()
        harness.finish(parent, first["attempt"], "done", closeout_text("blocked", "验证受限"),
                       auto_fallback=False, meta={"sandbox": "read-only"})
        harness.adapters[provider].queue(
            RuntimeEvent("session", "00000000-0000-0000-0000-000000000010"),
            RuntimeEvent("delta", "首轮答复"), RuntimeEvent("done", meta={"finish_reason": "stop"}),
        )
        asyncio.run(harness.step_subtask())
        assert harness.row(child)["status"] == "done"
        tool(harness, "send_subtask_message", {"subtask_id": child, "message": "追问验证依据"})
        asyncio.run(harness.step_subtask())
        turn = harness.adapters[provider].turns[-1]
        prompt = turn.fallback_prompt if provider in ("codex", "claude", "dsh") else turn.user_text
        assert prompt.count("## 前置依赖子任务交付摘要") == 1, provider
        assert "验证受限" in prompt and "追问验证依据" in prompt
        assert subtasks.delivery_status(harness.row(child)) == "done"


@P0
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("access", ["standard", "full_access"])
def test_p0_05_task_mode_sandbox_persisted(harness, provider, access, monkeypatch):
    settings = WebSearchConfig(mode="off", execution_permission_mode=access)
    monkeypatch.setattr(storage, "web_search_settings", lambda: settings)
    for mode, expected in [
        ("execute", "danger-full-access"), ("design", "read-only"),
        ("review", "read-only"), ("research", "read-only"),
    ]:
        tid = harness.dispatch(target_provider=provider, task_mode=mode)
        asyncio.run(harness.step_subtask())
        if settings.full_access and mode != "review":
            expected = "danger-full-access"
        elif provider == "dsh" and mode == "execute":
            expected = "workspace-write"
        turn = harness.adapters[provider].turns[-1]
        assert turn.sandbox == expected
        if provider == "deepseek":
            names = {tool["function"]["name"] for tool in turn.tools or []}
            if mode != "execute":
                assert ("run_command" in names) == (settings.full_access and mode != "review")
                assert not names.intersection({"edit_file", "write_file"})
        else:
            assert turn.allow_native_tools
            if mode != "execute":
                assert "Playwright/Chromium" in turn.user_text and "/tmp" in turn.user_text
                assert "禁止修改业务仓库" in turn.user_text
        # API runtimes do not expose a physical CLI sandbox but persist the policy.
        assert metadata(harness.row(tid))["sandbox"] == expected


@P1
def test_p1_01_runner_result_contract(harness):

    async def noop(*_args):
        return None

    for provider in PROVIDERS:
        adapter = harness.adapters[provider]
        for kind in ("normal", "multi", "empty", "failure", "timeout"):
            if kind == "normal":
                adapter.queue(RuntimeEvent("delta", closeout_text()),
                              RuntimeEvent("done", meta={"finish_reason": "stop"}))
            elif kind == "multi":
                adapter.queue(RuntimeEvent("delta", "第一轮"), RuntimeEvent("turn_boundary"),
                              RuntimeEvent("delta", "第二轮"),
                              RuntimeEvent("done", meta={"finish_reason": "stop"}))
            elif kind == "empty":
                adapter.queue(RuntimeEvent("done", meta={"finish_reason": "stop"}))
            else:
                adapter.queue(failure=(RuntimeIdleTimeout("静默超时") if kind == "timeout"
                                       else RuntimeFailure("执行器故障")))
            task = {"id": 1, "title": "契约测试", "prompt": "完成任务", "target_provider": provider,
                    "target_model": "test", "task_mode": "review", "workdir": str(harness.root)}
            result = asyncio.run(runners.run_subtask(task, [
                {"role": "system", "content": "系统"}, {"role": "user", "content": "完成任务"}
            ], noop, asyncio.Event()))
            assert result.meta["sandbox"] == "read-only", (provider, kind)
            assert isinstance(result.meta["duration_ms"], int), (provider, kind)
            if kind in ("empty", "failure", "timeout"):
                assert result.error and not result.text, (provider, kind)
            else:
                assert result.text, (provider, kind)
                if kind == "normal":
                    parsed, visible = closeout.extract_closeout(result.text)
                    assert parsed["status"] == "done" and "<closeout>" not in visible
                if kind == "multi":
                    assert "第一轮" in result.text and "第二轮" in result.text

        adapter.queue(RuntimeEvent("delta", "取消后不得交付"))
        cancelled = asyncio.Event()
        cancelled.set()
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(runners.run_subtask(task, [
                {"role": "user", "content": "完成任务"}
            ], noop, cancelled))


@P1
@pytest.mark.parametrize("failure,expected", [
    (RuntimeFailure(""), "模型执行失败"),
    (TimeoutError(), "模型执行超时"),
])
def test_p1_01_api_runner_empty_errors_keep_failure_category(harness, monkeypatch, failure, expected):
    class BrokenAdapter:
        async def stream(self, *_args):
            raise failure
            yield  # pragma: no cover

    monkeypatch.setattr(runners.adapters, "get_adapter", lambda _provider: BrokenAdapter())

    async def noop(*_args):
        return None

    result = asyncio.run(runners.run_api_model(
        {"target_provider": "test-api", "target_model": "test", "auxiliary": True,
         "workdir": str(harness.root)},
        [{"role": "user", "content": "检查"}], noop, asyncio.Event(),
    ))
    assert result.error == expected and result.text is None


@P1
def test_p1_01_cli_readonly_argument_mapping(monkeypatch, tmp_path):
    turn = RuntimeTurn(messages=[{"role": "user", "content": "检查"}],
                       sandbox="read-only", allow_native_tools=True, workdir=str(tmp_path))
    claude_args = ClaudeBareAdapter._permission_args(turn)
    assert claude_args[claude_args.index("--permission-mode") + 1] == "dontAsk"
    assert "Bash" not in claude_args[claude_args.index("--tools") + 1]
    monkeypatch.setattr(dsh_config, "_sandbox_probe", lambda: True)
    patch = dsh_config.patch(turn, "headless")
    assert next(item for item in patch if item.get("id") == "sandbox-policy")["config"]["mode"] == "read-only"

    requests = []

    class Rpc:
        async def request(self, method, payload, **_kwargs):
            requests.append((method, payload))
            if method == "thread/resume":
                raise RuntimeFailure("原会话不可用")
            if method == "turn/start":
                return {"turn": {"id": "new-turn"}}
            return {"thread": {"id": "new-thread"}}

        async def next_notification(self, *_args):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    @asynccontextmanager
    async def codex_process(*_args, **_kwargs):
        yield object()

    async def initialize(*_args):
        return Rpc(), False

    codex_adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(codex_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(codex_adapter, "_env", lambda: {})
    monkeypatch.setattr(codex_adapter, "_initialize", initialize)
    monkeypatch.setattr(codex, "managed_process", codex_process)
    monkeypatch.setattr(codex.config, "CODEX_BIN", "fake-codex")

    async def codex_start():
        async with aclosing(codex_adapter.stream(turn)) as stream:
            assert (await anext(stream)).kind == "session"

    asyncio.run(codex_start())
    assert requests[0][0] == "thread/start"
    assert requests[0][1]["sandbox"] == "read-only"
    assert requests[0][1]["approvalPolicy"] == "never"

    resume_turn = RuntimeTurn(
        messages=turn.messages, workdir=turn.workdir, sandbox="read-only",
        allow_native_tools=True, session_id="00000000-0000-0000-0000-000000000010",
        fallback_prompt="恢复失败后重放完整上下文",
    )
    requests.clear()
    asyncio.run(_consume_codex_resume(codex_adapter, resume_turn, requests))
    assert [method for method, _ in requests[:2]] == ["thread/resume", "thread/start"]
    assert requests[0][1]["excludeTurns"] is True
    assert all(payload["sandbox"] == "read-only" for _, payload in requests[:2])

    captured = []

    @asynccontextmanager
    async def agy_process(argv, *_args, **_kwargs):
        captured.extend(argv)
        yield SimpleNamespace(stdout=object(), stdin=SimpleNamespace(close=lambda: None))

    async def agy_line(*_args, **_kwargs):
        return b'{"event":"init"}'

    monkeypatch.setattr(agy, "managed_process", agy_process)
    monkeypatch.setattr(agy, "read_stdout_line", agy_line)
    monkeypatch.setattr(agy.config, "AGY_BIN", "fake-agy")

    async def agy_start():
        async with aclosing(agy.AgyAdapter().stream(turn)) as stream:
            assert (await anext(stream)).kind == "progress"
            assert (await anext(stream)).kind == "progress"

    asyncio.run(agy_start())
    assert captured[captured.index("--mode") + 1] == "plan"
    assert "--sandbox" in captured and "--disable-slash-commands" in captured
    assert agy._READ_ONLY_PROMPT in captured[captured.index("--print") + 1]


async def _consume_codex_resume(adapter, turn, requests):
    async with aclosing(adapter.stream(turn)) as stream:
        assert (await anext(stream)).meta["resumed"] is False
        assert (await anext(stream)).kind == "progress"
        assert (await anext(stream)).kind == "done"
    turn_start = next(payload for method, payload in requests if method == "turn/start")
    assert turn_start["input"][0]["text"] == turn.fallback_prompt
