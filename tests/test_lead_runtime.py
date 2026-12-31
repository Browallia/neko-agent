"""Project boundary tests using real task storage, tool policy and loopback routes."""

import asyncio
import json
import os
import socket
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend.agent.tools import execute_tool
from backend.api.chat import ChatExecution
from backend.api.plugins import router
from backend.core import storage
from backend.plugins import manager
from backend.plugins.models import Package, PluginError
from backend.plugins.modules import PluginGeneration
from backend.plugins.sdk import PluginBase, RuntimeExecutionPort
from backend.runtime import app_mcp, budget_guard, session_input, subtasks
from backend.runtime.adapters import RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.base import RunnerResult
from backend.runtime.adapters.codex import CodexAppServerAdapter, _thread_id
from backend.runtime.lead import (
    TASK_TOOLS,
    LeadTurn,
    OwnerAccess,
)
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, get_policy_engine, safety_context

PROJECT_PLUGIN = "neko-plugin-dev-projects"
PROJECT_TOOLS = ("inspect_project", "update_project", "follow_git")


def access_for(host, plugin_id=PROJECT_PLUGIN):
    package = Package(
        {"id": plugin_id, "permissions": ["runtime:invoke", "runtime:owner"]},
        host.root, False, {}, "digest", True, {}, {}, approved=True,
    )
    host.packages[package.id] = package
    gen = package.generation = PluginGeneration(
        package, deliver=host.deliver, perform=host.perform, note_result=host.note_result
    )
    gen.loading = False
    gen.instance = package.instance = PluginBase(None)
    return OwnerAccess(host, gen)


def test_owner_binding_uses_manifest_not_project_names(memory_trust_home):
    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host, "example-notebook")
        package = access.generation.package
        tool = dict(name="read_note", description="查看笔记", risk_level="L1",
                    owner_binding={"id": "note_id"}, scope="owner",
                    parameters={"type": "object", "properties": {"note_id": {"type": "string"}}})
        package.manifest.update(tools=[tool], runtime={})
        host.rebuild_tools()
        turn = LeadTurn(access, access.owner("note"), uuid4(), asyncio.Event(), None)
        assert turn.owner == "example-notebook/note"
        assert not turn.schemas["read_note"]["function"]["parameters"]["properties"]
        assert not (await turn.invoke("read_note", {"note_id": "other"}, "spoof"))["ok"]

    asyncio.run(run())


def test_port_and_worker_cannot_supply_identity(memory_trust_home):
    async def run():
        port = RuntimeExecutionPort()
        assert port.caller_owner() is None
        with pytest.raises(PermissionError):
            port.list_tasks("p")
        for key in ("owner_id", "owner", "_lead", "_plugin_mcp"):
            with pytest.raises(PermissionError):
                await port.run_turn({key: "p"}, [], None, asyncio.Event())
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        for key in ("", "p/2", "..", "main:p"):
            with pytest.raises(ValueError):
                access.owner(key)
        port = RuntimeExecutionPort(_owners=access)
        with pytest.raises(ValueError):
            await port.run_turn({"owner_id": "p", "request_id": "missing"}, [], None, asyncio.Event())
        access.generation.package.approved = False
        with pytest.raises(PermissionError):
            port.list_tasks("p")
        assert not (await host.deliver_task(f"{PROJECT_PLUGIN}/p", {}))["accepted"]

    asyncio.run(run())
    ctx = {"plugin_only": True, "turn": {"subtask_id": 7}}
    for name in (*TASK_TOOLS, f"plugin__{PROJECT_PLUGIN}__create_project"):
        assert not app_mcp.execute_mcp_call(name, {}, ctx)["ok"]
        assert not app_mcp.execute_mcp_call("invoke_app_tool", {"name": name}, ctx)["ok"]
        with safety_context(SafetyContext(scope_type="subtask", subtask_id=7)):
            assert not execute_tool(name, {}, {})[0]


def test_project_resume_requires_the_original_codex_thread(memory_trust_home):
    sid = str(uuid4())
    response = {"thread": {"id": sid}}
    assert _thread_id(response, RuntimeTurn(messages=[], owner_tools=True)) == sid
    resumed = RuntimeTurn(messages=[], owner_tools=True, session_id=sid, require_session=True)
    assert _thread_id(response, resumed) == sid
    for invalid in (None, {}, {"thread": {"id": "invalid"}}, {"thread": {"id": str(uuid4())}}):
        with pytest.raises(RuntimeFailure):
            _thread_id(invalid, resumed)

    async def run():
        port = RuntimeExecutionPort(_owners=access_for(manager.PluginManager(memory_trust_home)))
        task = dict(owner_id="p", request_id=str(uuid4()), target_provider="codex",
                    require_session=True, prompt="继续核对")
        for invalid in ("", "invalid"):
            with pytest.raises(ValueError):
                await port.run_turn({**task, "native_session_id": invalid}, [], None, asyncio.Event())
        result = await port.run_turn(
            {**task, "target_provider": "ollama", "native_session_id": sid}, [], None, asyncio.Event()
        )
        assert "不能续接" in result.error
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM budget_ledger").fetchone()

    asyncio.run(run())


