import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest

from backend.agent import cli_chat, taint_policy
from backend.core import storage
from backend.core.web_search_config import WebSearchConfig
from backend.runtime.adapters import agy
from backend.runtime.adapters.base import (
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeTurn,
)
from backend.runtime.web_routing import NativeSearchFailure


@pytest.fixture
def run_agy(monkeypatch, tmp_path):
    monkeypatch.setattr(agy.config, "AGY_BIN", "agy-test")

    def run(
        packets, *, events=None, exit_code=0, stderr="", cancel_event=None,
        stdout_eof=True, **turn_options,
    ):
        seen = events if events is not None else []
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "检查工作区"}],
            workdir=str(tmp_path),
            **turn_options,
        )

        @asynccontextmanager
        async def fake_process(cmd, *_args, **_kwargs):
            proc = SimpleNamespace(
                stdin=BytesIO(), stdout=asyncio.StreamReader(), stderr_tail=stderr.encode(),
            )
            for packet in packets:
                proc.stdout.feed_data(json.dumps(packet).encode() + b"\n")
            if stdout_eof:
                proc.stdout.feed_eof()
            proc.wait = lambda: asyncio.sleep(0, result=exit_code)
            commands.append(cmd)
            yield proc

        async def collect():
            async for event in agy.AgyAdapter().stream(turn, cancel_event):
                seen.append(event)

        commands = []
        monkeypatch.setattr(agy, "managed_process", fake_process)
        asyncio.run(collect())
        return seen, commands[0]

    return run


def _result(**overrides):
    return {
        "event": "result",
        "result": {"status": "SUCCESS", "response": "", **overrides},
    }


@pytest.mark.parametrize(
    ("result_fields", "message"),
    [
        (
            {"denied_actions": [{"action": "command", "display_name": "Bash"}]},
            "agy CLI 权限被拒绝（Bash）且未返回有效正文",
        ),
        ({"denied_actions": [{"action": "command"}]}, "权限被拒绝（command）"),
        ({}, "agy CLI 输出为空"),
        ({"response": " \n "}, "agy CLI 输出为空"),
        (
            {"status": "ERROR", "error": {"message": "转发失败"}},
            "agy CLI 输出为空（转发失败）",
        ),
    ],
)
def test_zero_exit_with_empty_response_fails(run_agy, result_fields, message):
    events = []
    with pytest.raises(RuntimeFailure) as exc:
        run_agy([{"event": "init"}, _result(**result_fields)], events=events)

    assert message in str(exc.value)
    assert not any(event.kind in {"delta", "done"} for event in events)
    meta = next(event.value for event in events if event.kind == "meta")
    assert meta["exit_code"] == 0
    assert meta["status"] == result_fields.get("status", "SUCCESS")
    assert meta["denied_actions"] == result_fields.get("denied_actions", [])
    assert meta["error"] == (result_fields.get("error") or {}).get("message")


@pytest.mark.parametrize(
    ("packets", "live", "answer"),
    [
        (
            [
                {"event": "step_update", "step_update": {
                    "step_type": "agent_response", "text_delta": "流式正文",
                }},
                _result(response="  "),
            ],
            ["流式正文"],
            "流式正文",
        ),
        ([_result(response=" 正常正文 ")], [], "正常正文"),
        (
            [{"response": "兼容正文"}, {"response": ""}, _result()],
            [],
            "兼容正文",
        ),
    ],
)
def test_stream_preserves_text_delivery(run_agy, packets, live, answer):
    events, _ = run_agy(packets)
    assert [event.value for event in events if event.kind == "live_delta"] == live
    assert [event.value for event in events if event.kind == "delta"] == [answer]
    assert events[-1].kind == "done"


def test_step_updates_use_state_and_tool_info(run_agy, tmp_path):
    read = {"name": "read_file", "parameters": {"Path": str(tmp_path / "README.md")}}
    command = {"name": "run_command", "parameters": {"CommandLine": "ls -la"}}
    updates = [
        (2, "ACTIVE", read, {}),
        (2, "DONE", {**read, "output": "文件已读取"}, {"duration_seconds": 0.125}),
        (3, "ACTIVE", command, {}),
        (3, "ERROR", {**command, "error": {"message": "Bash 权限被拒绝"}}, {}),
    ]
    packets = [
        {"event": "step_update", "step_update": {
            "step_type": "tool",
            "step_index": index,
            "state": state,
            "tool_info": info,
            **extra,
        }}
        for index, state, info, extra in updates
    ]
    events, _ = run_agy([*packets, _result(response="分析完成")])
    reading, read_done, running, failed = [
        event.value for event in events if event.kind == "step"
    ]

    assert reading["item_id"] == read_done["item_id"] == "agy-2"
    assert running["item_id"] == failed["item_id"] == "agy-3"
    assert reading["status"] == running["status"] == "running"
    assert read_done["status"] == "done"
    assert read_done["kind"] == "file_read"
    assert read_done["title"] == "读取 README.md"
    assert read_done["output_preview"] == "文件已读取"
    assert read_done["duration_ms"] == 125
    assert failed["status"] == "failed"
    assert failed["kind"] == "command"
    assert failed["title"] == "ls -la"
    assert "执行失败" in failed["summary"]
    assert "Bash 权限被拒绝" in failed["output_preview"]


