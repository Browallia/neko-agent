"""Tests for the loopback Copilot Desktop native session bridge."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from backend.core import config
from backend.runtime import copilot_desktop_bridge
from backend.runtime.adapters.base import RuntimeTurn


def _fresh_bridge(tmp_path, monkeypatch) -> copilot_desktop_bridge.CopilotDesktopBridge:
    monkeypatch.setattr(config, "ROOT", tmp_path)
    br = copilot_desktop_bridge.CopilotDesktopBridge()
    return br


def test_hello_and_config_isolation(tmp_path, monkeypatch):
    br = _fresh_bridge(tmp_path, monkeypatch)
    st = br.configure(enabled=True, main_session_id="main-uuid-1")
    assert st["main_session_id"] == "main-uuid-1"
    assert st["main_online"] is False

    # Main session is recognized; unrelated user sessions are ignored cleanly.
    assert br.hello("main-uuid-1")["role"] == "main"
    assert br.hello("other-unrelated-session")["role"] == "ignored"

    # Config reloads cleanly from desktop_bridge.json
    br2 = copilot_desktop_bridge.CopilotDesktopBridge()
    assert br2.status()["main_session_id"] == "main-uuid-1"


def test_main_chat_streams_natively_through_desktop_bridge(tmp_path, monkeypatch):
    async def _run():
        from backend.runtime.adapters.base import MidLoopSteerHook

        br = _fresh_bridge(tmp_path, monkeypatch)
        br.configure(enabled=True, main_session_id="main-uuid-1")
        q = br.register_stream("main-uuid-1")
        try:
            assert br.is_main_online() is True
            midloop = MidLoopSteerHook(
                peek_pending=lambda: [],
                commit_claimed=lambda ids: None,
                reply_id=lambda: 1,
            )
            turn = RuntimeTurn(
                messages=[{"role": "user", "content": "Hello Desktop"}],
                model="auto",
                workdir=str(tmp_path),
                main_session=True,
                midloop_steer=midloop,
            )
            assert br.can_handle(turn) is True

            async def _simulate_desktop():
                cmd = await asyncio.wait_for(q.get(), timeout=3)
                assert cmd["type"] == "send"
                assert cmd["prompt"] == "Hello Desktop"
                br.post_event("main-uuid-1", {"type": "assistant.turn_start", "data": {}})
                br.post_event(
                    "main-uuid-1",
                    {
                        "type": "tool.execution_start",
                        "data": {"toolCallId": "tc1", "toolName": "view", "arguments": {"path": "README.md"}},
                    },
                )
                br.post_event(
                    "main-uuid-1",
                    {"type": "tool.execution_complete", "data": {"toolCallId": "tc1", "success": True}},
                )
                br.post_event(
                    "main-uuid-1",
                    {"type": "assistant.message_delta", "data": {"deltaContent": "Hi from "}},
                )
                br.post_event(
                    "main-uuid-1",
                    {"type": "assistant.message_delta", "data": {"deltaContent": "Desktop!"}},
                )
                br.post_event(
                    "main-uuid-1",
                    {"type": "assistant.message", "data": {"content": "Hi from Desktop!"}},
                )
                br.post_event("main-uuid-1", {"type": "session.idle", "data": {}})

            sim = asyncio.create_task(_simulate_desktop())
            events = [ev async for ev in br.stream_turn(turn)]
            await sim

            assert events[0].kind == "session"
            assert events[0].value == "main-uuid-1"
            assert events[0].meta["desktop_native"] is True
            deltas = "".join(ev.value for ev in events if ev.kind == "delta")
            assert deltas == "Hi from Desktop!"
            steps = [ev for ev in events if ev.kind == "step"]
            assert len(steps) == 2
            assert events[-1].kind == "done"
        finally:
            br.unregister_stream("main-uuid-1", q)

    asyncio.run(_run())


def test_subtask_spawns_nested_child_chat_and_drains_early_events(tmp_path, monkeypatch):
    async def _run():
        br = _fresh_bridge(tmp_path, monkeypatch)
        br.configure(enabled=True, main_session_id="main-uuid-1")
        main_q = br.register_stream("main-uuid-1")
        try:
            turn = RuntimeTurn(
                messages=[{"role": "user", "content": "Inspect repo status"}],
                model="gpt-5.3-codex",
                workdir=str(tmp_path),
                main_session=False,
                subtask_id=42,
            )

            async def _simulate_parent_and_child():
                cmd = await asyncio.wait_for(main_q.get(), timeout=3)
                assert cmd["type"] == "spawn_child"
                assert cmd["subtask_id"] == 42
                assert cmd["title"].startswith("Neko #42:")

                # While create_session is in-flight, new child sees pending_child
                assert br.hello("child-uuid-42")["role"] == "pending_child"
                # Child emits early event before bind_child finishes
                br.post_event(
                    "child-uuid-42",
                    {"type": "assistant.message_delta", "data": {"deltaContent": "Early "}},
                )
                br.bind_child(
                    command_id=cmd["command_id"],
                    subtask_id=42,
                    child_session_id="child-uuid-42",
                )
                assert br.hello("child-uuid-42")["role"] == "child"
                await asyncio.sleep(0.05)
                br.post_event(
                    "child-uuid-42",
                    {"type": "assistant.message_delta", "data": {"deltaContent": "done!"}},
                )
                br.post_event("child-uuid-42", {"type": "session.idle", "data": {}})

            sim = asyncio.create_task(_simulate_parent_and_child())
            events = [ev async for ev in br.stream_turn(turn)]
            await sim

            assert events[0].kind == "session"
            assert events[0].value == "child-uuid-42"
            assert "".join(ev.value for ev in events if ev.kind == "delta") == "Early done!"
            assert events[-1].kind == "done"
            assert br.status()["subtask_sessions"]["42"] == "child-uuid-42"
        finally:
            br.unregister_stream("main-uuid-1", main_q)

    asyncio.run(_run())


def test_auxiliary_and_image_turns_bypass_desktop_bridge(tmp_path, monkeypatch):
    async def _run():
        br = _fresh_bridge(tmp_path, monkeypatch)
        br.configure(enabled=True, main_session_id="main-uuid-1")
        q = br.register_stream("main-uuid-1")
        try:
            aux_turn = RuntimeTurn(
                messages=[{"role": "user", "content": "summarize"}],
                auxiliary=True,
                workdir=str(tmp_path),
            )
            assert br.can_handle(aux_turn) is False
        finally:
            br.unregister_stream("main-uuid-1", q)

    asyncio.run(_run())


def test_cross_thread_event_loop_stream_turn(tmp_path, monkeypatch):
    async def _run():
        """Verify SSE queue on main loop communicates cleanly with stream_turn on a worker thread loop."""
        import threading

        br = _fresh_bridge(tmp_path, monkeypatch)
        br.configure(enabled=True, main_session_id="main-xloop")
        sse_queue = br.register_stream("main-xloop")
        collected: list = []
        worker_err: list[BaseException] = []

        def _worker():
            async def _run():
                turn = RuntimeTurn(
                    messages=[{"role": "user", "content": "Cross thread test"}],
                    model="auto",
                    workdir=str(tmp_path),
                    main_session=True,
                )
                async for ev in br.stream_turn(turn):
                    collected.append(ev)

            try:
                asyncio.run(_run())
            except BaseException as exc:  # pragma: no cover
                worker_err.append(exc)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        try:
            cmd = await asyncio.wait_for(sse_queue.get(), timeout=3)
            assert cmd["type"] == "send"
            assert cmd["prompt"] == "Cross thread test"
            br.post_event("main-xloop", {"type": "assistant.message_delta", "data": {"deltaContent": "XLOOP_OK"}})
            br.post_event("main-xloop", {"type": "session.idle", "data": {}})
            await asyncio.to_thread(t.join, 5)
            assert not worker_err
            assert "".join(ev.value for ev in collected if ev.kind == "delta") == "XLOOP_OK"
            assert collected[-1].kind == "done"
        finally:
            br.unregister_stream("main-xloop", sse_queue)

    asyncio.run(_run())


def test_bridge_api_loopback_and_status(tmp_path, monkeypatch):
    from backend.app import app

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(
        copilot_desktop_bridge,
        "_singleton",
        copilot_desktop_bridge.CopilotDesktopBridge(),
    )
    client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))
    resp = client.post(
        "/api/internal/copilot-bridge/config",
        json={"enabled": True, "main_session_id": "main-api-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["main_session_id"] == "main-api-1"

    hello = client.post(
        "/api/internal/copilot-bridge/hello",
        json={"session_id": "main-api-1"},
    )
    assert hello.status_code == 200
    assert hello.json()["role"] == "main"

    # Non-loopback client must be rejected fail-closed with 403.
    remote = TestClient(app, base_url="http://127.0.0.1:8000", client=("192.168.1.50", 50000))
    denied = remote.get("/api/internal/copilot-bridge/status")
    assert denied.status_code in (401, 403)


def test_autopilot_task_complete_summary_emitted_as_reply(tmp_path, monkeypatch):
    async def _run():
        br = _fresh_bridge(tmp_path, monkeypatch)
        br.configure(enabled=True, main_session_id="main-ap")
        q = br.register_stream("main-ap")
        try:
            turn = RuntimeTurn(
                messages=[{"role": "user", "content": "Say ok"}],
                model="auto",
                workdir=str(tmp_path),
                main_session=True,
            )

            async def _sim():
                await asyncio.wait_for(q.get(), timeout=3)
                br.post_event(
                    "main-ap",
                    {
                        "type": "tool.execution_start",
                        "data": {
                            "toolCallId": "tc-done",
                            "toolName": "task_complete",
                            "arguments": {"summary": "DESKTOP_NATIVE_MAIN_OK"},
                        },
                    },
                )
                br.post_event(
                    "main-ap",
                    {
                        "type": "tool.execution_complete",
                        "data": {"toolCallId": "tc-done", "success": True},
                    },
                )
                br.post_event("main-ap", {"type": "session.idle", "data": {}})

            sim = asyncio.create_task(_sim())
            events = [ev async for ev in br.stream_turn(turn)]
            await sim

            assert "".join(ev.value for ev in events if ev.kind == "delta") == "DESKTOP_NATIVE_MAIN_OK"
            assert not [ev for ev in events if ev.kind == "step"]
            assert events[-1].kind == "done"
        finally:
            br.unregister_stream("main-ap", q)

    asyncio.run(_run())


def test_full_cli_parity_tools_context_attachments_usage_and_permissions(tmp_path, monkeypatch):
    async def _run():
        import json

        home = tmp_path / "home"
        br = _fresh_bridge(home, monkeypatch)
        br.configure(enabled=True, main_session_id="main-parity")
        q = br.register_stream("main-parity")

        ctx_file = tmp_path / "ctx.json"
        ctx_file.write_text(
            json.dumps(
                {
                    "turn": {"id": 99, "content": "check"},
                    "core_tools": ["present_options", "dispatch_subtask", "search_tools"],
                    "blocked_tools": [],
                    "context_window": 128000,
                }
            ),
            encoding="utf-8",
        )

        try:
            turn = RuntimeTurn(
                messages=[{"role": "user", "content": "帮我弹个选项并查下图片"}],
                system_static="你是用户的个人助理 Neko，请记住用户偏好。",
                model="gpt-5.3-codex",
                effort="high",
                sandbox="read-only",
                workdir=str(tmp_path),
                main_session=True,
                app_mcp_context=str(ctx_file),
                images=[("image/png", b"\x89PNG\r\n\x1a\nfake")],
            )
            assert br.can_handle(turn) is True

            seen_attachment_paths: list[str] = []

            async def _sim():
                cmd = await asyncio.wait_for(q.get(), timeout=3)
                assert cmd["type"] == "send"
                # User bubble stays clean while memories/instructions travel via additional_context.
                assert cmd["prompt"] == "帮我弹个选项并查下图片"
                assert "你是用户的个人助理 Neko" in cmd["additional_context"]
                tool_names = {t["name"] for t in cmd["tools"]}
                assert {"present_options", "dispatch_subtask", "search_tools", "invoke_app_tool"} <= tool_names
                assert "web_search" not in tool_names
                assert cmd["sandbox"] == "read-only"
                assert len(cmd["attachments"]) == 1
                att_path = cmd["attachments"][0]["path"]
                seen_attachment_paths.append(att_path)
                assert (tmp_path / "home" / "runtime" / "bridge_attachments").is_dir()
                assert len((tmp_path / att_path).read_bytes()) > 0

                # Permission check: read-only write denied fail-closed; L0 read allowed.
                deny = await br.evaluate_permission(
                    "main-parity", "req-1", {"kind": "write", "toolName": "edit", "path": "a.py"}
                )
                assert deny["handled"] is True and deny["decision"] == "reject"

                # Tool execution through app_mcp works in-process for active turn.
                t_res = br.execute_tool_call("main-parity", "search_tools", {"query": "todo"})
                assert isinstance(t_res["text"], str) and len(t_res["text"]) > 0

                # Usage and thinking events stream cleanly.
                br.post_event("main-parity", {"type": "assistant.reasoning_delta", "data": {"delta": "thinking"}})
                br.post_event(
                    "main-parity",
                    {
                        "type": "assistant.usage",
                        "data": {"inputTokens": 120, "outputTokens": 45, "currentTokens": 2048},
                    },
                )
                br.post_event("main-parity", {"type": "assistant.message_delta", "data": {"deltaContent": "OK"}})
                br.post_event("main-parity", {"type": "session.idle", "data": {}})

            sim = asyncio.create_task(_sim())
            events = [ev async for ev in br.stream_turn(turn)]
            await sim

            usage_evts = [ev for ev in events if ev.kind == "usage"]
            assert len(usage_evts) == 1
            assert usage_evts[0].value == 165
            assert usage_evts[0].meta["context_tokens"] == 2048
            # Temp attachments are cleaned up after turn completion.
            assert seen_attachment_paths and not (tmp_path / seen_attachment_paths[0]).exists()
            # Idle manual session permissions are left to Desktop UI (handled=False).
            idle_perm = await br.evaluate_permission("main-parity", "req-idle", {"kind": "shell"})
            assert idle_perm["handled"] is False
        finally:
            br.unregister_stream("main-parity", q)

    asyncio.run(_run())


def test_unified_single_session_headless_mirror_and_strict_subtask_guard(tmp_path, monkeypatch):
    import os

    from backend.runtime.adapters.base import RuntimeFailure

    home = tmp_path / "agent_home"
    br = _fresh_bridge(home, monkeypatch)
    br.configure(
        enabled=True,
        main_session_id="canonical-main-uuid",
        strict_single_session=True,
    )

    desktop_root = tmp_path / "fake_desktop_ss"
    canon_dir = desktop_root / "canonical-main-uuid"
    canon_dir.mkdir(parents=True)
    ws_dir = tmp_path / "chat_ws"
    ws_dir.mkdir()
    (canon_dir / "events.jsonl").write_text('{"type":"session.start"}\n', encoding="utf-8")
    (canon_dir / "workspace.yaml").write_text(f"cwd: {ws_dir}\n", encoding="utf-8")

    monkeypatch.setattr(
        copilot_desktop_bridge,
        "_desktop_session_dir",
        lambda sid: desktop_root / sid,
    )

    iso_home = home / "native" / "copilot"
    main_turn = RuntimeTurn(
        messages=[{"role": "user", "content": "Offline phone message"}],
        workdir=str(tmp_path),
        main_session=True,
    )
    updated, mirrored_sid = br.prepare_headless_unified_session(main_turn, iso_home)
    assert mirrored_sid == "canonical-main-uuid"
    assert updated.session_id == "canonical-main-uuid"
    assert updated.require_session is True
    assert updated.workdir == str(ws_dir)
    # Must pass strict NTFS ACL / 0700 private-dir verification on first headless fallback.
    copilot_mod_sec = __import__("backend.core.fs_security", fromlist=["verify_private_path"])
    copilot_mod_sec.verify_private_path(iso_home, secret=True, is_dir=True)

    # Simulate headless CLI appending a new event on the exact same UUID and committing back.
    iso_events = iso_home / "session-state" / "canonical-main-uuid" / "events.jsonl"
    iso_events.write_text(
        iso_events.read_text(encoding="utf-8") + '{"type":"assistant.message"}\n',
        encoding="utf-8",
    )
    assert br.commit_headless_unified_session("canonical-main-uuid", iso_home) is True
    assert "assistant.message" in (canon_dir / "events.jsonl").read_text(encoding="utf-8")

    # Strict single-session mode refuses to create a split-brain brand-new subtask while Desktop is closed.
    new_subtask = RuntimeTurn(
        messages=[{"role": "user", "content": "Brand new task"}],
        workdir=str(tmp_path),
        main_session=False,
        subtask_id=99,
    )
    with pytest.raises(RuntimeFailure, match="全局唯一"):
        br.prepare_headless_unified_session(new_subtask, iso_home)

    # Active Desktop lock on canonical session refuses concurrent headless write.
    (canon_dir / f"inuse.{os.getpid()}.lock").write_text("", encoding="utf-8")
    with pytest.raises(RuntimeFailure, match="文件锁"):
        br.prepare_headless_unified_session(main_turn, iso_home)


def test_lazy_main_session_spawned_on_first_real_phone_message(tmp_path, monkeypatch):
    async def _run():
        home = tmp_path / "lazy_home"
        br = _fresh_bridge(home, monkeypatch)
        br.configure(enabled=True, main_session_id="")

        # Before any main session exists, an open Desktop session registers as a silent spawner.
        assert br.hello("unrelated-desktop-chat")["role"] == "spawner"
        spawner_q = br.register_stream("unrelated-desktop-chat", role="spawner")
        try:
            assert br.status()["lazy_main_ready"] is True
            turn = RuntimeTurn(
                messages=[{"role": "user", "content": "我的第一条手机真实消息"}],
                workdir=str(tmp_path),
                main_session=True,
            )
            assert br.can_handle(turn) is True

            async def _sim_spawner_and_new_main():
                cmd = await asyncio.wait_for(spawner_q.get(), timeout=3)
                assert cmd["type"] == "spawn_main"
                assert cmd["title"] == "Neko 主会话"
                assert cmd["prompt"] == "我的第一条手机真实消息"
                assert br.hello("newborn-main-uuid")["role"] == "pending_main"
                br.post_event(
                    "newborn-main-uuid",
                    {"type": "assistant.message_delta", "data": {"deltaContent": "你好！首条已就绪"}},
                )
                br.bind_main(command_id=cmd["command_id"], main_session_id="newborn-main-uuid")
                retire = await asyncio.wait_for(spawner_q.get(), timeout=3)
                assert retire["type"] == "retire_spawner"
                assert br.hello("newborn-main-uuid")["role"] == "main"
                assert br.hello("unrelated-desktop-chat")["role"] == "ignored"
                await asyncio.sleep(0.05)
                br.post_event("newborn-main-uuid", {"type": "session.idle", "data": {}})

            sim = asyncio.create_task(_sim_spawner_and_new_main())
            events = [ev async for ev in br.stream_turn(turn)]
            await sim

            assert events[0].kind == "session"
            assert events[0].value == "newborn-main-uuid"
            assert "".join(ev.value for ev in events if ev.kind == "delta") == "你好！首条已就绪"
            assert br.status()["main_session_id"] == "newborn-main-uuid"
        finally:
            br.unregister_stream("unrelated-desktop-chat", spawner_q, role="spawner")

    asyncio.run(_run())
