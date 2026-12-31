"""Claude SDK stream-json slot, with a fake CLI and a real host HTTP MCP child."""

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
from backend.runtime import app_mcp, web_routing
from backend.runtime.adapters import claude_resident as resident
from backend.runtime.adapters import resident_common
from backend.runtime.adapters.base import (
    RuntimeFailure,
    RuntimeIdleTimeout,
    RuntimeIndeterminateTurn,
    RuntimeTurn,
)
from backend.runtime.adapters.claude import ClaudeBareAdapter


@pytest.fixture
def fake(monkeypatch, tmp_path, memory_trust_home):
    script = tmp_path / "claude"
    log = tmp_path / "invocations.jsonl"
    script.write_text(f"#!{sys.executable}\nLOG = {str(log)!r}\n" + '''
import json, os, sys, uuid

def send(**message):
    print(json.dumps(message), flush=True)

def record(**record):
    with open(LOG, "a") as f:
        print(json.dumps(dict(pid=os.getpid(), **record)), file=f)

args = sys.argv[1:]
sid = next((args[args.index(flag)+1] for flag in ('--resume', '--session-id') if flag in args), None)
sid = sid or str(uuid.uuid4())
model = args[args.index('--model') + 1] if '--model' in args else ''
record(kind='start', argv=args)
servers = {}
first = True
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg['type'] == 'control_request':
        req = msg['request']
        name = req['subtype']
        record(kind=name)
        response, subtype = {}, 'success'
        if name == 'mcp_set_servers':
            if model == 'unsupported':
                subtype = 'error'
            servers = req['servers']
            response = {'errors': {}}
        if name == 'mcp_status':
            response = {'mcpServers': [{'name': k, 'status': 'connected'} for k in servers]}
        send(type='control_response', response={'request_id': msg['request_id'],
                                              'subtype': subtype, 'response': response})
        continue
    text = msg['message']['content']
    record(kind='user', text=text, sid=sid, servers=servers)
    if text == 'lost-ack':
        os._exit(9)
    if text == 'terminal-error':
        send(type='result', subtype='error', session_id=sid, is_error=True, errors=['provider error'])
        continue
    native_web = '--disallowedTools' not in args
    if first:
        tools = [] if text == 'search-unavailable' and native_web else ['WebSearch']
        send(type='system', subtype='init', session_id=sid, tools=tools)
    first = False
    if text == 'stall':
        continue
    if text == 'search-rejected' and native_web:
        send(type='result', subtype='error', session_id=sid, is_error=True, errors=['WebSearch unsupported'])
        continue
    if 'REPLAY-TOOL:' in text:
        name = text.split('REPLAY-TOOL:', 1)[1].split()[0]
        block = {'type': 'tool_use', 'id': 'call-1', 'name': name, 'input': {'action': 'list'}}
        send(type='stream_event', event={'type': 'content_block_start', 'index': 0, 'content_block': block})
        send(type='stream_event', event={'type': 'content_block_stop', 'index': 0})
        send(type='assistant', message={'content': [block]})
        send(type='tool_result', tool_use_id='call-1', content='tool result')
    send(type='result', subtype='success', session_id=sid, result='ok')
''')
    script.chmod(0o700)
    monkeypatch.setattr(config, "CLAUDE_BIN", str(script))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "fake-claude-test-only")
    monkeypatch.setattr(telemetry, "record_event", lambda *args: None)
    monkeypatch.setenv("NEKO_CLAUDE_RESIDENT", "1")
    monkeypatch.delenv("NEKO_SUBTASK_ID", raising=False)
    turn = RuntimeTurn(
        main_session=True, allow_native_tools=True, sandbox="read-only", web_backend="off",
        messages=[{"role": "user", "content": "hello"}], workdir=str(tmp_path),
        fallback_prompt="full-history", timeout=10,
    )
    return ClaudeBareAdapter(), turn, log


def records(log, kind):
    return [r for line in log.read_text().splitlines() if (r := json.loads(line))["kind"] == kind]


async def drain(adapter, turn, cancel=None):
    events = [e async for e in adapter.stream(turn, cancel)]
    assert events[-1].kind == "done"
    return next(e for e in events if e.kind == "session")


def context(root, mid, *, known=()):
    path = root / f"ctx-{mid}.json"
    app_mcp.write_private_atomic(path, json.dumps({
        "turn": {"id": mid, "_trust_turn_id": mid, "_known_tasks": list(known)},
        "core_tools": ["search_tools"],
    }).encode())
    return str(path)


