"""Regression contracts at the host's slot, execution and approval boundaries."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.core import config, event_analysis, storage
from backend.core.web_search_config import WebSearchConfig
from backend.plugins.manager import PluginManager
from backend.plugins.models import Package
from backend.plugins.modules import PluginGeneration
from backend.plugins.sdk import PluginBase, RuntimeExecutionPort
from backend.runtime import app_mcp, owned_tasks, runners, session_input, subtasks
from backend.runtime.adapters import codex, codex_resident, resident_common
from backend.runtime.adapters.base import RuntimeEvent, RuntimeTurn
from backend.runtime.lead import OwnerAccess
from backend.safety.broker import ApprovalBroker
from backend.safety.policy import PolicyEngine, SafetyContext


@pytest.mark.parametrize("fields", [
    {"owner_tools": True, "app_mcp_context": "owner-context", "web_backend": "off",
     "allow_native_tools": False},
    {"main_session": False},
    {"subtask_id": 7},
    {"auxiliary": True},
], ids=["owner-even-with-main-flag", "ordinary-cold", "worker", "auxiliary"])
def test_non_main_codex_turn_never_takes_main_slot(monkeypatch, memory_trust_home, fields):
    # Simulate only the model process; keep resident admission and provider
    # selection real. An in-flight main turn must not serialize these turns,
    # and an idle main provider must not be retired by any of them.
    retire_main = AsyncMock()
    monkeypatch.setitem(resident_common._retire, "test-main", retire_main)
    monkeypatch.setattr(config, "CODEX_BIN", "fake-codex")
    monkeypatch.setenv("NEKO_CODEX_RESIDENT", "1")

    async def process_exit():
        await asyncio.Event().wait()

    class Rpc:
        recycle_after_turn = False

        def __init__(self):
            self.proc = SimpleNamespace(
                returncode=None, stdin=SimpleNamespace(is_closing=lambda: False), wait=process_exit,
            )
            self.sent_completion = False
            self.close = AsyncMock()
            self.set_turn_hooks = lambda *args: None
            self.reset_turn_hooks = AsyncMock(return_value=True)

        async def request(self, method, params, **kwargs):
            if method == "thread/start":
                return {"thread": {"id": str(uuid4())}}
            assert method == "turn/start"
            return {"turn": {"id": "test-turn"}}

        async def next_notification(self, cancel):
            assert not self.sent_completion, "adapter did not accept the completion"
            self.sent_completion = True
            return {"method": "turn/completed", "params": {"turn": {"id": "test-turn", "status": "completed"}}}

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield object()

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(codex, "managed_process", process)
    monkeypatch.setattr(codex, "codex_app_mcp_args", lambda *a, **kw: [])
    monkeypatch.setattr(adapter, "_env", lambda: {})
    async def initialize(*args):
        return Rpc(), False

    monkeypatch.setattr(adapter, "_initialize", initialize)
    main = RuntimeTurn(messages=[{"role": "user", "content": "Summarize"}], workdir=str(memory_trust_home),
                       allow_native_tools=True, main_session=True)
    turn = replace(main, **fields)

    async def run(request):
        assert "done" in [event.kind async for event in adapter.stream(request)]

    async def scenario():
        async with codex_resident.resident_scope():
            pool = codex_resident.host()
            monkeypatch.setattr(pool, "_resource_reason", AsyncMock(return_value=None))
            await asyncio.wait_for(run(main), 5)
            warm = pool.current
            assert warm and warm.alive

            assert not resident_common.main_turn(turn)
            assert not codex_resident.eligible(turn)
            async with resident_common.main_slot("codex"):
                retire_main.reset_mock()
                await asyncio.wait_for(run(turn), 3)
            await asyncio.wait_for(run(turn), 3)
            retire_main.assert_not_awaited()
            assert pool.current is warm and warm.alive and warm.turns == 1

    asyncio.run(scenario())


@pytest.fixture
def captured_codex(memory_trust_home, monkeypatch):
    captured = []
    monkeypatch.setattr(config, "CODEX_BIN", "fake-codex")
    monkeypatch.setattr(config, "CODEX_SANDBOX", "danger-full-access")
    settings = WebSearchConfig(mode="builtin", execution_permission_mode="full_access")
    monkeypatch.setattr(storage, "web_search_settings", lambda: settings)

    async def stream(adapter, turn, settings, cancel, **kwargs):
        tools = []
        if turn.app_mcp_context:
            context = await asyncio.to_thread(Path(turn.app_mcp_context).read_text, encoding="utf-8")
            tools = app_mcp.list_mcp_tools(json.loads(context))
        captured.append((turn, settings, tools))
        yield RuntimeEvent("delta", "Reviewed")
        yield RuntimeEvent("done", None)

    monkeypatch.setattr(runners.subtask_provenance, "stream_with_web", stream)
    return captured


async def progress(*args):
    pass


def assert_no_local_execution(turn, tools):
    assert turn.sandbox == "read-only"
    assert not turn.allow_native_tools
    assert not turn.shell_network_enabled
    assert not turn.main_session
    assert {"write_file", "edit_file", "run_command", "invoke_app_tool"}.isdisjoint(
        tool.name for tool in tools
    )


def test_forge_event_worker_cannot_inherit_ambient_permissions(captured_codex, monkeypatch, tmp_path):
    monkeypatch.setattr(event_analysis, "prefetch", AsyncMock(return_value=None))
    main_thread = str(uuid4())
    task = dict(id=7, owner="main", dispatch_key="event:1:triage", task_mode="review",
                target_provider="codex", title="Review", prompt="Review changes", workdir=str(tmp_path),
                native_session_id=main_thread, require_session=True,
                _plugin_mcp={"app_mcp_context": "main-context"})
    # Positive control: the global setting really grants full access elsewhere.
    assert runners.subtask_sandbox(dict(task, dispatch_key="main:1:dispatch", task_mode="execute")) == "danger-full-access"
    assert runners.subtask_sandbox(dict(task, dispatch_key="main:1:dispatch")) == "read-only"
    result = asyncio.run(runners.run_subtask(task, [], progress, asyncio.Event()))
    assert result.text == "Reviewed"
    (turn, settings, tools), = captured_codex
    assert_no_local_execution(turn, tools)
    assert turn.isolated_auxiliary and turn.auxiliary
    assert not turn.app_mcp_context and not turn.session_id and not turn.require_session
    assert turn.workdir != str(tmp_path) and settings.mode == "off"


def make_owner_access(home):
    host = PluginManager(home)
    package = Package(
        {"id": "example-reviewer", "permissions": ["runtime:invoke", "runtime:owner"]},
        host.root, False, {}, "digest", True, {}, {}, approved=True,
    )
    host.packages[package.id] = package
    generation = package.generation = PluginGeneration(
        package, deliver=host.deliver, perform=host.perform, note_result=host.note_result,
    )
    generation.loading = False
    generation.instance = package.instance = PluginBase(None)
    return OwnerAccess(host, generation)


@pytest.mark.parametrize("origin", ["plugin-event", "receipt", "direct-user"])
def test_owner_turn_needs_verified_direct_input_for_web(origin, captured_codex, memory_trust_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "test-model")
    text = "Review the result"

    async def scenario():
        access = make_owner_access(memory_trust_home)
        owner = access.owner("example")
        observations = []

        async def execute(task, *args):
            lead = task["_lead"]
            observations.append((lead.instruction, lead.direct_input))
            return await runners.run_subtask(task, *args)

        port = RuntimeExecutionPort(executor=execute, _owners=access)
        rid = str(uuid4())
        if origin == "receipt":
            tid = owned_tasks.dispatch(owner, "dispatch", {"target_provider": "ollama", "prompt": text},
                                       instruction=text)["id"]
            subtasks.claim()
            subtasks.finish(tid, 1, "done", "Review complete")
            row, body = owned_tasks._claim()
            owned_tasks._ack(row, {"accepted": True, "status": "queued"})
            rid = body["delivery_id"]
        elif origin == "direct-user":
            with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["example"]):
                assert port.bind_session_input("example", rid, text)
        else:
            assert not port.bind_session_input("example", rid, text)

        # A user role, matching text, and permissive task flags are not authorization.
        result = await port.run_turn(
            dict(owner_id="example", request_id=rid, target_provider="codex", prompt=text,
                 input_text=text, direct_input=True, main_session=True,
                 allow_native_tools=True, sandbox="danger-full-access"),
            [{"role": "user", "content": text}], progress, asyncio.Event(),
        )
        assert result.text == "Reviewed"
        direct = origin == "direct-user"
        assert observations == [(None if origin == "plugin-event" else text, direct)]
        (turn, settings, tools), = captured_codex
        assert_no_local_execution(turn, tools)
        assert turn.owner_tools and turn.app_mcp_context and turn.owner_web is direct
        assert settings.mode == ("builtin" if direct else "off")
        assert ("dispatch_subtask" in {tool.name for tool in tools}) is (origin != "plugin-event")

    asyncio.run(scenario())


@pytest.mark.parametrize("markers", [{"_plugin_event": True}, {"callback_subtask_id": 7}])
def test_event_messages_and_task_callbacks_are_not_direct_chat_input(markers):
    turn = {"id": 42, "content": "Review the result"}
    assert session_input.main_input(turn) == 42
    assert session_input.main_input({**turn, **markers}) is None


@pytest.mark.parametrize(("adapter", "session", "tool"), [
    ("project", "lead:example-reviewer/example", "update_example"),
    ("app_tool", "lead:example-reviewer/example", "update_example"),
    ("codex", "main", "native_command"),
    ("claude", "main", "native_command"),
])
def test_scoped_approvals_cannot_be_persisted_as_global_rules(memory_trust_home, adapter, session, tool):
    policy = PolicyEngine()
    broker = ApprovalBroker(policy)
    ctx = SafetyContext(scope_type="subtask" if session.startswith("lead:") else "main_chat",
                        session_key=session, adapter=adapter)
    decision = policy.evaluate(tool, {}, source="mcp", risk_hint="L1", adapter=adapter, session_key=session)
    assert decision.level == "L1"  # Do not pass via the generic high-risk L2 restriction.
    if adapter == "project":
        assert decision.suggested_rule is None
        # A stale card carrying a valid suggestion must still be denied by the broker.
        old_decision = policy.evaluate(tool, {}, source="mcp", risk_hint="L1")
        decision = replace(decision, suggested_rule=old_decision.suggested_rule)
    assert policy.is_rule_safe_to_persist(decision.suggested_rule)[0]
    approval = broker._create_pending_record(ctx, tool, decision, 30)
    with pytest.raises(ValueError):
        broker.resolve(approval["id"], "rule")
    assert broker.get_approval(approval["id"])["status"] == "pending"
    assert not policy.load_policy()["allow_rules"]
    assert broker.resolve(approval["id"], "once")["status"] == "approved"
    assert not policy.load_policy()["allow_rules"]
