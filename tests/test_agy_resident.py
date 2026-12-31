"""End-to-end ACP stdio fixture against the real Phase 4A HTTP MCP child."""

import asyncio
import json
import os
import sys
from contextlib import aclosing
from dataclasses import replace

import httpx
import pytest

from backend.agent import cli_chat
from backend.core import config, storage, telemetry
from backend.core.web_search_config import WebSearchConfig
from backend.runtime import app_mcp
from backend.runtime.adapters import agy_resident as resident
from backend.runtime.adapters import resident_common as common
from backend.runtime.adapters.agy import AgyAdapter
from backend.runtime.adapters.base import (
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
    RuntimeTurn,
)


@pytest.fixture
def fake(monkeypatch, tmp_path, memory_trust_home):
    script = tmp_path / "agy"
    log = tmp_path / "wire.jsonl"
    release = tmp_path / "release"
    script.write_text(f"#!{sys.executable}\nLOG = {str(log)!r}\nRELEASE = {str(release)!r}\n" + '''
import json, os, pathlib, sys, time, urllib.error, urllib.request, uuid

def record(kind, **fields):
    with open(LOG, 'a') as file:
        print(json.dumps({'kind': kind, 'pid': os.getpid(), **fields}), file=file)

def send(**fields):
    print(json.dumps(dict(jsonrpc='2.0', **fields)), flush=True)

def update(sid, kind, **fields):
    send(method='session/update', params={'sessionId':sid, 'update':{'sessionUpdate':kind, **fields}})

def text(sid, value):
    update(sid, 'agent_message_chunk', content={'type':'text', 'text':value})

def http(server, method, params=None):
    headers = {row['name']:row['value'] for row in server['headers']}
    headers |= {'Accept':'application/json, text/event-stream', 'Content-Type':'application/json'}
    data = json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params or {}}).encode()
    req = urllib.request.Request(server['url'], data, headers)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with op.open(req, timeout=4) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {}

record('start', argv=sys.argv[1:])
if 'acp' not in sys.argv:
    print(json.dumps({'event':'result','result':{'response':'legacy'}}), flush=True)
    sys.exit(0)

sid, server, previous = '', None, None
for raw in sys.stdin:
    msg = json.loads(raw)
    method, params = msg['method'], msg['params']
    record(method, params=params)
    result = {}
    if method == 'initialize':
        result = {'protocolVersion':1, 'agentCapabilities':{
            'sessionCapabilities':{'resume':{}, 'close':{}}, 'mcpCapabilities':{'http':True},
            'promptCapabilities':{'image':True}, '_meta':{'antigravity':{'systemPrompt':{'append':True}}},
        }}
    if method in ('session/new', 'session/resume'):
        assert not sid, 'ACP session was not closed before selection'
        server = next(iter(params['mcpServers']), None)
        if server:
            status, result = http(server, 'tools/list')
            record('discover', status=status, names=[t['name'] for t in result['result']['tools']])
            status, result = http(server, 'tools/call', {'name':'search_tools','arguments':{'query':'help'}})
            record('discover_call', status=status, result=result)
            if previous:
                record('stale', status=http(previous, 'tools/list')[0])
        sid = params.get('sessionId') or str(uuid.uuid4())
        if sid == 'missing':
            send(id=msg['id'], error={'code':-32002,'message':'not found'})
            continue
        if method == 'session/resume':
            text(sid, 'replayed history')
        result = {'sessionId': 'ambiguous' if sid == 'wrong-resume' else sid,
                  'modes':{'currentModeId':'plan'}, 'configOptions':[
            {'id':'thought_level','currentValue':'low','options':[{'value':'low'},{'value':'high'}]},
        ]}
    if method == 'session/set_mode' and pathlib.Path(RELEASE).exists():
        send(id=msg['id'], error={'code':-32602,'message':'simulated sensitive diagnostics'})
        continue
    if method == 'session/close':
        assert sid == params['sessionId']
        if server:
            record('close_http', status=http(server, 'tools/list')[0])
        previous, sid = server, ''
    if method == 'session/prompt':
        if params['prompt'][0]['text'] == 'lost-ack':
            os._exit(9)
        if server:
            prefix = 'mcp_' + server['name'] + '_3453415b_'
            old = 'mcp_' + previous['name'] + '_3453415b_' if previous else 'mcp_stale_3453415b_'
            options = [{'optionId':'always','kind':'allow_always'}, {'optionId':'allow','kind':'allow_once'},
                       {'optionId':'deny','kind':'reject_once'}]
            for i, (target, title, choices) in enumerate([
                (sid,prefix+'search_tools', options), (sid,prefix+'list_subtasks', options),
                (sid,'mcp_external_search_tools', options), ('stale',prefix+'search_tools', options),
                (sid,'run_command', options), (sid,'search_tools', options),
                (sid,'Use '+prefix+'search_tools', options), (sid,prefix+'search_tools', options[:1]),
                (sid,old+'search_tools', options),
            ]):
                send(id=i+100,method='session/request_permission', params={
                    'sessionId':target, 'toolCall':{'name':title, 'kind':'other', 'title':'Run '+prefix+'search_tools'},
                    'options':choices,
                })
                record('permission', outcome=json.loads(sys.stdin.readline())['result']['outcome'])
        text('wrong-session', 'wrong session')
        text(sid, 'first ')
        prompt = params['prompt'][0]['text']
        if prompt.startswith('burst'):
            for i in range(257 if prompt == 'burst-mode' else 640):
                text(sid, f'chunk-{i}')
        if prompt == 'burst-mode':
            update(sid, 'current_mode_update', currentModeId='auto')
        if prompt in ('stall', 'burst-idle'):
            while not pathlib.Path(RELEASE).exists():
                time.sleep(.01)
        text(sid, 'second')
        update(sid,'usage_update',used=42)
        result = {'stopReason':'end_turn', 'usage':{'inputTokens':3,'outputTokens':2}}
    send(id=msg['id'], result=result)
''')
    script.chmod(0o700)
    monkeypatch.setattr(config, "AGY_BIN", str(script))
    monkeypatch.setattr(telemetry, "record_event", lambda *args: None)
    monkeypatch.delenv("NEKO_SUBTASK_ID", raising=False)
    monkeypatch.setenv("NEKO_AGY_RESIDENT", "1")
    ctx = tmp_path / "context.json"
    app_mcp.write_private_atomic(ctx, json.dumps({
        "turn": {"id": 11}, "core_tools": ["search_tools", "list_subtasks"], "blocked_tools": ["list_subtasks"],
    }).encode())
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "hello"}], system_static="Rules for `neko_app`",
        main_session=True, allow_native_tools=True, sandbox="read-only", workdir=str(tmp_path),
        app_mcp_context=str(ctx), fallback_prompt="full history", timeout=15,
    )
    return AgyAdapter(), turn, log, release