def assert_reaped(conn):
    for proc in conn.processes:
        if proc:
            assert proc.returncode is not None
            with pytest.raises(ProcessLookupError):
                os.killpg(proc.pid, 0)
    assert not conn.directory.exists()


@pytest.mark.parametrize(("name", "expected"), [
    ("mcp__neko_app__search_tools", ()),
    ("mcp__neko_app__manage_behavior", ()),
    ("mcp__example__search_tools", ("native:mcp",)),
    ("WebSearch", ("native:web",)),
])
def test_tool_identity_survives_every_claude_stream_frame(fake, monkeypatch, name, expected):
    adapter, _, _ = fake
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    text = f"REPLAY-TOOL:{name}"
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content, reply, created_at, archived) VALUES(?, '', CURRENT_TIMESTAMP, 0)", (text,)).lastrowid
    events = list(cli_chat.stream(
        "claude", "default", [{"role": "user", "content": text}], [],
        mcp_turn_ctx={"turn": {"id": mid, "_non_user_turn": False}},
        web_settings=WebSearchConfig.parse({"web_search_mode": "native"}),
    ))
    assert any(event.get("delta") == "ok" for event in events)
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mid) == expected
        assert db.execute("SELECT tainted FROM native_session_trust").fetchone()[0] == bool(expected)


def test_main_slot_hit_and_excludes_other_turns(fake):
    adapter, turn, log = fake

    async def scenario():
        async with resident.resident_scope():
            first = await drain(adapter, turn)
            conn = resident.host().current
            assert first.meta == {"resumed": False, "resident_reused": 0}
            hot = await drain(adapter, replace(turn, session_id=first.value))
            assert hot.value == first.value and hot.meta == {"resumed": True, "resident_reused": 1}
            for fields in ({"main_session": False}, {"subtask_id": 1}, {"owner_tools": True},
                           {"auxiliary": True}, {"isolated_checkout": True}):
                e = await drain(adapter, replace(turn, **fields))
                assert "resident_reused" not in e.meta
                assert resident.host().current is conn and conn.turns == 2
            by_pid = records(log, "user")
            assert [r["text"] for r in by_pid if r["pid"] == conn.proc.pid] == ["full-history", "hello"]
        assert_reaped(conn)

    asyncio.run(scenario())