@pytest.mark.parametrize(
    ("invalid", "expected_steps"),
    [
        ("unknown_step", ["message", "file_read"]),
        (["malformed"], ["file_read"]),
        (42, ["file_read"]),
        (None, ["file_read"]),
    ],
)
def test_malformed_stream_frames_degrade_safely(run_agy, invalid, expected_steps):
    events, _ = run_agy([
        invalid,
        {"event": "step_update", "step_update": invalid},
        {"event": "step_update", "step_update": {
            "step_type": invalid, "text_delta": "流式正文",
        }},
        {"event": "step_update", "step_update": {
            "step_type": "tool", "tool_info": invalid, "tool_call": invalid,
            "tool_name": 7, "name": "read_file", "arguments": invalid, "error": invalid,
        }},
        _result(response="正文", usage=invalid, denied_actions=42),
        {"event": "result", "result": invalid},
    ])

    assert [event.value for event in events if event.kind == "live_delta"] == ["流式正文"]
    assert [event.value["kind"] for event in events if event.kind == "step"] == expected_steps
    assert [event.value for event in events if event.kind == "delta"] == ["正文"]
    assert not any(event.kind == "usage" for event in events)
    assert next(event.value for event in events if event.kind == "meta")["denied_actions"] == []
    assert events[-1].kind == "done"


def test_malformed_result_without_text_fails_through_runtime_contract(run_agy):
    with pytest.raises(RuntimeFailure, match="agy CLI 输出为空"):
        run_agy([{"event": "result", "result": ["malformed"]}])


@pytest.mark.parametrize("boolean", [True, False])
def test_boolean_numbers_are_ignored(run_agy, boolean):
    events, _ = run_agy([
        {"event": "step_update", "step_update": {
            "step_type": "tool", "step_index": boolean, "state": "DONE",
            "duration_seconds": boolean, "tool_name": "run_command", "exit_code": boolean,
        }},
        _result(response="正文", usage={"total_tokens": boolean}),
    ])

    step = next(event.value for event in events if event.kind == "step")
    assert step["item_id"] == "agy-tool-0"
    assert step["status"] == "done"
    assert step["duration_ms"] is None
    assert not any(event.kind == "usage" for event in events)


def test_same_state_step_emits_updated_output_preview(run_agy):
    update = {
        "step_type": "tool", "step_index": 0, "state": "DONE", "tool_name": "read_file",
    }
    packets = [
        {"event": "step_update", "step_update": {**update, "output": output}}
        for output in ("", "补充输出", "补充输出")
    ]
    events, _ = run_agy([*packets, _result(response="正文", usage={"total_tokens": 0})])

    steps = [event.value for event in events if event.kind == "step"]
    assert [step["output_preview"] for step in steps] == [None, "补充输出"]
    assert all(step["item_id"] == "agy-0" and step["status"] == "done" for step in steps)
    assert [event.value for event in events if event.kind == "usage"] == [0]


def test_prompt_tokens_are_context_depth_for_text_turn(run_agy):
    events, _ = run_agy([_result(response="完成", usage={
        "prompt_tokens": 1800, "completion_tokens": 100,
    })])
    usage = next(event for event in events if event.kind == "usage")
    assert usage.meta["input_tokens"] == 1800
    assert usage.meta["context_tokens"] == 1800


