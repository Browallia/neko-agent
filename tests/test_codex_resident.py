"""Test the real lifecycle and wire protocol; only the model CLI is simulated."""

import asyncio
import fcntl
import json
import sys
import textwrap
from contextlib import aclosing
from dataclasses import replace
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core import config, telemetry
from backend.runtime import app_mcp
from backend.runtime.adapters import codex_resident as resident
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.codex import CodexAppServerAdapter
from backend.runtime.step_summary import MAIN_CHAT_STEP_BUDGET


@pytest.fixture
def fake(monkeypatch, tmp_path):
    script = tmp_path / "codex-fake"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''
        import json, os, sys, uuid
        sid = ''
        turn = ''
        seq = 0
        calls = 0
        resumed = False
        turns_in_thread = 0
        bad = {'message': '{"error":{"code":"InvalidParameter","message":"Missing text in content of type text."}}'}
        def send(**frame):
            print(json.dumps(frame), flush=True)
        def tool(name):
            send(id=name, method='item/tool/call', params=dict(threadId=sid, turnId=turn,
                    namespace='neko_app', tool='list_subtasks', arguments={'limit': 1}))
        def finish():
            send(method='item/completed', params={'threadId': sid, 'turnId': turn,
                    'item': {'id': 'tool', 'type': 'dynamicToolCall', 'namespace': 'neko_app',
                             'tool': 'list_subtasks', 'success': False}})
            send(method='item/agentMessage/delta', params={'threadId': sid, 'turnId': turn,
                    'itemId': 'answer', 'delta': 'Done.', 'phase': 'final_answer'})
            send(method='turn/completed', params={'threadId': sid, 'turn': {'id': turn, 'status': 'completed'}})
        for line in sys.stdin:
            msg = json.loads(line)
            method = msg.get('method')
            with open('wire.jsonl', 'a') as fp:
                fp.write(json.dumps({'pid': os.getpid(), 'method': method, 'id': msg.get('id')}) + '\\n')
            result = {}
            if method == 'initialized':
                continue
            if method == 'thread/start':
                sid = str(uuid.uuid4())
                resumed = False
                turns_in_thread = 0
                result = {'thread': {'id': sid}}
            elif method == 'thread/resume':
                sid = msg['params']['threadId']
                if os.path.exists('bad-resume'):
                    send(id=msg['id'], error={'code': -32000, **bad})
                    continue
                resumed = True
                result = {'thread': {'id': sid}}
            elif method == 'turn/start':
                text = msg['params']['input'][0]['text']
                seq += 1
                turns_in_thread += 1
                turn = str(seq)
                calls = 0
                if text == 'missing' and not os.path.exists('rejected'):
                    open('rejected', 'w').close()
                    send(id=msg['id'], error={'code': -32600, 'message': 'thread not found'})
                    continue
                if text == 'lost-ack':
                    sys.exit(0)
                send(id=msg['id'], result={'turn': {'id': turn}})
                if text == 'post-ack':
                    sys.exit(0)
                if ('RECOVER' in text and (resumed or turns_in_thread > 1)) or 'FAIL-TWICE' in text or 'BAD-REQUEST' in text:
                    if 'TOOL-ACTIVITY' in text:
                        send(method='item/started', params={'threadId': sid, 'turnId': turn,
                             'item': {'id': 'command', 'type': 'commandExecution'}})
                    error = {'message': 'HTTP 400 invalid request'} if 'BAD-REQUEST' in text else bad
                    send(method='turn/completed', params={'threadId': sid,
                         'turn': {'id': turn, 'status': 'failed', 'error': error}})
                    continue
                if 'EMPTY-ITEM' in text:
                    send(method='item/completed', params={'threadId': sid, 'turnId': turn,
                         'item': {'id': 'empty', 'type': 'agentMessage', 'text': ''}})
                if 'RECOVER' in text and 'prior summary' not in text:
                    send(method='turn/completed', params={'threadId': sid, 'turn': {
                         'id': turn, 'status': 'failed', 'error': {'message': 'missing summary'}}})
                    continue
                if text == 'block':
                    continue
                if text.startswith('tool-budget:'):
                    _, count, threshold = text.split(':')
                    count, threshold = int(count), int(threshold)
                    send(method='item/completed', params={'threadId': sid, 'turnId': turn,
                         'item': {'id': 'card', 'type': 'mcpToolCall', 'server': 'neko_app',
                                  'tool': 'present_options', 'status': 'completed'}})
                    for index in range(count):
                        send(method='item/completed', params={'threadId': sid, 'turnId': turn,
                             'item': {'id': f'command-{index}', 'type': 'commandExecution',
                                      'command': 'pwd', 'status': 'completed'}})
                    if count < threshold:
                        send(method='item/agentMessage/delta', params={'threadId': sid, 'turnId': turn,
                             'itemId': 'answer', 'delta': 'Done.', 'phase': 'final_answer'})
                        send(method='turn/completed', params={'threadId': sid,
                             'turn': {'id': turn, 'status': 'completed'}})
                    continue
                if text == 'c1':
                    tool('call-1')
                else:
                    finish()
                continue
            elif method == 'turn/steer':
                if text.startswith('tool-budget:'):
                    with open('nudges.jsonl', 'a') as fp:
                        print(json.dumps(msg['params']), file=fp)
                send(id=msg['id'], result={'turnId': turn})
                if text.startswith('tool-budget:'):
                    send(method='item/agentMessage/delta', params={'threadId': sid, 'turnId': turn,
                         'itemId': 'answer', 'delta': 'Done.', 'phase': 'final_answer'})
                    send(method='turn/completed', params={'threadId': sid,
                         'turn': {'id': turn, 'status': 'completed'}})
                continue
            elif method == 'mcpServer/tool/call':
                calls += 1
                if calls == 1:
                    tool('call-2')
                result = {'content': [{'type': 'text', 'text': 'ok'}], 'structuredContent': {'ok': True}}
            elif method is None:
                if msg['id'] == 'call-2':
                    finish()
                continue
            send(id=msg['id'], result=result)
    '''))
    script.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(script))
    monkeypatch.setenv("NEKO_CODEX_RESIDENT", "1")
    monkeypatch.delenv("NEKO_SUBTASK_ID", raising=False)
    monkeypatch.setattr(telemetry, "record_event", lambda *args: None)
    adapter = CodexAppServerAdapter()
    turn = RuntimeTurn(messages=[], main_session=True, allow_native_tools=True, workdir=str(tmp_path), timeout=5)
    return adapter, turn, tmp_path / "wire.jsonl"


def with_text(turn, text):
    return replace(turn, messages=[{"role": "user", "content": text}])


async def run(adapter, turn):
    return [event async for event in adapter.stream(turn)]


def wire(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_eligibility_rejects_non_main_and_off_loop(fake):
    adapter, turn, _ = fake

    async def other_loop():
        assert not resident.eligible(turn)
        assert (await run(adapter, turn))[-1].kind == "done"

    async def scenario():
        assert not resident.eligible(turn)
        async with resident.resident_scope():
            assert resident.eligible(turn)
            for fields in ({"subtask_id": 1}, {"owner_tools": True}, {"auxiliary": True},
                           {"main_session": False}, {"allow_native_tools": False}, {"web_mcp": True}):
                assert not resident.eligible(replace(turn, **fields))
            assert not resident.eligible(turn, use_bridge=True)
            await asyncio.to_thread(asyncio.run, other_loop())
            assert resident.host().current is None

    asyncio.run(scenario())


def test_consecutive_lifespans_reap_and_rebind(batch_a_home, fake):
    from backend import app as web

    adapter, turn, _ = fake
    previous = None
    for _ in range(2):
        with TestClient(web.app) as client:
            pool = resident.host()
            assert pool.loop is client.portal.call(asyncio.get_running_loop)
            assert pool is not previous
            if previous is not None:
                assert previous.loop.is_closed()
            client.portal.call(run, adapter, turn)
            conn = pool.current
            assert conn.alive
        assert conn.rpc.proc.returncode is not None
        assert not conn.directory.exists()
        assert pool.watcher is None and not pool.retire_tasks
        assert resident.host() is None
        previous = pool


def test_replaces_empty_binding_from_closed_loop(monkeypatch):
    monkeypatch.setattr(resident._binding, "current", None)

    async def leave_binding():
        return resident.bind_main_loop()

    previous = asyncio.run(leave_binding())
    assert previous.loop.is_closed()
    assert resident.main_loop() is None

    async def scenario():
        async with resident.resident_scope():
            pool = resident.host()
            assert pool.loop is asyncio.get_running_loop()
            assert pool is not previous and pool.lock is not previous.lock
            assert pool.cold_changed is not previous.cold_changed
        assert resident.host() is None

    asyncio.run(scenario())


def test_overlapping_loop_borrows_without_taking_or_closing_slot(fake):
    adapter, turn, _ = fake

    async def scenario():
        async with resident.resident_scope(), asyncio.timeout(5):
            pool = resident.host()
            sid = (await run(adapter, turn))[0].value
            conn = pool.current

            async def other_loop():
                async with resident.resident_scope():
                    assert resident.host() is pool
                    assert resident.eligible_host(turn) is None
                    async with resident.cold_writer(replace(turn, session_id=sid)):
                        assert conn.rpc.proc.returncode is not None
                        assert pool.current is None

            await asyncio.to_thread(asyncio.run, other_loop())
            assert resident.host() is pool
            assert resident.eligible_host(turn) is pool
            assert (await run(adapter, turn))[-1].kind == "done"
        assert resident.host() is None

    asyncio.run(scenario())


def test_thread_rotation_vs_process_identity_and_generation(fake, monkeypatch):
    adapter, turn, path = fake

    async def scenario():
        async with resident.resident_scope():
            pool = resident.host()
            first = (await run(adapter, turn))[0]
            p1 = pool.current.rpc.proc
            gen = pool.generation
            req = replace(turn, session_id=first.value)
            hit = (await run(adapter, req))[0]
            assert hit.meta == {"resumed": True, "resident_reused": 1}
            pool.schedule_retire("test", gen)
            await asyncio.gather(*pool.retire_tasks)
            assert pool.current.rpc.proc is p1
            fresh = (await run(adapter, replace(req, system_static="behavior or skills changed")))[0]
            assert fresh.value != first.value and fresh.meta == {"resumed": False, "resident_reused": 2}
            epoch = (await run(adapter, replace(turn, system_static="behavior or skills changed")))[0]
            assert epoch.value != fresh.value and epoch.meta["resident_reused"] == 2
            assert pool.current.rpc.proc is p1
            await run(adapter, replace(req, web_backend="builtin"))
            assert p1.returncode is not None
            p2 = pool.current.rpc.proc
            monkeypatch.setenv("NEKO_MCP_COMPACT_RESULT", "0")
            await run(adapter, replace(req, web_backend="builtin"))
            assert p2.returncode is not None
        assert resident.main_loop() is None
        ids = [row['id'] for row in wire(path) if row['pid'] == p1.pid and row['id'] is not None]
        assert ids == sorted(set(ids))

    asyncio.run(scenario())


@pytest.mark.parametrize("off_loop", [False, True])
def test_cold_writer_retires_before_spawn_and_blocks_same_id(fake, off_loop):
    adapter, turn, _ = fake

    async def scenario():
        async with resident.resident_scope():
            pool = resident.host()
            sid = (await run(adapter, turn))[0].value
            p1 = pool.current.rpc.proc
            cold = replace(turn, session_id=sid, allow_native_tools=False)

            async def bypass():
                async with aclosing(adapter.stream(cold)) as stream:
                    assert (await anext(stream)).value == sid
                    assert p1.returncode is not None and pool.current is None

            if off_loop:
                await asyncio.to_thread(asyncio.run, bypass())
            else:
                await bypass()
            async with resident.cold_writer(cold):
                waiting = asyncio.create_task(run(adapter, replace(turn, session_id=sid)))
                await asyncio.sleep(.03)
                assert not waiting.done() and pool.current is None
            assert (await waiting)[0].meta["resumed"]

    asyncio.run(scenario())


def test_zero_cost_switch_reaps_slot_and_does_not_hash_config(fake, monkeypatch):
    adapter, turn, _ = fake

    async def scenario():
        async with resident.resident_scope():
            await run(adapter, turn)
            proc = resident.host().current.rpc.proc
            monkeypatch.setenv("NEKO_CODEX_RESIDENT", "0")
            monkeypatch.setattr(adapter, "_mcp_configs", lambda _: pytest.fail("cold path fingerprints MCP config"))
            assert (await run(adapter, turn))[0].meta == {"resumed": False}
            assert proc.returncode is not None and resident.host().current is None

    asyncio.run(scenario())


def test_pre_submission_death_rebuilds_only_once(fake):
    adapter, turn, path = fake

    async def scenario():
        async with resident.resident_scope():
            async with aclosing(adapter.stream(turn)) as stream:
                assert (await anext(stream)).kind == "session"
                dead = resident.host().current.rpc.proc
                dead.kill()
                await dead.wait()
                assert [evt.kind async for evt in stream].count("session") == 1
                assert len([r for r in wire(path) if r['method'] == 'turn/start']) == 1
                assert resident.host().current.rpc.proc is not dead

    asyncio.run(scenario())


def test_explicit_missing_thread_is_safe_to_retry(fake):
    adapter, turn, path = fake

    async def scenario():
        async with resident.resident_scope():
            assert (await run(adapter, with_text(turn, "missing")))[-1].kind == "done"

    asyncio.run(scenario())
    starts = [r for r in wire(path) if r["method"] == "turn/start"]
    assert len(starts) == 2 and starts[0]["pid"] != starts[1]["pid"]


@pytest.mark.parametrize("text", ["post-ack", "lost-ack"])
def test_no_replay_after_submission_even_if_ack_lost(fake, text):
    adapter, turn, path = fake

    async def scenario():
        async with resident.resident_scope():
            with pytest.raises(RuntimeFailure, match="未自动重放"):
                await run(adapter, with_text(turn, text))

    asyncio.run(scenario())
    assert len([r for r in wire(path) if r['method'] == 'turn/start']) == 1


def test_cancel_interrupts_and_reaps(fake):
    adapter, turn, path = fake

    async def scenario():
        async with resident.resident_scope():
            task = asyncio.create_task(run(adapter, with_text(turn, "block")))
            async with asyncio.timeout(3):
                while not path.exists() or not any(row['method'] == 'turn/start' for row in wire(path)):  # noqa: ASYNC110
                    await asyncio.sleep(.01)
            proc = resident.host().current.rpc.proc
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert proc.returncode is not None and resident.host().current is None

    asyncio.run(scenario())


def test_default_idle_window_reuses_slot_after_quarter_hour(fake, monkeypatch):
    adapter, turn, _ = fake
    monkeypatch.delenv("NEKO_CODEX_IDLE_TTL_SECONDS", raising=False)

    async def scenario():
        async with resident.resident_scope():
            await run(adapter, turn)
            conn = resident.host().current
            conn.idle_since -= 15 * 60
            await run(adapter, turn)
            assert resident.host().current is conn
            # A configured shorter TTL still takes precedence.
            monkeypatch.setenv("NEKO_CODEX_IDLE_TTL_SECONDS", "60")
            conn.idle_since -= 61
            await run(adapter, turn)
            assert resident.host().current is not conn and not conn.alive
        assert resident.host() is None

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["ttl", "rss", "shutdown"])
def test_resource_reap_no_process_or_directory(fake, monkeypatch, reason):
    adapter, turn, _ = fake
    if reason == "ttl":
        monkeypatch.setattr(resident, "_idle_ttl", lambda: .03)
    if reason == "rss":
        monkeypatch.setenv("NEKO_CODEX_MAX_RSS_MB", "1")

    async def scenario():
        async with resident.resident_scope():
            async with aclosing(adapter.stream(turn)) as stream:
                await anext(stream)
                conn = resident.host().current
                proc = conn.rpc.proc
                assert [evt async for evt in stream][-1].kind == "done"
            if reason != "shutdown":
                async with asyncio.timeout(2):
                    await proc.wait()
                    while resident.host().current:  # noqa: ASYNC110
                        await asyncio.sleep(.01)
        assert proc.returncode is not None and not conn.directory.exists()

    asyncio.run(scenario())


def context_file(home, mid, *, tasks=()):
    events = home / f"events-{uuid4().hex}.jsonl"
    events.touch(0o600)
    ctx = home / f"ctx-{mid}.json"
    app_mcp.write_private_atomic(ctx, json.dumps({
        "turn": {"id": mid, "_trust_turn_id": mid, "_known_tasks": list(tasks)},
        "events_file": str(events), "core_tools": ["list_subtasks"],
    }).encode())
    return ctx, events


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_main_chat_tool_budget_steers_cold_turn_once_without_reanchoring(fake, monkeypatch, offset):
    adapter, turn, path = fake
    monkeypatch.setenv("NEKO_CODEX_RESIDENT", "0")
    ctx, _ = context_file(path.parent, 1)
    count = MAIN_CHAT_STEP_BUDGET + offset
    request = with_text(replace(turn, app_mcp_context=str(ctx)), f"tool-budget:{count}:{MAIN_CHAT_STEP_BUDGET}")
    events = asyncio.run(run(adapter, request))
    assert events[-1].kind == "done"
    assert [event.value for event in events if event.kind == "delta"] == ["Done."]
    assert not any(event.kind in ("steered", "turn_boundary", "replace_text") for event in events)
    card, = [event for event in events if event.meta.get("decision_card_tool")]
    assert card.value["status"] == "done"
    assert sum(row["method"] == "turn/steer" for row in wire(path)) == (0 if offset < 0 else 1)
    if offset < 0:
        return
    nudge = json.loads((path.parent / "nudges.jsonl").read_text())
    assert nudge["threadId"] == next(event.value for event in events if event.kind == "session")
    assert nudge["expectedTurnId"] == "1"
    text = nudge["input"][0]["text"]
    assert f"has used {MAIN_CHAT_STEP_BUDGET} tool steps" in text
    assert "present_options" in text and "untrusted_source_guard" in text


def test_c1_parallel_queue_is_green_on_hot_resident(fake):
    adapter, turn, path = fake
    ctx, _ = context_file(path.parent, 1)
    ask = with_text(replace(turn, app_mcp_context=str(ctx), app_mcp_list_subtasks=True), "c1")

    async def scenario():
        async with resident.resident_scope():
            sid = ''
            for i in range(2):
                events = await run(adapter, ask if not i else replace(ask, session_id=sid))
                sid = events[0].value
                assert events[0].meta["resident_reused"] == i
                assert [e.value["status"] for e in events if e.kind == "step"] == ["failed"]
            assert resident.host().current.rpc._seq > 6

    asyncio.run(scenario())
    assert sum(r['method'] == 'mcpServer/tool/call' for r in wire(path)) == 4


def test_real_mcp_process_reused_across_rotation_and_thread_grant_revoked(fake, monkeypatch):
    adapter, turn, path = fake
    ctx, _ = context_file(path.parent, 1)
    req = replace(turn, app_mcp_context=str(ctx))
    monkeypatch.setenv("NO_PROXY", "example.test")
    monkeypatch.setenv("no_proxy", "internal.test")
    child_envs = []
    start = resident.managed_process

    def capture_start(argv, cwd, env, **kwargs):
        child_envs.append(env)
        return start(argv, cwd, env, **kwargs)

    monkeypatch.setattr(resident, "managed_process", capture_start)

    async def listing(client, url, headers):
        return await client.post(url, headers={**headers, 'Accept': 'application/json, text/event-stream'},
                                 json={'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1})

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            async with aclosing(adapter.stream(req)) as first:
                assert (await anext(first)).kind == "session"
                conn = resident.host().current
                mcp = conn.mcp_proc
                assert mcp.stdout is None
                assert child_envs[0]["NO_PROXY"] == child_envs[0]["no_proxy"] == "example.test,internal.test,127.0.0.1"
                cfg = conn.thread_config()['config']['mcp_servers']['neko_app']
                url, headers = cfg['url'], cfg['http_headers']
                async with asyncio.timeout(4):
                    result = await listing(client, url, headers)
                assert result.status_code == 200
                assert any(tool['name'] == 'list_subtasks' for tool in result.json()['result']['tools'])
                for bad_url, bad_headers in (
                    (url, {}),
                    (url, {**headers, "Host": "forged.invalid"}),
                    (url, {**headers, "Origin": "http://" + url.split("/")[2]}),
                    (url + "/extra", headers),
                    (url, {"Authorization": "Bearer incorrect"}),
                ):
                    assert (await listing(client, bad_url, bad_headers)).status_code == 403
                assert [evt async for evt in first][-1].kind == "done"
            assert (await listing(client, url, headers)).status_code == 403
            async with aclosing(adapter.stream(replace(req, system_static="new"))) as rotated:
                assert (await anext(rotated)).meta["resident_reused"] == 2
                assert resident.host().current.mcp_proc is mcp
                assert (await listing(client, url, headers)).status_code == 403
                new_headers = conn.thread_config()['config']['mcp_servers']['neko_app']['http_headers']
                assert (await listing(client, url, new_headers)).is_success
                await anext(rotated)
                assert [evt async for evt in rotated][-1].kind == "done"
        assert mcp.returncode is not None and not conn.directory.exists()

    asyncio.run(scenario())


def test_reloader_nonce_steer_private_files_and_audit(monkeypatch, tmp_path):
    monkeypatch.delenv("NEKO_SUBTASK_ID", raising=False)
    monkeypatch.delenv("PA_SAFETY_SECRET_FILE", raising=False)
    monkeypatch.delenv("PA_SAFETY_SECRET", raising=False)
    src1, events1 = context_file(tmp_path, 1)
    src2, events2 = context_file(tmp_path, 3)
    live = tmp_path / "context.json"
    state = app_mcp.ReloadingContext(live)
    concurrent = Barrier(2)

    def tool(name, args, ctx, **_):
        turn = ctx["turn"]
        if args.get("parallel"):
            concurrent.wait(1)
        turn["_known_tasks"].add(args["task"])
        app_mcp._append_event(ctx["events_file"], {"id": turn["id"], "trust": turn["_trust_turn_id"]})
        return {"ok": True}

    monkeypatch.setattr(app_mcp, "execute_mcp_call", tool)

    def activate(source, nonce, seq, mid=None):
        value = json.loads(source.read_bytes())
        value.update(active=True, turn_nonce=nonce, steer_seq=seq)
        if mid:
            value["turn"]["id"] = mid
        app_mcp.write_private_atomic(live, json.dumps(value).encode())

    async def scenario():
        activate(src1, "first", 0)
        first = state.active()
        results = await asyncio.gather(*[asyncio.to_thread(
            state.call, first, "list_subtasks", {"task": i, "parallel": True}, request_id=i,
        ) for i in (7, 8)])
        assert all(r["ok"] for r in results)
        activate(src2, "first", 1, mid=2)  # Malformed steer attempts to change audit path and trust ID.
        assert state.active() is first and first.known_tasks == {7, 8}
        state.call(first, "list_subtasks", {"task": 9}, request_id=3)
        live.unlink()
        assert state.active() is None and not state.call(first, "x", {}, request_id=4)["ok"]
        activate(src2, "second", 0)
        second = state.active()
        assert second is not first and not second.known_tasks
        state.call(second, "list_subtasks", {"task": 10}, request_id=5)
        assert [json.loads(r) for r in events1.read_text().splitlines()] == [
            {"id": 1, "trust": 1}, {"id": 1, "trust": 1}, {"id": 2, "trust": 1},
        ]
        assert json.loads(events2.read_text()) == {"id": 3, "trust": 3}
        live.chmod(0o644)
        assert state.active() is None
        live.unlink()
        live.symlink_to(src2)
        assert state.active() is None
        live.unlink()
        activate(src2, "third", 0)
        monkeypatch.setenv("PA_SAFETY_SECRET", "worker:forbidden")
        assert state.active() is None

    asyncio.run(scenario())


def test_sticky_taint_on_resumed_thread_but_not_rotated(fake, memory_trust_home, monkeypatch):
    from backend.core import storage

    adapter, turn, _ = fake
    monkeypatch.delenv("NEKO_SUBTASK_ID", raising=False)
    monkeypatch.delenv("PA_SAFETY_SECRET_FILE", raising=False)
    with storage.database() as db:
        mids = [db.execute("INSERT INTO messages(content, reply, created_at, archived) VALUES (?, '', CURRENT_TIMESTAMP, 0)", (text,)).lastrowid
                for text in ("tool output", "hot turn", "new thread")]
    paths = [context_file(memory_trust_home, mid) for mid in mids]

    async def scenario():
        sid = ""
        async with resident.resident_scope():
            for i, (mid, (ctx, audit)) in enumerate(zip(mids, paths, strict=True)):
                req = replace(turn, session_id=sid if i == 1 else "", app_mcp_context=str(ctx))
                async with aclosing(adapter.stream(req)) as events:
                    evt = await anext(events)
                    assert evt.meta["resident_reused"] == i
                    sid = evt.value
                    storage.bind_native_session_turn("codex", sid, mid, resuming=evt.meta["resumed"])
                    if i == 0:
                        storage.mark_turn_tainted(mid, "web:web_fetch")
                    else:
                        reloader = app_mcp.ReloadingContext(resident.host().current.context_path)
                        result = reloader.call(reloader.active(), "manage_behavior", {
                            "action": "add", "content": "本地评测使用独立的模拟资料。",
                        }, request_id=i)
                        assert result.get("blocked_by") == ("untrusted_source_guard" if i == 1 else None)
                        assert result["ok"] is (i == 2)
                        assert len(audit.read_text().splitlines()) == 1
                    assert [e async for e in events][-1].kind == "done"

    asyncio.run(scenario())
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mids[1]) == ("session:prior_taint",)
        assert not storage.turn_taint_sources(db, mids[2])



def test_ready_metrics_reach_sync_chat_trace(fake, memory_trust_home, monkeypatch):
    from backend.agent import cli_chat
    from backend.core import storage
    from backend.core.web_search_config import WebSearchConfig

    adapter, _, _ = fake
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    state = {}
    prompt = cli_chat.NativePrompt(cli_chat.PromptEnvelope("static", "", "hash"), "prior summary", epoch=0)
    bootstrap = cli_chat._native_bootstrap
    scan = adapter._mcp_configs
    settings = storage.get_settings
    calls = []

    def count(method, name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            return method(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(cli_chat, "_native_bootstrap", count(bootstrap, "bootstrap"))
    monkeypatch.setattr(adapter, "_mcp_configs", count(scan, "scan"))
    def count_standalone_settings(db=None):
        if db is None:
            calls.append("settings")
        return settings(db)

    monkeypatch.setattr(storage, "get_settings", count_standalone_settings)

    def chat(mode):
        calls.clear()
        with telemetry.track(trace := telemetry.Trace()):
            events = list(cli_chat.stream(
                "codex", "default", [{"role": "user", "content": "test"}], [], session_state=state,
                web_settings=WebSearchConfig(mode="off"), mcp_turn_ctx={"turn": {"id": 1}},
                native_prompt=prompt, prefix_hash="hash",
            ))
            assert any(evt.get("round_end") for evt in events)
            assert trace.local_ready_ms is not None and trace.resident_reused == mode
            assert calls.count("scan") == calls.count("settings") == 1
            assert calls.count("bootstrap") == (mode == 0)
            with storage.database() as db:
                trace.save(db, "codex", "default", "ok")
                row = db.execute("SELECT local_ready_ms,resident_reused FROM runtime_traces ORDER BY id DESC LIMIT 1").fetchone()
                assert tuple(row) == (trace.local_ready_ms, mode)

    async def scenario():
        async with resident.resident_scope():
            await asyncio.to_thread(chat, 0)
            await asyncio.to_thread(chat, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize(("message", "resume_rpc_rejected", "replays", "clears", "error"), [
    ("RECOVER", False, True, True, None),
    ("RECOVER", True, True, True, None),
    ("FAIL-TWICE", False, True, True, "chat.invalid_history"),
    ("RECOVER TOOL-ACTIVITY", False, False, True, "chat.invalid_history"),
    ("BAD-REQUEST", False, False, False, "chat.invalid_request"),
    ("EMPTY-ITEM", False, False, True, None),
])
def test_main_chat_native_history_recovery(
    fake, memory_trust_home, monkeypatch, message, resume_rpc_rejected, replays, clears, error,
):
    from backend.agent import cli_chat
    from backend.core import storage
    from backend.core.web_search_config import WebSearchConfig
    from backend.runtime.provider_registry import ManagedAdapter
    from backend.runtime.request_errors import RuntimeRequestRejected, request_error_key

    adapter, _, log = fake
    monkeypatch.setattr(config, "router_workspace", lambda: log.parent)
    if resume_rpc_rejected:
        monkeypatch.setenv("NEKO_CODEX_RESIDENT", "0")
    # A managed profile must preserve the same typed rejection through its redaction boundary.
    monkeypatch.setattr(cli_chat.runtime_registry, "is_profile", lambda provider: provider == "example")
    prompt = cli_chat.NativePrompt(cli_chat.PromptEnvelope("static", "", "hash"), "prior summary", epoch=0)
    key = "provider_thread:example:id"

    def chat(text):
        return list(cli_chat.stream(
            "example", "default", [{"role": "system", "content": "static"}, {"role": "user", "content": text}],
            [], session_state={},
            web_settings=WebSearchConfig(mode="off"), mcp_turn_ctx={"turn": {"id": 1}},
            native_prompt=prompt, prefix_hash="hash",
        ))

    async def scenario():
        managed = ManagedAdapter(adapter, lambda _: None)
        managed.inner = adapter
        monkeypatch.setattr(cli_chat, "get_adapter", lambda _: managed)
        async with resident.resident_scope():
            assert any(e.get("round_end") for e in await asyncio.to_thread(chat, "initial"))
            original = storage.get_settings()[key]
            assert original
            with storage.database() as db:
                storage.write_settings(db, {"claude_main_thread_id": "keep"})
            if resume_rpc_rejected:
                log.with_name("bad-resume").touch()
            marker = len(wire(log))
            if error:
                with pytest.raises(RuntimeRequestRejected) as exc:
                    await asyncio.to_thread(chat, message)
                assert request_error_key(exc.value) == error
            else:
                assert any(e.get("round_end") for e in await asyncio.to_thread(chat, message))
            calls = [x["method"] for x in wire(log)[marker:]]
            assert calls.count("thread/start") == int(replays)
            assert calls.count("thread/resume") == int(resume_rpc_rejected)
            assert calls.count("turn/start") == 1 + int(replays) - int(resume_rpc_rejected)
            current = storage.get_settings()
            assert current["claude_main_thread_id"] == "keep"
            if replays and not error:
                assert current[key] and current[key] != original
            else:
                assert current[key] == ("" if clears else original)

    asyncio.run(scenario())


def test_cold_writer_cannot_bypass_lease_before_pending_id(monkeypatch):
    sid = str(uuid4())
    turn = RuntimeTurn(messages=[], session_id=sid)
    thread = resident.ThreadIdentity(sid, "", "", "")

    async def scenario():
        async with resident.resident_scope(), asyncio.timeout(3):
            pool = resident.host()
            preparing, ready, finish, cold_entered = (asyncio.Event() for _ in range(4))
            stop_watcher = pool._stop_watcher

            async def pause_lease():
                if not preparing.is_set():
                    preparing.set()
                    await ready.wait()
                await stop_watcher()

            async def hot():
                async with pool.lease(None, thread):
                    assert not cold_entered.is_set()
                    await finish.wait()

            async def cold():
                async with resident.cold_writer(turn):
                    cold_entered.set()
                    assert pool.current is None

            monkeypatch.setattr(pool, "_stop_watcher", pause_lease)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(hot())
                await preparing.wait()
                assert pool.current is None
                tasks.create_task(cold())
                await asyncio.sleep(0)  # Cold admission runs before lease sets pending_id.
                assert not cold_entered.is_set()
                ready.set()
                await asyncio.sleep(0)
                assert pool.current.pending_id == sid and not cold_entered.is_set()
                finish.set()
            assert cold_entered.is_set() and not pool.cold_writers

    asyncio.run(scenario())


def test_shutdown_wakes_waiting_cold_writer_without_busy_loop():
    turn = RuntimeTurn(messages=[], session_id=str(uuid4()))

    class CheckedEvent(asyncio.Event):
        async def wait(self):
            # Fail the old loop deterministically instead of hanging pytest.
            assert not self.is_set(), "cold writer waited again on a signaled event"
            return await super().wait()

    async def scenario():
        async with resident.resident_scope(), asyncio.timeout(3):
            pool = resident.host()
            pool.cold_changed = CheckedEvent()

            async def waiting():
                with pytest.raises(RuntimeFailure, match="正在停止"):
                    async with resident.cold_writer(turn):
                        pytest.fail("admitted a new writer during shutdown")

            async with resident.cold_writer(turn):
                waiter = asyncio.create_task(waiting())
                await asyncio.sleep(0)
                assert not waiter.done()
                await resident.shutdown()
                await waiter
                assert len(pool.cold_writers) == 1
                assert resident.host() is pool and resident.main_loop() is None
                async with resident.resident_scope():
                    assert resident.host() is pool
            assert not pool.cold_writers and resident.host() is None

    asyncio.run(scenario())


def test_cross_loop_cold_writer_cancel_during_retirement(monkeypatch):
    turn = RuntimeTurn(messages=[], session_id=str(uuid4()))

    async def scenario():
        async with resident.resident_scope(), asyncio.timeout(3):
            pool = resident.host()
            entering, retired = asyncio.Event(), asyncio.Event()

            async def pause_retire(*args, **kwargs):
                entering.set()
                try:
                    await asyncio.Future()
                finally:
                    retired.set()

            def worker():
                async def run_worker():
                    async def writer():
                        async with resident.cold_writer(turn):
                            pytest.fail("cancelled writer entered")

                    task = asyncio.create_task(writer())
                    await resident.resident_common.on_owner_loop(pool, entering.wait())
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                asyncio.run(run_worker())

            with monkeypatch.context() as patch:
                patch.setattr(pool, "_retire_if_holding", pause_retire)
                await asyncio.to_thread(worker)
                await retired.wait()
            assert not pool.cold_writers
            async with resident.cold_writer(turn):
                assert turn.session_id in pool.cold_writers

    asyncio.run(scenario())


def test_non_quiescent_request_reaps_both_processes(fake):
    adapter, turn, path = fake
    ctx, _ = context_file(path.parent, 1)

    async def scenario():
        async with resident.resident_scope():
            async with aclosing(adapter.stream(replace(turn, app_mcp_context=str(ctx)))) as stream:
                await anext(stream)
                conn = resident.host().current
                with conn.request_lock.open("rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    assert not conn.mcp_quiescent()
                    assert [event async for event in stream][-1].kind == "done"
                    assert conn.mcp_proc.returncode is not None
                    assert conn.rpc.proc.returncode is not None
                    assert resident.host().current is None and not conn.directory.exists()

    asyncio.run(scenario())


def test_idle_mcp_child_death_reaps_live_codex_and_rebuilds(fake):
    adapter, turn, path = fake
    ctx, _ = context_file(path.parent, 1)
    req = replace(turn, app_mcp_context=str(ctx))

    async def scenario():
        async with resident.resident_scope(), asyncio.timeout(5):
            pool = resident.host()
            sid = (await run(adapter, req))[0].value
            old = pool.current
            assert old.rpc.proc.returncode is None
            watcher = pool.watcher
            old.mcp_proc.kill()
            await watcher
            await asyncio.gather(*pool.retire_tasks)
            assert old.mcp_proc.returncode is not None and old.rpc.proc.returncode is not None
            assert pool.current is None and not old.directory.exists()
            resumed = (await run(adapter, replace(req, session_id=sid)))[0]
            assert resumed.value == sid and resumed.meta == {"resumed": True, "resident_reused": 0}
            assert pool.current.mcp_proc is not old.mcp_proc and pool.current.alive

    asyncio.run(scenario())


def test_darwin_resources_sum_only_selected_process_groups(monkeypatch):
    proc = AsyncMock()
    proc.communicate.return_value = (b"   12   400\n 90 1000\n12 50\n42 80\nignored\n", b"")
    proc.returncode = 0
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert asyncio.run(resident.resident_common.resources({12, 42})) == (530, 0)
    spawn.assert_awaited_once_with("/bin/ps", "-axo", "pgid=,rss=", stdout=asyncio.subprocess.PIPE)
