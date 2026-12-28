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
    from backend.runtime.adapters.registry import _ADAPTERS
    from backend.runtime.codex_profiles import HostCodexProfileFactory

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

        for prompt in ("first-project-input", "next-project-input"):
            rid = str(uuid4())
            if not sessions:
                with session_input.incoming(port._owners.generation.package, {"request_id": rid, "text": prompt}, ["p"]):
                    assert port.bind_session_input("p", rid, prompt)
            result = await port.run_turn(
                dict(task, request_id=rid, prompt=prompt, input_text=prompt), [], progress, asyncio.Event(),
                on_session=session,
            )
            assert result.error and not result.text
            assert sessions and result.meta.get("thread_id") == sessions[0], result.error
            task.update(native_session_id=sessions[0], require_session=True)
        missing = await port.run_turn(
            dict(task, native_session_id=str(uuid4()), request_id=str(uuid4()), prompt="do-not-send"),
            [], progress, asyncio.Event(), on_session=session,
        )
        assert missing.error and not missing.meta.get("thread_id")
        assert len(sessions) == 2 and sessions[0] == sessions[1]
        assert len(requests) == 2
        assert "first-project-input" in json.dumps(requests[0]["input"])
        assert "first-project-input" in json.dumps(requests[1]["input"])
        assert "next-project-input" in json.dumps(requests[1]["input"])
        for i, request in enumerate(requests):
            tools = json.dumps(request["tools"])
            assert "neko_app" in tools
            assert {name for name in TASK_TOOLS if name in tools} == (
                set(TASK_TOOLS) if i == 0 else {"get_subtask_result"}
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
        scoped = dict(tool, scope="owner", owner_binding={"id": "project_id"}, parameters={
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
    turn.instruction = session_input.claim(owner, rid, text)
    assert turn.instruction == text
    return turn


def test_lead_task_calls_and_scoped_mcp(memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")

    async def run():
        host = manager.PluginManager(memory_trust_home)
        access = access_for(host)
        turn = user_turn(access, access.owner("p"), uuid4(), asyncio.Event(), memory_trust_home)
        assert set(turn.schemas) == set(TASK_TOOLS)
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
        result = await port.run_turn(task, [], None, asyncio.Event())
        assert result.error == budget_guard.LIMIT_NOTICE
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
        package = host.read_package(Path(os.environ["NEKO_DEV_PROJECTS_SOURCE"]))
        host.packages[package.id] = package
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
            assert names == {*TASK_TOOLS, *PROJECT_TOOLS}
            assert not (await turn.invoke("inspect_project", {"project_id": "other"}, "1"))["ok"]
            assert not (await turn.invoke("create_project", {}, "2"))["ok"]
            inspected = await turn.invoke("inspect_project", {}, "3")
            change = {"expected_revision": inspected["data"]["revision"], "summary": "已检查"}
            assert (await turn.invoke("update_project", change, "4"))["ok"]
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
        assert session_input.claim(owner, rid, text) == text
        assert session_input.claim(owner, rid, text) is None
        for extra in ({"system_record": 1}, {"callback_subtask_id": 1}, {"_continuation_context": {}}):
            assert session_input.main_input({"id": 3, **extra}) is None

    asyncio.run(run())