@pytest.mark.skipif("NEKO_TEST_CODEX_BIN" not in os.environ, reason="需要本机 Codex CLI")
def test_installed_codex_reopens_project_thread(memory_trust_home, monkeypatch):
    """Exercise two app-server processes without login, inference or synthetic replies."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from backend.core import config
    from backend.plugins.sdk import CodexProfileSpec, ModelDescriptor
    from backend.runtime import app_mcp
    from backend.runtime.adapters.registry import _ADAPTERS
    from backend.runtime.codex_profiles import HostCodexProfileFactory

    # Reproduce an MCP provider slower than CLI startup. No external endpoint.
    original = app_mcp.app_mcp_server

    def delayed(*args, **kwargs):
        server = original(*args, **kwargs)
        server["args"] = ["-c", "import time,runpy;time.sleep(1.8);runpy.run_module('backend.runtime.app_mcp',run_name='__main__')"]
        return server

    monkeypatch.setattr(app_mcp, "app_mcp_server", delayed)
    monkeypatch.setenv("HOME", str(memory_trust_home))
    monkeypatch.setattr(config, "CODEX_BIN", os.environ["NEKO_TEST_CODEX_BIN"])
    requests = []

    class Offline(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_error(400, "offline")

    async def run():
        port = RuntimeExecutionPort(_owners=access_for(manager.PluginManager(memory_trust_home)))
        task = dict(owner_id="p", target_provider="codex", target_model="sample",
                    workdir=str(memory_trust_home))
        sessions = []

        async def session(value):
            sessions.append(value)

        async def progress(_):
            pass

        preferences = ["pref-alpha", "pref-beta", storage.BEHAVIOR_HEADING]
        for prompt, preference in zip(("first-project-input", "next-project-input", "clear-project-input"), preferences, strict=True):
            monkeypatch.setattr(storage, "read_behavior", lambda value=preference: value)
            rid = str(uuid4())
            with session_input.incoming(port._owners.generation.package, {"request_id": rid, "text": prompt}, ["p"]):
                assert port.bind_session_input("p", rid, prompt)
            result = await port.run_turn(
                dict(task, request_id=rid, prompt=prompt, input_text=prompt), [], progress, asyncio.Event(),
                on_session=session,
            )
            assert result.error and not result.text
            assert sessions and result.meta.get("thread_id") == sessions[0], result.error
            task.update(native_session_id=sessions[0], require_session=True)
        rid = str(uuid4())
        with session_input.incoming(port._owners.generation.package, {"text": "do-not-send"}, ["p"]):
            assert port.bind_session_input("p", rid, "do-not-send")
        missing = await port.run_turn(
            dict(task, native_session_id=str(uuid4()), request_id=rid, prompt="do-not-send", input_text="do-not-send"),
            [], progress, asyncio.Event(), on_session=session,
        )
        assert missing.error and not missing.meta.get("thread_id")
        assert missing.meta.get("session_unavailable"), missing.error
        assert len(sessions) == 3 and len(set(sessions)) == 1
        assert len(requests) == 3
        assert "first-project-input" in json.dumps(requests[0]["input"])
        assert "first-project-input" in json.dumps(requests[1]["input"])
        assert "next-project-input" in json.dumps(requests[1]["input"])
        for i, request in enumerate(requests):
            current = json.dumps(request["input"][-1])
            assert "Shared rules (behavior.md)" in current
            if i < 2:
                assert preferences[i] in current
            else:
                assert "pref-alpha" not in current and "pref-beta" not in current
            tools = json.dumps(request["tools"])
            assert "neko_app" in tools
            assert {name for name in TASK_TOOLS if name in tools} == (
                set(TASK_TOOLS)
            )
            assert "invoke_app_tool" not in tools

    with ThreadingHTTPServer(("127.0.0.1", 0), Offline) as server:
        factory = HostCodexProfileFactory(memory_trust_home, "test-plugin")
        adapter = factory.create_adapter(CodexProfileSpec(
            "test-profile", "Local", f"http://127.0.0.1:{server.server_port}/v1",
            models=(ModelDescriptor("sample"),), default_model="sample",
        ))
        monkeypatch.setitem(_ADAPTERS, "codex", adapter)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            asyncio.run(asyncio.wait_for(run(), 30))
        finally:
            server.shutdown()
            thread.join()


def test_main_message_linked_to_task_is_not_a_worker(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','核对','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    args = {"prompt": "检查", "target_provider": "ollama"}
    first = execute_tool("dispatch_subtask", args, {"id": mid})[1]
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    assert turn["subtask_id"] == first["subtask_id"]
    lookup = {"subtask_id": first["subtask_id"]}
    assert execute_tool("get_subtask_result", lookup, turn)[0]
    assert "dispatch_subtask" in {t.name for t in app_mcp.list_mcp_tools({"turn": turn})}
    assert execute_tool("dispatch_subtask", args, turn)[0]
    with safety_context(SafetyContext(scope_type="subtask", subtask_id=first["subtask_id"])):
        assert not execute_tool("dispatch_subtask", args, turn)[0]
        assert not execute_tool("get_subtask_result", lookup, turn)[0]
    assert not app_mcp.execute_mcp_call("dispatch_subtask", args, {
        "plugin_only": True, "turn": turn,
    })["ok"]


def test_global_task_interventions_preserve_project_delivery(memory_trust_home, monkeypatch):
    from backend.runtime import owned_tasks

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    owner = f"{PROJECT_PLUGIN}/p"
    tid = owned_tasks.dispatch(owner, str(uuid4()), {"prompt": "检查", "target_provider": "ollama"})["id"]
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','跟进','',?,0)",
            (subtasks.now(),),
        ).lastrowid
    personal = subtasks.enqueue_for_message(mid, "work", "个人任务", target_provider="ollama")
    with storage.database() as db:
        turn = storage.fetch_turn(db, mid)
    assert turn["subtask_id"] == personal["id"]
    lookup = {"subtask_id": tid}
    # Neither a main message ID nor a model-supplied owner grants cross-project access.
    assert not execute_tool("get_subtask_result", lookup, turn)[0]
    assert not execute_tool("cancel_subtask", lookup, turn)[0]
    assert [s["id"] for s in execute_tool("list_subtasks", {}, turn)[1]["subtasks"]] == [personal["id"]]
    with safety_context(SafetyContext(scope_type="main_chat", message_id=mid)):
        tasks = execute_tool("list_subtasks", {}, turn)[1]["subtasks"]
        assert {s["id"]: s["owner"] for s in tasks} == {personal["id"]: "main", tid: owner}
        turn["_known_tasks"] = {s["id"] for s in tasks}
        assert execute_tool("get_subtask_result", lookup, turn)[1]["subtask"]["owner"] == owner
        assert not execute_tool("cancel_subtask", {**lookup, "owner": owner}, turn)[0]
        assert execute_tool("cancel_subtask", lookup, turn)[0]
        sent = execute_tool("send_subtask_message", {**lookup, "message": "继续"}, turn)
        assert sent[0] and sent[1]["action"] == "resumed"
        assert sent[3]["anchor_message_id"] is None
        assert execute_tool("cancel_subtask", lookup, turn)[0]
        assert execute_tool("retry_subtask", lookup, turn)[0]
    row = subtasks.detail(tid)
    assert row["owner"] == owner and row["attempt"] == 3
    assert row["message_id"] is row["anchor_message_id"] is None
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert db.execute("SELECT DISTINCT owner FROM owned_outbox").fetchone()[0] == owner


def test_same_tool_name_is_bound_to_the_calling_session(memory_trust_home, monkeypatch):
    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        project = host.packages[PROJECT_PLUGIN]
        project.official = True
        tool = dict(name="follow_git", description="关注", risk_level="L1",
                    parameters={"type": "object", "properties": {}, "additionalProperties": False})
        scoped = dict(tool, scope="owner", side_effect="write", owner_binding={"id": "project_id"}, parameters={
            **tool["parameters"], "properties": {"project_id": {"type": "string"}}, "required": ["project_id"],
        })
        project.manifest.update(tools=[scoped], runtime={})
        git = Package(
            {"id": "git", "permissions": [], "tools": [tool]}, memory_trust_home,
            True, {}, "digest", True, {}, {}, instance=PluginBase(None),
        )
        host.packages[git.id] = git
        host.rebuild_tools()
        assert [s["function"]["name"] for s in host.schemas()] == ["follow_git"]
        assert host.binding("follow_git")[0] is git
        calls = []

        async def invoke(name, args):
            calls.append((name, args, access.caller_owner()))
            return {"ok": True}

        monkeypatch.setattr(project.instance, "invoke_tool", invoke, raising=False)
        turn = LeadTurn(access, access.owner("p"), uuid4(), asyncio.Event(), memory_trust_home)
        turn.session_title = "项目甲"
        params = turn.schemas["follow_git"]["function"]["parameters"]
        canonical = f"plugin__{project.id}__follow_git"
        with pytest.raises(PluginError, match="独立会话"):
            await host.invoke(canonical, {"project_id": "p"}, host.binding(canonical))
        assert "project_id" not in params["properties"] and not params["required"]
        assert not (await turn.invoke("follow_git", {"project_id": "q"}, "foreign"))["ok"]
        invocation = asyncio.create_task(turn.invoke("follow_git", {}, "local"))
        broker = get_approval_broker()
        async with asyncio.timeout(3):
            while not (pending := broker.list_approvals(status="pending")):  # noqa: ASYNC110 - cross-thread publication
                await asyncio.sleep(0.01)
        (card,) = pending
        assert card["risk_level"] == "L1" and card["tool_name"] == canonical
        assert card["impact_scope"]["session_title"] == "项目甲"
        assert "修改" in card["action_summary"] and "只读" not in card["action_summary"]
        assert not calls
        broker.resolve(card["id"], "once")
        assert (await invocation)["ok"]
        assert calls == [("follow_git", {"project_id": "p"}, access.owner("p"))]
        assert access.caller_owner() is None
        assert scoped["parameters"]["required"] == ["project_id"]

    asyncio.run(run())


def user_turn(access, owner, request, cancel, workdir):
    turn = LeadTurn(access, owner, request, cancel, workdir)
    text = "核对并修复，先不要推送"
    rid = str(request)
    with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, [turn.subject]):
        assert RuntimeExecutionPort(_owners=access).bind_session_input(turn.subject, rid, text)
    turn.instruction = session_input.claim(owner, rid, text).instruction
    assert turn.instruction == text
    turn.direct_input = True
    return turn


def test_lead_task_calls_and_scoped_mcp(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")

    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        turn = user_turn(access, access.owner("p"), uuid4(), asyncio.Event(), memory_trust_home)
        assert set(turn.schemas) == set(TASK_TOOLS)
        descriptions = {
            tool.name: tool.description for tool in app_mcp.list_mcp_tools({"owner_tools": turn.schemas})
        }
        assert "automatically" in descriptions["dispatch_subtask"]
        assert "this session" in descriptions["schedule_continuation"]
        assert "main chat" not in descriptions["schedule_continuation"]
        args = {"prompt": "检查", "target_provider": "ollama"}
        for key in ("owner", "request_id", "owner_id", "dispatch_key"):
            assert not (await turn.invoke("dispatch_subtask", {**args, key: "x"}, "a"))["ok"]
        assert not (await turn.invoke("dispatch_subtask", {**args, "workdir": "/"}, "a"))["ok"]
        task = await turn.invoke("dispatch_subtask", args, "a")
        assert task["ok"] and task["_untrusted_external_data"], task
        tid = task["data"]["subtask_id"]
        repeated = await turn.invoke("dispatch_subtask", args, "a")
        assert repeated["data"]["subtask_id"] == tid
        other = await turn.invoke("dispatch_subtask", args, "b")
        assert other["data"]["subtask_id"] != tid
        assert not access.list_tasks("q")
        assert len(access.list_tasks("p")) == 2
        assert (await turn.invoke("send_subtask_message", {
            "message": "追加检查", "subtask_id": tid,
        }, "c"))["ok"]
        assert (await turn.invoke("schedule_continuation", {
            "instruction": "核对结果", "wait_for_subtask_ids": [tid],
        }, "d"))["ok"]
        assert not execute_tool("get_subtask_result", {"subtask_id": tid}, {})[0]
        assert not execute_tool("list_subtasks", {}, {})[1]["subtasks"]
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM messages").fetchall()
            assert not db.execute("SELECT 1 FROM subtasks WHERE message_id IS NOT NULL").fetchall()

        app = FastAPI()
        app.include_router(router)
        path = app_mcp.PLUGIN_BRIDGE_PATH
        query = dict(operation="owner_tool", name="get_subtask_result",
                     call_id="tool-3", arguments={"subtask_id": tid})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://localhost") as client:
            with app_mcp.scoped_grant({}, turn) as grant:
                client.headers["X-PA-Safety-Secret"] = grant
                result = await client.post(path, json=query)
                assert result.json()["data"]["subtask"]["id"] == tid
                for name in ("create_project", "read_file", "invoke_app_tool", "manage_behavior"):
                    assert not (await client.post(path, json={**query, "name": name})).json()["ok"]
                assert (await client.post(path, json={"operation": "discover"})).status_code == 403
                access.generation.package.enabled = False
                assert (await client.post(path, json=query)).status_code == 403
                access.generation.package.enabled = True
            assert (await client.post(path, json=query)).status_code == 403
            with app_mcp.scoped_grant({"subtask_id": tid, "attempt": 1}) as grant:
                client.headers["X-PA-Safety-Secret"] = grant
                assert (await client.post(path, json=query)).status_code == 403
                forged = {**query, "operation": "main_task", "message_id": 1, "known_tasks": [tid]}
                assert (await client.post(path, json=forged)).status_code == 403
        turn.cancel.set()
        with pytest.raises(asyncio.CancelledError):
            await turn.invoke("dispatch_subtask", args, "e")

    asyncio.run(run())


@pytest.mark.parametrize(("provider", "reported"), [("codex", 1000), ("claude", 50)])
def test_lead_subscription_turn_discounts_cached_input(memory_trust_home, provider, reported):
    async def execute(*_):
        return RunnerResult(text="完成", tokens=reported, meta={
            "input_tokens": 960, "cached_input_tokens": 950, "output_tokens": 40,
        })

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        port = RuntimeExecutionPort(executor=execute, _owners=access)
        task = dict(owner_id="p", request_id=str(uuid4()), target_provider=provider, prompt="检查")
        result = await port.run_turn(task, [], None, asyncio.Event())
        assert result.text == "完成"

    asyncio.run(run())
    with storage.database() as db:
        (row,) = db.execute(
            """SELECT provider,tier,tokens,effective_tokens,cached_tokens FROM budget_ledger
               WHERE scope='lead' AND runs=0"""
        ).fetchall()
    assert tuple(row) == (provider, "cli_subscription", reported, 145, 950)


@pytest.mark.parametrize("batch", [False, True])
def test_budget_competition_preserves_unstarted_input(memory_trust_home, monkeypatch, batch):
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        port = RuntimeExecutionPort(_owners=access)
        messages = [(str(uuid4()), text) for text in (["先检查", "只读"] if batch else ["只读"])]
        for rid, text in messages:
            with session_input.incoming(access.generation.package, {"text": text}, ["p"]):
                assert port.bind_session_input("p", rid, text)
        task = dict(owner_id="p", request_id=rid, input_text=text, target_provider="codex", prompt="检查")
        if batch:
            task["input_batch"] = messages
        start = LeadTurn.start_budget

        def competing_run(turn, *args):
            with storage.database() as db:
                budget_guard.record(db, "subtask", "codex", "cli_subscription", runs=10000)
            return start(turn, *args)

        monkeypatch.setattr(LeadTurn, "start_budget", competing_run)
        result = await port.run_turn(task, [], None, asyncio.Event())
        assert result.meta.get("budget_blocked") and result.error == budget_guard.LIMIT_NOTICE
        for key, value in messages:
            assert session_input.claim(access.owner("p"), key, value).direct

    asyncio.run(run())


def test_lead_budget_and_approval_do_not_use_main(memory_trust_home, monkeypatch):
    monkeypatch.delenv("NEKO_BUDGET_GUARD_DISABLED", raising=False)

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        port = RuntimeExecutionPort(_owners=access)
        task = dict(owner_id="p", request_id=str(uuid4()), target_provider="codex", prompt="检查")
        with storage.database() as db:
            budget_guard.record(db, "subtask", "codex", "cli_subscription", runs=10000)
            hit = budget_guard.check(db, "cli_subscription")
            assert hit and hit.reason == "runs"
        task["input_text"] = task["prompt"]
        with session_input.incoming(access.generation.package, {"text": task["prompt"]}, ["p"]):
            assert port.bind_session_input("p", task["request_id"], task["prompt"])
        result = await port.run_turn(task, [], None, asyncio.Event())
        assert session_input.claim(access.owner("p"), task["request_id"], task["prompt"]).direct
        assert result.error == budget_guard.LIMIT_NOTICE
        assert result.meta.get("budget_blocked") is True
        turn = LeadTurn(access, access.owner("p"), uuid4(), asyncio.Event(), memory_trust_home)
        policy, broker = get_policy_engine(), get_approval_broker()
        decision = policy.evaluate("mcp_example_write", {}, source="mcp", risk_hint="L2")
        waiter = asyncio.create_task(broker.request_and_wait(
            "mcp_example_write", decision, ctx=turn.context, cancel_event=turn.cancel,
        ))
        async with asyncio.timeout(3):
            while True:
                rows = broker.list_approvals(status="pending")
                if rows:
                    break
                await asyncio.sleep(0.01)
        (row,) = rows
        assert row["session_key"] == f"lead:{turn.owner}"
        assert row["message_id"] is None and row["subtask_id"] is None
        with pytest.raises(ValueError):
            broker.resolve(row["id"], "rule")
        turn.cancel.set()
        assert (await waiter).status == "cancelled"
        assert broker.get_approval(row["id"])["status"] == "cancelled"

    asyncio.run(run())


def test_codex_mcp_isolated_and_usable(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    workspace = memory_trust_home / "workspace"
    (workspace / ".codex").mkdir(parents=True)
    (workspace / ".codex/config.toml").write_text('[mcp_servers.other]\ncommand="unused"\n')
    assert "mcp_servers.other.enabled=false" in CodexAppServerAdapter()._project_overrides(workspace)

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        lead = user_turn(access, access.owner("p"), uuid4(), asyncio.Event(), workspace)
        ctx = memory_trust_home / "context.json"
        ctx.write_text(json.dumps({"owner_tools": lead.schemas}))
        app = FastAPI()
        app.include_router(router)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off", ws="none"))
        with socket.socket() as sock, app_mcp.scoped_grant({}, lead) as key:
            sock.bind(("127.0.0.1", 0))
            srv = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if srv.done():
                            await srv
                            pytest.fail("MCP 宿主未启动")
                        await asyncio.sleep(0.01)
                    secret = memory_trust_home / "grant"
                    app_mcp.write_safety_secret_file(secret, key)
                    params = StdioServerParameters(**app_mcp.app_mcp_server(
                        str(ctx), safety_secret_file=str(secret),
                        safety_hook_url=f"http://127.0.0.1:{sock.getsockname()[1]}/internal/safety/pre-tool",
                    ))
                    async with (
                        stdio_client(params) as streams, ClientSession(*streams) as session,
                    ):
                        await session.initialize()
                        assert {t.name for t in (await session.list_tools()).tools} == set(TASK_TOOLS)
                        result = await session.call_tool("dispatch_subtask", {
                            "prompt": "检查", "target_provider": "ollama",
                        })
                        assert result.structuredContent["ok"], result
                        assert access.list_tasks("p")[0]["id"] == result.structuredContent["data"]["subtask_id"]
                        assert not access.list_tasks("q")
                    # Main MCP has no ambient Python SafetyContext. The active chat
                    # execution in the host, not the request's message ID, authorizes it.
                    with storage.database() as db:
                        mid = db.execute(
                            "INSERT INTO messages(content,reply,created_at,archived) VALUES('跟进','',?,0)",
                            (subtasks.now(),),
                        ).lastrowid
                    execution = app.state.chat_execution = ChatExecution(mid, mid, None)
                    execution.safety = SafetyContext(scope_type="main_chat", message_id=mid)
                    main_secret = memory_trust_home / "main.secret"
                    app_mcp.write_safety_secret_file(main_secret, get_approval_broker().hook_secret)
                    monkeypatch.setenv("PA_SAFETY_SECRET_FILE", str(main_secret))
                    monkeypatch.setenv("PA_SAFETY_HOOK_URL", params.env["PA_SAFETY_HOOK_URL"])
                    main = {"turn": {"id": mid, "_known_tasks": []}}
                    listed = await asyncio.to_thread(app_mcp.execute_mcp_call, "list_subtasks", {}, main)
                    tid = result.structuredContent["data"]["subtask_id"]
                    assert listed["subtasks"][0]["id"] == tid
                    lookup = {"subtask_id": tid}
                    detail = await asyncio.to_thread(app_mcp.execute_mcp_call, "get_subtask_result", lookup, main)
                    assert detail["subtask"]["owner"] == lead.owner
                    stopped = await asyncio.to_thread(app_mcp.execute_mcp_call, "cancel_subtask", lookup, main)
                    assert stopped["status"] == "cancelled"
                    resumed = await asyncio.to_thread(
                        app_mcp.execute_mcp_call, "send_subtask_message", {**lookup, "message": "复核"}, main
                    )
                    assert resumed["action"] == "resumed"
                    assert subtasks.detail(tid)["anchor_message_id"] is None
                    app.state.chat_execution = None
                    denied = await asyncio.to_thread(app_mcp.execute_mcp_call, "cancel_subtask", lookup, main)
                    assert not denied["ok"] and subtasks.detail(tid)["status"] == "queued"
            finally:
                server.should_exit = True
                await srv

    asyncio.run(run())


@pytest.mark.skipif("NEKO_DEV_PROJECTS_SOURCE" not in os.environ, reason="需要独立项目插件源码目录")
def test_live_project_package_and_pump(memory_trust_home, monkeypatch):
    """Cross-repository merge gate; load the approved immutable source snapshot in place."""
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")

    async def run():
        host = manager.PluginManager(memory_trust_home)
        source = Path(os.environ["NEKO_DEV_PROJECTS_SOURCE"])
        host.directory = source.parent
        package = await host.discover(source.name)
        assert package is not None
        prior = manager.host()
        manager.set_host(host)
        try:
            await host.enable(package.id, True, package.fingerprint, confirm=True)
            port = package.instance.ctx.runtime
            pump = host._task_pumps[package.id]
            assert pump and not pump.done()
            # No remote model calls: the host has no configured Codex executable.
            name = f"plugin__{PROJECT_PLUGIN}__create_project"
            created = await host.invoke(name, {"goal": "核对实现"}, host.binding(name))
            assert created["ok"], created
            pid = created["id"]
            turn = user_turn(port._owners, f"{PROJECT_PLUGIN}/{pid}", uuid4(),
                            asyncio.Event(), memory_trust_home)
            names = {t.name for t in app_mcp.list_mcp_tools({"owner_tools": turn.schemas})}
            declared = {t["name"]: t for t in package.manifest["tools"]}
            expected = {name for name, spec in declared.items() if spec.get("owner_binding")}
            assert set(PROJECT_TOOLS) <= expected
            assert names == {*TASK_TOOLS, *expected}
            assert not (await turn.invoke("inspect_project", {"project_id": "other"}, "1"))["ok"]
            assert not (await turn.invoke("create_project", {}, "2"))["ok"]
            inspected = await turn.invoke("inspect_project", {}, "3")
            change = {"expected_revision": inspected["data"]["revision"], "summary": "已检查"}
            update = asyncio.create_task(turn.invoke("update_project", change, "4"))
            if declared["update_project"]["risk_level"] == "L1":
                broker = get_approval_broker()
                async with asyncio.timeout(5):
                    while not (pending := broker.list_approvals(status="pending")):  # noqa: ASYNC110
                        await asyncio.sleep(0.01)
                (card,) = pending
                assert card["tool_name"] == f"plugin__{PROJECT_PLUGIN}__update_project"
                broker.resolve(card["id"], "once")
            assert (await update)["ok"]
            assert port.caller_owner() is None
            canonical = f"plugin__{PROJECT_PLUGIN}__inspect_project"
            assert turn.bindings["inspect_project"] is host.binding(canonical)
            assert turn.bindings["inspect_project"][1]["name"] == "inspect_project"
            with monkeypatch.context() as scoped:
                scoped.setitem(host.tools, canonical, host.binding(name))
                assert not (await turn.invoke("inspect_project", {}, "wrong-name"))["ok"]
                assert "inspect_project" not in turn._schemas()
            task = await turn.invoke("dispatch_subtask", {
                "target_provider": "ollama", "prompt": "只检查",
            }, "5")
            subtasks.cancel(task["data"]["subtask_id"])
            async with asyncio.timeout(5):
                while True:
                    with storage.database() as db:
                        row = db.execute("SELECT status FROM owned_outbox").fetchone()
                    if row and row["status"] in ("queued", "running", "done", "failed"):
                        break
                    await asyncio.sleep(0.05)
            await host.enable(package.id, False)
            assert pump.done() and not host._task_pumps
            with pytest.raises(PermissionError):
                port.list_tasks(pid)
            assert not (await host.deliver_task(turn.owner, {}))["accepted"]
        finally:
            manager.set_host(prior)
            await host.close()
        assert pump.done()

    asyncio.run(run())


def test_verified_lead_selects_real_directories_without_project_allowlist(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    home = memory_trust_home.resolve()
    main, extra, outside = home / "app", home / "shared", home / "app-other"
    nested = main / "web"
    for path in (nested, extra, outside, main / ".git", main / "web "):
        path.mkdir(parents=True)
    (main / "linked").symlink_to(outside, target_is_directory=True)
    (main / "file").touch()

    async def run():
        access = access_for(manager.PluginManager(home))
        owner = access.owner("p")
        turn = user_turn(access, owner, uuid4(), asyncio.Event(), str(main))
        args = {"prompt": "核对", "task_mode": "review", "target_provider": "ollama"}
        unbound = LeadTurn(access, owner, uuid4(), asyncio.Event(), main)
        assert not (await unbound.invoke("dispatch_subtask", {"prompt": "核对"}, "default"))["ok"]
        alias = home / "alias"
        alias.symlink_to(main, target_is_directory=True)
        linked = user_turn(access, owner, uuid4(), asyncio.Event(), str(alias))
        assert (await linked.invoke("dispatch_subtask", {**args, "workdir": None}, "null"))["ok"]
        for index, path in enumerate((main, nested, extra, outside)):
            params = {**args, "workdir": str(path)} if index else args
            res = await turn.invoke("dispatch_subtask", params, str(index))
            assert res["ok"], res
            with storage.database() as db:
                row = db.execute("SELECT workdir FROM subtasks WHERE id=?",
                                 (res["data"]["subtask_id"],)).fetchone()
                assert row[0] == str(path)
        for bad in (Path("/"), main / "linked", main / "file", main / "missing",
                    main / ".." / "shared", main / ".git", main / "web ", "web", ""):
            rejected = await turn.invoke("dispatch_subtask", {**args, "workdir": str(bad)}, "bad")
            assert not rejected["ok"], bad
        forged = await turn.invoke("dispatch_subtask", {**args, "workdirs": [str(outside)]}, "roots")
        assert not forged["ok"]
        assert len(access.list_tasks("p")) == 5
        nested.rmdir()
        nested.symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError):
            turn._invoke_task("invalid", "dispatch_subtask", {**args, "workdir": str(nested)})

    asyncio.run(run())


def test_worker_cannot_discover_or_request_approval_for_main_follow(monkeypatch):
    from types import SimpleNamespace

    package = SimpleNamespace(manifest={"permissions": ["continuation:signal", "network:outbound:*"]},
                              id="demo", official=False)
    spec = {"name": "follow", "parameters": {"properties": {"continue_with": {}}},
            "risk_level": "L1", "side_effect": "write"}
    host = SimpleNamespace(binding=lambda name: (package, spec, None))
    monkeypatch.setattr(manager, "host", lambda: host)
    assert not app_mcp.worker_tool("follow")
    with safety_context(SafetyContext(scope_type="subtask", subtask_id=51)):
        ok, result, *_ = execute_tool("follow", {"action": "list"}, {},
                                      request_approval=lambda *args: pytest.fail("unexpected approval"))
    assert not ok and "主会话" in result["error"]
    spec["parameters"] = {}
    assert app_mcp.worker_tool("follow")


def test_input_is_one_shot_bound_to_owner_and_message(memory_trust_home):
    async def run():
        access = access_for(manager.PluginManager(memory_trust_home), "example-notebook")
        port = RuntimeExecutionPort(_owners=access)
        rid, text = str(uuid4()), "核对本地资料，不外发"
        owner = access.owner("note")
        assert not port.bind_session_input("note", rid, text)
        with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["note"]):
            assert not port.bind_session_input("other", rid, text)
            assert not port.bind_session_input("note", rid, "改为推送")
            assert port.bind_session_input("note", rid, text)
            assert not port.bind_session_input("note", rid, text)
        assert session_input.claim(access.owner("other"), rid, text) is None
        assert session_input.claim(owner, rid, "改为推送") is None
        assert session_input.claim(owner, rid, text) == session_input.ClaimedInput(text, True)
        assert session_input.claim(owner, rid, text) is None
        for extra in ({"system_record": 1}, {"callback_subtask_id": 1}, {"_continuation_context": {}}):
            assert session_input.main_input({"id": 3, **extra}) is None

    asyncio.run(run())


def test_owner_web_follows_settings_only_for_verified_input(memory_trust_home, monkeypatch):
    from backend.agent.tool_schemas import TOOLS
    from backend.core.web_search_config import WebSearchConfig
    from backend.runtime import runners

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        original = json.dumps(TOOLS)
        settings = WebSearchConfig(mode="builtin")
        monkeypatch.setattr(storage, "web_search_settings", lambda: settings)
        seen = []

        async def execute(task, messages, *args):
            lead = task["_lead"]
            seen.append((runners._search_settings(lead).mode, "dispatch_subtask" in lead.schemas))
            assert runners._search_settings(lead, auxiliary=True).mode == "off"
            if lead.direct_input:
                fields = lead.schemas["dispatch_subtask"]["function"]["parameters"]["properties"]
                dispatch = next(s["function"] for s in TOOLS if s["function"]["name"] == "dispatch_subtask")
                assert fields["task_mode"] == dispatch["parameters"]["properties"]["task_mode"]
            return runners.RunnerResult(text="ok")

        port = RuntimeExecutionPort(executor=execute, _owners=access)
        rid, text = str(uuid4()), "核对公开文档"
        with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["p"]):
            assert port.bind_session_input("p", rid, text)
        task = dict(owner_id="p", request_id=rid, target_provider="codex", input_text=text, prompt=text)
        for _ in range(2):
            await port.run_turn(task, [], None, asyncio.Event())
        assert seen == [("builtin", True), ("off", False)]
        assert json.dumps(TOOLS) == original
        assert runners._search_settings(None) is settings

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["unrelated", "failure", "scheduled", "not_read", "delivered"])
def test_only_confirmed_delivery_skips_plain_receipts(memory_trust_home, monkeypatch, outcome):
    from backend.runtime import owned_tasks
    from backend.runtime.adapters.base import RunnerResult

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        owner = access.owner("p")
        tid = owned_tasks.dispatch(owner, "one", {"target_provider": "ollama", "prompt": "核对"})["id"]
        if outcome == "scheduled":
            owned_tasks.invoke(owner, "plan", "schedule_continuation",
                               {"wait_for_subtask_ids": [tid], "instruction": "合并结果"})
        subtasks.claim()
        subtasks.finish(tid, 1, "done", "结果已核实")
        row, body = owned_tasks._claim()
        owned_tasks._ack(row, {"accepted": True, "status": "queued"})
        calls = []

        async def model(task, messages, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1 and outcome != "not_read":
                reply = await task["_lead"].invoke("get_subtask_result", {"subtask_id": tid}, "read")
                assert reply["data"]["subtask"]["result"] == "结果已核实"
                if outcome == "failure":
                    return RunnerResult(None, error="连接失败")
            return RunnerResult("只回答了另一个问题")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        task = dict(owner_id="p", target_provider="ollama", target_model="local", prompt="核对")
        await port.run_turn(dict(task, request_id=str(uuid4())), [], None, asyncio.Event())
        if outcome == "delivered":
            with storage.database() as db:
                db.execute("UPDATE owned_outbox SET next_at=0")
            retry, _ = owned_tasks._claim()
            owned_tasks._ack(retry, {"accepted": True, "status": "done"})
        assert not owned_tasks.result_seen(access.owner("other"), body["delivery_id"])
        result = await port.run_turn(dict(task, request_id=body["delivery_id"], skip_seen_receipt=True),
                                     [], None, asyncio.Event())
        assert bool(result.meta.get("receipt_seen")) == (outcome == "delivered")
        assert len(calls) == (1 if outcome == "delivered" else 2)

    asyncio.run(run())


def test_read_only_worker_network_does_not_depend_on_chat_or_resident_flags():
    from dataclasses import replace

    worker = RuntimeTurn(messages=[], subtask_id=42, sandbox="read-only", allow_native_tools=True)
    assert worker.shell_network_enabled
    assert not replace(worker, subtask_id=None, main_session=True).shell_network_enabled
    assert not replace(worker, owner_tools=True).shell_network_enabled
    assert not replace(worker, auxiliary=True).shell_network_enabled
    assert not replace(worker, allow_native_tools=False).shell_network_enabled
    assert not replace(worker, sandbox="workspace-write").shell_network_enabled


@pytest.mark.parametrize("owner,direct,main", [
    (False, True, False), (True, True, False), (True, False, False), (False, False, False), (False, False, True),
])
@pytest.mark.parametrize("backend", ["builtin", "off"])
def test_codex_chat_shell_policy(monkeypatch, owner, direct, main, backend):
    from contextlib import asynccontextmanager

    from backend.core import config
    from backend.runtime.adapters import codex

    sid = str(uuid4())

    @asynccontextmanager
    async def process(argv, *args, **kwargs):
        assert ("shell_tool" not in argv) == (not owner)
        assert "multi_agent" in argv
        yield object()

    class Rpc:
        async def request(self, method, params, **kwargs):
            if method == "thread/resume":
                assert params["sandbox"] == "read-only"
                return {"thread": {"id": sid}}
            assert method == "turn/start"
            if direct and not owner and backend != "off":
                assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": True}
            elif main:
                assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            else:
                assert "sandboxPolicy" not in params
            return {"turn": {"id": "turn"}}

        async def next_notification(self, cancel):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    async def initialize(*args):
        return Rpc(), False

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(adapter, "_env", lambda: {})
    monkeypatch.setattr(adapter, "_initialize", initialize)
    monkeypatch.setattr(adapter, "_mcp_configs", lambda cwd: [])
    monkeypatch.setattr(codex, "managed_process", process)
    monkeypatch.setattr(codex.codex_resident, "eligible", lambda _: False)
    monkeypatch.setattr(codex, "codex_app_mcp_args", lambda *a, **kw: [])

    async def run():
        turn = RuntimeTurn(messages=[{"role": "user", "content": "查询"}], networked_read_only_shell=direct,
                           owner_tools=owner, owner_web=owner and direct, app_mcp_context="ctx", main_session=main,
                           session_id=sid, web_backend=backend if not owner or direct else "off", allow_native_tools=not owner)
        assert "done" in [event.kind async for event in adapter.stream(turn)]
        if owner:
            from dataclasses import replace

            with pytest.raises(RuntimeFailure):
                await anext(adapter.stream(replace(turn, allow_native_tools=True)))

    asyncio.run(run())


def test_shared_rules_follow_current_behavior_without_personal_context(memory_trust_home, monkeypatch):
    from backend.agent import harness
    from backend.runtime.adapters.base import RunnerResult

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        observed = []

        async def model(task, messages, *args):
            assert messages[0]["role"] == "system"
            assert messages[1]["role"] == "user"
            observed.append(messages[0]["content"])
            return RunnerResult("ok")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        for index, value in enumerate(("review-scope-alpha", "review-scope-beta", storage.BEHAVIOR_HEADING)):
            monkeypatch.setattr(storage, "read_behavior", lambda v=value: v)
            rid = str(uuid4())
            if index < 2:
                with session_input.incoming(access.generation.package, {"request_id": rid, "text": "test"}, ["p"]):
                    assert port.bind_session_input("p", rid, "test")
            task = dict(owner_id="p", request_id=rid, target_provider="codex", input_text="test", prompt="test")
            await port.run_turn(task, [{"role": "system", "content": "plugin-only"}], None, asyncio.Event())
            personal = harness.build_static_prefix()
            shared = harness.build_shared_rules(can_delegate=index < 2)
            assert shared in observed[-1] and "plugin-only" not in observed[-1]
            assert ("dispatch_subtask" in observed[-1]) == (index < 2)
            if index < 2:
                assert shared in personal and observed[-1].count(value) == personal.count(value) == 1
            for private in (harness.PERSONA_BLOCK, harness.MEMORY_RULES, "present_options", "manage_profile",
                            "cancel_subtask", harness.ROUTING_HEADING):
                assert private not in observed[-1]
        assert "review-scope-alpha" not in observed[1]
        assert "review-scope-beta" not in observed[2]
        assert "review-scope-alpha" not in observed[2]

    asyncio.run(run())


def test_native_rules_refresh_only_after_success(memory_trust_home, monkeypatch):
    from backend.runtime.adapters.base import RunnerResult

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        sid, other = str(uuid4()), str(uuid4())
        prompts = []

        async def execute(task, messages, *args):
            prompts.append(task["prompt"])
            assert "Shared rules (behavior.md)" in messages[0]["content"]
            if len(prompts) == 3:
                return RunnerResult(text=None, error="failed")
            return RunnerResult("ok", meta={"thread_id": task.get("native_session_id", sid)})

        port = RuntimeExecutionPort(executor=execute, _owners=access)
        for session, pref in [(None, "alpha"), (sid, "alpha"), (sid, "beta"), (sid, "beta"),
                              (sid, "beta"), (sid, ""), (sid, ""), (other, "")]:
            monkeypatch.setattr(storage, "read_behavior", lambda v=pref: v)
            task = dict(owner_id="p", request_id=str(uuid4()), target_provider="codex", prompt="check")
            with session_input.incoming(access.generation.package, {"text": "check"}, ["p"]):
                assert port.bind_session_input("p", task["request_id"], "check")
            task["input_text"] = "check"
            if session:
                task.update(native_session_id=session, require_session=True)
            await port.run_turn(task, [], None, asyncio.Event())
        assert ["behavior.md" in p for p in prompts] == [True, False, True, True, False, True, False, True]
        assert "beta" in prompts[3] and "beta" not in prompts[5]
        assert all("check" in p and "按本次交办" in p for p in prompts)

        # The same native thread must bootstrap once for a new plugin generation.
        restarted = RuntimeExecutionPort(executor=execute, _owners=access_for(manager.PluginManager(memory_trust_home)))
        for _ in range(2):
            rid = str(uuid4())
            with session_input.incoming(restarted._owners.generation.package, {"text": "check"}, ["p"]):
                assert restarted.bind_session_input("p", rid, "check")
            await restarted.run_turn(dict(task, request_id=rid), [], None, asyncio.Event())
        assert "behavior.md" in prompts[-2] and "behavior.md" not in prompts[-1]

    asyncio.run(run())


def test_receipt_matching_original_text_is_not_new_user_input(memory_trust_home, monkeypatch):
    from backend.runtime import owned_tasks, runners

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        owner = access.owner("p")
        text = "核对结果"
        tid = owned_tasks.dispatch(owner, "one", {"target_provider": "ollama", "prompt": text}, instruction=text)["id"]
        subtasks.claim()
        subtasks.finish(tid, 1, "done", "结果已核实")
        row, body = owned_tasks._claim()
        owned_tasks._ack(row, {"accepted": True, "status": "queued"})
        seen = []

        async def execute(task, *args):
            lead = task["_lead"]
            assert runners.subtask_sandbox(task) == "read-only"
            assert "dispatch_subtask" not in lead.schemas
            assert not (await lead.invoke("dispatch_subtask", {"prompt": "更新"}, "write"))["ok"]
            seen.append((lead.instruction, lead.direct_input, runners._search_settings(lead).mode))
            return runners.RunnerResult(text="ok")

        port = RuntimeExecutionPort(executor=execute, _owners=access)
        task = dict(owner_id="p", request_id=body["delivery_id"], target_provider="ollama",
                    target_model="local", input_text=text, prompt=text)
        await port.run_turn(task, [], None, asyncio.Event())
        assert seen == [(text, False, "off")]

    asyncio.run(run())


def test_owner_activity_and_drain(memory_trust_home):
    from backend.core import events
    from backend.ops.server_ctl import is_idle

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        task = dict(owner_id="p", request_id=str(uuid4()), target_provider="ollama", prompt="check")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def model(*args, **kwargs):
            entered.set()
            await release.wait()
            return RunnerResult("ok")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        active = asyncio.create_task(port.run_turn(task, [], None, asyncio.Event()))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            assert not is_idle(dict(active_chat=False, active_subtasks=0, busy_reasons=events.activity_reasons()))
            events.set_draining("test-owner", True)
            res = await asyncio.wait_for(port.run_turn(dict(task, request_id=str(uuid4())), [], None,
                                                       asyncio.Event()), 2)
            assert res.meta["deferred"] and res.error
        finally:
            events.set_draining("test-owner", False)
            release.set()
            await active
        assert "owner_turn" not in events.activity_reasons()

    asyncio.run(run())


def test_shutdown_preserves_authorized_owner_input(memory_trust_home, monkeypatch):
    from backend.core import events

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        seen = []

        async def model(task, *args):
            seen.append(task["_lead"].direct_input)
            return RunnerResult("ok")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        rid, text = str(uuid4()), "核对"
        with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["p"]):
            assert port.bind_session_input("p", rid, text)
        task = dict(owner_id="p", request_id=rid, input_text=text, target_provider="ollama")

        async def turn(**overrides):
            return await port.run_turn(dict(task, **overrides), [], None, asyncio.Event())

        events.set_quiesced(True)
        try:
            assert (await turn()).meta["deferred"]
            with pytest.raises(ValueError):
                await turn(request_id="bad")
            with monkeypatch.context() as patch:
                patch.setattr(access.generation.package, "approved", False)
                with pytest.raises(PermissionError):
                    await turn()
        finally:
            events.set_quiesced(False)
        with monkeypatch.context() as patch:
            patch.setattr(events, "is_shutting_down", lambda: True)
            assert (await turn()).meta["deferred"]
        assert not seen and "owner_turn" not in events.activity_reasons()
        assert (await turn()).text == "ok" and seen == [True]

    asyncio.run(run())


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
def test_owner_activity_released_on_error(memory_trust_home, error):
    from backend.core import events

    async def run():
        async def model(*args):
            assert "owner_turn" in events.activity_reasons()
            raise error()

        port = RuntimeExecutionPort(executor=model, _owners=access_for(manager.PluginManager(memory_trust_home)))
        task = dict(owner_id="p", request_id=str(uuid4()), target_provider="ollama")
        with pytest.raises(error):
            await port.run_turn(task, [], None, asyncio.Event())
        assert "owner_turn" not in events.activity_reasons()

    asyncio.run(run())


def test_turn_queue_leaves_capacity_for_refresh_and_stop(memory_trust_home):
    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host, "example-notebook")
        package = access.generation.package
        package.manifest["runtime"] = {"max_concurrency": 8, "type": "python_inproc"}
        started = asyncio.Queue()
        finish = asyncio.Event()

        async def model(task, *args):
            started.put_nowait((task["title"], task["_lead"].direct_input))
            await finish.wait()
            return RunnerResult("ok")

        port = RuntimeExecutionPort(executor=model, _owners=access)

        def launch(owner, title, cancel, rid=None):
            task = dict(owner_id=owner, input_text="read", request_id=rid or str(uuid4()),
                        target_provider="ollama", title=title)
            return asyncio.create_task(port.run_turn(task, [], None, cancel))

        stop = asyncio.Event()
        tasks = [launch(str(i), i, stop if i == 0 else asyncio.Event()) for i in range(4)]
        assert {await started.get() for _ in tasks} == {(i, False) for i in range(4)}
        # The second request from the same owner waits outside the shared
        # execution limit. A different owner should be able to run first.
        queued = launch("1", 4, asyncio.Event())
        rid = str(uuid4())
        with session_input.incoming(package, {"request_id": rid, "text": "read"}, ["5"]):
            assert port.bind_session_input("5", rid, "read")
        cancel = asyncio.Event()
        dropped = launch("5", 5, cancel, rid)
        await asyncio.sleep(0)
        cancel.set()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        next_turn = launch("5", 6, asyncio.Event(), rid)

        reading = asyncio.Queue()
        release = asyncio.Event()

        async def read():
            reading.put_nowait(True)
            await release.wait()
            return True

        reads = [asyncio.create_task(host.perform(package, package.instance, read, read_request=True))
                 for _ in range(8)]
        for _ in range(7):
            await reading.get()
        assert len(package.calls) == 7 and package.waiting_calls == 1
        assert started.empty()
        async def stop_turn():
            stop.set()

        await host.perform(package, package.instance, stop_turn)
        release.set()
        assert all(await asyncio.gather(*reads))
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert await started.get() == (6, True)
        finish.set()
        await asyncio.gather(*tasks[1:], next_turn, queued)
        assert await started.get() == (4, False)
        assert not package.owner_turns and not package.calls and not package.waiting_calls

    asyncio.run(asyncio.wait_for(run(), 8))


def test_unload_aborts_active_and_queued_work(memory_trust_home):
    from types import SimpleNamespace

    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host, "example-notebook")
        package = access.generation.package
        package.manifest["runtime"] = {"type": "python_inproc", "max_concurrency": 1}
        package.instance.ctx = SimpleNamespace(attention=None)
        started = asyncio.Queue()

        async def hold(*args):
            started.put_nowait(True)
            await asyncio.Event().wait()

        port = RuntimeExecutionPort(executor=hold, _owners=access)
        turns = [asyncio.create_task(port.run_turn(
            dict(owner_id="same", request_id=str(uuid4()), target_provider="ollama"), [], None, asyncio.Event()
        )) for _ in range(2)]
        await started.get()
        first = asyncio.create_task(host.perform(package, package.instance, hold))
        await started.get()
        with pytest.raises(PluginError) as busy:
            await host.perform(package, package.instance, hold)
        assert busy.value.status == 429 and not package.waiting_calls
        pending = asyncio.create_task(host.perform(package, package.instance, hold))
        await asyncio.sleep(0)
        assert package.waiting_calls == 1
        await host.unload(package)
        results = await asyncio.gather(*turns, first, pending, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results[:2])
        assert all(isinstance(r, PluginError) and r.status == 409 for r in results[2:])
        assert started.empty() and not package.owner_turns and not package.calls and not package.waiting_calls

    asyncio.run(asyncio.wait_for(run(), 8))


@pytest.mark.parametrize("case", ["ok", "legacy", "failed"])
def test_followup_confirmation_after_owner_tool(memory_trust_home, monkeypatch, case):
    import sqlite3

    def fail_registration(*args):
        raise sqlite3.OperationalError("busy")

    if case == "failed":
        monkeypatch.setattr(session_input, "remember_followup", fail_registration)

    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        port = RuntimeExecutionPort(_owners=access)
        assert port.supports_followup_confirmation and not port.supports_session_followup
        project = access.generation.package
        project.official = True
        tool = dict(name="follow_git", description="关注", risk_level="L1", side_effect="write",
                    scope="owner", owner_binding={"id": "project_id"}, parameters={
                        "type": "object", "required": ["project_id"], "additionalProperties": False,
                        "properties": {"project_id": {"type": "string"}, "continue_work": {"type": "boolean"}},
                    })
        project.manifest.update(tools=[tool], runtime={})
        host.rebuild_tools()
        turn = LeadTurn(access, access.owner("p"), uuid4(), asyncio.Event(), memory_trust_home)
        turn.instruction = "review"
        ref = uuid4().hex
        requests = []

        async def invoke(name, args):
            rid = port.followup_request_id()
            assert rid and not port.followup_confirmed("p", rid, ref)
            requests.append(rid)
            if case == "legacy":
                return {"ok": True, "_followup_id": ref}
            return {"ok": True, "_followup_id": ref, "_followup_request_id": rid}

        monkeypatch.setattr(project.instance, "invoke_tool", invoke, raising=False)
        monkeypatch.setattr(get_policy_engine(), "is_session_allowed", lambda *a: True)
        invocation = asyncio.create_task(turn.invoke("follow_git", {"continue_work": True}, "one"))
        broker = get_approval_broker()
        async with asyncio.timeout(3):
            while not (pending := broker.list_approvals(status="pending")):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert not requests
        broker.resolve(pending[0]["id"], "once")
        result = await invocation
        assert result["ok"] and ref not in str(result)
        assert port.followup_request_id() is None
        restarted = RuntimeExecutionPort(_owners=access)
        assert restarted.followup_confirmed("p", requests[0], ref) == (case == "ok")
        if case != "ok":
            assert not session_input.claim_followup(turn.owner, uuid4().hex, ref)
            return
        assert not restarted.followup_confirmed("q", requests[0], ref)
        assert restarted.revoke_followup("p", ref)
        assert not port.followup_confirmed("p", requests[0], ref)

    asyncio.run(run())


def test_event_cannot_register_owner_input_even_with_user_context(memory_trust_home, monkeypatch):
    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        package = access.generation.package
        package.official = True
        port = RuntimeExecutionPort(_owners=access)
        rid = str(uuid4())
        args = {"request_id": rid, "text": "review", "project_id": "p"}
        tool = {"name": "send", "risk_level": "L0", "parameters": {"properties": {}}}
        monkeypatch.setattr(manager, "host", lambda: host)
        monkeypatch.setattr(host, "binding", lambda name: (package, tool, None))

        def invoke(name, args, binding):
            return {"ok": port.bind_session_input("p", rid, args["text"])}

        monkeypatch.setattr(host, "invoke_sync", invoke)
        with safety_context(SafetyContext(scope_type="main_chat", user_message_id=2)):
            assert not execute_tool("send", args, {"id": 1, "_plugin_event": True})[0]
            assert not session_input.claim(access.owner("p"), rid, "review")
            assert execute_tool("send", args, {"id": 2})[0]
            assert session_input.claim(access.owner("p"), rid, "review").direct

    asyncio.run(run())


def test_confirmed_followup_has_no_interactive_authority(memory_trust_home):
    from backend.runtime import runners
    from backend.runtime.adapters import resident_common
    from backend.runtime.adapters.base import RuntimeTurn

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        storage.set_settings({"execution_permission_mode": "full_access", "web_search_mode": "builtin"})
        ref = uuid4().hex
        assert session_input.remember_followup(access.owner("p"), ref, "处理评论")
        seen = []

        async def model(task, *_args):
            lead = task["_lead"]
            assert lead.instruction == "处理评论" and not lead.direct_input
            assert lead.context.session_key == lead.execution != f"lead:{lead.owner}"
            assert "native_session_id" not in task and "require_session" not in task
            assert not {"dispatch_subtask", "schedule_continuation", "send_subtask_message"} & lead.schemas.keys()
            assert runners.subtask_sandbox(task) == "read-only"
            assert runners._worker_search_settings(task).mode == "off"
            assert not resident_common.main_turn(RuntimeTurn(messages=[], owner_tools=True, main_session=True))
            seen.append(True)
            return RunnerResult("已核对")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        result = await port.run_turn(dict(
            owner_id="p", request_id=str(uuid4()), target_provider="codex", target_model="default",
            followup_id=ref, native_session_id=str(uuid4()), require_session=True, prompt="待核对的外部评论",
        ), [], None, asyncio.Event())
        assert seen and result.text == "已核对"

    asyncio.run(run())


def test_owner_batch_is_atomic_and_bound_to_each_message(memory_trust_home):
    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        owner = access.owner("p")
        seen = []

        async def model(task, *_args):
            seen.append(task["_lead"].instruction)
            return RunnerResult("已收到更正")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        messages = [(str(uuid4()), text) for text in ("检查 A", "先不修改")]
        for key, text in messages:
            with session_input.incoming(access.generation.package, {"text": text}, ["p"]):
                assert port.bind_session_input("p", key, text)
        first, last = messages
        task = dict(owner_id="p", request_id=last[0], input_text=last[1],
                    target_provider="ollama", prompt="核对两条消息")
        for invalid in ([first, first], [last, first], [first, (last[0], "改为推送")]):
            failed = await port.run_turn(dict(task, input_batch=invalid), [], None, asyncio.Event())
            assert failed.error and not seen
        result = await port.run_turn(dict(task, input_batch=messages), [], None, asyncio.Event())
        assert result.text and seen == ["检查 A\n先不修改"]
        assert all(session_input.claim(owner, key, text) is None for key, text in messages)
        assert (await port.run_turn(dict(task, input_batch=messages), [], None, asyncio.Event())).error
        assert len(seen) == 1

    asyncio.run(run())


def test_owner_host_tools_require_verified_opt_in_and_live_permission(memory_trust_home, monkeypatch):
    from backend.plugins import preferences
    from backend.runtime import mcp_tools

    async def run():
        access = access_for(manager.PluginManager(memory_trust_home))
        package = access.generation.package
        storage.set_settings({"execution_permission_mode": "full_access"})
        mounts = []

        async def mount(registry):
            from backend.runtime.local_tools import ToolSpec

            registry.register(ToolSpec(
                "mcp_fixture_probe", "offline", {"type": "object", "properties": {}},
                lambda: "offline-fixture-ok", source="mcp", risk_hint="L0",
            ))
            mounts.append(registry)

        monkeypatch.setattr(mcp_tools, "mount", mount)
        seen = []
        (memory_trust_home / "sample.txt").write_text("owner-read-probe")

        async def model(task, *_args):
            lead = task["_lead"]
            seen.append("run_command" in lead.schemas)
            assert ("mcp_fixture_probe" in lead.schemas) is seen[-1]
            if seen[-1]:
                assert lead.direct_input
                assert {"read_skill", "search_tools", "invoke_app_tool", "list_subtasks", "cancel_subtask"} <= lead.schemas.keys()
                assert "search_memory" not in lead.schemas
                tasks = await lead.invoke("list_subtasks", {}, "ls")
                assert tasks["ok"] and not tasks["data"]["count"]
                response = await lead.invoke("mcp_fixture_probe", {}, "probe")
                assert response["ok"] and "offline-fixture-ok" in str(response)
                assert {"read_file", "write_file", "edit_file"} <= lead.schemas.keys()
                out = await lead.invoke("read_file", {"path": "sample.txt"}, "read")
                assert "owner-read-probe" in str(out), out
                import sys

                if sys.platform == "darwin":
                    # Exercise the real sandbox in the test checkout, including
                    # the difference between running a command and listing it.
                    command = await lead.invoke("run_command", {"command": "printf ok > owner-check.txt"}, "smoke")
                    assert command["ok"] and (memory_trust_home / "owner-check.txt").read_text() == "ok", command
                    outside = memory_trust_home.parent / "outside-probe.txt"
                    outside.write_text("not part of this checkout")
                    denied = await lead.invoke("read_file", {"path": str(outside)}, "escape")
                    assert not denied["ok"] and "not part of this checkout" not in str(denied)
                preferences.update_host_preferences(package, {"owner_tools": {"enabled": False}})
                assert not (await lead.invoke("read_file", {"path": "sample.txt"}, "revoked"))["ok"]
            return RunnerResult("已核对")

        port = RuntimeExecutionPort(executor=model, _owners=access)
        assert not port.owner_tools_enabled
        for enabled, selected, source in [(False, True, "ui"), (True, False, "ui"),
                                           (True, True, "forge"), (True, True, "forward"),
                                           (True, True, "ui")]:
            preferences.update_host_preferences(package, {"owner_tools": {"enabled": enabled}})
            key, text = str(uuid4()), "读取文件"
            fields = dict(request_id=key, text=text, owner_tools=selected)
            if source != "forge":
                mid = 12 if source == "forward" else None
                with session_input.incoming(package, fields, ["p"], message_id=mid,
                                            interactive="editor" if selected else ""):
                    assert port.bind_session_input("p", key, text)
            task = dict(owner_id="p", request_id=key, input_text=text, owner_tools=True,
                        target_provider="ollama", prompt=text, workdir=str(memory_trust_home))
            assert (await port.run_turn(task, [], None, asyncio.Event())).text
        assert seen == [False, False, False, False, True]
        assert len(mounts) == 1

    asyncio.run(asyncio.wait_for(run(), 10))


def test_only_explicit_direct_local_writes_follow_full_access(memory_trust_home, monkeypatch):
    from backend.agent.tools import local_plugin_write

    engine = get_policy_engine()
    policy = engine.load_policy()
    tool = "plugin__fixture__link"
    policy["allow_rules"].append({"kind": "full_access_plugin", "pattern": tool})
    monkeypatch.setattr(engine, "load_policy", lambda: policy)
    binding = (None, {"side_effect": "write"}, None)
    assert local_plugin_write(binding, {})
    assert not local_plugin_write(binding, {"continue_work": True})
    assert not local_plugin_write((None, {"side_effect": "write", "uses_network": True}, None), {})
    assert not local_plugin_write((None, {"side_effect": "write", "parameters": {
        "properties": {"continue_with": {}}}}, None), {})

    for adapter in ("app_tool", "project"):
        def check(name=tool, direct=True, adapter=adapter):
            return engine.evaluate(name, {}, adapter=adapter, source="mcp",
                                   risk_hint="L1", direct_plugin_write=direct).level

        with safety_context(SafetyContext(adapter=adapter)):
            storage.set_settings({"execution_permission_mode": "full_access"})
            assert check() == "L0"
            assert check(direct=False) == check(tool + "_other") == "L1"
            storage.set_settings({"execution_permission_mode": "default"})
            assert check() == "L1"
