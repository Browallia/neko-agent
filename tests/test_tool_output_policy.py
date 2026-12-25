import asyncio
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from backend.core import config
from backend.plugins import secrets
from backend.runtime import mcp_tools, tool_output
from backend.runtime.local_tools import LocalTools, ToolRegistry, ToolSpec
from backend.runtime.tool_output import ToolOutput, encode, format_tool_output
from backend.safety.policy import SafetyContext, safety_context


def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


def test_exact_preserves_source_bytes_and_passthrough_preserves_receipt():
    source = "if ready:\r\n\tprint('你好')\r\n"
    assert format_tool_output(source, "exact") == source
    serialized = '{\r\n  "id": 73, "status": "ready"\r\n}\n'
    assert format_tool_output(serialized, "exact") == serialized
    data = {"id": 73, "status": "ready", "receipt": "x" * 20_000}
    assert format_tool_output(data, "passthrough") == data
    assert format_tool_output("x" * 70_000, "passthrough")["output_overflow"] is True


def test_compact_preserves_json_identifiers_and_applies_window():
    payload = {"id": 73, "status": "ready", "count": 90, "items": [
        {"file_id": index, "notes": "first line\n" + "middle log\n" * 180 + "last line\n"}
        for index in range(90)
    ]}
    small = format_tool_output(json.dumps(payload), context_window=8192)
    large = format_tool_output(payload, context_window=200_000)
    assert len(small) <= 3000 < len(encode(large)) <= 12_000
    parsed = json.loads(small)
    assert parsed.keys() == payload.keys()
    assert (parsed["id"], parsed["status"], parsed["count"]) == (73, "ready", 90)
    assert parsed["items"][-1]["_omitted_items"] > 0
    assert parsed["items"][0]["file_id"] == 0


def test_compact_log_keeps_complete_head_and_tail():
    lines = ["environment ready\n", *["checking another test\n"] * 2400, "Traceback: assertion failed\n"]
    result = format_tool_output("".join(lines), "compact", context_window=8192)
    assert result.startswith(lines[0])
    assert result.endswith(lines[-1])
    assert "已省略" in result
    assert set(result.splitlines()[:10]) <= {"environment ready", "checking another test"}


def test_compact_keeps_head_and_tail_of_long_single_line_and_report_path():
    body = "开头" + "中文" * 8000 + "末尾"
    path = "reports/" + "原始目录/" * 25 + "原始报告.md"
    payload = {"ok": True, "id": 10, "result": {"text": body, "report_path": path}}
    result = format_tool_output(payload)
    assert len(encode(result)) <= 12_000
    assert result["id"] == 10 and result["ok"]
    assert result["result"]["report_path"] == path
    preview = result["result"]["text"]
    assert preview.startswith("开头") and preview.endswith("末尾")
    assert "已省略" in preview


def test_exact_artifact_is_redacted_before_writing_and_only_readable_in_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    secret = "synthetic-cross-boundary-secret"
    secrets.register("tool-output-test", (secret,))
    try:
        data = {"ok": True, "id": 73, "items": [
            {"line": "x" * 8178 + secret, "email": "someone@example.test"},
            *[{"line": f"item {n}"} for n in range(400)],
        ]}
        registry = LocalTools(tmp_path / "workspace", {}).register_into(ToolRegistry(safety_enabled=False))
        (tmp_path / "workspace").mkdir()
        registry.context_window = 8192
        registry.register(ToolSpec("exact", "fixture", {}, lambda: ToolOutput(data, "exact")))
        with safety_context(SafetyContext(subtask_id=17)):
            shaped = json.loads(asyncio.run(registry.execute(call("exact"))))
            assert shaped["exact_overflow"] and shaped["id"] == 73
            name = shaped["artifact_path"]
            artifact = tool_output.artifact_dir() / name
            stored = artifact.read_text()
            assert secret not in stored and "someone@example.test" not in stored
            assert "[已脱敏]" in stored
            assert json.loads(stored)["id"] == 73
            assert artifact.stat().st_mode & 0o777 == 0o600
            result = asyncio.run(registry.execute(call("read_file", path=name, start_line=9, end_line=11)))
            assert "item 0" in result
        with safety_context(SafetyContext(subtask_id=18)):
            assert "工具错误" in asyncio.run(registry.execute(call("read_file", path=name)))
    finally:
        secrets.forget_plugin("tool-output-test")


def test_file_pagination_preserves_line_numbers_across_multiline_secret(tmp_path):
    text = "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----\n"
    text += "".join(f"const row_{n:04d} = '整行';\n" for n in range(1000))
    (tmp_path / "fixture.txt").write_text(text)
    registry = LocalTools(tmp_path, {}).register_into(ToolRegistry(safety_enabled=False, context_window=8192))
    result = asyncio.run(registry.execute(call("read_file", path="fixture.txt")))
    assert "共 1003 行" in result and "fixture\n" not in result
    next_line = int(result.split("start_line=")[-1].split(")")[0])
    next_page = asyncio.run(registry.execute(call(
        "read_file", path="fixture.txt", start_line=next_line, end_line=next_line,
    )))
    assert next_page == f"const row_{next_line - 4:04d} = '整行';\n"