@pytest.mark.parametrize(
    ("exit_code", "error", "stderr", "web_backend", "failure_type"),
    [
        (0, None, "", "builtin", RuntimeFailure),
        (0, {"message": "转发失败"}, "", "builtin", RuntimeFailure),
        (0, None, "进程诊断", "builtin", RuntimeFailure),
        (7, None, "", "builtin", RuntimeFailure),
        (7, {"message": "转发失败"}, "进程诊断", "builtin", RuntimeFailure),
        (7, {"message": "转发失败"}, "web_search denied", "native", NativeSearchFailure),
    ],
)
def test_denied_actions_are_redacted_and_keep_error_context(
    run_agy, tmp_path, exit_code, error, stderr, web_backend, failure_type,
):
    workdir = str(tmp_path)
    secret = "sk-proj-AbcDeF0123456789xYz"
    denied = [
        {
            "action": f"read {workdir}/README.md",
            "display_name": f"读取 {workdir}/README.md {secret}",
            "arguments": {"token": secret},
        },
        {"action": "command", "display_name": ["malformed"]},
        f"retry {secret}",
        [secret],
        42,
        None,
    ]
    events = []
    stderr_line = f"{stderr} {workdir}/stderr.log {secret}" if stderr else ""
    with pytest.raises(failure_type) as exc:
        run_agy(
            [_result(denied_actions=denied, error=error)],
            events=events, exit_code=exit_code, stderr=stderr_line, web_backend=web_backend,
        )

    message = str(exc.value)
    assert "权限被拒绝（读取 README.md [已隐藏]、command、retry [已隐藏]）" in message
    if error:
        assert error["message"] in message
    if exit_code:
        assert f"退出码 {exit_code}" in message
    if stderr:
        assert f"{stderr} stderr.log [已隐藏]" in message
    assert workdir not in message and secret not in message
    meta = next(event.value for event in events if event.kind == "meta")
    assert meta["denied_actions"] == [
        {"action": "read README.md", "display_name": "读取 README.md [已隐藏]"},
        {"action": "command"},
        {"action": "retry [已隐藏]"},
    ]
    assert meta["exit_code"] == exit_code
    assert meta["error"] == (error["message"] if error else None)


@pytest.mark.parametrize("allow_native_tools", [True, False])
def test_nonzero_exit_keeps_existing_answer_policy(run_agy, allow_native_tools):
    options = {"exit_code": 4, "stderr": "进程失败", "allow_native_tools": allow_native_tools}
    with pytest.raises(RuntimeFailure, match="退出码 4.*进程失败"):
        run_agy([_result()], **options)

    if allow_native_tools:
        events, _ = run_agy([_result(response="正文")], **options)
        assert [event.value for event in events if event.kind == "delta"] == ["正文"]
        assert events[-1].kind == "done"
    else:
        with pytest.raises(RuntimeFailure, match="退出码 4.*进程失败"):
            run_agy([_result(response="正文")], **options)


def test_cancel_event_interrupts_stream(run_agy):
    cancel_event = asyncio.Event()
    cancel_event.set()
    events = []
    with pytest.raises(asyncio.CancelledError, match="runtime cancelled"):
        run_agy([], events=events, cancel_event=cancel_event, stdout_eof=False)

    assert [event.kind for event in events] == ["progress"]


def test_idle_timeout_interrupts_stream(run_agy):
    events = []
    with pytest.raises(RuntimeIdleTimeout, match="模型长时间无响应"):
        run_agy([], events=events, idle_timeout=0.01, stdout_eof=False)

    assert [event.kind for event in events] == ["progress"]


@pytest.mark.parametrize(
    ("sandbox", "allow_native_tools", "read_only"),
    [
        ("read-only", True, True),
        ("workspace-write", False, True),
        ("workspace-write", True, False),
    ],
)
def test_read_only_cli_and_prompt(run_agy, sandbox, allow_native_tools, read_only):
    _, cmd = run_agy(
        [_result(response="分析完成")],
        sandbox=sandbox,
        allow_native_tools=allow_native_tools,
        web_backend="builtin",
    )
    assert cmd[cmd.index("--mode") + 1] == ("plan" if read_only else "auto")
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert ("--sandbox" in cmd) == read_only
    assert ("--disable-slash-commands" in cmd) == read_only
    prompt = cmd[cmd.index("--print") + 1]
    if read_only:
        assert prompt.startswith("检查工作区\n\n")
        assert "不要调用 run_command、Bash" in prompt
        assert all(tool in prompt for tool in (
            "list_dir", "read_file", "view_file", "grep_search", "find_by_name",
        ))
    else:
        assert prompt == "检查工作区"
    assert json.loads(cmd[cmd.index("--settings") + 1]) == {
        "permissions": {"deny": ["read_url(*)", "execute_url(*)", "search_web(*)", "google_search(*)"]},
    }