def test_http_grant_is_revoked_and_replaced_on_same_native_thread(fake, tmp_path):
    adapter, turn, log = fake
    paths = [context(tmp_path, n, known=(n,)) for n in (11, 22)]
    secret_paths = [tmp_path / s for s in ("secret1", "secret2")]
    for i, path in enumerate(secret_paths):
        app_mcp.write_private_atomic(path, f"per-turn-{i}".encode())

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            async def listing(url, headers):
                return await client.post(url, headers=[*headers, ("accept", "application/json, text/event-stream")],
                                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

            headers = []
            sid = ""
            nonces = set()
            previous_state = None
            for i, path in enumerate(paths):
                request = replace(turn, session_id=sid, app_mcp_context=path, safety_hook_url="http://127.0.0.1:1",
                                  safety_secret_file=str(secret_paths[i]))
                async with aclosing(adapter.stream(request)) as events:
                    session = await anext(events)
                    assert session.meta["resident_reused"] == i
                    sid = session.value
                    current = resident.host().current
                    if i == 0:
                        conn, mcp = current, current.mcp_proc
                        reloader = app_mcp.ReloadingContext(conn.context_path)
                    assert conn is current and mcp is conn.mcp_proc
                    state = reloader.active()
                    nonces.add(state.nonce)
                    assert state.known_tasks == {11 if i == 0 else 22}
                    assert state.ctx["turn_epoch"] == i + 1
                    if previous_state:
                        assert not reloader.call(previous_state, "search_tools", {}, request_id=8)["ok"]
                    previous_state = state
                    assert conn.secret_path.read_text() == f"per-turn-{i}"
                    url = conn.url
                    assert (await listing(url, headers)).status_code == 403
                    new_headers = list(conn.headers.items())
                    assert new_headers != headers
                    headers = new_headers
                    result = await listing(url, headers)
                    assert result.is_success and "search_tools" in {t["name"] for t in result.json()["result"]["tools"]}
                    for bad in (
                        [*headers, ("Host", "untrusted.test")],
                        [*headers, ("Origin", "http://127.0.0.1")],
                        [*headers, ("Authorization", "Bearer duplicate")],
                        [("Authorization", "Bearer wrong")],
                    ):
                        assert (await listing(url, bad)).status_code == 403
                    assert (await listing(url + "/other", headers)).status_code == 403
                    assert [e async for e in events][-1].kind == "done"
                assert (await listing(url, headers)).status_code == 403
                assert not conn.context_path.exists() and not conn.secret_path.exists()
            assert len(nonces) == 2
            assert len(records(log, "mcp_set_servers")) >= 2
        assert_reaped(conn)
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(url)

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", ["behavior", "profile", "static"])
def test_preference_or_prefix_change_starts_clean_thread(fake, changed):
    adapter, turn, _ = fake
    with storage.database() as db:
        mids = [db.execute("INSERT INTO messages(content,reply,created_at,archived) VALUES (?, '', CURRENT_TIMESTAMP, 0)",
                           (s,)).lastrowid for s in ("first", "hot", "clean")]

    def bound(i):
        async def bind(sid, resumed):
            storage.bind_native_session_turn("claude", sid, mids[i], resuming=resumed)
        return bind

    async def scenario():
        nonlocal turn
        async with resident.resident_scope():
            first = await drain(adapter, replace(turn, on_native_session=bound(0)))
            conn = resident.host().current
            storage.mark_turn_tainted(mids[0], "web:web_fetch")
            hot = await drain(adapter, replace(turn, on_native_session=bound(1), session_id=first.value))
            assert hot.value == first.value
            if changed == "static":
                turn = replace(turn, system_static="new static prefix")
            else:
                getattr(storage, f"write_{changed}")(f"# {changed}\n- updated\n")
            clean = await drain(adapter, replace(turn, on_native_session=bound(2), session_id=first.value))
            assert clean.value != first.value and not clean.meta["resumed"]
            assert_reaped(conn)
    asyncio.run(scenario())
    with storage.database() as db:
        assert storage.turn_taint_sources(db, mids[1]) == ("session:prior_taint",)
        assert storage.turn_taint_sources(db, mids[2]) == ()


def test_post_submit_loss_is_not_replayed_and_next_turn_recovers(fake):
    adapter, turn, log = fake

    async def scenario():
        async with resident.resident_scope():
            first = await drain(adapter, turn)
            dead = resident.host().current
            with pytest.raises(RuntimeIndeterminateTurn, match="未自动重试"):
                await drain(adapter, replace(turn, session_id=first.value,
                                             messages=[{"role": "user", "content": "lost-ack"}]))
            assert resident.host().current is None
            assert_reaped(dead)
            after = await drain(adapter, replace(turn, session_id=first.value))
            assert after.meta["resident_reused"] == 0
            assert [r["text"] for r in records(log, "user")] == ["full-history", "lost-ack", "hello"]
    asyncio.run(scenario())


@pytest.mark.parametrize(("endpoint", "prompt"), [
    ("https://api.anthropic.com", "search-unavailable"),
    ("https://claude.example.test", "search-rejected"),
])
def test_resident_native_search_failure_falls_back_to_builtin(fake, tmp_path, monkeypatch, endpoint, prompt):
    adapter, turn, log = fake
    monkeypatch.setattr(config, "ANTHROPIC_BASE_URL", endpoint)
    monkeypatch.setattr(web_routing, "_rejected", {})
    request = replace(turn, fallback_prompt=prompt, app_mcp_web=True, app_mcp_context=context(tmp_path, 1))

    async def scenario():
        attempts = []

        async def run(request, cancel):
            assert resident.host().current is None
            attempts.append(request.web_backend)
            async with aclosing(adapter.stream(request, cancel)) as events:
                async for event in events:
                    if event.kind == "session":
                        assert event.meta["resident_reused"] == 0
                    yield event

        async with resident.resident_scope():
            events = [e async for e in web_routing.stream_with_web(
                adapter, request, WebSearchConfig(mode="auto"), run=run,
            )]
            initial_backend = "native" if endpoint == "https://api.anthropic.com" else "hybrid"
            assert attempts == [initial_backend, "builtin"]
            assert any(e.kind == "progress" and "切换到内置联网工具" in e.value for e in events)
            assert events[-1].kind == "done"
            attempts_log = records(log, "user")
            assert [entry["text"] for entry in attempts_log] == [prompt, prompt]
            assert attempts_log[0]["pid"] != attempts_log[1]["pid"]
            assert "--disallowedTools" in records(log, "start")[1]["argv"]
            assert "neko_app" in attempts_log[1]["servers"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("prompt", "options", "error", "message"), [
    ("terminal-error", {}, RuntimeFailure, "Claude Code 执行失败"),
    ("stall", {"idle_timeout": .05}, RuntimeIdleTimeout, "模型长时间无响应"),
    ("stall", {"timeout": 1}, TimeoutError, None),
])
def test_resident_errors_keep_their_type_without_replay(fake, prompt, options, error, message):
    adapter, turn, log = fake

    async def scenario():
        async with resident.resident_scope():
            # Resume a fresh process: a terminal error can arrive before system.init.
            sid = "be7266bb-2461-4633-9055-0811a5d2b16f"
            request = replace(turn, session_id=sid, messages=[{"role": "user", "content": prompt}], **options)
            async with aclosing(adapter.stream(request)) as events:
                assert (await anext(events)).meta == {"resumed": True, "resident_reused": 0}
                conn = resident.host().current
                with pytest.raises(error, match=message) as caught:
                    async for _ in events:
                        pass
                assert type(caught.value) is error
            assert resident.host().current is None
            assert_reaped(conn)
            assert [entry["text"] for entry in records(log, "user")] == [prompt]

    asyncio.run(scenario())


def test_pre_submit_dead_slot_can_recover(fake):
    adapter, turn, log = fake

    async def scenario():
        async with resident.resident_scope():
            first = await drain(adapter, turn)
            dead = resident.host().current
            dead.proc.kill()
            await dead.proc.wait()
            after = await drain(adapter, replace(turn, session_id=first.value))
            assert after.value == first.value and after.meta["resident_reused"] == 0
            assert_reaped(dead)
            assert len(records(log, "user")) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("feature_disabled", [True, False])
def test_switch_or_unsupported_cli_falls_back_before_user_frame(fake, tmp_path, monkeypatch, feature_disabled):
    adapter, turn, log = fake
    path = context(tmp_path, 1)

    async def scenario():
        async with resident.resident_scope():
            if feature_disabled:
                await drain(adapter, turn)
                conn = resident.host().current
                monkeypatch.setenv("NEKO_CLAUDE_RESIDENT", "0")
                request = replace(turn, app_mcp_context=path)
            else:
                request = replace(turn, app_mcp_context=path, model="unsupported")
            evt = await drain(adapter, request)
            assert "resident_reused" not in evt.meta and resident.host().current is None
            assert len(records(log, "user")) == (2 if feature_disabled else 1)
            argv = records(log, "start")[-1]["argv"]
            assert json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["neko_app"]["command"]
            if feature_disabled:
                assert_reaped(conn)
            else:
                assert len(records(log, "mcp_set_servers")) == 1
    asyncio.run(scenario())


def test_cross_loop_scope_overlap_rebind_and_cold_writer_fence(fake):
    adapter, turn, _ = fake

    async def scenario(overlap):
        async with resident.resident_scope():
            owner = resident.host()
            assert owner.loop is asyncio.get_running_loop()
            first = await drain(adapter, turn)
            conn = owner.current
            if overlap:
                def borrowed():
                    async def cold():
                        async with resident.resident_scope():
                            assert resident.host() is owner
                            request = replace(turn, session_id=first.value, main_session=False)
                            assert "resident_reused" not in (await drain(adapter, request)).meta
                    asyncio.run(cold())
                await asyncio.to_thread(borrowed)
                assert owner is resident.host() and owner.current is None
            else:
                async with resident_common.main_slot("agy"):
                    assert owner.current is None
        assert resident.host() is None and resident.main_loop() is None
        assert_reaped(conn)
        return owner

    assert asyncio.run(scenario(True)).loop is not asyncio.run(scenario(False)).loop


def test_cancel_reaps_cli_and_host_http(fake, tmp_path):
    adapter, turn, _ = fake

    async def scenario():
        async with resident.resident_scope():
            cancel = asyncio.Event()
            req = replace(turn, messages=[{"role": "user", "content": "stall"}], fallback_prompt="",
                          app_mcp_context=context(tmp_path, 1), idle_timeout=.01, is_idle_paused=lambda: True)
            async with aclosing(adapter.stream(req, cancel)) as events:
                assert (await anext(events)).kind == "session"
                conn = resident.host().current
                assert (await anext(events)).kind == "meta"
                pending = asyncio.create_task(anext(events))
                await asyncio.sleep(.05)
                assert not pending.done()  # Approval pause suppresses idle expiry.
                cancel.set()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            assert resident.host().current is None
            assert_reaped(conn)

    asyncio.run(scenario())


def test_fastapi_lifespan_owns_slot_and_sync_chat_uses_it(fake, monkeypatch):
    from fastapi import FastAPI

    from backend import app as web
    from backend.agent import cli_chat

    adapter, _, log = fake
    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: adapter)
    monkeypatch.setattr(web.config, "router_workspace", lambda: config.ROOT)
    monkeypatch.setattr(web.agy_catalog, "warmup", lambda: None)
    # Use the production lifespan and context stack, without starting unrelated
    # background jobs (including update polling and the plugin manager).
    async def park(*args):
        await asyncio.Event().wait()

    class PluginStub:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(web.plugin_manager, "PluginManager", PluginStub)
    monkeypatch.setattr(web.plugin_manager, "set_host", lambda _: None)
    monkeypatch.setattr(web.events, "shutdown_event", type(web.events.shutdown_event)())
    monkeypatch.setattr(web, "set_auth_token", lambda *args: None)
    async def park_scheduler(*, chat_busy):
        assert callable(chat_busy)
        await park()

    monkeypatch.setattr(web.routines, "scheduler", park_scheduler)
    for obj, name in ((web.watches, "watch_scheduler"),
                      (web.routines, "todo_scheduler"), (web.subtasks, "worker"),
                      (web.embeddings, "worker"), (web.media, "maintenance"),
                      (web, "continuation_worker")):
        monkeypatch.setattr(obj, name, park)
    app = FastAPI(lifespan=web.lifespan)
    app.state.auth_token = web.auth_token.TokenConfig("fixture", "explicit", None)
    app.state.update_discovery = type("Discovery", (), {"poll": park})()
    state = {}

    def chat(mode, mid):
        from backend.core import telemetry

        with telemetry.track(trace := telemetry.Trace()):
            events = list(cli_chat.stream(
                "claude", "default", [{"role": "user", "content": "hello"}], [],
                session_state=state, web_settings=WebSearchConfig(mode="off"),
                mcp_turn_ctx={"turn": {"id": mid}}, prefix_hash="static-test",
                trust_turn_id=mid,
            ))
            assert any(e.get("round_end") for e in events)
            assert trace.local_ready_ms is not None and trace.resident_reused == mode

    async def scenario():
        async with app.router.lifespan_context(app):
            owner = resident.host()
            assert resident.main_loop() is asyncio.get_running_loop()
            await asyncio.to_thread(chat, 0, 1)
            conn = owner.current

            def overlap():
                async def visit():
                    async with app.router.lifespan_context(app):
                        assert resident.host() is owner
                        await asyncio.to_thread(chat, 1, 2)
                asyncio.run(visit())

            await asyncio.to_thread(overlap)
            assert resident.host() is owner and owner.current is conn
            assert conn.turns == 2
        assert resident.host() is None
        assert_reaped(conn)
        return owner

    async def rebound():
        async with app.router.lifespan_context(app):
            assert resident.host() is not first and resident.main_loop() is asyncio.get_running_loop()
            await asyncio.to_thread(chat, 0, 3)
            conn = resident.host().current
        assert_reaped(conn)

    first = asyncio.run(scenario())
    asyncio.run(rebound())
    assert len(records(log, "user")) == 3


