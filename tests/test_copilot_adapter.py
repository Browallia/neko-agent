"""Unit and mock-ACP protocol tests for native GitHub Copilot CLI adapter (`copilot --acp`)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Response

from backend.core import config, events, file_lock, i18n, process_control, storage
from backend.runtime import (
    adapters,
    app_mcp,
    copilot_catalog,
    providers,
    quotas,
    runners,
    subtasks,
)
from backend.runtime.adapters import copilot as copilot_mod
from backend.runtime.adapters.base import (
    MidLoopSteerHook,
    PendingMessage,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
    RuntimeTurn,
    SteerMessage,
    TurnControl,
)
from backend.runtime.adapters.process import (
    JsonRpcChannel,
    StreamCancelToken,
    cli_env,
    managed_process,
    run_async_stream,
)
from backend.runtime.provider_registry import registry
from backend.safety import broker, policy


@pytest.fixture(autouse=True)
def _isolate_agent_root(tmp_path, monkeypatch):
    copilot_mod.invalidate_copilot_binary_cache()
    monkeypatch.setattr(config, "ROOT", tmp_path / "agent_root")
    monkeypatch.setattr(copilot_catalog, "_CACHED_MODELS", [])
    monkeypatch.setattr(copilot_catalog, "_CACHED_META", {})
    monkeypatch.setattr(copilot_catalog, "_CACHED_EFFORTS", {})
    monkeypatch.setattr(copilot_catalog, "_CACHED_CONTEXT_TIERS", copilot_catalog.CONTEXT_TIERS)
    monkeypatch.setattr(copilot_catalog, "_PROMPT_IMAGES", None)
    monkeypatch.setattr(copilot_catalog, "_HYDRATED_PATH", None)
    for key in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(key, raising=False)


def _write_fake_copilot(tmp_path: Path, mode: str, record_file: Path, monkeypatch) -> str:
    """Launch the ACP test peer through Python directly, without any shell shims."""
    header = (
        f"MODE = {mode!r}\n"
        f"RECORD_FILE = {str(record_file)!r}\n"
    )
    script_body = header + FAKE_ACP_SERVER
    py_script = tmp_path / f"fake_copilot_{mode}.py"
    py_script.write_text(script_body, encoding="utf-8")
    resolve = copilot_mod._copilot_launch_prefix
    monkeypatch.setattr(copilot_mod, "_copilot_launch_prefix", lambda exe: [*resolve(exe), str(py_script)])
    return getattr(sys, "_base_executable", sys.executable) if sys.platform == "win32" else sys.executable


FAKE_ACP_SERVER = r'''
import json, os, sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")

args = sys.argv[1:]
mode = MODE
rec = Path(RECORD_FILE)
rec.write_text(json.dumps({"argv": args, "copilot_home": os.environ.get("COPILOT_HOME", "")}), encoding="utf-8")
if args == ["login"]:
    if mode == "login_tree":
        import subprocess, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"])
        rec.with_suffix(".child").write_text(str(child.pid))
        time.sleep(40)
    sys.exit(0)

def receive():
    raw = sys.stdin.readline()
    if not raw:
        sys.exit(0)
    pkt = json.loads(raw)
    with rec.with_suffix(".wire").open("a", encoding="utf-8") as log:
        log.write(json.dumps(pkt) + "\n")
    return pkt

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def update(**body):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": body}})

def delta(text):
    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})

def result(rid, **body):
    send({"jsonrpc": "2.0", "id": rid, "result": body})

def reject(rid):
    send({"jsonrpc": "2.0", "id": rid, "error": {
        "code": -32602, "message": "internal validation details", "data": {"private": "server trace"},
    }})

turn_count = 0

while True:
    pkt = receive()
    rid = pkt.get("id")
    method = pkt.get("method")
    params = pkt.get("params") or {}

    if mode == "silent_" + method.removeprefix("session/"):
        continue

    if method == "initialize":
        steering_ok = mode != "no_steering"
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 999 if mode == "bad_version" else 1,
                "agentInfo": {"name": "Copilot", "version": "1.0.129-test"},
                "agentCapabilities": {
                    "loadSession": mode != "no_load",
                    "promptCapabilities": {"image": mode != "steering_text_only"},
                    "sessionCapabilities": {"close": {}, "list": {}},
                },
                "_meta": {"steering": {"supported": steering_ok}},
            },
        })
        # Persist initialize params for test inspection
        (rec.parent / "init_params.json").write_text(json.dumps(params), encoding="utf-8")

    elif method == "session/new":
        session_id = "copilot-sess-001"
        if mode == "live_catalog" and rec.with_suffix(".logout").exists():
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Not logged in"}})
            continue
        if mode == "reject_new":
            reject(rid)
            continue
        if mode == "missing_session":
            result(rid)
            continue
        if mode == "control_session":
            result(rid, sessionId="sid-1\ninjected\x1b[31m")
            continue
        if mode == "cached_catalog":
            result(rid, sessionId=session_id, models={"availableModels": [
                {"modelId": "model-a", "name": "Model A", "vision": True, "_meta": {"copilotUsage": "1x"}},
                {"modelId": "model-b"},
            ]}, configOptions=[
                {"id": "reasoning_effort", "options": ["low", "high"]},
                {"id": "contextTier", "options": ["long_context"]},
            ])
            continue
        if mode.startswith("probe_config_"):
            config_path = Path(os.environ["COPILOT_HOME"]) / "config.json"
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            assert "trustedFolders" not in cfg
            cfg["lastModel"] = "auto"
            if mode == "probe_config_account_change":
                cfg["loggedInUsers"] = [{"login": "other"}]
            config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            # A real rewrite, independent of filesystem timestamp resolution.
            os.utime(config_path, (2000, 2000))
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": session_id,
                "models": {
                    "availableModels": [
                        {"modelId": "auto", "name": "Auto"},
                        {"modelId": "copilot-test-model", "name": "Test model", "vision": True, "_meta": {"copilotUsage": "1x"}},
                        *([{"modelId": "copilot-next"}] if mode == "live_catalog" and rec.with_suffix(".next").exists() else []),
                    ],
                    "currentModelId": "copilot-test-model",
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
        if mode == "reject_tier":
            reject(rid)
            continue
        if mode == "refuse_default":
            result(rid, ok=False)
            continue
        if mode == "mismatched_default":
            result(rid, configOptions=[{"id": "contextTier", "currentValue": "long_context"}])
            continue
        (rec.parent / "config_option.json").write_text(json.dumps(params), encoding="utf-8")
        send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})

    elif method == "session/prompt":
        turn_count += 1
        if mode == "config_update":
            update(sessionUpdate="config_option_update", configOptions=[{"id":"model","options":[{"value":"copilot-pro"}]}])
        prompt_text = "".join(b.get("text", "") for b in params.get("prompt", []) if b.get("type") == "text")
        if mode == "reject_prompt":
            reject(rid)
            continue
        if mode in ("rpc_internal", "rpc_internal_after_tool", "rpc_invalid_after_tool"):
            if mode.endswith("_after_tool"):
                update(sessionUpdate="tool_call_update", toolCallId="side-effect", title="Write", status="completed")
            if mode == "rpc_invalid_after_tool":
                reject(rid)
            else:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "Internal error"}})
            continue
        if mode == "usage_snapshots":
            if turn_count == 1:
                update(sessionUpdate="usage_update", used=800, usage={"inputTokens": 30, "outputTokens": 10})
                update(sessionUpdate="usage_update", used=500, usage={"outputTokens": 20, "cachedReadTokens": 5})
            else:
                update(sessionUpdate="usage_update", usage={"outputTokens": 3})
            result(rid, stopReason="end_turn")
            continue
        if mode == "exit_before_text":
            sys.exit(8)
        if mode.startswith("deferred_"):
            if turn_count == 1:
                steer = receive()
                assert steer["method"] == "_session/steering"
                result(steer["id"], outcome="promptRequired")
                delta("initial reply")
                result(rid, stopReason="end_turn")
            else:
                update(sessionUpdate="config_option_update", configOptions=[])
                if mode == "deferred_rejected":
                    reject(rid)
                elif mode == "deferred_crash":
                    sys.exit(8)
                else:
                    result(rid, stopReason="end_turn")
            continue
        if mode == "silent":
            continue
        if mode in ("permission_cancel", "permission_per_turn"):
            send({
                "jsonrpc": "2.0", "method": "session/request_permission", "id": "approval-request",
                "params": {
                    "sessionId": session_id,
                    "toolCall": {"toolCallId": "read-1", "kind": "read", "rawInput": {"path": "example.txt"}},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}],
                },
            })
            if mode == "permission_per_turn":
                assert receive()["result"]["outcome"]["optionId"] == "yes"
                delta("approved")
                result(rid, stopReason="end_turn")
                continue
            # The peer won't finish cancelling until the client answers the approval.
            first, second = receive(), receive()
            assert any(p.get("method") == "session/cancel" for p in (first, second))
            assert any(p.get("id") == "approval-request" for p in (first, second))
            result(rid, stopReason="cancelled")
            continue
        if mode == "no_steering" and turn_count == 1:
            assert receive()["method"] == "session/cancel"
            result(rid, stopReason="cancelled")
            continue
        if mode.startswith("double_required") and turn_count == 1:
            first = receive()
            assert first["method"] == "_session/steering"
            result(first["id"], outcome="promptRequired")
            delta("first deferred")
            second = receive()
            assert second["method"] == "_session/steering"
            delta(" / finishing")
            # Race completion of the original prompt against the second steer ACK.
            result(rid, stopReason=mode.removeprefix("double_required").lstrip("_") or "end_turn")
            result(second["id"], outcome="promptRequired")
            continue
        if mode == "exit_after_text":
            delta("partial reply")
            sys.exit(8)
        if mode == "exit_after_tool":
            update(sessionUpdate="tool_call", toolCallId="tool-1", title="view", status="in_progress")
            sys.exit(8)
        if mode in ("refusal", "max_turn_requests", "max_tokens", "cancelled", "error") and turn_count == 1:
            delta("partial reply")
            if mode == "error":
                result(rid, stopReason="end_turn", error={"code": 42})
            else:
                result(rid, stopReason=mode)
            continue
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
        if mode in ("steering_injected", "steering_text_only", "steering_prompt_required", "steering_permission") and turn_count == 1:
            # Wait briefly for client to send _session/steering while prompt is running
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_thought_chunk"}}})
            # Read next line synchronously (expecting _session/steering)
            steer_pkt = receive()
            assert steer_pkt["method"] == "_session/steering"
            steer_text = "".join(b.get("text", "") for b in steer_pkt["params"]["prompt"] if b.get("type") == "text")
            if mode != "steering_prompt_required":
                if mode == "steering_permission":
                    delta("Before the steer")
                result(steer_pkt["id"], outcome="injected")
                if mode == "steering_permission":
                    send({
                        "jsonrpc": "2.0", "method": "session/request_permission", "id": "injected-approval",
                        "params": {
                            "sessionId": session_id,
                            "toolCall": {"toolCallId": "read-1", "kind": "read", "rawInput": {"path": "example.txt"}},
                            "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}],
                        },
                    })
                    assert receive()["result"]["outcome"]["optionId"] == "yes"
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
        result(rid)
'''


def _fake(tmp_path, monkeypatch, mode):
    record = tmp_path / "copilot.json"
    monkeypatch.setattr(config, "COPILOT_BIN", _write_fake_copilot(tmp_path, mode, record, monkeypatch))
    return record


def _wire(record):
    return [json.loads(line) for line in record.with_suffix(".wire").read_text(encoding="utf-8").splitlines()]


def _turn(tmp_path, **kwargs):
    return RuntimeTurn(
        messages=[{"role": "user", "content": "Initial task"}],
        workdir=str(tmp_path),
        timeout=8,
        **kwargs,
    )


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


def test_unsolicited_form_is_declined_without_a_dead_card(tmp_path, monkeypatch, caplog):
    turn = _turn(tmp_path, main_session=True)
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.activate(turn)
    conn.context = tmp_path / "context.json"
    conn.context.write_text("{}", encoding="utf-8")
    conn.request_lock = tmp_path / "requests.lock"
    conn.request_lock.touch()
    monkeypatch.setattr(app_mcp, "execute_mcp_call", lambda *a: pytest.fail("unexpected decision card"))
    packet = {"method": "elicitation/create", "params": {
        "mode": "form", "requestedSchema": {"properties": {"answer": {"type": "boolean"}}},
    }}
    with caplog.at_level("INFO", logger=copilot_mod.__name__):
        assert asyncio.run(conn._handle_server_request(packet)) == {"action": "decline"}
    assert "no interactive responder" in caplog.text


@pytest.mark.parametrize("method", ["new", "load", "set_config_option"])
def test_silent_session_setup_is_bounded_even_without_a_turn_deadline(tmp_path, monkeypatch, method):
    record = _fake(tmp_path, monkeypatch, "silent_" + method)
    monkeypatch.setattr(copilot_mod, "SETUP_SECONDS", 0.25)
    if method == "set_config_option":
        monkeypatch.setenv("COPILOT_CONTEXT_TIER", "long_context")
    turn = replace(_turn(tmp_path, session_id="saved" if method == "load" else ""), timeout=0)
    with pytest.raises(copilot_mod.CopilotFailure) as error:
        asyncio.run(asyncio.wait_for(_collect(adapters.get_adapter("copilot").stream(turn)), 5))
    assert error.value.message_key == "chat.timeout"
    assert "session/" + method in [p["method"] for p in _wire(record)]
    assert not _prompts(record)


def test_rejected_long_context_never_runs_a_default_tier_prompt(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "reject_tier")
    monkeypatch.setenv("COPILOT_CONTEXT_TIER", "long_context")
    with pytest.raises(copilot_mod.CopilotFailure) as failure:
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path))))
    assert "context" in failure.value.user_message("en") and "长上下文" in failure.value.user_message("zh")
    assert not _prompts(record)


@pytest.mark.parametrize("resident", [False, True])
def test_home_and_catalog_writes_stay_off_the_loop(tmp_path, monkeypatch, resident):
    _fake(tmp_path, monkeypatch, "config_update")
    observed = []
    home = copilot_mod.ensure_isolated_home
    update = copilot_catalog.update_from_session

    def observe(fn):
        def run(*args, **kwargs):
            observed.append((fn, threading.get_ident()))
            return fn(*args, **kwargs)
        return run

    monkeypatch.setattr(copilot_mod, "ensure_isolated_home", observe(home))
    monkeypatch.setattr(copilot_catalog, "update_from_session", observe(update))

    async def scenario():
        async with copilot_mod.resident_scope():
            await _collect(adapters.get_adapter("copilot").stream(_turn(tmp_path, main_session=resident)))

    asyncio.run(scenario())
    assert [fn for fn, _ in observed] == [home, update, update]
    assert all(worker != threading.get_ident() for _, worker in observed)
    assert "copilot-pro" in copilot_catalog.choices()


def test_concurrent_catalog_publication_cannot_overwrite_a_newer_snapshot(monkeypatch):
    writing, release, second_started = threading.Event(), threading.Event(), threading.Event()
    write = copilot_mod.fs_security.atomic_write_text

    def delayed_write(path, text, **kwargs):
        if json.loads(text)["models"] == ["first"]:
            writing.set()
            assert release.wait(5)
        write(path, text, **kwargs)

    def publish(model):
        if model == "second":
            second_started.set()
        copilot_catalog.update_from_session({"models": {"availableModels": [{"modelId": model}]}})

    monkeypatch.setattr(copilot_mod.fs_security, "atomic_write_text", delayed_write)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(publish, "first")
        try:
            assert writing.wait(5)
            second = workers.submit(publish, "second")
            assert second_started.wait(5)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.2)
        finally:
            release.set()
        first.result(timeout=5)
        second.result(timeout=5)
    cache = config.resolve_copilot_home() / "catalog_cache.json"
    assert json.loads(cache.read_bytes())["models"] == ["second"]
    assert copilot_catalog.choices() == ["auto", "second"]


def test_catalog_publishes_only_changes_after_unlocking(monkeypatch):
    published = []

    def publish(kind):
        assert not copilot_catalog._LOCK.locked()
        published.append(kind)

    monkeypatch.setattr(events, "publish", publish)
    updates = [
        ({"models": {"availableModels": [{"modelId": "copilot-next"}]}}, None, True),
        ({"models": {"availableModels": [{"modelId": "copilot-next", "vision": True}]}}, None, False),
        ({"configOptions": [{"id": "reasoning_effort", "options": ["high"]}]}, None, False),
        ({"configOptions": [{"id": "contextTier", "options": ["default"]}]}, None, False),
        ({"sessionId": "existing"}, False, False),
        ({"models": {"availableModels": []}}, None, True),
    ]
    for n, (payload, images, models_changed) in enumerate(updates, 1):
        assert copilot_catalog.update_from_session(payload, prompt_images=images) is models_changed
        assert not copilot_catalog.update_from_session(payload, prompt_images=images)
        assert published == ["providers"] * n
    assert copilot_catalog.choices() == ["auto"]


@pytest.mark.parametrize("bare_ids", [False, True])
def test_model_option_updates_keep_metadata_and_only_notify_on_change(monkeypatch, bare_ids):
    copilot_catalog.update_from_session({"models": {"availableModels": [
        {"modelId": "model-a", "name": "Model A", "vision": True,
         "_meta": {"copilotUsage": "1x", "copilotPriceCategory": "standard"}},
        {"modelId": "model-b"},
    ]}}, prompt_images=True)
    published = []
    monkeypatch.setattr(events, "publish", published.append)
    ids = ["model-a", "model-b", "model-c"]
    options = ids if bare_ids else [{"value": mid} for mid in ids]
    update = {"configOptions": [{"id": "model", "options": options}]}
    assert copilot_catalog.update_from_session(update)
    assert copilot_catalog.choices() == ["auto", "model-a", "model-b", "model-c"]
    assert copilot_catalog.supports_vision("model-a")
    expected = {"name": "Model A", "usage": "1x", "price_category": "standard", "supports_vision": True}
    assert copilot_catalog.model_meta()["model-a"] == expected
    cache = config.resolve_copilot_home() / "catalog_cache.json"
    assert json.loads(cache.read_bytes())["meta"]["model-a"] == expected
    assert published == ["providers"]
    published.clear()
    assert not copilot_catalog.update_from_session(update)
    assert published == []


def test_model_options_fill_missing_fields_but_snapshot_wins():
    options = [{"id": "model", "options": [
        {"value": "model-a", "vision": True, "name": "Model\x00 A"},
        {"value": "model-b", "vision": True},
    ]}]
    copilot_catalog.update_from_session({
        "models": {"availableModels": [
            {"modelId": "model-a", "vision": False}, {"modelId": "model-b"}, {"modelId": "removed"},
        ]},
        "configOptions": options,
    })
    assert not copilot_catalog.supports_vision("model-a")
    assert copilot_catalog.supports_vision("model-b")
    copilot_catalog.update_from_session({"configOptions": options})
    assert copilot_catalog.model_meta() == {
        "model-a": {"name": "Model A", "supports_vision": False}, "model-b": {"supports_vision": True},
    }
    copilot_catalog.update_from_session({"models": {"availableModels": []}, "configOptions": options})
    assert copilot_catalog.choices() == ["auto"] and not copilot_catalog.model_meta()


@pytest.fixture
def cached_catalog():
    cache = copilot_mod.ensure_isolated_home() / "catalog_cache.json"
    cache.write_text(json.dumps({
        "models": ["model-a", "model-b"],
        "meta": {"model-a": {"name": "Model A", "supports_vision": True, "usage": "1x"}},
        "efforts": {"*": ["low", "high"]},
        "context_tiers": ["long_context"],
    }), encoding="utf-8")
    return cache


@pytest.mark.parametrize("read_choices_first", [False, True])
def test_identical_cold_probe_neither_retires_nor_notifies(tmp_path, monkeypatch, cached_catalog, read_choices_first):
    _fake(tmp_path, monkeypatch, "cached_catalog")
    published, changes = [], []
    update = copilot_catalog.update_from_session

    def observe(*args, **kwargs):
        changed = update(*args, **kwargs)
        changes.append(changed)
        return changed

    monkeypatch.setattr(copilot_catalog, "update_from_session", observe)
    monkeypatch.setattr(copilot_mod, "retire_main_session", lambda: pytest.fail("unchanged catalog retired session"))
    monkeypatch.setattr(events, "publish", published.append)
    if read_choices_first:
        assert copilot_catalog.choices() == ["auto", "model-a", "model-b"]
        assert copilot_catalog.efforts("model-a") == ("low", "high")
        assert copilot_catalog.context_tiers() == ("long_context",)
        assert not copilot_catalog.supports_vision("auto")
    assert asyncio.run(copilot_mod.probe_isolated_health()).available
    assert changes == [False] and published == []
    assert copilot_catalog.supports_vision("auto")


def test_cold_full_revocation_publishes_and_clears_disk(monkeypatch, cached_catalog):
    published = []
    monkeypatch.setattr(events, "publish", published.append)
    assert copilot_catalog.update_from_session({"models": {"availableModels": []}}) is True
    assert published == ["providers"]
    disk = json.loads(cached_catalog.read_bytes())
    assert disk["models"] == [] and disk["meta"] == {}
    assert copilot_catalog.choices() == ["auto"]
    assert not copilot_catalog.supports_vision("model-a")


def test_cold_effort_only_load_preserves_disk_catalog(cached_catalog):
    before = json.loads(cached_catalog.read_bytes())
    assert not copilot_catalog.update_from_session({
        "sessionId": "existing", "configOptions": [{"id": "reasoning_effort", "options": ["medium"]}],
    })
    assert json.loads(cached_catalog.read_bytes()) == {**before, "efforts": {"*": ["medium"]}}
    assert copilot_catalog.choices() == ["auto", "model-a", "model-b"]
    assert copilot_catalog.supports_vision("model-a")
    assert not copilot_catalog.supports_vision("auto")


def test_catalog_home_switch_drops_live_capabilities_and_validates_disk(tmp_path, monkeypatch, cached_catalog):
    copilot_catalog.update_from_session({}, prompt_images=True)
    assert copilot_catalog.supports_vision("auto")
    home = tmp_path / "other-home"
    monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(home))
    cache = copilot_mod.ensure_isolated_home() / "catalog_cache.json"
    cache.write_text(json.dumps({
        "models": ["model-c", None, "bad id", "model-c"],
        "meta": {"model-c": {"name": "Model\x00 C", "supports_vision": "true", "unknown": "ignore"},
                 "model-a": {"supports_vision": True}},
        "efforts": {"*": ["medium", None, "unknown"], "bad id": ["high"]},
        "context_tiers": ["default", "bad", 1],
        "prompt_images": True,
    }), encoding="utf-8")
    assert not copilot_catalog.supports_vision("auto")
    assert copilot_catalog.choices() == ["auto", "model-c"]
    assert copilot_catalog.model_meta() == {"model-c": {"name": "Model C"}}
    assert copilot_catalog.efforts("model-c") == ("medium",)
    assert copilot_catalog.context_tiers() == ("default",)
    monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(cached_catalog.parent))
    assert copilot_catalog.supports_vision("model-a")
    assert not copilot_catalog.supports_vision("auto")


def test_probe_retires_changed_models_after_active_turn_but_keeps_unchanged_resident(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    adapter = adapters.get_adapter("copilot")
    turn = _turn(tmp_path, main_session=True)

    async def scenario():
        async with asyncio.timeout(15), copilot_mod.resident_scope():
            pool = copilot_mod._main_connection
            await _collect(adapter.stream(turn))
            warm = pool.current
            proc = warm.channel.proc
            assert (await copilot_mod.probe_isolated_health()).available
            await asyncio.sleep(0)
            assert pool.current is warm and not pool.retire_tasks
            async with aclosing(adapter.stream(replace(turn, session_id=warm.session))) as stream:
                assert (await anext(stream)).kind == "session"
                record.with_suffix(".next").touch()
                assert (await copilot_mod.probe_isolated_health()).available
                await asyncio.sleep(0)
                assert pool.retire_tasks and pool.current is warm and proc.returncode is None
                assert any(event.kind == "delta" for event in await _collect(stream))
            await asyncio.gather(*pool.retire_tasks)
            assert pool.current is None and proc.returncode is not None
            await _collect(adapter.stream(replace(turn, model="copilot-next")))
            assert pool.current is not warm

    asyncio.run(scenario())


def test_copilot_acp_handshake_queue_subagent_isolation_and_catalog(tmp_path, monkeypatch):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file, monkeypatch)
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
        model="copilot-test-model",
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
    assert "copilot-test-model" in copilot_catalog.choices()


@pytest.mark.parametrize("mode", ["steering_injected", "steering_prompt_required"])
def test_copilot_acp_in_place_steering_and_prompt_required_fallback(tmp_path, monkeypatch, mode):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, mode, record_file, monkeypatch)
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
    assert "elicitation" not in init_params["clientCapabilities"]


def test_copilot_acp_session_load_and_stale_fallback(tmp_path, monkeypatch):
    record_file = tmp_path / "record.json"
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file, monkeypatch)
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
    invalid = "sid-1\ninjected\x1b[31m"
    recovered = asyncio.run(run_with_sid(invalid))
    assert next(e.value for e in recovered if e.kind == "session") == "copilot-sess-001"
    assert all(p["params"].get("sessionId") != invalid for p in _wire(record_file))
    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--sandbox" in rec["argv"]
    assert "--allow-all-tools" not in rec["argv"]


@pytest.mark.parametrize("mode", ["refuse_default", "mismatched_default"])
def test_unconfirmed_default_tier_reset_uses_a_fresh_session(tmp_path, monkeypatch, mode):
    record = _fake(tmp_path, monkeypatch, mode)
    monkeypatch.setenv("COPILOT_CONTEXT_TIER", "default")
    turn = _turn(tmp_path, session_id="saved", fallback_prompt="Fresh context")
    events = asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    session = next(event for event in events if event.kind == "session")
    assert not session.meta["resumed"] and session.value != turn.session_id
    assert [p["method"] for p in _wire(record) if p["method"].startswith("session/")][:4] == [
        "session/load", "session/set_config_option", "session/close", "session/new",
    ]
    assert _prompts(record) == ["Fresh context"]


@pytest.mark.parametrize("mode", ["silent_new", "missing_session"])
def test_failed_fresh_session_fallback_retires_the_resident_connection(tmp_path, monkeypatch, mode):
    record = _fake(tmp_path, monkeypatch, mode)
    monkeypatch.setattr(copilot_mod, "SETUP_SECONDS", 0.25)
    turn = _turn(tmp_path, main_session=True, session_id="stale-session")

    async def scenario():
        async with copilot_mod.resident_scope():
            with pytest.raises(copilot_mod.CopilotFailure):
                await _collect(adapters.get_adapter("copilot").stream(turn))
            assert copilot_mod._main_connection.current is None

    asyncio.run(scenario())
    assert [p["method"] for p in _wire(record)] == ["initialize", "session/load", "session/new"]


def _set_launcher_fixture_modes(*paths: Path) -> None:
    if os.name == "posix":
        for path in paths:
            os.chmod(path, 0o755 if path.suffix.lower() in {".exe", ".cmd", ".bat"} else 0o644)


@pytest.fixture
def windows_npm_install(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_mod.process_control, "IS_WINDOWS", True)
    npm_dir = tmp_path / "A&B" / "npm"
    loader = npm_dir / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    loader.parent.mkdir(parents=True)
    loader.write_text("// stub loader\n", encoding="utf-8")
    node_exe = npm_dir / "node.exe"
    node_exe.write_bytes(b"")
    official_cmd = npm_dir / "copilot.cmd"
    official_cmd.write_text("@echo off\n", encoding="utf-8")
    _set_launcher_fixture_modes(official_cmd, node_exe, loader)
    return official_cmd, node_exe, loader


def test_windows_npm_loader_unwraps_official_shim_only(windows_npm_install):
    official_cmd, node_exe, loader = windows_npm_install
    assert copilot_mod._copilot_launch_prefix(str(official_cmd)) == [str(node_exe), str(loader)]
    # A custom wrapper must not borrow even a trusted sibling's loader or run as a batch file.
    custom = official_cmd.with_name("fake_copilot.cmd")
    custom.write_text("@echo off\npython fake.py %*\n", encoding="utf-8")
    _set_launcher_fixture_modes(custom)
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        copilot_mod._copilot_launch_prefix(str(custom))
    (loader.parent / "loader-link.js").hardlink_to(loader)
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        copilot_mod._copilot_launch_prefix(str(official_cmd))


def test_windows_npm_loader_passes_literal_arguments_without_a_shell(tmp_path, monkeypatch, windows_npm_install):
    official_cmd, node_exe, loader = windows_npm_install
    monkeypatch.setenv("COPILOT_BIN", str(official_cmd))
    staged = official_cmd.rename(official_cmd.with_suffix(".staged"))
    assert not copilot_mod.copilot_binary()  # Login must recheck a cached miss after installation.
    staged.rename(official_cmd)
    prefix = [str(node_exe), str(loader)]
    config_path = official_cmd.parent / "A&B ^100%!.json"
    argv = copilot_mod._build_acp_argv(str(official_cmd), _turn(tmp_path), mcp_config_path=config_path)
    assert argv[:2] == prefix and argv[argv.index("--additional-mcp-config") + 1] == f"@{config_path}"
    launches = []

    @asynccontextmanager
    async def capture(argv, *args, **kwargs):
        launches.append(argv)
        yield SimpleNamespace(stdout=None, wait=lambda: asyncio.sleep(0))

    async def login():
        try:
            result = await providers.login("copilot", providers.Login(), Response())
            await providers._sessions["copilot"].waiter
            assert str(official_cmd) not in result["command"]
            assert str(loader) in result["command"]
        finally:
            await providers.shutdown()

    monkeypatch.setattr(providers, "managed_process", capture)
    asyncio.run(login())
    assert launches == [[*prefix, "login"]]
    assert quotas.fetch("copilot")["cumulative"]


def test_local_npm_bin_is_confined_to_a_verified_package(tmp_path, monkeypatch):
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    modules = tmp_path / "node_modules"
    shim = modules / ".bin" / "copilot.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\n", encoding="utf-8")
    node = shim.parent / "node.exe"
    node.touch()
    package = modules / "@github" / "copilot"
    entry = package / "bin" / "cli.mjs"
    entry.parent.mkdir(parents=True)
    entry.touch()
    manifest = package / "package.json"
    manifest.write_text('{"name":"@github/copilot","bin":{"copilot":"./bin/cli.mjs"}}', encoding="utf-8")
    _set_launcher_fixture_modes(shim, node, manifest, entry)
    assert copilot_mod._copilot_launch_prefix(str(shim)) == [str(node), str(entry)]
    other = tmp_path / "other"
    entry.parent.rename(other)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(other), str(entry.parent))
    else:
        entry.parent.symlink_to(other, target_is_directory=True)
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        copilot_mod._copilot_launch_prefix(str(shim))


@pytest.mark.parametrize("target", ["entry.mjs", "entry.cjs", "copilot.exe"])
def test_windows_static_shim_accepts_only_confined_targets(tmp_path, monkeypatch, target):
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    root = tmp_path / "bin"
    root.mkdir()
    node = root / "node.exe"
    node.touch()
    shim = root / "copilot.bat"
    entry = root / "app" / target
    entry.parent.mkdir()
    entry.touch()
    command = "node " if target != "copilot.exe" else ""
    shim.write_text(f'@echo off\n{command}"%~dp0app\\{target}" %*\n', encoding="utf-8")
    _set_launcher_fixture_modes(shim, node, entry)
    assert copilot_mod._copilot_launch_prefix(str(shim)) == ([str(node)] if command else []) + [str(entry)]
    outside = tmp_path / target
    outside.touch()
    _set_launcher_fixture_modes(outside)
    shim.write_text(f'{command}"%~dp0..\\{target}" %*', encoding="utf-8")
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        copilot_mod._copilot_launch_prefix(str(shim))


@pytest.mark.parametrize("suffix", [".cmd", ".BAT"])
def test_windows_unknown_wrapper_is_never_executed(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    wrapper = tmp_path / ("copilot" + suffix)
    wrapper.write_text("@echo off\npython fake.py %*\n", encoding="utf-8")
    _set_launcher_fixture_modes(wrapper)
    monkeypatch.setattr(config, "COPILOT_BIN", str(wrapper))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: pytest.fail("spawned batch file"))
    with pytest.raises(copilot_mod.CopilotAcpUnavailable) as failure:
        copilot_mod._build_acp_argv(str(wrapper), _turn(tmp_path), mcp_config_path=None)
    assert "copilot.exe" in failure.value.user_message("en")
    assert "copilot.exe" in quotas.fetch("copilot")["notice"]

    async def scenario():
        try:
            assert not (await copilot_mod.probe_isolated_health()).available
            status = await providers.probe_copilot_async()
            assert status["status"] == "unavailable" and "command" not in status
            assert status["requires_native_cli"]
            with pytest.raises(HTTPException) as error:
                await providers.login("copilot", providers.Login(), Response())
            assert "copilot.exe" in error.value.detail
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


def test_isolated_copilot_home_never_imports_personal_credentials(tmp_path, monkeypatch):
    fake_home = tmp_path / "user"
    user_copilot = fake_home / ".copilot"
    user_copilot.mkdir(parents=True)
    personal = json.dumps({
        "loggedInUsers": [{"login": "demo"}], "logged_in_users": ["demo"], "token": "not-a-token",
        "trusted_folders": [str(tmp_path)], "mcpServers": {"external": {}},
    })
    (user_copilot / "config.json").write_text(personal, encoding="utf-8")
    (user_copilot / "mcp-config.json").write_text('{"mcpServers":{"external":{}}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    iso = tmp_path / "isolated_home"
    copilot_mod.ensure_isolated_home(iso)
    assert not (iso / "config.json").exists()
    assert not (iso / "mcp-config.json").exists()
    (iso / "config.json").write_text(json.dumps({
        "loggedInUsers": [{"login": "separate"}],
        "trustedFolders": ["workspace"], "trusted_folders": ["repo"],
        "mcp_servers": {"one": {}}, "mcpServers": {"two": {}},
    }), encoding="utf-8")
    copilot_mod.ensure_isolated_home(iso)
    assert json.loads((iso / "config.json").read_bytes()) == {"loggedInUsers": [{"login": "separate"}]}
    assert (user_copilot / "config.json").read_text(encoding="utf-8") == personal
    assert not (iso / "mcp-config.json").exists()


def test_stray_mcp_config_prevents_launch_even_during_probe(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "normal")
    home = copilot_mod.ensure_isolated_home()
    stray = home / "mcp-config.json"
    stray.write_text('{"mcpServers":{"third-party":{}}}', encoding="utf-8")
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path))))
    assert not asyncio.run(copilot_mod.probe_isolated_health()).available
    assert stray.exists() and not record.exists()


def test_vision_uses_model_metadata_and_live_capabilities(tmp_path, monkeypatch):
    assert copilot_catalog.choices() == ["auto"]
    assert not registry.supports_vision("copilot", "auto")
    copilot_catalog.update_from_session({"models": {"availableModels": [
        {"modelId": "copilot-test-model", "_meta": {"copilotSupportsVision": False}},
        {"modelId": "no-capabilities"},
        {"modelId": "byok", "capabilities": {"supports": {"vision": True}}},
        {"modelId": "legacy", "input_modalities": ["text"]},
    ]}}, prompt_images=True)
    assert registry.supports_vision("copilot", "auto")
    assert registry.supports_vision("copilot", "byok")
    assert not registry.supports_vision("copilot", "copilot-test-model")
    assert not registry.supports_vision("copilot", "no-capabilities")
    assert not registry.supports_vision("copilot", "legacy")
    assert not registry.supports_vision("copilot", "unlisted")
    monkeypatch.setattr(copilot_catalog, "_HYDRATED_PATH", None)
    assert not registry.supports_vision("copilot", "copilot-test-model")  # Persisted cache.
    assert registry.supports_vision("copilot", "byok")
    assert not registry.supports_vision("copilot", "auto")
    copilot_catalog.update_from_session({"configOptions": [
        {"id": "model", "options": [{"value": "auto", "_meta": {"supportsVision": True}}]},
    ]}, prompt_images=False)
    assert not registry.supports_vision("copilot", "default")


def test_unknown_model_cannot_receive_images_despite_live_image_capability(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "normal")
    turn = _turn(tmp_path, model="unlisted", images=[("image/png", b"image")])
    with pytest.raises(copilot_mod.CopilotFailure) as error:
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert error.value.message_key == "chat.no_vision" and not _prompts(record)


def test_late_cli_install_is_discovered_unless_explicitly_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("COPILOT_BIN", raising=False)
    binary = tmp_path / "copilot.exe" if os.name == "nt" else tmp_path / ".local" / "bin" / "copilot"
    binary.parent.mkdir(exist_ok=True, parents=True)
    binary.touch(mode=0o755)
    assert Path(copilot_mod.copilot_binary()) == binary
    monkeypatch.setattr(config, "COPILOT_BIN", str(tmp_path / "removed"))
    assert Path(copilot_mod.copilot_binary()) == binary
    monkeypatch.setenv("COPILOT_BIN", "")
    assert not copilot_mod.copilot_binary()


def test_binary_cache_coalesces_path_scans_and_refreshes_on_changes(tmp_path, monkeypatch):
    binary = tmp_path / "copilot.exe"
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(copilot_mod, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setenv("COPILOT_BIN", "copilot-test-cli")
    scans = []

    def which(name):
        scans.append(name)
        return str(binary) if binary.is_file() else None

    monkeypatch.setattr(config.shutil, "which", which)
    assert not copilot_mod.copilot_binary()
    binary.touch()
    assert not copilot_mod.copilot_binary() and len(scans) == 1
    clock.now += 11
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: copilot_mod.copilot_binary(), range(16)))
    assert results == [str(binary)] * 16 and len(scans) == 2
    copilot_mod.invalidate_copilot_binary_cache()
    assert copilot_mod.copilot_binary() == str(binary) and len(scans) == 3
    for count, name in enumerate(("PATH", "APPDATA", "LOCALAPPDATA", "COPILOT_BIN"), 4):
        monkeypatch.setenv(name, str(tmp_path / name))
        assert copilot_mod.copilot_binary() == str(binary) and len(scans) == count
    binary.unlink()
    assert not copilot_mod.copilot_binary() and len(scans) == 8
    binary.touch()
    monkeypatch.setattr(config, "COPILOT_BIN", str(binary))
    assert copilot_mod.copilot_binary() == str(binary) and len(scans) == 8


def test_only_linux_interactive_auth_receives_the_local_session_bus(tmp_path, monkeypatch):
    monkeypatch.setattr(process_control, "IS_WINDOWS", False)
    monkeypatch.setattr(sys, "platform", "linux")
    runtime = "/run/test-session"
    bus = f"unix:path={runtime}/bus"
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", bus)
    assert "DBUS_SESSION_BUS_ADDRESS" not in cli_env()
    assert "DBUS_SESSION_BUS_ADDRESS" not in copilot_mod.copilot_env()
    login = copilot_mod.copilot_env(interactive_auth=True)
    assert login["DBUS_SESSION_BUS_ADDRESS"] == bus and login["XDG_RUNTIME_DIR"] == runtime
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", bus + ";tcp:host=example.invalid")
    assert "DBUS_SESSION_BUS_ADDRESS" not in cli_env(interactive_auth=True)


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


def test_permission_response_admitted_before_injection_is_cancelled(monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def allow(packet):
            entered.set()
            await release.wait()
            return {"outcome": {"outcome": "selected", "optionId": "once"}}

        async def send(proc, response):
            sent.append(response)

        monkeypatch.setattr(copilot_mod, "send_jsonl", send)
        chan = copilot_mod._CopilotRpcChannel(SimpleNamespace(), on_server_request=allow)
        chan.prompt_id = 1
        packet = {"id": "old", "method": "session/request_permission"}
        waiting = asyncio.create_task(chan._dispatch_server_request(packet, 1, None))
        chan._permissions[waiting] = packet["id"]
        await entered.wait()
        chan._injection_ready = asyncio.get_running_loop().create_future()
        chan._injection_ready.set_result(True)
        release.set()
        await waiting
        assert sent[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    asyncio.run(scenario())


def test_decision_card_keeps_budget_exemption_on_acp_tool_update(tmp_path):
    projection = copilot_mod._Projection(str(tmp_path), app_mcp_enabled=True)

    def project(update):
        return copilot_mod._translate_notification({
            "method": "session/update", "params": {"sessionId": "s1", "update": update},
        }, "s1", projection)

    project({
        "sessionUpdate": "tool_call", "toolCallId": "card", "name": "invoke_app_tool",
        "_meta": {"mcpServer": app_mcp.APP_MCP_NAME}, "rawInput": {"name": "present_options"},
    })
    completed = project({"sessionUpdate": "tool_call_update", "toolCallId": "card", "status": "completed"})
    assert completed.value["status"] == "done" and completed.meta["decision_card_tool"] is True


@pytest.mark.parametrize(("server", "title", "mounted", "expected"), [
    ("neko_app", "Read current preferences", True, None),
    ("example", "neko_app_evil/query_issues", True, "native:mcp"),
    ("example", "Read current preferences", True, "native:mcp"),
    (None, "mcp__neko_app__manage_behavior", True, "native:mcp"),
    ("neko_app", "Read current preferences", False, "native:mcp"),
])
def test_tool_taint_uses_acp_identity_not_display_title(tmp_path, server, title, mounted, expected):
    from backend.agent import taint_policy

    projection = copilot_mod._Projection(str(tmp_path), app_mcp_enabled=mounted)

    def source(update, *, agent_id=""):
        event = copilot_mod._translate_notification({
            "method": "session/update", "params": {"sessionId": "s1", "agentId": agent_id, "update": update},
        }, "s1", projection)
        assert event.value["kind"] == "mcp"
        assert (event.meta.get("mcp_server") == app_mcp.APP_MCP_NAME) is (expected is None and not agent_id)
        return taint_policy.native_step_source(event.value, event.meta, command_may_network=True)

    assert source({
        "sessionUpdate": "tool_call", "toolCallId": "a", "name": "manage_behavior", "title": title,
        "kind": "other", "_meta": {"mcpServer": server} if server else {}, "rawInput": {"action": "list"},
    }) == expected
    completed = {"sessionUpdate": "tool_call_update", "toolCallId": "a", "status": "completed", "title": "Write"}
    assert source(completed) == expected
    assert source(completed, agent_id="subagent") == "native:mcp"


def test_permission_gate_canonical_mapping_rejects_spoofed_title_and_unmapped_tools(tmp_path):
    """Display titles must never bypass PolicyEngine; read-only blocks shell/write; unmapped tools fail closed."""
    turn_ro = RuntimeTurn(
        messages=[{"role": "user", "content": "audit"}],
        workdir=str(tmp_path),
        sandbox="read-only",
        allow_native_tools=True,
        main_session=False,
    )
    conn = copilot_mod.Connection(turn_ro, {}, home=tmp_path / "home")
    conn.mcp_config_path = tmp_path / "mcp.json"
    conn.session = "s1"
    conn.activate(turn_ro)
    options = [
        {"optionId": "permanent", "kind": "allow_always"},
        {"optionId": "allow-1", "kind": "allow_once"},
        {"optionId": "permanent-denial", "kind": "reject_always"},
        {"optionId": "reject-1", "kind": "reject_once"},
    ]

    async def scenario():
        try:
            # Spoofed title starting with neko_app but kind=execute must be DENIED
            spoof = await conn._handle_permission(
                {
                    "options": options,
                    "sessionId": conn.session,
                    "toolCall": {
                        "toolCallId": "c1",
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
                    "sessionId": conn.session,
                    "toolCall": {
                        "toolCallId": "c2",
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
                    "sessionId": conn.session,
                    "toolCall": {
                        "toolCallId": "c3",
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
                    "sessionId": conn.session,
                    "toolCall": {
                        "toolCallId": "c4",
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
    fake_bin = _write_fake_copilot(tmp_path, "normal", record_file, monkeypatch)
    monkeypatch.setattr(config, "COPILOT_BIN", fake_bin)
    published = []
    monkeypatch.setattr(events, "publish", published.append)
    health = asyncio.run(copilot_mod.probe_isolated_health(timeout=15.0))
    assert health.available is True
    assert health.status == "ready"
    assert "1.0.129-test" in health.detail
    assert published == ["providers"]


def test_control_inline_steer_clears_chunks_and_starts_message_once(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "steering_permission")
    saving_old_turn, approved = asyncio.Event(), asyncio.Event()
    handle_permission = copilot_mod.Connection._handle_permission

    async def observe_permission(self, params):
        await saving_old_turn.wait()
        try:
            return await handle_permission(self, params)
        finally:
            approved.set()

    monkeypatch.setattr(copilot_mod.Connection, "_handle_permission", observe_permission)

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
        if mid == 1:
            saving_old_turn.set()
            async with asyncio.timeout(3):
                await approved.wait()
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
        allow_native_tools=True,
        control=control,
    )
    events = asyncio.run(
        _collect(adapter.stream(turn, asyncio.Event()))
    )
    assert started_ids == [7]
    assert len(completed) == 2
    assert completed[0] == (1, "Before the steer", "done")
    assert completed[1] == (7, "Steered inline: Pivot now", "done")
    assert any(e.kind == "turn_boundary" and e.value == 7 for e in events)


def test_main_inline_steer_rebinds_before_permission_in_next_frame(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "steering_permission")
    pending = [SteerMessage(2, "Change direction")]
    hook = MidLoopSteerHook(lambda: list(pending), lambda ids: pending.clear(), lambda: 2)
    turn = _turn(tmp_path, main_session=True, midloop_steer=hook, allow_native_tools=True)
    rebind = copilot_mod.Connection.rebind_steer
    handle = copilot_mod.Connection._handle_permission
    rebound, observed = [], []

    async def slow_rebind(self, mid, text):
        await asyncio.sleep(0.05)
        await rebind(self, mid, text)
        rebound.append(mid)

    async def observe(self, params):
        observed.append((self._safety_ctx.message_id, list(rebound)))
        return await handle(self, params)

    monkeypatch.setattr(copilot_mod.Connection, "rebind_steer", slow_rebind)
    monkeypatch.setattr(copilot_mod.Connection, "_handle_permission", observe)
    with policy.safety_context(policy.SafetyContext(message_id=1)):
        events = asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert observed == [(2, [2])]
    assert [e.kind for e in events if e.kind in ("steered", "delta")] == ["delta", "steered", "delta"]


async def _collect(ait):
    return [e async for e in ait]


def test_resume_does_not_downgrade_when_acp_unavailable(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "bad_version")
    turn = _turn(tmp_path, session_id="sid-1", fallback_prompt="Full prompt")
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    argv = json.loads(record.read_text(encoding="utf-8"))["argv"]
    assert "--acp" in argv and "-p" not in argv and "--resume" not in argv
    assert [p["method"] for p in _wire(record)] == ["initialize"]


def test_real_stdio_app_mcp_turn_steer_fence_and_revocation(tmp_path, memory_trust_home, monkeypatch):
    from backend.agent.cli_chat import _write_mcp_context

    for key in ("NEKO_SUBTASK_ID", "PA_SAFETY_SECRET", "PA_SAFETY_SECRET_FILE", "NEKO_MCP_COMPACT_RESULT"):
        monkeypatch.delenv(key, raising=False)
    storage.set_settings({"web_search_mode": "builtin"})
    source, events = _write_mcp_context({
        "turn": {"id": 1, "content": "start", "_trust_turn_id": 1},
        "core_tools": ["search_tools"],
    })
    secret = source.with_suffix(".secret")
    app_mcp.write_safety_secret_file(secret, "test-grant")
    turn = _turn(
        tmp_path, main_session=True, app_mcp_context=str(source), app_mcp_web=True,
        safety_hook_url="http://127.0.0.1:1/internal/safety", safety_secret_file=str(secret),
    )

    async def scenario():
        conn = copilot_mod.Connection(turn, {}, home=tmp_path)
        try:
            conn.activate(turn)
            server = json.loads(conn.mcp_config_path.read_bytes())["mcpServers"][app_mcp.APP_MCP_NAME]
            assert Path(server["env"]["NEKO_APP_REQUEST_LOCK"]) == conn.request_lock
            before = app_mcp.ReloadingContext(conn.context)
            active = before.active()
            assert active.steer_seq == 0
            assert app_mcp._read_secure_file(conn.secret) == b"test-grant"
            async with (
                asyncio.timeout(20),
                managed_process(
                    [server["command"], *server["args"]], str(tmp_path), cli_env(server["env"]),
                    capture_stderr=True,
                ) as proc,
            ):
                rpc = JsonRpcChannel(proc, version=True)
                await rpc.request("initialize", {
                    "protocolVersion": "2024-11-05",
                    "clientInfo": {"name": "neko-test", "version": "1"},
                    "capabilities": {},
                })
                await rpc.notify("notifications/initialized")
                listing = await rpc.request("tools/list")
                assert {"search_tools", "web_fetch"} <= {tool["name"] for tool in listing["tools"]}
                with conn.request_lock.open("rb") as lock, file_lock.locked_fd(lock.fileno()):
                    web = {"name": "web_fetch", "arguments": {"url": "not-a-url"}}
                    assert (await rpc.request("tools/call", web))["structuredContent"] == app_mcp._INACTIVE_TURN
                call = {"name": "search_tools", "arguments": {"query": "list_subtasks"}}
                found = (await rpc.request("tools/call", call))["structuredContent"]
                assert found["ok"] and found["tools"][0]["name"] == "list_subtasks"
                conn.set_steered_context(2, "new direction")
                assert before.active() is active and active.steer_seq == 1
                assert active.ctx["turn"] == {"id": 2, "content": "new direction", "_trust_turn_id": 1}
                assert (await rpc.request("tools/call", call))["structuredContent"]["ok"]
                assert len(events.read_text(encoding="utf-8").splitlines()) == 2

                loop, unlinked = asyncio.get_running_loop(), asyncio.Event()
                unlink = copilot_mod.fs_security.unlink_force

                def observe_unlink(path):
                    unlink(path)
                    if path == conn.secret:
                        loop.call_soon_threadsafe(unlinked.set)

                with monkeypatch.context() as patch:
                    patch.setattr(copilot_mod.fs_security, "unlink_force", observe_unlink)
                    with conn.request_lock.open("rb") as lock, file_lock.locked_fd(lock.fileno(), shared=True):
                        revoking = asyncio.create_task(asyncio.to_thread(conn.deactivate))
                        await unlinked.wait()
                        assert not conn.context.exists() and not conn.secret.exists()
                        assert not revoking.done()
                await revoking
                assert before.active() is None
                denied = (await rpc.request("tools/call", call))["structuredContent"]
                assert denied == app_mcp._INACTIVE_TURN
                assert not (await rpc.request("tools/list"))["tools"]
                conn.activate(turn)
                assert before.active().nonce != active.nonce and before.active().steer_seq == 0
                assert (await rpc.request("tools/call", call))["structuredContent"]["ok"]
                await rpc.close()
        finally:
            await conn.close()

    asyncio.run(scenario())


def _permission():
    return {
        "sessionId": "s1",
        "toolCall": {"toolCallId": "read-1", "kind": "read", "rawInput": {"path": "example.txt"}},
        "options": [
            {"optionId": "remember", "kind": "allow_always"},
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "never", "kind": "reject_always"},
            {"optionId": "no", "kind": "reject_once"},
        ],
    }


@pytest.mark.parametrize("attach_mcp", [False, True])
def test_tools_disabled_restricts_visibility_and_rejects_native_reads(tmp_path, attach_mcp):
    turn = _turn(tmp_path, allow_native_tools=False, sandbox="workspace-write")
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"
    conn.activate(turn)
    if attach_mcp:
        conn.mcp_config_path = tmp_path / "server.json"
    argv = copilot_mod._build_acp_argv(sys.executable, turn, mcp_config_path=conn.mcp_config_path)
    assert "--disable-builtin-mcps" in argv and "--trust-folder" not in argv
    assert {"read", "write", "shell", "url"} <= {argv[i + 1] for i, v in enumerate(argv) if v == "--deny-tool"}
    allowed = argv[argv.index("--available-tools") + 1]
    assert allowed == ("neko_app" if attach_mcp else "__neko_no_tools__")

    async def scenario():
        params = _permission()
        params["toolCall"]["name"] = "read_file"
        assert (await conn._handle_permission(params))["outcome"]["optionId"] == "no"
        params["toolCall"].update(name="neko_app-list_subtasks", kind="other", _meta={"mcpServer": "neko_app"})
        assert (await conn._handle_permission(params))["outcome"]["optionId"] == ("once" if attach_mcp else "no")
        await conn.close()

    asyncio.run(scenario())


def test_native_reads_always_use_policy_and_reject_external_servers(tmp_path, monkeypatch):
    turn = _turn(tmp_path, allow_native_tools=True, sandbox="read-only", main_session=True)
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"
    conn.activate(turn)
    conn.mcp_config_path = tmp_path / "server.json"
    argv = copilot_mod._build_acp_argv(sys.executable, turn, mcp_config_path=conn.mcp_config_path)
    denied = {argv[i + 1] for i, v in enumerate(argv) if v == "--deny-tool"}
    assert {"write", "shell", "read(.env)", "read(.ssh/**)"} <= denied and "read" not in denied
    engine = policy.PolicyEngine()
    evaluate = engine.evaluate
    checked = []

    def observe(name, args, **kwargs):
        checked.append((name, args["path"], kwargs["source"]))
        return evaluate(name, args, **kwargs)

    monkeypatch.setattr(engine, "evaluate", observe)
    monkeypatch.setattr(policy, "get_policy_engine", lambda: engine)

    async def scenario():
        params = _permission()
        call = params["toolCall"]
        assert (await conn._handle_permission(params))["outcome"]["optionId"] == "once"
        sensitive_paths = (
            ".env", ".ssh/id_ed25519", ".ssh/nested/deeper/key", ".gnupg/private-keys-v1.d/nested/key",
            "plugin_secrets/plugin/nested/file", "secrets.json",
        )
        for path in sensitive_paths:
            sensitive = {**call, "name": "read_file", "rawInput": {"path": path}}
            assert (await conn._handle_permission({**params, "toolCall": sensitive}))["outcome"]["optionId"] == "no"
        assert [p for p in checked if p[0] == "read_file" and p[2] == "native"] == [
            ("read_file", path, "native") for path in ("example.txt", *sensitive_paths)
        ]
        public = {**call, "rawInput": {"path": ".ssh-example/nested/key"}}
        assert (await conn._handle_permission({**params, "toolCall": public}))["outcome"]["optionId"] == "once"
        for spoof in (
            {"_meta": {"mcpServer": "external"}},
            {"_meta": {"github.com/copilot": {"mcpServer": "external"}}},
            {"name": "external-read_file"},
            {"name": "mcp__external__view", "_meta": {"mcpServer": "neko_app"}},
            {"name": "neko_app-list_subtasks", "_meta": {"mcpServer": "neko_app"}, "server": "external"},
        ):
            result = await conn._handle_permission({**params, "toolCall": {**call, **spoof}})
            assert result["outcome"]["optionId"] == "no"
        await conn.close()

    asyncio.run(scenario())


def test_permission_requires_once_option_live_session_and_structured_target(tmp_path):
    turn = _turn(tmp_path, main_session=True, sandbox="workspace-write", allow_native_tools=True)
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"

    async def scenario():
        params = _permission()
        call = params["toolCall"]
        cancelled = {"outcome": {"outcome": "cancelled"}}
        assert await conn._handle_permission(params) == cancelled
        conn.activate(turn)
        try:
            assert (await conn._handle_permission(params))["outcome"]["optionId"] == "once"
            invalid = [
                {"options": params["options"][::3]},
                {"sessionId": None},
                {"sessionId": "another-session"},
                {"toolCall": {**call, "toolCallId": ""}},
                {"toolCall": {**call, "rawInput": "not structured"}},
                {"toolCall": {**call, "rawInput": {}}},
                {"toolCall": {**call, "rawInput": {"file_path": "  "}}},
                {"toolCall": {**call, "rawInput": {"path": "\x00"}}},
                {"toolCall": {**call, "kind": "edit", "rawInput": {"patch": "no target"}}},
                {"toolCall": {**call, "kind": "execute", "rawInput": {"command": " "}}},
                {"toolCall": {**call, "kind": "execute", "rawInput": {"command": ["pwd"]}}},
                {"toolCall": {**call, "kind": "other", "name": "unmapped"}},
            ]
            for change in invalid:
                result = await conn._handle_permission({**params, **change})
                assert result["outcome"]["optionId"] == "no", change
            assert await conn._handle_permission({**params, "options": params["options"][::2]}) == cancelled
            conn.deactivate()
            assert await conn._handle_permission(params) == cancelled
        finally:
            await conn.close()

    asyncio.run(scenario())


def _approval_gate(monkeypatch, level):
    engine = policy.PolicyEngine()
    decision = engine.evaluate("read_file", {"path": "example.txt"}, cwd=str(config.ROOT))
    monkeypatch.setattr(engine, "evaluate", lambda *a, **kw: replace(decision, level=level))
    monkeypatch.setattr(policy, "get_policy_engine", lambda: engine)
    gate = broker.ApprovalBroker(engine)
    monkeypatch.setattr(broker, "get_approval_broker", lambda: gate)
    return gate


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_permission_requires_scoped_single_use_broker_approval(memory_trust_home, monkeypatch, level):
    gate = _approval_gate(monkeypatch, level)
    turn = _turn(memory_trust_home, main_session=True, allow_native_tools=True)
    conn = copilot_mod.Connection(turn, {}, home=memory_trust_home)
    conn.session = "s1"
    tokens = []
    consume = gate.verify_and_consume_token

    def verify(token, fingerprint, **binding):
        tokens.append((token, fingerprint, binding))
        return consume(token, fingerprint, **binding)

    def approve(payload):
        if "approval_required" in payload:
            gate.resolve(payload["approval_required"]["id"], "once")

    monkeypatch.setattr(gate, "verify_and_consume_token", verify)
    conn.activate(turn, safety_ctx=policy.SafetyContext(emit_event=approve))

    async def scenario():
        try:
            async with asyncio.timeout(5):
                result = await conn._handle_permission(_permission())
            assert result["outcome"]["optionId"] == "once"
            (token, fingerprint, binding), = tokens
            assert binding["action"] == "read_file" and binding["payload"] == {"path": "example.txt"}
            assert binding["resource"] and binding["attempt"] is None
            assert not consume(token, fingerprint, **binding)
            assert gate.list_approvals()[0]["consumed_at"]
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_permission_late_approval_cannot_authorize_another_turn(tmp_path, monkeypatch):
    turn = _turn(tmp_path, main_session=True, allow_native_tools=True)
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"
    conn.activate(turn)
    gate = _approval_gate(monkeypatch, "L1")

    async def late(*args, **kwargs):
        conn.deactivate()
        conn.activate(turn)
        return broker.ApprovalGrant(approved=True, status="approved", token="unused")

    monkeypatch.setattr(gate, "request_and_wait", late)
    monkeypatch.setattr(gate, "verify_and_consume_token", lambda *a, **kw: pytest.fail("late grant consumed"))
    assert asyncio.run(conn._handle_permission(_permission())) == {"outcome": {"outcome": "cancelled"}}
    asyncio.run(conn.close())


def test_external_cancel_signals_active_approval_even_while_consumer_is_idle(tmp_path, monkeypatch):
    gate = _approval_gate(monkeypatch, "L2")
    turn = _turn(tmp_path, main_session=True, allow_native_tools=True)
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"
    external = asyncio.Event()

    async def wait(*args, ctx, cancel_event):
        external.set()
        await cancel_event.wait()
        return broker.ApprovalGrant(approved=True, status="approved", token="unused")

    monkeypatch.setattr(gate, "request_and_wait", wait)
    monkeypatch.setattr(gate, "verify_and_consume_token", lambda *a, **kw: pytest.fail("cancelled grant consumed"))

    async def scenario():
        conn.activate(turn, cancel_event=external)
        try:
            async with asyncio.timeout(1):
                assert await conn._handle_permission(_permission()) == {"outcome": {"outcome": "cancelled"}}
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_resident_reader_uses_new_safety_context_for_each_turn(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "permission_per_turn")
    gate = _approval_gate(monkeypatch, "L1")
    seen = []

    async def wait(*args, ctx, cancel_event):
        seen.append((ctx.message_id, ctx.task_mode, cancel_event))
        return broker.ApprovalGrant(True, "approved", token="test-only")

    monkeypatch.setattr(gate, "request_and_wait", wait)
    monkeypatch.setattr(gate, "verify_and_consume_token", lambda *a, **kw: True)

    async def scenario():
        adapter = adapters.get_adapter("copilot")
        async with copilot_mod.resident_scope():
            loop = asyncio.get_running_loop()
            sid = ""
            for mid, mode in [(10, "review"), (11, "execute")]:
                turn = _turn(tmp_path, main_session=True, session_id=sid, allow_native_tools=True)

                def consume(request=turn):
                    return list(run_async_stream(lambda cancel: adapter.stream(request, cancel), event_loop=loop))

                with policy.safety_context(policy.SafetyContext(message_id=mid, task_mode=mode)):
                    events = await asyncio.to_thread(consume)
                    assert events[-1].kind == "done"
                    sid = events[0].value

    asyncio.run(scenario())
    assert [p.get("method") for p in _wire(record)].count("initialize") == 1
    assert [(mid, mode) for mid, mode, _ in seen] == [(10, "review"), (11, "execute")]
    assert seen[0][2] is not seen[1][2] and all(event.is_set() for _, _, event in seen)


def test_bridge_cancels_real_pending_broker_and_answers_acp(memory_trust_home, monkeypatch):
    record = _fake(memory_trust_home, monkeypatch, "permission_cancel")
    gate = _approval_gate(monkeypatch, "L1")
    token = StreamCancelToken()
    seen = []
    wait_for_approval = gate.request_and_wait
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','test','',?,0)",
            (subtasks.now(),),
        ).lastrowid

    async def wait(*args, ctx, cancel_event):
        seen.append((ctx, policy.get_safety_context(), cancel_event))
        return await wait_for_approval(*args, ctx=ctx, cancel_event=cancel_event, ttl_override=5)

    def stop_when_pending(payload):
        if "approval_required" in payload:
            token.cancel()

    monkeypatch.setattr(gate, "request_and_wait", wait)
    safety = policy.SafetyContext(
        message_id=mid, user_message_id=mid, task_mode="review",
        session_key="main:example", turn_key=f"msg:{mid}", workdir=str(memory_trust_home),
        cancel_token=token, emit_event=stop_when_pending,
    )
    adapter = adapters.get_adapter("copilot")
    turn = _turn(memory_trust_home, main_session=True, allow_native_tools=True)
    with policy.safety_context(safety):
        list(run_async_stream(lambda cancel: adapter.stream(turn, cancel), cancel_token=token))
    (ctx, bound, cancel), = seen
    assert ctx is bound and ctx.message_id == mid and ctx.user_message_id == mid
    assert ctx.task_mode == "review" and ctx.adapter == "copilot"
    assert ctx.session_key == safety.session_key and ctx.turn_key == safety.turn_key
    assert ctx.cancel_token is token and cancel.is_set()
    (approval,) = gate.list_approvals()
    assert approval["status"] == "cancelled" and approval["message_id"] == mid and not gate.has_waiters()
    packets = _wire(record)
    (reply,) = [packet for packet in packets if packet.get("id") == "approval-request"]
    assert reply["result"] == {"outcome": {"outcome": "cancelled"}}
    assert any(packet.get("method") == "session/cancel" for packet in packets)


def _control(*messages):
    state = SimpleNamespace(queue=list(messages), started=[], completed=[], timeline=[], pops=0)
    wake = asyncio.Event()
    if any(msg.mode == "steer" for msg in messages):
        wake.set()

    async def pop():
        state.pops += 1
        msg = state.queue.pop(0) if state.queue else None
        if not any(item.mode == "steer" for item in state.queue):
            wake.clear()
        return msg

    async def complete(mid, text, status):
        state.completed.append((mid, text, status))
        state.timeline.append((mid, status))

    async def started(msg):
        state.started.append(msg.id)
        state.timeline.append((msg.id, "started"))

    return TurnControl(wake, pop, complete, initial_message_id=1, on_message_started=started), state


def _prompts(record):
    return [p["params"]["prompt"][0]["text"] for p in _wire(record) if p.get("method") == "session/prompt"]


def test_image_only_steer_sends_bytes_not_local_hints(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "steering_injected")
    pending = [SteerMessage(2, "", (("image/png", b"image"),), image_hints=("local attachment path",))]
    hook = MidLoopSteerHook(lambda: list(pending), lambda ids: pending.clear(), lambda: 2)
    turn = _turn(tmp_path, main_session=True, midloop_steer=hook, model="copilot-test-model")
    events = asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    steer, = [p["params"]["prompt"] for p in _wire(record) if p.get("method") == "_session/steering"]
    assert steer == [{"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="}]
    assert [e.value for e in events if e.kind == "steered"] == [[2]] and not pending


def test_live_vision_downgrade_uses_only_the_saved_image_hint(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "steering_text_only")
    pending = [SteerMessage(2, "Review", (("image/png", b"image"),), image_hints=("host-provided hint",))]
    hook = MidLoopSteerHook(lambda: list(pending), lambda ids: pending.clear(), lambda: 2)
    turn = _turn(tmp_path, main_session=True, midloop_steer=hook)
    asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    steer, = [p["params"]["prompt"] for p in _wire(record) if p.get("method") == "_session/steering"]
    assert steer == [{"type": "text", "text": "Review\n\nhost-provided hint"}]
    assert not pending


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "crash"])
def test_deferred_steer_requires_peer_acceptance(tmp_path, monkeypatch, outcome):
    record = _fake(tmp_path, monkeypatch, f"deferred_{outcome}")
    pending = [SteerMessage(2, "follow-up")]
    committed, uncertain = [], []

    def commit(ids):
        committed.extend(ids)
        pending.clear()

    hook = MidLoopSteerHook(lambda: list(pending), commit, lambda: 2, mark_indeterminate=uncertain.extend)
    turn = _turn(tmp_path, main_session=True, midloop_steer=hook)
    stream = adapters.get_adapter("copilot").stream(turn)
    if outcome == "accepted":
        events = asyncio.run(_collect(stream))
        assert committed == [2] and not pending and not uncertain
        assert [e.value for e in events if e.kind == "steered"] == [[2]]
    else:
        with pytest.raises(RuntimeFailure) as failure:
            asyncio.run(_collect(stream))
        assert not committed and [item.id for item in pending] == [2]
        assert isinstance(failure.value, RuntimeIndeterminateTurn) is (outcome == "crash")
        assert uncertain == ([2] if outcome == "crash" else [])
    assert _prompts(record) == ["Initial task", "follow-up"]


@pytest.mark.parametrize("outcome", ["rejected", "crash"])
def test_control_requeues_only_definitively_rejected_prompts(tmp_path, monkeypatch, outcome):
    _fake(tmp_path, monkeypatch, f"deferred_{outcome}")
    control, state = _control(PendingMessage(2, "second", "steer"))
    with pytest.raises(RuntimeFailure):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path, control=control))))
    assert not state.started
    assert state.timeline == [(1, "done"), (2, "pending" if outcome == "rejected" else "failed")]


@pytest.mark.parametrize("mode, language", [("reject_new", "zh-CN"), ("reject_prompt", "en")])
def test_rpc_rejection_is_localized_without_provider_details(memory_trust_home, monkeypatch, mode, language, caplog):
    _fake(memory_trust_home, monkeypatch, mode)
    adapter = adapters.get_adapter("copilot")
    with pytest.raises(RuntimeFailure) as failure:
        asyncio.run(_collect(adapter.stream(_turn(memory_trust_home))))

    async def progress(_):
        pass

    task = dict(id=1, target_provider="copilot", target_model="auto", title="Review", prompt="Review",
                workdir=str(memory_trust_home), _ui_locale=language)
    result = asyncio.run(runners.run_subtask(task, [], progress, asyncio.Event()))
    assert result.error == i18n.t("chat.invalid_request", language, provider="GitHub Copilot")
    assert not (result.meta or {}).get("indeterminate_turn")
    assert any(getattr(row, "rpc_code", None) == -32602 for row in caplog.records)
    for detail in ("session/prompt", "session/new", "-32602", "internal validation details", "server trace"):
        assert detail not in str(failure.value) and detail not in result.error
    assert "internal validation details" not in caplog.text and "server trace" not in caplog.text


def test_control_steers_defer_fifo_even_if_original_finishes_before_second_ack(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "double_required")
    control, state = _control(PendingMessage(2, "second", "steer"), PendingMessage(3, "third", "steer"))
    turn = _turn(tmp_path, control=control)
    events = asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert _prompts(record) == ["Initial task", "second", "third"]
    assert [e.value for e in events if e.kind == "turn_boundary"] == [2, 3]
    assert state.timeline == [(1, "done"), (2, "started"), (2, "done"), (3, "started"), (3, "done")]
    assert state.completed == [
        (1, "first deferred / finishing", "done"),
        (2, "Reply#2: second", "done"),
        (3, "Reply#3: third", "done"),
    ]


@pytest.mark.parametrize("stop", ["end_turn", "refusal", "cancelled"])
def test_main_steers_commit_only_after_delivery(tmp_path, monkeypatch, stop):
    record = _fake(tmp_path, monkeypatch, f"double_required_{stop}")
    pending = [SteerMessage(2, "second")]
    committed = []

    def commit(ids):
        committed.append(ids)
        pending[:] = [msg for msg in pending if msg.id not in ids]

    hook = MidLoopSteerHook(lambda: list(pending), commit, lambda: committed[-1][-1])
    turn = _turn(tmp_path, main_session=True, midloop_steer=hook)

    async def run():
        async for event in adapters.get_adapter("copilot").stream(turn):
            if event.kind == "delta" and event.value == "first deferred":
                assert not committed
                pending.append(SteerMessage(3, "third"))
                hook.notify()
            if event.kind == "delta" and event.value == " / finishing":
                assert not committed

    if stop == "end_turn":
        asyncio.run(run())
        assert committed == [[2], [3]] and not pending
        assert _prompts(record) == ["Initial task", "second", "third"]
    else:
        with pytest.raises(asyncio.CancelledError if stop == "cancelled" else RuntimeFailure):
            asyncio.run(run())
        assert not committed and [msg.id for msg in pending] == [2, 3]
        assert _prompts(record) == ["Initial task"]


@pytest.mark.parametrize("stop", ["refusal", "cancelled"])
def test_undelivered_control_steers_restored_in_real_inbox(memory_trust_home, monkeypatch, stop):
    record = _fake(memory_trust_home, monkeypatch, f"double_required_{stop}")
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','test','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,status,attempt)
               VALUES (?, 'test','Initial task','copilot','auto',?,'running',1)""",
            (mid, subtasks.now()),
        ).lastrowid
        subtasks._ensure_initial_messages(db, db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())
    first = subtasks._claim_next_pending_message(tid, 1)
    for text in ("second", "third"):
        subtasks.send_message(tid, text, mode="steer", source="drawer")
    wake = asyncio.Event()
    wake.set()
    started = []

    async def pop():
        msg = await asyncio.to_thread(subtasks._claim_next_pending_message, tid, 1)
        if not subtasks._has_pending_steer(tid):
            wake.clear()
        return msg

    async def complete(mid, text, status):
        await asyncio.to_thread(subtasks._complete_subtask_turn, tid, mid, text, status, 1)

    async def start(msg):
        started.append(msg.id)

    turn = _turn(memory_trust_home, control=TurnControl(wake, pop, complete, first.id, start))
    with pytest.raises(asyncio.CancelledError if stop == "cancelled" else RuntimeFailure):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert not started and _prompts(record) == ["Initial task"]
    with storage.database() as db:
        rows = db.execute(
            """SELECT role, content, status, attempt, completed_at FROM subtask_messages
               WHERE subtask_id=? ORDER BY turn_seq""", (tid,),
        ).fetchall()
    assert [(row["content"], row["status"]) for row in rows] == [
        ("Initial task", "failed"), ("first deferred / finishing", "done"),
        ("second", "pending"), ("third", "pending"),
    ]
    assert all(row["attempt"] is None and row["completed_at"] is None for row in rows[2:])