def records(log, kind):
    return [row for line in log.read_text().splitlines() if (row := json.loads(line))["kind"] == kind]


async def drain(adapter, turn):
    return [e async for e in adapter.stream(turn)]


async def listing(client, url, headers):
    return (await client.post(url, headers={**headers, "Accept": "application/json, text/event-stream"},
                              json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).status_code


def assert_reaped(conn):
    assert not conn.directory.exists()
    for proc in filter(None, conn.processes):
        assert proc.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(proc.pid, 0)


def test_rotation_modes_permission_gate_and_session_switch(fake):
    adapter, turn, log, _ = fake

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            sid = ""
            previous = []
            for requested in ("new", "resume", "switch"):
                turn_req = replace(turn, session_id=sid if requested != "new" else "",
                                   system_static=f"{requested} `neko_app`")
                async with aclosing(adapter.stream(turn_req)) as events:
                    session = await anext(events)
                    assert session.kind == "session"
                    assert session.meta["resumed"] == (requested != "new")
                    sid = session.value
                    conn = resident.host().current
                    if requested == "new":
                        first_conn = conn
                    assert conn is first_conn
                    assert await listing(client, conn.url, conn.headers) == 200
                    for headers in previous:
                        assert await listing(client, conn.url, headers) == 403
                    previous.append(conn.headers)
                    tail = [e async for e in events]
                assert [e.value for e in tail if e.kind == "delta"] == ["first ", "second"]
                assert {e.meta.get("context_tokens") for e in tail if e.kind == "usage"} == {42, 3}
                assert tail[-1].kind == "done"
                assert await listing(client, conn.url, previous[-1]) == 403
                if requested == "resume":
                    sid = "different-session"
            assert len(records(log, "start")) == 1
            assert [r["status"] for r in records(log, "close_http")] == [403] * 3
            assert [r["status"] for r in records(log, "stale")] == [403] * 2
            assert all(r["names"] == ["search_tools", "invoke_app_tool"] for r in records(log, "discover"))
            assert all("当前没有运行中的主会话轮次" in str(r["result"]) for r in records(log, "discover_call"))
            wire = [json.loads(line) for line in log.read_text().splitlines()]
            assert [r["kind"] for r in wire if r["kind"] in {
                "session/new", "session/resume", "session/set_mode", "session/prompt", "session/close",
            }] == ["session/new", "session/set_mode", "session/prompt", "session/close"] + [
                "session/resume", "session/set_mode", "session/prompt", "session/close",
            ] * 2
            assert all(r["params"]["modeId"] == "plan" for r in records(log, "session/set_mode"))
            mounts = records(log, "session/new") + records(log, "session/resume")
            names = set()
            for request, record in zip(("new", "resume", "switch"), mounts, strict=True):
                params = record["params"]
                name = params["mcpServers"][0]["name"]
                names.add(name)
                assert params["_meta"]["antigravity"] == {
                    "systemPrompt": {"append": f"{request} `{name}`"},
                    "disableBuiltInTools": True, "eagerMcpServers": [name],
                }
            assert len(names) == 3
            assert [r["params"]["prompt"][0]["text"] for r in records(log, "session/prompt")] == [
                "full history", "hello", "hello",
            ]
            assert [r["outcome"].get("optionId") for r in records(log, "permission")] == [
                "allow", "deny", "deny", "deny", "deny", "deny", "deny", None, "deny",
            ] * 3
        assert_reaped(first_conn)

    asyncio.run(scenario())


@pytest.mark.parametrize("exit_kind", ["cancel", "generator_close", "finish", "invalidate"])
def test_streams_before_result_then_revokes_before_teardown(fake, exit_kind):
    adapter, turn, _, release = fake

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            statuses = []
            cancel = asyncio.Event()
            request = replace(turn, fallback_prompt="stall")
            async with aclosing(adapter.stream(request, cancel)) as events:
                assert (await anext(events)).kind == "session"
                conn = resident.host().current
                url, headers = conn.url, conn.headers

                async def check_before_teardown():
                    statuses.append(await listing(client, url, headers))

                # Check real HTTP while still listening: a process exit alone
                # would only cause connection refusal, not authorize/reject.
                conn.stack.push_async_callback(check_before_teardown)
                assert (await asyncio.wait_for(anext(events), 5)).value == "first "
                assert await listing(client, url, headers) == 200
                if exit_kind == "cancel":
                    cancel.set()
                    with pytest.raises(asyncio.CancelledError):
                        await anext(events)
                elif exit_kind in {"finish", "invalidate"}:
                    if exit_kind == "invalidate":
                        resident.retire_main_session()
                        await asyncio.sleep(0)
                        assert await listing(client, url, headers) == 403
                    release.touch()
                    assert [e.value async for e in events if e.kind == "delta"] == ["second"]
                    if exit_kind == "finish":
                        assert await listing(client, url, headers) == 403
                        async with common.main_slot("claude"):
                            assert resident.host().current is None
            assert statuses == [403]
            assert_reaped(conn)

    asyncio.run(scenario())


@pytest.mark.parametrize("exit_kind", ["finish", "cancel", "close", "timeout", "idle", "mode"])
def test_full_notification_queue_backpressures_and_releases(fake, monkeypatch, exit_kind):
    adapter, turn, log, _ = fake

    async def scenario():
        blocked = asyncio.Event()
        put = asyncio.Queue.put

        async def observe_put(queue, update):
            if queue.maxsize == 256 and queue.full():
                blocked.set()
            await put(queue, update)

        monkeypatch.setattr(asyncio.Queue, "put", observe_put)

        # Keep startup out of the deadline race; expire the real turn timer
        # only once the producer is provably blocked on put().
        deadline = turn.timeout_context()
        monkeypatch.setattr(RuntimeTurn, "timeout_context", lambda _: deadline)
        prompt = {"mode": "burst-mode", "idle": "burst-idle"}.get(exit_kind, "burst")
        request = replace(turn, fallback_prompt=prompt, idle_timeout=1 if exit_kind == "idle" else None)
        cancel = asyncio.Event()
        statuses = []

        async with httpx.AsyncClient(trust_env=False) as client, resident.resident_scope():
            async def consume():
                async with aclosing(adapter.stream(request, cancel)) as events:
                    assert (await anext(events)).kind == "session"
                    conn = resident.host().current
                    url, headers = conn.url, conn.headers
                    revoked = asyncio.Event()
                    revoke = conn.revoke

                    def observe_revoke():
                        revoke()
                        revoked.set()

                    monkeypatch.setattr(conn, "revoke", observe_revoke)

                    async def check_before_teardown():
                        statuses.append(await listing(client, url, headers))

                    async def wait_for_revoke():
                        await revoked.wait()
                        assert await listing(client, url, headers) == 403

                    conn.stack.push_async_callback(check_before_teardown)
                    assert (await anext(events)).value == "first "
                    await blocked.wait()
                    assert await listing(client, url, headers) == 200
                    if exit_kind == "finish":
                        tail = [event async for event in events]
                        assert [e.value for e in tail if e.kind == "delta"] == [
                            *(f"chunk-{i}" for i in range(640)), "second",
                        ]
                        assert tail[-1].kind == "done"
                        assert resident.host().current is conn
                        assert await listing(client, url, headers) == 403
                    elif exit_kind == "cancel":
                        cancel.set()
                        await wait_for_revoke()  # No downstream reads to free the queue.
                        with pytest.raises(asyncio.CancelledError):
                            await anext(events)
                    elif exit_kind == "timeout":
                        deadline.reschedule(asyncio.get_running_loop().time())
                        with pytest.raises(asyncio.CancelledError):
                            # The timeout fires in the consumer (e.g. a blocked
                            # bridge emit), not inside the generator's next read.
                            await asyncio.Future()
                        assert deadline.expired()
                    elif exit_kind == "mode":
                        # Free exactly one slot so stdout reaches the mode
                        # update with the queue full again.
                        assert (await anext(events)).value == "chunk-0"
                        await wait_for_revoke()
                        with pytest.raises(RuntimeIndeterminateTurn, match="未自动重试"):
                            await anext(events)
                    elif exit_kind == "idle":
                        with pytest.raises(RuntimeIdleTimeout, match="已撤销授权"):
                            async for _ in events:
                                pass
                return conn

            conn = await asyncio.wait_for(consume(), 10)
            if exit_kind == "finish":
                assert [r["status"] for r in records(log, "close_http")] == [403]
            else:
                assert resident.host().current is None
                assert records(log, "session/close") == []
        assert statuses == [403]
        assert_reaped(conn)

    asyncio.run(scenario())


@pytest.mark.slow
def test_missing_resume_rebuild_and_lost_ack_not_replayed(fake):
    adapter, turn, log, _ = fake

    async def scenario():
        async with resident.resident_scope():
            events = await drain(adapter, replace(turn, session_id="missing"))
            assert events[0].meta["resumed"] is False
            assert len(records(log, "start")) == 2
            assert [r["params"]["prompt"][0]["text"] for r in records(log, "session/prompt")] == ["full history"]
            conn = resident.host().current
            with pytest.raises(RuntimeFailure, match="无法恢复"):
                await drain(adapter, replace(turn, session_id="missing", require_session=True))
            assert_reaped(conn)
            crash = replace(turn, fallback_prompt="lost-ack")
            with pytest.raises(RuntimeIndeterminateTurn, match="未自动重试"):
                await drain(adapter, crash)
            assert resident.host().current is None
            assert [r["params"]["prompt"][0]["text"] for r in records(log, "session/prompt")] == ["full history", "lost-ack"]
            events = await drain(adapter, replace(turn, session_id=events[0].value))
            assert events[0].meta["resumed"] is True
            assert len(records(log, "start")) == 4
            with pytest.raises(RuntimeFailure, match="不同的会话编号"):
                await drain(adapter, replace(turn, session_id="wrong-resume"))
            assert len(records(log, "session/prompt")) == 3
            assert resident.host().current is None

    asyncio.run(scenario())


def test_plan_failure_revokes_before_prompt_then_applies_model_and_effort(fake):
    adapter, turn, log, fail_mode = fake

    async def scenario():
        async with resident.resident_scope():
            fail_mode.touch()
            with pytest.raises(RuntimeFailure, match="会话未就绪") as err:
                await drain(adapter, turn)
            assert "sensitive diagnostics" not in str(err.value)
            assert records(log, "session/prompt") == []
            assert resident.host().current is None
            fail_mode.unlink()
            await drain(adapter, replace(turn, model="chosen-model", effort="high"))
            assert records(log, "session/set_model")[-1]["params"]["modelId"] == "chosen-model"
            assert records(log, "session/set_config_option")[-1]["params"]["value"] == "high"

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy_reason", ["rollback", "memory_retry"])
def test_cli_chat_persists_resume_live_stream_and_clears_on_legacy(fake, monkeypatch, tmp_path, legacy_reason):
    _, _, log, _ = fake
    monkeypatch.setattr(config, "router_workspace", lambda: tmp_path)

    def run(text, *, memory_retry=False):
        return list(cli_chat.stream(
            "agy", "default", [{"role": "system", "content": "Static"}, {"role":"user", "content":text}], [],
            prefix_hash="prefix",
            mcp_turn_ctx=None if memory_retry else {"turn": {"id": 11}, "core_tools": ["search_tools"]},
            web_settings=WebSearchConfig(mode="auto"), memory_retry=memory_retry,
        ))

    async def scenario():
        async with resident.resident_scope():
            rows = await asyncio.to_thread(run, "first user")
            assert [r["delta"] for r in rows if r.get("live")] == ["first ", "second"]
            assert rows[-1]["round_end"]["content"] == "first second"
            assert storage.get_settings()["agy_main_thread_id"]
            await asyncio.to_thread(run, "second user")
            assert len(records(log, "session/resume")) == 1
            conn = resident.host().current
            if legacy_reason == "rollback":
                monkeypatch.setenv("NEKO_AGY_RESIDENT", "0")
            rows = await asyncio.to_thread(run, "third user", memory_retry=legacy_reason == "memory_retry")
            assert [r["delta"] for r in rows if "delta" in r] == ["legacy"]
            assert storage.get_settings()["agy_main_thread_id"] == ""
            assert "--output-format" in records(log, "start")[-1]["argv"]
            assert len(records(log, "session/prompt")) == 2
            # Invalidation is asynchronous on the owner loop for memory retry.
            async with asyncio.timeout(5), resident.host().lock:
                assert resident.host().current is None
            assert_reaped(conn)
            if legacy_reason == "memory_retry":
                await asyncio.to_thread(run, "fourth user")
                assert len(records(log, "session/resume")) == 1
                assert len(records(log, "session/new")) == 2

    asyncio.run(scenario())
