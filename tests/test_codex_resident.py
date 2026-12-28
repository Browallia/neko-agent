"""Test the real lifecycle and wire protocol; only the model CLI is simulated."""

import asyncio
import json
import sys
import textwrap
from contextlib import aclosing
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import httpx
import pytest

from backend.core import config, telemetry
from backend.runtime import app_mcp
from backend.runtime.adapters import codex_resident as resident
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.codex import CodexAppServerAdapter


@pytest.fixture
def fake(monkeypatch, tmp_path):
    script = tmp_path / "codex-fake"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''
        import json, os, sys, uuid
        sid = ''
        turn = ''
        seq = 0
        calls = 0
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
                result = {'thread': {'id': sid}}
            elif method == 'thread/resume':
                sid = msg['params']['threadId']
                result = {'thread': {'id': sid}}
            elif method == 'turn/start':
                text = msg['params']['input'][0]['text']
                seq += 1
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
                if text == 'block':
                    continue
                if text == 'c1':
                    tool('call-1')
                else:
                    finish()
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


def test_real_mcp_process_reused_across_rotation_and_thread_grant_revoked(fake):
    adapter, turn, path = fake
    ctx, _ = context_file(path.parent, 1)
    req = replace(turn, app_mcp_context=str(ctx))

    async def listing(client, url, headers):
        return await client.post(url, headers={**headers, 'Accept': 'application/json, text/event-stream'},
                                 json={'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1})

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            async with aclosing(adapter.stream(req)) as first:
                assert (await anext(first)).kind == "session"
                conn = resident.host().current
                mcp = conn.mcp_proc
                cfg = conn.thread_config()['config']['mcp_servers']['neko_app']
                url, headers = cfg['url'], cfg['http_headers']
                async with asyncio.timeout(4):
                    result = await listing(client, url, headers)
                assert result.status_code == 200
                assert any(tool['name'] == 'list_subtasks' for tool in result.json()['result']['tools'])
                assert (await listing(client, url, {})).status_code == 403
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

    def chat(mode):
        with telemetry.track(trace := telemetry.Trace()):
            events = list(cli_chat.stream(
                "codex", "default", [{"role": "user", "content": "test"}], [], session_state=state,
                web_settings=WebSearchConfig(mode="off"), mcp_turn_ctx={"turn": {"id": 1}},
            ))
            assert any(evt.get("round_end") for evt in events)
            assert trace.local_ready_ms is not None and trace.resident_reused == mode
            with storage.database() as db:
                trace.save(db, "codex", "default", "ok")
                row = db.execute("SELECT local_ready_ms,resident_reused FROM runtime_traces ORDER BY id DESC LIMIT 1").fetchone()
                assert tuple(row) == (trace.local_ready_ms, mode)

    async def scenario():
        async with resident.resident_scope():
            await asyncio.to_thread(chat, 0)
            await asyncio.to_thread(chat, 1)

    asyncio.run(scenario())