def test_http_child_exits_on_parent_pipe_eof_and_slot_retires(fake, tmp_path):
    adapter, turn, _ = fake

    async def scenario():
        async with resident.resident_scope(), httpx.AsyncClient(trust_env=False) as client:
            async with aclosing(adapter.stream(replace(turn, app_mcp_context=context(tmp_path, 1)))) as events:
                assert (await anext(events)).kind == "session"
                conn = resident.host().current
                # Ensure tail of HTTP startup has completed before closing the
                # life pipe. No signal is sent here to either child.
                resp = await client.get(conn.url, headers=conn.headers)
                assert resp.status_code == 405 and resp.headers["allow"] == "POST"
                assert [e async for e in events][-1].kind == "done"
            mcp = conn.mcp_proc
            mcp.stdin.close()
            assert await asyncio.wait_for(mcp.wait(), 4) == 0
            async with asyncio.timeout(3):
                while resident.host().current is not None:  # noqa: ASYNC110
                    await asyncio.sleep(.01)
            assert_reaped(conn)
    asyncio.run(scenario())


def test_resource_cap_retires_connection(fake, monkeypatch):
    adapter, turn, _ = fake

    async def stats(groups):
        assert groups
        return 32 * 1024, 513

    monkeypatch.setattr(resident_common, "resources", stats)
    turns = []

    async def scenario():
        async with resident.resident_scope():
            async with aclosing(adapter.stream(turn)) as events:
                assert (await anext(events)).kind == "session"
                conn = resident.host().current
                turns.extend([e async for e in events])
            assert turns[-1].kind == "done" and conn.rss_mb == 32
            assert resident.host().current is None
            assert_reaped(conn)
    asyncio.run(scenario())