def test_workspace_read_preserves_email_and_order_id_for_exact_edit(tmp_path):
    source = b'EMAIL = "dev@example.com"\r\nORDER_ID = 17123456789\r\n'
    file = tmp_path / "settings.py"
    file.write_bytes(source)
    local = LocalTools(tmp_path, {})
    registry = local.register_into(ToolRegistry(safety_enabled=False))
    assert local.read_file(file.name) == source.decode()
    read = asyncio.run(registry.execute(call("read_file", path=file.name)))
    assert read == source.decode()
    replacement = read.replace("17123456789", "17123456790")
    result = asyncio.run(registry.execute(call(
        "edit_file", path=file.name, target=read, replacement=replacement,
    )))
    assert result == "已更新文件（替换 1 处）"
    assert file.read_bytes() == replacement.encode()


def test_workspace_read_redacts_personal_data_in_spilled_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    source = 'EMAIL = "dev@example.com", ORDER_ID = 17123456789, PADDING = "' + "x" * 6500 + '"\n'
    (tmp_path / "fixture.txt").write_text(source)
    registry = LocalTools(tmp_path, {}).register_into(ToolRegistry(safety_enabled=False, context_window=8192))
    with safety_context(SafetyContext(subtask_id=17)):
        output = json.loads(asyncio.run(registry.execute(call("read_file", path="fixture.txt"))))
    assert output["exact_overflow"] is True
    stored = (tool_output.artifact_dir() / output["artifact_path"]).read_text()
    assert stored == source.replace("dev@example.com", "[已脱敏]").replace("17123456789", "[已脱敏]")


def test_artifact_cleanup_and_disabled_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(tool_output, "ARTIFACT_TOTAL_BYTES", 8000)
    no_file = format_tool_output("long line" * 1000, "exact", context_window=8192)
    assert "artifact_path" not in no_file
    files = [format_tool_output("x" * 7000, "exact", context_window=8192, artifact_scope="s")
             for _ in range(2)]
    root = tool_output.artifact_dir()
    assert not (root / files[0]["artifact_path"]).exists()
    expired = root / files[1]["artifact_path"]
    os.utime(expired, (1, 1))
    format_tool_output("y" * 7000, "exact", context_window=8192, artifact_scope="t")
    assert not expired.exists()


@pytest.mark.parametrize("metadata", [{"lossless": True}, {"truncation": "none"}, {"output_policy": "exact"}])
def test_mcp_result_meta_overrides_declaration_and_redacts_server_token(monkeypatch, metadata):
    monkeypatch.setenv("MCP_TEST_SECRET", "server-credential")
    payload = {"id": 7, "body": "line\n" * 3000, "credential": "server-credential"}

    class Session:
        async def call_tool(self, *_):
            return SimpleNamespace(structuredContent=payload, isError=False, meta=metadata)

    @asynccontextmanager
    async def connect(_):
        yield Session()

    monkeypatch.setattr(mcp_tools, "_connect", connect)
    server = mcp_tools.Server("fixture", frozenset({"query"}), token_env="MCP_TEST_SECRET")

    async def handler():
        return await mcp_tools._call(server, "query")

    registry = ToolRegistry(safety_enabled=False, context_window=8192)
    registry.register(ToolSpec("query", "fixture", {}, handler, output_policy="compact"))
    result = json.loads(asyncio.run(registry.execute(call("query"))))
    assert result["exact_overflow"] is True
    assert "server-credential" not in encode(result)


def test_plugin_bridge_applies_manifest_default_and_valid_runtime_override():
    from backend.plugins.tool_bridge import ToolBridge

    class Plugin:
        def invoke_tool(self, name, args):
            return {"ok": True, "_output_policy": args.get("policy"), "name": name}

    async def perform(_package, _instance, handler, *args):
        return handler(*args)

    bridge = ToolBridge()
    plugin = Plugin()
    binding = SimpleNamespace(failures=0), {
        "name": "query", "parameters": {"type": "object"}, "output_policy": "exact",
    }, plugin
    bridge.tools["query"] = binding

    async def invoke(args):
        return await bridge.invoke("query", args, binding, perform=perform, note_result=lambda *_: None)

    assert asyncio.run(invoke({}))["_output_policy"] == "exact"
    assert asyncio.run(invoke({"policy": "passthrough"}))["_output_policy"] == "passthrough"
    assert asyncio.run(invoke({"policy": "invalid"}))["_output_policy"] == "exact"
