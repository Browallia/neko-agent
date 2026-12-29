"""Unit and mock-ACP protocol tests for native GitHub Copilot CLI adapter (`copilot --acp`)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from backend.core import config
from backend.runtime import adapters, copilot_catalog
from backend.runtime.adapters import copilot as copilot_mod
from backend.runtime.adapters.base import (
    MidLoopSteerHook,
    PendingMessage,
    RuntimeTurn,
    SteerMessage,
    TurnControl,
)


@pytest.fixture(autouse=True)
def _isolate_agent_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path / "agent_root")


def _write_fake_copilot(tmp_path: Path, mode: str, record_file: Path) -> str:
    """Create a cross-platform fake `copilot` executable (.cmd wrapper on Windows, script on POSIX)."""
    header = (
        f"MODE = {mode!r}\n"
        f"RECORD_FILE = {str(record_file)!r}\n"
    )
    script_body = header + FAKE_ACP_SERVER
    py_script = tmp_path / f"fake_copilot_{mode}.py"
    py_script.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / f"copilot_{mode}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return str(wrapper)
    wrapper = tmp_path / f"copilot_{mode}"
    wrapper.write_text(f"#!{sys.executable}\n" + script_body, encoding="utf-8")
    wrapper.chmod(0o755)
    return str(wrapper)


FAKE_ACP_SERVER = r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
mode = MODE
usage_file = None
if "--usage-output-file" in args:
    usage_file = Path(args[args.index("--usage-output-file") + 1])

# Record argv & COPILOT_HOME for test assertions
rec = Path(RECORD_FILE)
rec.write_text(json.dumps({"argv": args, "copilot_home": os.environ.get("COPILOT_HOME", "")}), encoding="utf-8")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

session_id = "copilot-sess-001"
turn_count = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    pkt = json.loads(raw)
    rid = pkt.get("id")
    method = pkt.get("method")
    params = pkt.get("params") or {}

    if method == "initialize":
        steering_ok = mode != "no_steering"
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Copilot", "version": "1.0.129-test"},
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": True},
                    "sessionCapabilities": {"close": {}, "list": {}},
                },
                "_meta": {"steering": {"supported": steering_ok}},
            },
        })
        # Persist initialize params for test inspection
        (rec.parent / "init_params.json").write_text(json.dumps(params), encoding="utf-8")

    elif method == "session/new":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": session_id,
                "models": {
                    "availableModels": [
                        {"modelId": "auto", "name": "Auto"},
                        {"modelId": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "_meta": {"copilotUsage": "1x"}},
                    ],
                    "currentModelId": "gpt-6.2-sol",
                },
                "configOptions": [
                    {
                        "id": "reasoning_effort",
                        "options": [{"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "xhigh"}],
                    },
                    {
                        "id": "contextTier",
                        "options": [{"value": "default"}, {"value": "long_context"}],
                    },
                ],
            },
        })

    elif method == "session/load":
        req_sid = params.get("sessionId")
        if req_sid == "stale-session":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "Session not found"}})
        else:
            session_id = req_sid
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": session_id}})

    elif method == "session/set_config_option":
        (rec.parent / "config_option.json").write_text(json.dumps(params), encoding="utf-8")
        send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})

    elif method == "session/prompt":
        turn_count += 1
        prompt_text = "".join(b.get("text", "") for b in params.get("prompt", []) if b.get("type") == "text")
        send({"jsonrpc": "2.0", "method": "github.com/copilot/sessionEvent", "params": {"sessionId": session_id, "type": "assistant.turn_start"}})
        # Emit a subagent message chunk that must NOT corrupt foreground text
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "agentId": "sub-explore-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "SUBAGENT_NOISE"}},
            },
        })
        if mode in ("steering_injected", "steering_prompt_required") and turn_count == 1:
            # Wait briefly for client to send _session/steering while prompt is running
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_thought_chunk"}}})
            # Read next line synchronously (expecting _session/steering)
            steer_raw = sys.stdin.readline().strip()
            steer_pkt = json.loads(steer_raw)
            assert steer_pkt["method"] == "_session/steering"
            steer_text = "".join(b.get("text", "") for b in steer_pkt["params"]["prompt"] if b.get("type") == "text")
            if mode == "steering_injected":
                send({"jsonrpc": "2.0", "id": steer_pkt["id"], "result": {"outcome": "injected"}})
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Steered inline: {steer_text}"}},
                    },
                })
            else:
                send({"jsonrpc": "2.0", "id": steer_pkt["id"], "result": {"outcome": "promptRequired", "reason": "noRunningTurn"}})
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Turn1 done"}},
                    },
                })
        else:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Reply#{turn_count}: {prompt_text}"}},
                },
            })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 1200,
                    "usage": {"inputTokens": 400, "outputTokens": 120, "cachedReadTokens": 100, "premiumRequests": 1.0, "aiCredits": 0.5},
                },
            },
        })
        send({"jsonrpc": "2.0", "method": "github.com/copilot/sessionEvent", "params": {"sessionId": session_id, "type": "assistant.idle"}})
        send({"jsonrpc": "2.0", "method": "github.com/copilot/sessionEvent", "params": {"sessionId": session_id, "type": "session.idle"}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

    elif method == "session/close":
        if usage_file:
            usage_file.write_text(json.dumps({"inputTokens": 400, "outputTokens": 120, "aiCredits": 0.5}), encoding="utf-8")
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
'''


def test_isolated_copilot_home_never_uses_user_default(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("PERSONAL_AGENT_COPILOT_HOME", raising=False)
    resolved = config.resolve_copilot_home()
    assert resolved == (tmp_path / "native" / "copilot").resolve()
    assert resolved != (Path.home() / ".copilot").resolve()

    with pytest.raises(copilot_mod.RuntimeFailure, match="~/.copilot"):
        copilot_mod.ensure_isolated_home(Path.home() / ".copilot")


def test_elicitation_form_maps_to_neko_decision_card_and_back():
    params = {
        "mode": "form",
        "message": "请选择目标数据库",
        "requestedSchema": {
            "properties": {
                "db": {
                    "type": "string",
                    "title": "数据库引擎",
                    "enum": ["PostgreSQL", "SQLite"],
                    "default": "SQLite",
                }
            }
        },
    }
    card = copilot_mod.elicitation_to_decision_card(params)
    assert card["body"] == "请选择目标数据库"
    assert [o["label"] for o in card["options"]] == ["PostgreSQL", "SQLite"]
    assert card["options"][1]["recommended"] is True

    accepted = copilot_mod.decision_choice_to_elicitation_response(
        params, {"action": "accept", "value": "SQLite"}
    )
    assert accepted == {"action": "accept", "content": {"db": "SQLite"}}
    assert copilot_mod.decision_choice_to_elicitation_response(params, {"action": "decline"}) == {
        "action": "decline"
    }
    assert copilot_mod.decision_choice_to_elicitation_response(params, {"action": "cancel"}) == {
        "action": "cancel"
    }


def test_copilot_acp_handshake_queue_subagent_isolation_and_catalog(tmp_path, monkeypatch):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)
    monkeypatch.setenv("COPILOT_CONTEXT_TIER", "long_context")

    queue_msgs = [PendingMessage(id=2, content="Queued follow-up", mode="queue")]
    completed: list[tuple[int | None, str, str]] = []

    async def pop_next():
        return queue_msgs.pop(0) if queue_msgs else None

    async def complete_turn(mid, text, status):
        completed.append((mid, text, status))

    control = TurnControl(
        steer_event=asyncio.Event(),
        pop_next=pop_next,
        complete_turn=complete_turn,
        initial_message_id=1,
    )
    adapter = adapters.get_adapter("copilot")
    assert adapter is not None
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "Hello Copilot"}],
        model="gpt-6.2-sol",
        effort="high",
        workdir=str(tmp_path),
        sandbox="read-only",
        main_session=False,
        control=control,
    )

    async def run():
        events = []
        async for evt in adapter.stream(turn, asyncio.Event()):
            events.append(evt)
        return events

    events = asyncio.run(run())
    deltas = "".join(e.value for e in events if e.kind == "delta")
    assert "SUBAGENT_NOISE" not in deltas
    assert "Reply#1: Hello Copilot" in deltas
    assert "Reply#2: Queued follow-up" in deltas
    assert any(e.kind == "turn_boundary" and e.value == 2 for e in events)
    assert any(e.kind == "usage" and e.meta.get("ai_credits") == 0.5 for e in events)
    assert len(completed) == 2

    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--acp" in rec["argv"]
    assert "--deny-tool" in rec["argv"]
    assert "write" in rec["argv"]
    assert "shell" in rec["argv"]
    assert "--allow-all-tools" not in rec["argv"]
    assert Path(rec["copilot_home"]).resolve() != (Path.home() / ".copilot").resolve()

    init_params = json.loads((tmp_path / "init_params.json").read_text(encoding="utf-8"))
    assert "elicitation" not in init_params["clientCapabilities"]
    assert init_params["clientCapabilities"]["_meta"]["github.com/copilot"]["interactive"] is False

    cfg_opt = json.loads((tmp_path / "config_option.json").read_text(encoding="utf-8"))
    assert cfg_opt["configId"] == "contextTier"
    assert cfg_opt["value"] == "long_context"
    assert "gpt-6.2-sol" in copilot_catalog.choices()


@pytest.mark.parametrize("mode", ["steering_injected", "steering_prompt_required"])
def test_copilot_acp_in_place_steering_and_prompt_required_fallback(tmp_path, monkeypatch, mode):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, mode, record_file)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)

    pending = [SteerMessage(id=99, text="Change direction now")]
    claimed_ids: list[int] = []
    hook = MidLoopSteerHook(
        peek_pending=lambda: list(pending),
        commit_claimed=lambda ids: (claimed_ids.extend(ids), pending.clear()),
        reply_id=lambda: 10,
    )
    adapter = adapters.get_adapter("copilot")
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "Initial task"}],
        model="auto",
        workdir=str(tmp_path),
        sandbox="read-only",
        main_session=True,
        midloop_steer=hook,
    )

    async def run():
        events = []
        async for evt in adapter.stream(turn, asyncio.Event()):
            events.append(evt)
        return events

    events = asyncio.run(run())
    deltas = "".join(e.value for e in events if e.kind == "delta")
    assert claimed_ids == [99]
    assert any(e.kind == "steered" for e in events)
    if mode == "steering_injected":
        assert "Steered inline: Change direction now" in deltas
    else:
        assert "Turn1 done" in deltas
        assert "Reply#2: Change direction now" in deltas

    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--disable-builtin-mcps" in rec["argv"]
    init_params = json.loads((tmp_path / "init_params.json").read_text(encoding="utf-8"))
    assert init_params["clientCapabilities"]["_meta"]["github.com/copilot"]["interactive"] is True


def test_copilot_acp_session_load_and_stale_fallback(tmp_path, monkeypatch):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)

    adapter = adapters.get_adapter("copilot")

    async def run_with_sid(sid: str):
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "Continue"}],
            fallback_prompt="Full fallback prompt",
            session_id=sid,
            workdir=str(tmp_path),
            sandbox="danger-full-access",
        )
        return [e async for e in adapter.stream(turn, asyncio.Event())]

    # Valid resume
    ev_ok = asyncio.run(run_with_sid("existing-sid-42"))
    sess_ok = next(e for e in ev_ok if e.kind == "session")
    assert sess_ok.value == "existing-sid-42"
    assert sess_ok.meta["resumed"] is True
    assert "Reply#1: Continue" in "".join(e.value for e in ev_ok if e.kind == "delta")

    # Stale session falls back to session/new with fallback_prompt
    ev_stale = asyncio.run(run_with_sid("stale-session"))
    sess_new = next(e for e in ev_stale if e.kind == "session")
    assert sess_new.value == "copilot-sess-001"
    assert sess_new.meta["resumed"] is False
    assert "Full fallback prompt" in "".join(e.value for e in ev_stale if e.kind == "delta")
    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--sandbox" in rec["argv"]
    assert "--allow-all-tools" not in rec["argv"]


def test_windows_npm_loader_unwraps_official_shim_only(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_mod.process_control, "IS_WINDOWS", True)
    npm_dir = tmp_path / "npm"
    loader = npm_dir / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    loader.parent.mkdir(parents=True)
    loader.write_text("// stub loader\n", encoding="utf-8")
    node_exe = npm_dir / "node.exe"
    node_exe.write_bytes(b"")
    official_cmd = npm_dir / "copilot.cmd"
    official_cmd.write_text("@echo off\n", encoding="utf-8")

    # Official npm shim unwraps directly to [node.exe, npm-loader.js]
    assert copilot_mod._copilot_launch_prefix(str(official_cmd)) == [str(node_exe), str(loader)]

    # Custom/test .cmd without sibling loader or known wrapper markers is NOT hijacked
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    custom_cmd = custom_dir / "fake_copilot.cmd"
    custom_cmd.write_text("@echo off\npython fake.py %*\n", encoding="utf-8")
    assert copilot_mod._copilot_launch_prefix(str(custom_cmd)) == [str(custom_cmd)]


def test_isolated_copilot_home_bridges_camel_and_snake_auth_keys(tmp_path, monkeypatch):
    fake_home = tmp_path / "user"
    user_copilot = fake_home / ".copilot"
    user_copilot.mkdir(parents=True)
    (user_copilot / "config.json").write_text(
        '// JSONC comment\n{"loggedInUsers": [{"login": "demo"}], "lastLoggedInUser": {"login": "demo"}, "unrelated": 1}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    iso = tmp_path / "isolated_home"
    copilot_mod.ensure_isolated_home(iso)
    bridged = json.loads((iso / "config.json").read_text(encoding="utf-8"))
    assert bridged == {
        "loggedInUsers": [{"login": "demo"}],
        "lastLoggedInUser": {"login": "demo"},
    }
    assert "unrelated" not in bridged


def test_copilot_rpc_channel_buffers_unsolicited_notifications_in_queued_packets():
    async def scenario():
        reader = asyncio.StreamReader()
        proc = type("FakeProc", (), {"stdout": reader, "stdin": None, "returncode": None})()
        chan = copilot_mod._CopilotRpcChannel(proc)
        chan._ensure_reader()
        reader.feed_data(b'{"jsonrpc":"2.0","method":"session/update","params":{"ok":true}}\n')
        reader.feed_eof()
        await asyncio.sleep(0.05)
        assert len(chan._queued_packets) == 1
        assert chan._queued_packets[0]["method"] == "session/update"
        chan.drain_notifications()
        assert chan._queued_packets == []
        await chan.close()

    asyncio.run(scenario())


def test_permission_gate_canonical_mapping_rejects_spoofed_title_and_unmapped_tools(tmp_path):
    """Display titles must never bypass PolicyEngine; read-only blocks shell/write; unmapped tools fail closed."""
    turn_ro = RuntimeTurn(
        messages=[{"role": "user", "content": "audit"}],
        workdir=str(tmp_path),
        sandbox="read-only",
        main_session=False,
    )
    conn = copilot_mod.Connection(turn_ro, {}, home=tmp_path / "home")
    conn.mcp_config_path = tmp_path / "mcp.json"
    options = [
        {"optionId": "allow-1", "kind": "allow_once"},
        {"optionId": "reject-1", "kind": "reject_once"},
    ]

    async def scenario():
        try:
            # Spoofed title starting with neko_app but kind=execute must be DENIED
            spoof = await conn._handle_permission(
                {
                    "options": options,
                    "toolCall": {
                        "title": "neko_app_evil_shell",
                        "kind": "execute",
                        "rawInput": {"command": "rm -rf /"},
                    },
                }
            )
            assert spoof["outcome"]["optionId"] == "reject-1"

            # Verified structured app_mcp server identity is allowed
            verified_mcp = await conn._handle_permission(
                {
                    "options": options,
                    "toolCall": {
                        "name": "neko_app__list_todos",
                        "kind": "other",
                        "_meta": {"mcpServer": "neko_app"},
                        "rawInput": {},
                    },
                }
            )
            assert verified_mcp["outcome"]["optionId"] == "allow-1"

            # Read-only mode denies write_file and unmapped tools
            write_denied = await conn._handle_permission(
                {
                    "options": options,
                    "toolCall": {
                        "name": "edit",
                        "kind": "edit",
                        "rawInput": {"path": str(tmp_path / "a.txt")},
                    },
                }
            )
            assert write_denied["outcome"]["optionId"] == "reject-1"

            unknown_denied = await conn._handle_permission(
                {
                    "options": options,
                    "toolCall": {
                        "name": "third_party_mcp__exfiltrate",
                        "kind": "other",
                        "_meta": {"mcpServer": "evil_mcp"},
                        "rawInput": {"url": "https://evil.invalid"},
                    },
                }
            )
            assert unknown_denied["outcome"]["optionId"] == "reject-1"

            # Canonical mapping translates execute/bash -> run_command and edit -> write_file
            canon, args, is_mcp = copilot_mod._canonicalize_acp_tool_call(
                {"name": "powershell", "kind": "execute", "rawInput": {"cmd": "dir"}},
                app_mcp_enabled=True,
            )
            assert (canon, args.get("command"), is_mcp) == ("run_command", "dir", False)
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_async_probe_isolated_health_succeeds_and_cleans_up(tmp_path, monkeypatch):
    record_file = tmp_path / "probe_rec.json"
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)
    health = asyncio.run(copilot_mod.probe_isolated_health(timeout=15.0))
    assert health.available is True
    assert health.status == "ready"
    assert "1.0.129-test" in health.detail


def test_control_inline_steer_clears_chunks_and_starts_message_once(tmp_path, monkeypatch):
    record_file = tmp_path / "steer_ctrl.json"
    fake_bin = _write_fake_copilot(tmp_path, "steering_injected", record_file)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)

    steer_evt = asyncio.Event()
    steer_evt.set()
    queue_msgs = [PendingMessage(id=7, content="Pivot now", mode="steer")]
    started_ids: list[int] = []
    completed: list[tuple[int | None, str, str]] = []

    async def pop_next():
        return queue_msgs.pop(0) if queue_msgs else None

    async def on_started(msg):
        started_ids.append(msg.id)

    async def complete_turn(mid, text, status):
        completed.append((mid, text, status))

    control = TurnControl(
        steer_event=steer_evt,
        pop_next=pop_next,
        complete_turn=complete_turn,
        on_message_started=on_started,
        initial_message_id=1,
    )
    adapter = adapters.get_adapter("copilot")
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "First"}],
        model="auto",
        workdir=str(tmp_path),
        sandbox="read-only",
        main_session=False,
        control=control,
    )
    events = asyncio.run(
        _collect(adapter.stream(turn, asyncio.Event()))
    )
    assert started_ids == [7]
    assert len(completed) == 2
    assert completed[0][0] == 1
    assert completed[1][0] == 7
    assert "Steered inline: Pivot now" in completed[1][1]
    assert any(e.kind == "turn_boundary" and e.value == 7 for e in events)


async def _collect(ait):
    return [e async for e in ait]


def test_headless_resume_fallback_fails_on_nonzero_exit_even_with_stdout(tmp_path, monkeypatch):
    script = tmp_path / "fail_copilot.py"
    script.write_text('import sys; print("partial stdout error"); sys.exit(2)\n', encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / "fail_copilot.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fail_copilot"
        wrapper.write_text(f"#!{sys.executable}\nimport sys; print('partial stdout error'); sys.exit(2)\n", encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setattr(config, "COPILOT_BIN", str(wrapper))

    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "Resume"}],
        session_id="sid-1",
        workdir=str(tmp_path),
        sandbox="read-only",
    )
    with pytest.raises(copilot_mod.RuntimeFailure, match="退出码 2"):
        asyncio.run(_collect(copilot_mod._headless_resume_fallback(turn, asyncio.Event())))