@pytest.mark.parametrize(("name", "step_kind", "source"), [
    ("google_search", "web", "native:web"),
    ("grep_search", "search", None),
])
def test_print_stream_distinguishes_external_search_from_local_grep(run_agy, name, step_kind, source):
    events, _ = run_agy([{"event": "step_update", "step_update": {
        "step_type": "tool", "tool_name": name, "step_id": "a", "state": "done",
    }}, _result(response="已核对。")])
    step, = [event for event in events if event.kind == "step"]
    assert step.value["kind"] == step_kind
    assert taint_policy.native_step_source(step.value, step.meta, command_may_network=True) == source


@pytest.mark.parametrize(("tool", "mode", "expected"), [
    ({}, "native", ("native:web_opaque",)),
    ({"name": "google_search", "kind": "search"}, "off", ("native:web",)),
    ({"kind": "fetch"}, "native", ("native:web", "native:web_opaque")),
    ({"title": "mcp__neko_app__search_tools"}, "off", ("native:mcp",)),
])
def test_image_acp_native_web_uses_opaque_guard_and_projects_known_calls(
    memory_trust_home, monkeypatch, tool, mode, expected,
):
    monkeypatch.setattr(agy.config, "AGY_BIN", "agy-test")
    adapter = agy.AgyAdapter()
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content, reply, created_at, archived) VALUES('image', '', CURRENT_TIMESTAMP, 0)").lastrowid

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield object()

    class Rpc:
        def __init__(self, *args, **kwargs):
            pass

        async def request(self, method, params, **kwargs):
            if method == "initialize":
                return {"agentCapabilities": {"promptCapabilities": {"image": True}}}
            if method == "session/new":
                return {"sessionId": "img", "modes": {"currentModeId": "plan"}}
            if method == "session/prompt":
                assert any(block["type"] == "image" for block in params["prompt"])
                with storage.database() as db:
                    assert storage.turn_taint_sources(db, mid) == ((taint_policy.OPAQUE_WEB,) if mode == "native" else ())
                return {"text": "已查看。"}
            return {}

        def drain_notifications(self):
            if tool:
                for update in [
                    {"sessionUpdate": "tool_call", "toolCallId": "a", "status": "in_progress", **tool},
                    {"sessionUpdate": "tool_call_update", "toolCallId": "a", "status": "completed"},
                ]:
                    yield {"method": "session/update", "params": {"sessionId": "img", "update": update}}

    monkeypatch.setattr(agy, "managed_process", process)
    monkeypatch.setattr(agy, "JsonRpcChannel", Rpc)
    events = list(cli_chat.stream(
        "agy", "default", [{"role": "user", "content": "image"}], [],
        images=[("image/png", b"image bytes")], trust_turn_id=mid,
        web_settings=WebSearchConfig.parse({"web_search_mode": mode}),
    ))
    assert any(event.get("delta") == "已查看。" for event in events)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == expected
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == any(
            taint_policy.is_sticky_source(source) for source in expected
        )


def test_isolated_auxiliary_acp_uses_supported_logging_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(agy.config, "AGY_BIN", "agy-test")
    calls = []

    @asynccontextmanager
    async def process(cmd, cwd, *_args, **_kwargs):
        acp = cmd[cmd.index("acp") + 1:]
        assert acp == ["--sandbox", "--disable-telemetry", "--include-default-customizations=false",
                       "--log-file", str(tmp_path / "acp.log")]
        assert cwd == str(tmp_path)
        yield object()

    class Rpc:
        def __init__(self, *_args, **_kwargs):
            pass

        async def request(self, method, params, **_kwargs):
            calls.append(method)
            if method == "session/new":
                assert params == {"cwd": str(tmp_path), "mcpServers": [],
                                  "_meta": {"antigravity": {"disableBuiltInTools": True}}}
                return {"sessionId": "test", "modes": {"currentModeId": "plan"}}
            if method == "session/prompt":
                return {"text": '{"assignments":[]}'}
            return {}

        def drain_notifications(self):
            return ()

    async def collect():
        turn = RuntimeTurn(messages=[{"role": "user", "content": "Classify turns"}], workdir=str(tmp_path),
                           auxiliary=True, isolated_auxiliary=True, sandbox="read-only", allow_native_tools=False)
        return [ev.value async for ev in agy.AgyAdapter().stream(turn) if ev.kind == "delta"]

    monkeypatch.setattr(agy, "managed_process", process)
    monkeypatch.setattr(agy, "JsonRpcChannel", Rpc)
    assert asyncio.run(collect()) == ['{"assignments":[]}']
    assert calls == ["initialize", "session/new", "session/set_mode", "session/prompt"]