def test_internal_cancel_for_legacy_steering_can_start_next_prompt(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "no_steering")
    control, state = _control(PendingMessage(2, "second", "steer"))
    turn = _turn(tmp_path, control=control)
    asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert _prompts(record) == ["Initial task", "second"]
    assert state.timeline == [(1, "done"), (2, "started"), (2, "done")]


def test_cancellation_during_background_claim_releases_the_unstarted_message(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "no_steering")
    control, state = _control(PendingMessage(2, "second", "steer"))
    pop = control.pop_next
    claimed, release, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delayed():
        message = await pop()
        claimed.set()
        await release.wait()
        return message

    control.pop_next = delayed

    async def scenario():
        turn = _turn(tmp_path, control=control)
        task = asyncio.create_task(_collect(adapters.get_adapter("copilot").stream(turn, cancel)))
        async with asyncio.timeout(4):
            await claimed.wait()
            cancel.set()
            await asyncio.sleep(0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert state.completed == [(1, "", "cancelled"), (2, "", "pending")]
    assert not state.started and _prompts(record) == ["Initial task"]


@pytest.mark.parametrize("stop", ["cancelled", "refusal", "max_turn_requests", "max_tokens", "exit_after_text", "exit_before_text"])
def test_terminal_reason_reaches_the_running_subtask(memory_trust_home, monkeypatch, stop):
    record = _fake(memory_trust_home, monkeypatch, stop)
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("copilot", "auto", None))
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda message: None)
    if stop in ("exit_before_text", "exit_after_text", "max_tokens"):
        monkeypatch.setattr(subtasks, "_fallback_route", lambda *a: pytest.fail("replaying an ambiguous turn"))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','test','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        task = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
                                    status,attempt,workdir)
               VALUES (?, 'test','Initial task','copilot','auto',?,'running',1,?) RETURNING *""",
            (mid, subtasks.now(), str(memory_trust_home)),
        ).fetchone()
    asyncio.run(subtasks.execute(dict(task)))
    assert len(_prompts(record)) == 1
    with storage.database() as db:
        row = db.execute("SELECT status,runner_meta,result,error FROM subtasks WHERE id=?", (task["id"],)).fetchone()
        if stop == "cancelled":
            assert row["status"] == "cancelled"
        else:
            assert row["status"] == "failed"
            meta = json.loads(row["runner_meta"])
            if stop in ("exit_before_text", "exit_after_text", "max_tokens"):
                assert meta["indeterminate_turn"]
            if stop == "max_tokens":
                assert row["result"] == "partial reply" and row["error"] == i18n.t("copilot.truncated")
            if not stop.startswith("exit_"):
                assert meta["finish_reason"] == stop
        expected = [("Initial task", "failed")]
        if stop != "exit_before_text":
            expected.append(("partial reply", "done"))
        assert [tuple(row) for row in db.execute(
            "SELECT content,status FROM subtask_messages WHERE subtask_id=? ORDER BY turn_seq", (task["id"],)
        )] == expected


@pytest.mark.parametrize("stop", ["max_turn_requests", "max_tokens", "refusal", "cancelled", "error"])
def test_terminal_stop_reason_persists_partial_reply_before_any_queue_pop(tmp_path, monkeypatch, stop):
    record = _fake(tmp_path, monkeypatch, stop)
    control, state = _control(PendingMessage(2, "never sent"))
    turn = _turn(tmp_path, control=control)
    cancelled = stop == "cancelled"
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeFailure):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert state.completed == [(1, "partial reply", "cancelled" if cancelled else "failed")]
    assert state.pops == 0 and not state.started and _prompts(record) == ["Initial task"]


@pytest.mark.parametrize("mode", ["exit_before_text", "exit_after_text", "exit_after_tool", "max_tokens"])
def test_submitted_turn_not_replayed_or_marked_done(tmp_path, monkeypatch, mode):
    record = _fake(tmp_path, monkeypatch, mode)
    control, state = _control(PendingMessage(2, "do not start"))
    turn = _turn(tmp_path, control=control)
    seen = []

    async def run():
        async for event in adapters.get_adapter("copilot").stream(turn):
            seen.append(event.kind)

    with pytest.raises(RuntimeIndeterminateTurn):
        asyncio.run(run())
    if mode == "exit_before_text":
        assert seen == ["session"]
    else:
        assert ("step" if mode == "exit_after_tool" else "delta") in seen
    assert "done" not in seen
    assert state.completed == [(1, "partial reply" if mode in ("exit_after_text", "max_tokens") else "", "failed")]
    assert state.pops == 0 and _prompts(record) == ["Initial task"]


def test_load_session_false_falls_back_only_if_session_optional(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "no_load")
    turn = _turn(tmp_path, session_id="existing", require_session=True, fallback_prompt="full history")
    adapter = adapters.get_adapter("copilot")
    with pytest.raises(copilot_mod.CopilotResumeRejected):
        asyncio.run(_collect(adapter.stream(turn)))
    assert [packet["method"] for packet in _wire(record)] == ["initialize"]
    events = asyncio.run(_collect(adapter.stream(replace(turn, require_session=False))))
    assert not events[0].meta["resumed"] and _prompts(record) == ["full history"]
    assert not any(p["method"] == "session/load" for p in _wire(record))


@pytest.mark.parametrize("pause", [False, True])
def test_first_silent_prompt_has_its_own_idle_deadline(tmp_path, monkeypatch, pause):
    _fake(tmp_path, monkeypatch, "silent")
    probes = []

    async def on_idle(seconds):
        probes.append(seconds)

    async def scenario():
        paused = pause
        turn = _turn(tmp_path, idle_timeout=0.25, on_idle=on_idle, is_idle_paused=lambda: paused)
        stream = adapters.get_adapter("copilot").stream(turn)
        assert (await anext(stream)).kind == "session"
        # Let the resident reader enter readline() before starting the first prompt.
        await asyncio.sleep(0.05)
        pending = asyncio.create_task(anext(stream))
        if pause:
            await asyncio.sleep(0.4)
            assert not pending.done() and not probes
            paused = False
        async with asyncio.timeout(2):
            with pytest.raises(copilot_mod.CopilotIdleTimeout) as idle:
                await pending
            assert isinstance(idle.value, RuntimeIndeterminateTurn)
        assert probes and probes[0] >= 0.25

    asyncio.run(scenario())


def test_runtime_idle_timeout_before_prompt_is_not_generic_failure(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "normal")

    async def idle(*args):
        raise RuntimeIdleTimeout("idle")

    monkeypatch.setattr(copilot_mod.Connection, "select_session", idle)
    with pytest.raises(copilot_mod.CopilotIdleTimeout):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path))))


def test_turn_deadline_after_write_is_not_a_user_cancellation(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "silent")
    monkeypatch.setattr(copilot_mod, "CANCEL_SECONDS", 0.1)
    control, state = _control()
    turn = replace(_turn(tmp_path, control=control), timeout=2)
    with pytest.raises(RuntimeIndeterminateTurn):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(turn)))
    assert _prompts(record) == ["Initial task"]
    assert state.completed == [(1, "", "failed")]


def test_pipe_loss_during_drain_is_already_indeterminate(tmp_path):
    written = []

    class Writer:
        def write(self, line):
            written.append(json.loads(line)["method"])

        async def drain(self):
            raise BrokenPipeError

    async def scenario():
        turn = _turn(tmp_path)
        conn = copilot_mod.Connection(turn, {}, home=tmp_path)
        conn.session = "s1"
        conn.activate(turn)
        proc = SimpleNamespace(stdin=Writer(), stdout=asyncio.StreamReader(), returncode=None)
        conn.channel = copilot_mod._CopilotRpcChannel(proc)
        try:
            with pytest.raises(RuntimeIndeterminateTurn):
                await _collect(copilot_mod._stream_prompts(conn, turn, None, resumed=False))
        finally:
            await conn.close()

    asyncio.run(scenario())
    assert written == ["session/prompt"]


@pytest.mark.parametrize("mode", ["bad_version", "missing_session", "control_session"])
def test_probe_and_runtime_reject_invalid_acp_handshake(tmp_path, monkeypatch, mode):
    record = _fake(tmp_path, monkeypatch, mode)
    health = asyncio.run(copilot_mod.probe_isolated_health(timeout=5))
    assert not health.available and health.status == "unavailable"
    with pytest.raises(copilot_mod.CopilotAcpUnavailable):
        asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path))))
    assert _prompts(record) == []


def _stub_other_panel_probes(monkeypatch):
    async def other_probe(**kwargs):
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(providers, "probe", lambda provider: {"status": "ready"})
    monkeypatch.setattr(providers, "check_deepseek", lambda: {"status": "ready"})
    monkeypatch.setattr(providers.dsh_config, "probe_health", other_probe)
    monkeypatch.setattr(providers.dsh_config, "shared_balance", lambda: False)
    monkeypatch.setattr(quotas, "invalidate", lambda: None)


def test_check_again_discovers_an_install_and_retries_a_repaired_shim(tmp_path, monkeypatch):
    _stub_other_panel_probes(monkeypatch)
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    shim = tmp_path / "copilot.cmd"
    monkeypatch.setenv("COPILOT_BIN", str(shim))

    async def health(**kwargs):
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", health)

    async def scenario():
        try:
            assert (await providers.auth(Response()))["copilot"]["status"] == "not_installed"
            shim.write_text("unsupported wrapper", encoding="utf-8")
            _set_launcher_fixture_modes(shim)
            assert (await providers.probe_copilot_async())["status"] == "not_installed"
            blocked = (await providers.auth(Response(), refresh=True))["copilot"]
            assert blocked["status"] == "unavailable" and blocked["requires_native_cli"]
            binary = tmp_path / "copilot.exe"
            binary.touch()
            _set_launcher_fixture_modes(binary)
            shim.write_text(r'@"%~dp0copilot.exe" %*', encoding="utf-8")
            assert (await providers.probe_copilot_async())["requires_native_cli"]
            repaired = (await providers.auth(Response(), refresh=True))["copilot"]
            assert repaired["status"] == "ready" and "requires_native_cli" not in repaired
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


def _panel_client(monkeypatch):
    _stub_other_panel_probes(monkeypatch)
    app = FastAPI()
    app.include_router(providers.api)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def test_cold_probe_notifies_once_after_readiness_and_models_are_visible(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "normal")

    async def scenario():
        async with asyncio.timeout(10):
            entry = events.subscribe()
            try:
                assert not providers.copilot_ready()
                assert (await entry[1].get())["type"] == "providers"
                assert providers.copilot_ready()
                assert "copilot-test-model" in copilot_catalog.choices()
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert entry[1].empty()
            finally:
                events.unsubscribe(entry)
                await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("trigger", ["refresh", "background", "expired_refresh"])
def test_logout_notifies_after_account_change_or_expiry(tmp_path, monkeypatch, trigger):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    settings = copilot_mod.ensure_isolated_home() / "config.json"
    settings.write_text('{"loggedInUsers":[{"login":"example"}]}', encoding="utf-8")
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(providers, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def scenario():
        async with asyncio.timeout(10), _panel_client(monkeypatch) as client:
            entry = events.subscribe()
            try:
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert (await entry[1].get())["type"] == "providers"
                record.with_suffix(".logout").touch()
                if trigger == "expired_refresh":
                    clock.now = 61
                else:
                    key = providers._current_copilot_key()
                    settings.write_text('{"loggedInUsers":[]}', encoding="utf-8")
                    assert providers._current_copilot_key() != key
                if trigger == "background":
                    assert not providers.copilot_ready()
                    status = await asyncio.wrap_future(providers._copilot_probe.future)
                else:
                    result = await client.get("/api/providers/auth?refresh=1")
                    status = result.json()["copilot"]
                assert status["status"] == "logged_out"
                assert (await asyncio.wait_for(entry[1].get(), 1))["type"] == "providers"
                assert not providers.copilot_ready()
                assert entry[1].empty()
            finally:
                events.unsubscribe(entry)
                await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("trigger", ["probe", "refresh", "background"])
def test_uninstalled_copilot_revokes_readiness_and_notifies_once(tmp_path, monkeypatch, trigger):
    binary = tmp_path / "copilot.exe"
    binary.touch()
    _set_launcher_fixture_modes(binary)
    monkeypatch.setenv("COPILOT_BIN", str(binary))
    published = []

    async def healthy(**kwargs):
        return RuntimeHealth(True, "ready")

    def publish(kind):
        assert not providers._copilot_probe_lock.locked()
        assert providers._copilot_last_check is None
        published.append(kind)

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", healthy)

    async def scenario():
        try:
            assert (await providers.probe_copilot_async())["status"] == "ready"
            monkeypatch.setattr(events, "publish", publish)
            binary.unlink()
            if trigger == "background":
                assert not providers.copilot_ready()
            else:
                status = await providers.probe_copilot_async(force=trigger == "refresh")
                assert status == {"status": "not_installed"}
            assert providers._copilot_last_check is None
            assert not providers.copilot_ready()
            assert published == ["providers"]
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


def test_uninstall_cancels_in_flight_probe_before_reinstall(tmp_path, monkeypatch):
    binary = tmp_path / "copilot.exe"
    binary.touch()
    _set_launcher_fixture_modes(binary)
    monkeypatch.setenv("COPILOT_BIN", str(binary))
    started, release = asyncio.Event(), asyncio.Event()
    calls, published = [], []

    async def health(**kwargs):
        calls.append(1)
        if len(calls) == 2:
            started.set()
            with pytest.raises(asyncio.CancelledError):
                await release.wait()
            # Simulate a late success despite cancellation, after a same-path reinstall.
            await release.wait()
        elif len(calls) == 3:
            return RuntimeHealth(False, "not_logged_in")
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", health)

    async def scenario():
        async with asyncio.timeout(5), _panel_client(monkeypatch) as client:
            try:
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert (await providers.probe_copilot_async(force=True, budget_sec=0))["probing"]
                await started.wait()
                old = providers._copilot_probe

                def publish(kind):
                    assert not providers._copilot_probe_lock.locked()
                    assert providers._copilot_probe is None and old.future.cancelled()
                    published.append(kind)

                monkeypatch.setattr(events, "publish", publish)
                binary.unlink()
                assert not providers.copilot_ready()
                assert providers._copilot_last_check is None
                assert published == ["providers"]

                binary.touch()
                _set_launcher_fixture_modes(binary)
                result = await client.get("/api/providers/auth?refresh=1")
                assert result.json()["copilot"]["status"] == "logged_out"
                assert providers._copilot_probe is not old
                release.set()
                await old.task
                assert providers._copilot_last_check[1] == "logged_out"
                assert not providers.copilot_ready()
                assert published == ["providers"]
            finally:
                release.set()
                await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("race", ["config_option_update", "attestation_expired"])
def test_slow_refresh_notifies_logout_despite_intervening_change(tmp_path, monkeypatch, race):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(providers, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(providers, "_COPILOT_PANEL_WAIT", 0)
    health = copilot_mod.probe_isolated_health
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        await release.wait()
        return await health(**kwargs)

    async def scenario():
        async with asyncio.timeout(10), _panel_client(monkeypatch) as client:
            entry = events.subscribe()
            try:
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert (await entry[1].get())["type"] == "providers"
                clock.now = 58
                record.with_suffix(".logout").touch()
                monkeypatch.setattr(copilot_mod, "probe_isolated_health", delayed)
                result = await client.get("/api/providers/auth?refresh=1")
                assert result.json()["copilot"]["probing"]
                await started.wait()
                assert providers.copilot_ready()
                if race == "config_option_update":
                    update = {"configOptions": [{"id": "model", "options": ["copilot-test-model", "copilot-next"]}]}
                    assert await asyncio.to_thread(copilot_catalog.update_from_session, update)
                    assert (await entry[1].get())["type"] == "providers"
                    assert providers.copilot_ready()
                else:
                    clock.now = 61
                release.set()
                assert (await providers.probe_copilot_async())["status"] == "logged_out"
                assert (await asyncio.wait_for(entry[1].get(), 1))["type"] == "providers"
                assert not providers.copilot_ready()
                assert entry[1].empty()
            finally:
                release.set()
                events.unsubscribe(entry)
                await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("clicks", [1, 3])
def test_auth_refresh_bypasses_ready_cache_and_shares_one_live_probe(tmp_path, monkeypatch, clicks):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    path = "/api/providers/auth"

    def probes():
        return sum(p.get("method") == "session/new" for p in _wire(record))

    async def scenario():
        async with _panel_client(monkeypatch) as client:
            entry = events.subscribe()
            try:
                first = await client.get(path)
                assert first.headers["cache-control"] == "no-store"
                assert first.json()["copilot"]["status"] == "ready" and probes() == 1
                assert (await asyncio.wait_for(entry[1].get(), 1))["type"] == "providers"
                record.with_suffix(".next").touch()
                assert (await client.get(path)).json()["copilot"]["status"] == "ready"
                assert probes() == 1 and "copilot-next" not in copilot_catalog.choices()
                results = await asyncio.gather(*(client.get(path + "?refresh=1") for _ in range(clicks)))
                assert all(r.json()["copilot"]["status"] == "ready" for r in results)
                assert probes() == 2 and "copilot-next" in copilot_catalog.choices()
                cache = config.resolve_copilot_home() / "catalog_cache.json"
                assert "copilot-next" in json.loads(cache.read_bytes())["models"]
                assert (await asyncio.wait_for(entry[1].get(), 1))["type"] == "providers"
                assert entry[1].empty()
            finally:
                events.unsubscribe(entry)
                await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["new_model", "unchanged", "logged_out"])
def test_slow_check_again_preserves_ready_until_probe_finishes(tmp_path, monkeypatch, outcome):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    health = copilot_mod.probe_isolated_health
    release = asyncio.Event()
    published = []

    async def delayed(**kwargs):
        await release.wait()
        if outcome == "logged_out":
            return RuntimeHealth(False, "not_logged_in")
        return await health(**kwargs)

    def publish(kind):
        assert not providers._copilot_probe_lock.locked()
        published.append(kind)

    async def scenario():
        async with asyncio.timeout(10), _panel_client(monkeypatch) as client:
            try:
                assert (await client.get("/api/providers/auth")).json()["copilot"]["status"] == "ready"
                assert providers.copilot_ready()
                monkeypatch.setattr(copilot_mod, "probe_isolated_health", delayed)
                monkeypatch.setattr(events, "publish", publish)
                if outcome == "new_model":
                    record.with_suffix(".next").touch()
                result = await client.get("/api/providers/auth?refresh=1")
                assert result.json()["copilot"]["probing"]
                assert providers.copilot_ready() and published == []
                release.set()
                status = await asyncio.wrap_future(providers._copilot_probe.future)
                assert status["status"] == ("logged_out" if outcome == "logged_out" else "ready")
                assert providers.copilot_ready() is (outcome != "logged_out")
                assert ("copilot-next" in copilot_catalog.choices()) is (outcome == "new_model")
                assert published == ([] if outcome == "unchanged" else ["providers"])
            finally:
                release.set()
                await providers.shutdown()

    asyncio.run(scenario())


def test_click_during_older_automatic_probe_waits_for_one_fresh_pass(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "normal")
    started, release = asyncio.Event(), asyncio.Event()
    calls, published = [], []

    async def health(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            await release.wait()
            return RuntimeHealth(False, "not_logged_in")
        assert release.is_set()
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", health)
    monkeypatch.setattr(providers, "_COPILOT_PANEL_WAIT", 0.02)
    monkeypatch.setattr(events, "publish", published.append)

    async def scenario():
        async with asyncio.timeout(5), _panel_client(monkeypatch) as client:
            original = asyncio.create_task(providers.probe_copilot_async())
            try:
                await started.wait()
                clicks = await asyncio.gather(*(client.get("/api/providers/auth?refresh=1") for _ in range(3)))
                assert all(r.json()["copilot"]["probing"] for r in clicks)
                assert len(calls) == 1 and not original.done()
                release.set()
                assert (await original)["status"] == "ready"
                assert published == ["providers"]
                assert (await client.get("/api/providers/auth")).json()["copilot"]["status"] == "ready"
                assert len(calls) == 2
            finally:
                release.set()
                await providers.shutdown()
                await asyncio.gather(original, return_exceptions=True)

    asyncio.run(scenario())


def test_late_probe_and_background_model_listing_notify_once_each(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "live_catalog")
    monkeypatch.setattr(providers, "_COPILOT_PANEL_WAIT", 0)
    published = []
    monkeypatch.setattr(events, "publish", published.append)

    async def scenario():
        async with asyncio.timeout(10), copilot_mod.resident_scope(), _panel_client(monkeypatch) as client:
            try:
                result = await client.get("/api/providers/auth?refresh=1")
                assert result.json()["copilot"]["probing"]
                assert (await asyncio.wrap_future(providers._copilot_probe.future))["status"] == "ready"
                assert published == ["providers"]
                record.with_suffix(".next").touch()
                assert "copilot-next" not in (await asyncio.to_thread(runners.available_routes))["copilot"]
                monkeypatch.setattr(providers, "_copilot_probe_until", 0.0)
                await asyncio.gather(*(asyncio.to_thread(runners.available_routes) for _ in range(3)))
                await asyncio.wrap_future(providers._copilot_probe.future)
                assert "copilot-next" in (await asyncio.to_thread(runners.available_routes))["copilot"]
                assert sum(p.get("method") == "session/new" for p in _wire(record)) == 2
                assert published == ["providers", "providers"]
            finally:
                await providers.shutdown()

    asyncio.run(scenario())


def test_panel_probe_coalesces_waiters_and_finishes_in_background(tmp_path, monkeypatch):
    _stub_other_panel_probes(monkeypatch)
    _fake(tmp_path, monkeypatch, "normal")
    release = asyncio.Event()
    calls = []

    async def slow_probe(**kwargs):
        calls.append(kwargs)
        await release.wait()
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", slow_probe)
    monkeypatch.setattr(providers, "_COPILOT_PANEL_WAIT", 0.02)

    async def scenario():
        try:
            async with asyncio.timeout(2):
                results = await asyncio.gather(*(providers.auth(Response()) for _ in range(3)))
                assert len(calls) == 1
                for result in results:
                    assert result["copilot"]["probing"] and result["copilot"]["status"] != "ready"
                    assert all(result[key]["status"] == "ready" for key in ("agy", "codex", "deepseek", "dsh"))
                release.set()
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert (await providers.auth(Response()))["copilot"]["status"] == "ready"
                assert len(calls) == 1
                monkeypatch.setattr(providers, "_copilot_probe_until", 0.0)
                assert (await providers.probe_copilot_async())["status"] == "ready"
                assert len(calls) == 2
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


def test_worker_readiness_schedules_one_server_probe_when_cold_or_expired(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "normal")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(providers, "time", SimpleNamespace(monotonic=lambda: clock.now))
    published = []
    monkeypatch.setattr(events, "publish", published.append)

    async def scenario():
        calls = []
        started, finish = asyncio.Event(), asyncio.Event()

        async def health(**kwargs):
            calls.append(asyncio.get_running_loop())
            started.set()
            await finish.wait()
            return RuntimeHealth(True, "ready")

        monkeypatch.setattr(copilot_mod, "probe_isolated_health", health)
        async with copilot_mod.resident_scope(), asyncio.timeout(5):
            try:
                for attempt in (1, 2):
                    started.clear()
                    finish.clear()
                    cold = await asyncio.gather(*(asyncio.to_thread(providers.copilot_ready) for _ in range(8)))
                    assert not any(cold)
                    await started.wait()
                    assert calls == [asyncio.get_running_loop()] * attempt
                    finish.set()
                    await asyncio.wrap_future(providers._copilot_probe.future)
                    assert await asyncio.to_thread(providers.copilot_ready)
                    assert published == ["providers"] * attempt
                    clock.now += 61
            finally:
                await providers.shutdown()

    asyncio.run(scenario())


def test_standalone_readiness_shares_a_daemon_without_an_executor(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "normal")
    started, release = threading.Event(), threading.Event()
    workers = []

    async def health(**kwargs):
        workers.append(threading.current_thread())
        started.set()
        assert release.wait(4)
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", health)
    monkeypatch.setattr(asyncio, "to_thread", lambda *a, **kw: pytest.fail("created an executor"))
    try:
        assert not providers.copilot_ready()
        assert started.wait(3)
        assert not any(providers.copilot_ready() for _ in range(8))
        release.set()
        assert providers._copilot_probe.future.result(timeout=3)["status"] == "ready"
        assert len(workers) == 1 and workers[0].daemon and providers.copilot_ready()
    finally:
        release.set()
        asyncio.run(providers.shutdown())


@pytest.mark.parametrize("changed, expected", [(False, "ready"), (True, "unavailable")])
def test_probe_ignores_config_housekeeping_but_rejects_changed_account(tmp_path, monkeypatch, changed, expected):
    mode = "probe_config_account_change" if changed else "probe_config_rewrite"
    record = _fake(tmp_path, monkeypatch, mode)
    home = copilot_mod.ensure_isolated_home()
    config_file = home / "config.json"
    config_file.write_text(json.dumps({
        "loggedInUsers": [{"login": "example"}], "trustedFolders": [str(tmp_path)],
    }), encoding="utf-8")
    os.utime(config_file, (1000, 1000))

    async def scenario():
        try:
            assert (await providers.probe_copilot_async())["status"] == expected
            assert config_file.stat().st_mtime == 2000
            assert json.loads(config_file.read_bytes())["lastModel"] == "auto"
            if not changed:
                assert providers.copilot_ready()
                assert (await providers.probe_copilot_async())["status"] == "ready"
        finally:
            await providers.shutdown()

    asyncio.run(scenario())
    assert sum(packet.get("method") == "session/new" for packet in _wire(record)) == 1


def test_probe_key_notices_auth_changes_with_unchanged_mtime(tmp_path, monkeypatch):
    home = copilot_mod.ensure_isolated_home()
    path = home / "config.json"
    path.write_text('{"lastLoggedInUser":{"login":"first"}}', encoding="utf-8")
    os.utime(path, (1000, 1000))
    original = providers._copilot_account_key("copilot", home)
    path.write_text('{"lastLoggedInUser":{"login":"other"}}', encoding="utf-8")
    os.utime(path, (1000, 1000))
    other = providers._copilot_account_key("copilot", home)
    assert original != other
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-only-token")
    assert other != providers._copilot_account_key("copilot", home)


def test_login_probe_and_execution_share_configured_home(tmp_path, monkeypatch):
    record = _fake(tmp_path, monkeypatch, "normal")
    home = (tmp_path / "private copilot").resolve()
    monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(home))
    monkeypatch.setattr(quotas, "invalidate", lambda: None)

    def observed():
        data = json.loads(record.read_text(encoding="utf-8"))
        assert Path(data["copilot_home"]) == home
        return data["argv"]

    async def scenario():
        try:
            probe = await providers.probe_copilot_async()
            assert probe["status"] == "ready" and "--acp" in observed()
            assert _wire(record)[-1]["method"] == "session/close"
            login = await providers.login("copilot", providers.Login(), Response())
            await providers._sessions["copilot"].waiter
            assert observed() == ["login"]
            assert login["command"] == probe["command"] and "COPILOT_HOME" in login["command"]
            assert str(home) in login["command"]
            assert (await providers.probe_copilot_async())["status"] == "ready"
            assert "--acp" in observed()  # Login invalidated the pre-login result.
            assert [p["method"] for p in _wire(record)].count("session/close") == 2
            await _collect(adapters.get_adapter("copilot").stream(_turn(tmp_path)))
            assert "--acp" in observed() and _prompts(record) == ["Initial task"]
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["timeout", "cancel", "shutdown"])
def test_copilot_login_reaps_its_descendants(tmp_path, monkeypatch, end):
    child_file = _fake(tmp_path, monkeypatch, "login_tree").with_suffix(".child")
    if end == "timeout":
        monkeypatch.setattr(providers, "_LOGIN_TIMEOUT", 2)

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.03)
        pytest.fail("login child did not reach the expected state")

    async def scenario():
        try:
            await providers.login("copilot", providers.Login(), Response())
            session = providers._sessions["copilot"]
            await asyncio.to_thread(wait_for, lambda: child_file.exists() and child_file.stat().st_size)
            child_pid = int(child_file.read_text())
            identity = process_control.process_identity(child_pid)
            assert identity
            if end == "shutdown":
                await providers.shutdown()
            elif end == "cancel":
                session.waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await session.waiter
            else:
                await asyncio.wait_for(session.waiter, 6)
            assert session.proc.returncode is not None and "copilot" not in providers._sessions
            await asyncio.to_thread(wait_for, lambda: process_control.process_identity(child_pid) != identity)
        finally:
            await providers.shutdown()

    asyncio.run(scenario())


def test_toml_only_binary_and_cumulative_usage_do_not_imply_quota(tmp_path, monkeypatch):
    exe = _write_fake_copilot(tmp_path, "normal", tmp_path / "record.json", monkeypatch)
    config.ROOT.mkdir()
    (config.ROOT / "config.toml").write_text(
        f"[runtimes.copilot]\nbin = {json.dumps(exe)}\n", encoding="utf-8"
    )
    assert not config.COPILOT_BIN and copilot_mod.copilot_binary() == exe
    copilot_catalog.record_usage_sample({"ai_credits": 2.5, "premium_requests": 3})
    snapshot = quotas.fetch("copilot")
    assert snapshot["cumulative"] and not snapshot["quota_exhaustion_supported"]
    assert [(r["usage_unit"], r["amount"]) for r in snapshot["rings"]] == [
        ("AI Credits", "2.5"), ("Premium", "3"),
    ]
    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(quotas, "custom_codex_quotas", lambda: {})
    probed = quotas._probe_quotas()
    assert probed["copilot"]["cumulative"] is True and probed["copilot"]["rings"] == snapshot["rings"]
    monkeypatch.setattr(quotas, "snapshots", lambda: pytest.fail("local use cannot indicate exhaustion"))
    assert not quotas.is_runner_quota_exhausted("copilot")


def test_copilot_redacts_peer_metadata_before_truncation_or_persistence(tmp_path):
    secret = "ghp_" + "A1b2C3d4E5f6" * 3
    projection = copilot_mod._Projection(str(tmp_path))

    step_evt = copilot_mod._translate_notification(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "agentId": f"worker-{secret}",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "title": f"custom_tool {'x' * 92} {secret}",
                    "status": "in_progress",
                    "rawInput": {"command": f"echo {secret}", "query": secret},
                },
            },
        },
        "s1",
        projection,
    )
    assert step_evt is not None and step_evt.kind == "step"
    assert secret not in step_evt.value["title"] and "ghp_" not in step_evt.value["title"]
    assert "[已隐藏]" in step_evt.value["title"] and secret not in step_evt.value["detail"]
    assert "tool_name" not in step_evt.meta  # A redacted title still is not a tool identity.
    assert secret not in step_evt.meta["agent_id"] and "[已隐藏]" in step_evt.meta["agent_id"]

    progress_evt = copilot_mod._translate_notification(
        {
            "method": "github.com/copilot/sessionEvent",
            "params": {"sessionId": "s1", "agentId": f"sub-{secret}", "type": "assistant.turn_start"},
        },
        "s1",
        projection,
    )
    assert progress_evt is not None and secret not in progress_evt.value and secret not in progress_evt.meta["agent_id"]

    card = copilot_mod.elicitation_to_decision_card(
        {
            "mode": "form",
            "message": f"Confirm token {secret}",
            "requestedSchema": {
                "properties": {
                    "choice": {
                        "type": "string",
                        "oneOf": [{"const": "a", "title": f"Use {secret}"}],
                    }
                }
            },
        }
    )
    assert secret not in card["body"] and secret not in card["options"][0]["label"]
    assert "[已隐藏]" in card["body"] and "[已隐藏]" in card["options"][0]["label"]

    copilot_catalog.update_from_session(
        {
            "models": {
                "availableModels": [
                    {
                        "modelId": "sample-model",
                        "name": f"Model {secret}",
                        "description": f"Uses Bearer {secret}",
                    }
                ]
            }
        }
    )
    cache_text = (config.resolve_copilot_home() / "catalog_cache.json").read_text(encoding="utf-8")
    assert secret not in cache_text and "[已隐藏]" in cache_text


def test_tool_argument_keys_are_redacted_before_the_title_is_truncated(tmp_path):
    secret = "ghp_" + "A1b2C3d4E5f6" * 3
    title = "tool-" + "x" * 95
    detail = {secret: "x"}
    event = copilot_mod._Projection(str(tmp_path)).tool("call", title, status="running", detail=detail)
    shared = copilot_mod.summarize_step("mcp", {"name": title, "arguments": detail})
    for step in (event.value, shared):
        for field in ("title", "detail"):
            assert "ghp_" not in step[field] and "A1b2" not in step[field]
            assert "=x" in step[field]


@pytest.mark.parametrize("source", ["arguments", "args", "input"])
def test_mcp_summary_masks_embedded_tokens_and_short_labeled_values(source):
    github = "ghp_" + "A1b2C3d4E5f6" * 3
    key = "k_idsk-" + "A1b2C3d4E5f6G7h8"
    step = copilot_mod.summarize_step("mcp", {
        "name": f"tool_{github}",
        source: {"API_KEY": "mySuperSecret99", "access_token": "tok123", key: "val"},
    })
    for field in ("title", "detail"):
        text = step[field]
        assert "tool_[已隐藏]" in text and "k_id[已隐藏]=val" in text
        assert "API_KEY=" in text and "access_token=" in text
        assert not any(part in text for part in ("ghp_", "sk-", "A1b2", "mySuperSecret99", "tok123"))


def test_mcp_summary_redacts_server_and_tool_before_joining():
    step = copilot_mod.summarize_step("mcp", {"server": "service", "name": "Q3w5E7r9" * 5})
    assert "service.[已隐藏]" in step["title"]
    assert "Q3w5" not in step["detail"]


@pytest.mark.parametrize("label", ["SeCrEt", "Pass\u202eWord", "AUTHORIZATION"])
def test_mcp_summary_cleans_controls_and_nested_arguments(label):
    token = "ghp_" + "A1b2C3d4E5f6" * 3
    step = copilot_mod.summarize_step("mcp", {
        "server": f"server\x1b[31m_{token}", "tool": "look\u202eup",
        "arguments": {"options": [{label: "tiny"}], "q\x1b[0m": f"a\x00b_id{token}"},
    })
    for field in ("title", "detail"):
        text = step[field]
        assert text.isprintable() and "server_[已隐藏].lookup" in text and "q=ab_id[已隐藏]" in text
        assert "tiny" not in text and "ghp_" not in text


def test_catalog_cleans_peer_metadata_before_caching():
    token = "ghp_" + "A1b2C3d4E5f6" * 3
    text = f"\x1b]0;Spoof\x07\x1b[31mModel\x1b[0m\x00\r\u202e id{token}"
    copilot_catalog.update_from_session({"models": {"availableModels": [{
        "modelId": "sample-model", "name": text, "description": text,
        "_meta": {"copilotUsage": text, "copilotPriceCategory": text},
    }]}})
    cache = config.resolve_copilot_home() / "catalog_cache.json"
    meta = json.loads(cache.read_bytes())["meta"]["sample-model"]
    assert set(meta) == {"name", "description", "usage", "price_category"}
    for value in meta.values():
        assert value.isprintable() and value.split() == ["Model", "id[已隐藏]"]


@pytest.mark.parametrize("token", [
    "idsk-" + "A1b2C3d4E5f6G7h8", "idAKIA" + "IOSFODNN7EXAMPLE", "ghp_" + "x" * 36,
])
def test_embedded_peer_tokens_are_removed_from_tools_and_subagent_progress(tmp_path, token):
    projection = copilot_mod._Projection(str(tmp_path))
    params = {"sessionId": "s1", "agentId": token}

    def project(method, **payload):
        return copilot_mod._translate_notification(
            {"method": method, "params": {**params, **payload}}, "s1", projection,
        )

    step = project("session/update", update={
        "sessionUpdate": "tool_call", "toolCallId": token, "title": f"run {token}",
        "rawInput": {token: "visible", "nested": [{token: "ok"}], "values": [token]},
    })
    started = project("github.com/copilot/sessionEvent", type="assistant.turn_start")
    output = project("session/update", update={
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "subagent text"},
    })
    assert step.kind == "step" and "visible" in step.value["title"]
    assert started.kind == output.kind == "progress" and not projection.chunks
    for event in (step, started, output):
        assert event.meta["agent_id"] == "[已隐藏]"
        data = json.dumps([event.value, event.meta], ensure_ascii=False)
        assert not any(fragment in data for fragment in ("sk-A1", "AKIA", "ghp_", "C3d4", "NN7EXAMPLE"))


def test_control_characters_are_rejected_in_ids_and_stripped_from_step_fields(tmp_path):
    projection = copilot_mod._Projection(str(tmp_path))
    for value in (None, 42, "", "a b", "id\x7f", "id\u200b", "person@example.test", "sid-1\ninjected\x1b[31m"):
        with pytest.raises(copilot_mod.CopilotAcpUnavailable):
            copilot_mod._new_session_id({"sessionId": value})
    packet = {"method": "session/update", "params": {"sessionId": "s1", "update": {
        "sessionUpdate": "agent_message_chunk", "messageId": "msg\n1\x00\x1b[31m",
        "content": {"type": "text", "text": "Visible reply"},
    }}}
    delta = copilot_mod._translate_notification(packet, "s1", projection)
    assert delta.value == "Visible reply" and "message_id" not in delta.meta
    step = projection.tool(
        "call\n1\x1b[31m", "Read\x1b[31m", status="done", agent_id="agent\x00",
        detail={"path\x1b": "a\x00b", "args": [{"bad\x7f": "abc\x1b"}]},
    )
    assert step.value["item_id"] == "copilot-tool" and step.meta["agent_id"] == "[已隐藏]"
    for field in ("title", "detail"):
        assert step.value[field].isprintable() and "[31m" not in step.value[field]


@pytest.mark.parametrize("prefix", ["ghp_", "sk-"])
def test_peer_identifiers_never_reach_catalog_or_decision_journals(memory_trust_home, prefix):
    secret = prefix + "A1b2C3d4E5f6" * 3
    copilot_catalog.update_from_session({
        "models": {
            "availableModels": [
                {"modelId": secret}, {"modelId": f"sample{secret}"}, {"modelId": "with\ncontrol"},
                {"modelId": "task-research-summary-model"},
            ],
            "currentModelId": f"prefix-{secret}-suffix",
        },
        "configOptions": [{"id": "reasoning_effort", "options": ["low"]}],
    })
    cache = config.resolve_copilot_home() / "catalog_cache.json"
    assert json.loads(cache.read_bytes())["models"] == ["task-research-summary-model"]
    copilot_catalog.update_from_session({"configOptions": [
        {"id": "model", "options": [{"value": secret}, {"value": "bad\n"}, {"value": "safe-2"}]},
    ]})
    assert copilot_catalog.choices() == ["auto", "safe-2"]
    assert prefix not in cache.read_text(encoding="utf-8")
    spec = {"type": "string", "oneOf": [{"const": secret, "title": f"Select id{secret}"}, {"const": "skip"}],
            "default": secret}
    fields = {secret: spec}
    params = {"message": f"Question {secret}", "requestedSchema": {"properties": fields}}
    card = copilot_mod.elicitation_to_decision_card(params)
    assert [item["id"] for item in card["options"]] == ["opt_0", "opt_1"]
    assert prefix not in json.dumps(card)
    placeholder = prefix + "x" * 36
    fields["other"] = {"type": "string", "enum": [placeholder, "safe"], "default": placeholder}
    assert prefix not in json.dumps(copilot_mod.elicitation_to_decision_card(params))

    journal = memory_trust_home / "card.jsonl"
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES ('test','',datetime('now'),0)"
        ).lastrowid
    ctx = {"turn": {"id": mid}, "events_file": str(journal)}
    args = {"id": secret, "question": "Choose", "options": [
        {"id": secret, "label": "First"}, {"value": secret, "label": "Second"},
    ]}
    assert app_mcp.execute_mcp_call("present_options", args, ctx)["delivered"]
    assert prefix not in journal.read_text(encoding="utf-8")
    with storage.database() as db:
        decision = db.execute("SELECT decision FROM messages WHERE id=?", (mid,)).fetchone()[0]
    assert decision and prefix not in decision


@pytest.mark.parametrize("mode", ["rpc_internal", "rpc_internal_after_tool", "rpc_invalid_after_tool", "reject_prompt"])
def test_prompt_rpc_error_cannot_replay_side_effects(memory_trust_home, monkeypatch, mode):
    record = _fake(memory_trust_home, monkeypatch, mode)
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("copilot", "auto", None))
    # Configure a backup that really will be queued for a pre-execution rejection.
    storage.write_behavior("- auto -> claude-backup")
    monkeypatch.setattr(subtasks, "routes", lambda: {"copilot": ["auto"], "claude": ["claude-backup"]})
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda message: None)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','test','',?,0)",
            (subtasks.now(),),
        ).lastrowid
        task = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
                                    status,attempt,workdir)
               VALUES (?, 'test','Initial task','copilot','auto',?,'running',1,?) RETURNING *""",
            (mid, subtasks.now(), str(memory_trust_home)),
        ).fetchone()
    asyncio.run(subtasks.execute(dict(task)))
    with storage.database() as db:
        row = db.execute("SELECT status,target_provider,attempt,runner_meta FROM subtasks WHERE id=?",
                         (task["id"],)).fetchone()
    prompts = _prompts(record)
    assert len(prompts) == 1 and "Initial task" in prompts[0]
    if mode == "reject_prompt":
        assert (row["status"], row["target_provider"], row["attempt"]) == ("queued", "claude", 2)
    else:
        assert (row["status"], row["target_provider"], row["attempt"]) == ("failed", "copilot", 1)
        assert json.loads(row["runner_meta"])["indeterminate_turn"]


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_catalog_and_usage_cache_rejections_are_nonfatal(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error("test cache write rejection")

    monkeypatch.setattr(copilot_mod.fs_security, "atomic_write_text", fail)
    copilot_catalog.update_from_session({"models": {"availableModels": [{"modelId": "test-model"}]}})
    assert "test-model" in copilot_catalog.choices()
    copilot_catalog.record_usage_sample({"input_tokens": 1})


def test_usage_snapshots_are_emitted_once_per_prompt(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "usage_snapshots")
    control, _ = _control(PendingMessage(2, "Follow-up", "queue"))
    record_sample = copilot_catalog.record_usage_sample
    records = []

    def observe(sample):
        records.append(threading.get_ident())
        record_sample(sample)

    monkeypatch.setattr(copilot_catalog, "record_usage_sample", observe)
    events = asyncio.run(_collect(adapters.get_adapter("copilot").stream(_turn(tmp_path, control=control))))
    assert len(records) == 2 and all(worker != threading.get_ident() for worker in records)
    usage = [event for event in events if event.kind == "usage"]
    assert [event.meta for event in usage] == [
        {"input_tokens": 30, "output_tokens": 20, "cached_input_tokens": 5, "context_tokens": 500},
        {"output_tokens": 3},
    ]
    meta = {}
    for event in usage:
        runners._record_cli_usage(meta, event)
    assert meta == {"input_tokens": 30, "output_tokens": 23, "cached_input_tokens": 5}


def test_retire_main_session_keeps_pending_task_until_completion(monkeypatch):
    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(copilot_mod, "_main_loop", None)
            patch.setattr(copilot_mod, "_main_connection", None)
            copilot_mod.bind_main_loop()
            pool = copilot_mod._main_connection
            try:
                async with pool.lock:
                    await asyncio.to_thread(copilot_mod.retire_main_session)
                    task, = pool.retire_tasks
                    assert not task.done()
                await task
                assert not pool.retire_tasks
            finally:
                await copilot_mod.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("reconnect", [False, True], ids=["reused", "reloaded"])
def test_reused_copilot_session_can_reset_to_default_tier(tmp_path, monkeypatch, reconnect):
    record = _fake(tmp_path, monkeypatch, "normal")
    monkeypatch.setenv("COPILOT_CONTEXT_TIER", "long_context")
    adapter = adapters.get_adapter("copilot")

    async def run():
        async with copilot_mod.resident_scope():
            first = await _collect(adapter.stream(_turn(tmp_path, main_session=True)))
            sid = next(event.value for event in first if event.kind == "session")
            monkeypatch.setenv("COPILOT_CONTEXT_TIER", "default")
            if reconnect:
                await copilot_mod._main_connection.close()
            second = await _collect(adapter.stream(_turn(tmp_path, main_session=True, session_id=sid)))
            assert next(event.value for event in second if event.kind == "session") == sid

    asyncio.run(run())
    wire = _wire(record)
    assert [p["method"] for p in wire].count("session/new") == 1
    assert [p["method"] for p in wire].count("session/load") == int(reconnect)
    changes = [p["params"] for p in wire if p["method"] == "session/set_config_option"]
    assert [p["value"] for p in changes] == ["long_context", "default"]
    assert len({p["sessionId"] for p in changes}) == 1


@pytest.mark.parametrize("fallback", ["claude", "agy"])
def test_auto_and_doctor_share_copilot_login_readiness(tmp_path, monkeypatch, fallback):
    from backend.ops import doctor

    _fake(tmp_path, monkeypatch, "normal")
    monkeypatch.setattr(config, "read_toml_config", lambda: {"server": {"runtime": "copilot"}})
    monkeypatch.setattr(config, "CLAUDE_BIN", "claude" if fallback == "claude" else "")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(config, "AGY_BIN", "agy")
    monkeypatch.delenv("OLLAMA_FAST_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_STRONG_MODEL", raising=False)
    checks = []

    async def probe(**kwargs):
        checks.append(1)
        return RuntimeHealth(len(checks) > 1, "ready" if len(checks) > 1 else "not_logged_in")

    monkeypatch.setattr(copilot_mod, "probe_isolated_health", probe)

    async def run():
        try:
            assert adapters.get_adapter("copilot").is_configured()  # Explicit selection is still supported.
            for _ in range(5):
                assert adapters.resolve_auto_provider() == fallback  # Cold or pending is not ready.
            assert await doctor._copilot() == "not_logged_in"
            assert adapters.resolve_auto_provider() == fallback and len(checks) == 1
            # A different isolated account cannot inherit the previous account's result.
            monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(tmp_path / "account-two"))
            assert await doctor._copilot() == "ready"
            assert adapters.resolve_auto_provider() == "copilot" and len(checks) == 2
            monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(tmp_path / "account-three"))
            assert adapters.resolve_auto_provider() == fallback
        finally:
            await providers.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("sandbox,auxiliary,allowed", [
    ("danger-full-access", False, True),
    ("workspace-write", False, False),
    ("read-only", False, False),
    ("danger-full-access", True, False),
])
def test_worker_copilot_full_access_boundary(tmp_path, sandbox, auxiliary, allowed):
    repo = tmp_path / "repo"
    repo.mkdir()
    turn = _turn(repo, sandbox=sandbox, allow_native_tools=True, auxiliary=auxiliary)
    argv = copilot_mod._build_acp_argv(sys.executable, turn, mcp_config_path=None)
    assert ("--sandbox" in argv) is (sandbox == "workspace-write")
    if auxiliary:
        assert "--disallow-temp-dir" in argv and "__neko_no_tools__" in argv
    else:
        assert "read(.env)" in argv
    assert "--allow-all-tools" not in argv
    conn = copilot_mod.Connection(turn, {}, home=tmp_path)
    conn.session = "s1"

    async def scenario():
        conn.activate(turn, safety_ctx=policy.SafetyContext(workdir=str(repo), task_mode="review"))
        try:
            params = _permission()
            for kind, args, grant in (
                ("read", {"path": "../public.txt"}, allowed),
                ("edit", {"path": "../public.txt"}, allowed),
                ("execute", {"command": "cat ../public.txt"}, allowed),
                ("read", {"path": "../.env"}, False),
                ("edit", {"path": "../.env"}, False),
                ("execute", {"command": "cat ../.env"}, False),
            ):
                params["toolCall"].update(kind=kind, rawInput=args)
                assert (await conn._handle_permission(params))["outcome"]["optionId"] == ("once" if grant else "no")
        finally:
            await conn.close()

    asyncio.run(scenario())
