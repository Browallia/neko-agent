import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest

from backend.runtime.adapters import agy
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn


@pytest.fixture
def run_agy(monkeypatch, tmp_path):
    monkeypatch.setattr(agy.config, "AGY_BIN", "agy-test")

    def run(packets, *, events=None, **turn_options):
        seen = events if events is not None else []
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "检查工作区"}],
            workdir=str(tmp_path),
            **turn_options,
        )

        @asynccontextmanager
        async def fake_process(cmd, *_args, **_kwargs):
            proc = SimpleNamespace(stdin=BytesIO(), stdout=asyncio.StreamReader())
            for packet in packets:
                proc.stdout.feed_data(json.dumps(packet).encode() + b"\n")
            proc.stdout.feed_eof()
            proc.wait = lambda: asyncio.sleep(0, result=0)
            commands.append(cmd)
            yield proc

        async def collect():
            async for event in agy.AgyAdapter().stream(turn):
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
        "permissions": {"deny": ["read_url(*)", "execute_url(*)"]},
    }
