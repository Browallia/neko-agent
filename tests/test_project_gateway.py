"""Opt-in integration with a local Codex binary and an offline Neko gateway."""
import asyncio
import json
import os
import socket
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from test_lead_runtime import access_for

from backend.api.plugins import router
from backend.core import config
from backend.plugins import manager
from backend.plugins.sdk import RuntimeExecutionPort
from backend.runtime import session_input


@pytest.mark.skipif(not all(os.getenv(key) for key in ("NEKO_TEST_CODEX_BIN", "NEKO_TEST_GATEWAY")),
                    reason="Requires the local gateway fixture and Codex")
@pytest.mark.parametrize(("live", "quota"), [(False, False), (True, False), (True, True)])
def test_scoped_turns_via_responses(memory_trust_home, monkeypatch, live, quota):
    home = memory_trust_home.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "local")
    monkeypatch.setattr(config, "CODEX_BIN", os.environ["NEKO_TEST_CODEX_BIN"])
    source = home / "model-sources"
    source.mkdir(mode=0o700)
    file = source / "sources.json"
    model = "fixture-model"
    file.write_text(json.dumps(dict(schemaVersion=1, revision=1, preferred="copilot", sources=[
        dict(id="abcdef123456", label="Fixture", protocol="responses", baseUrl="https://fixture.invalid/v1",
             apiKey="mock-fixture", models=[dict(id=model)])])))
    file.chmod(0o600)
    with socket.socket() as local:
        local.bind(("127.0.0.1", 0))
        port = local.getsockname()[1]
    env = dict(HOME=str(home), PATH=os.environ["PATH"], NEKO_MODEL_PORT=str(port), NEKO_MODEL_HOME=str(home),
               CODEX_COPILOT_AUTH_MODE="environment", CODEX_COPILOT_GITHUB_TOKEN="mock-github",
               CODEX_COPILOT_API_BASE="https://github.invalid", CODEX_COPILOT_MODEL_SAMPLES="1")
    if quota:
        env["NEKO_TEST_MONTHLY_QUOTA"] = "1"
    provider = dict(name="test-source", base_url=f"http://127.0.0.1:{port}",
                    model_catalog_json=str(home / "models.json"), separate_models=True)
    monkeypatch.setattr(config, "read_toml_config", lambda: {"runtimes": {"codex": {"provider": provider}}})

    manifest = os.getenv("NEKO_TEST_PROJECT_MANIFEST")
    tools = json.loads(Path(manifest).read_text())["tools"] if manifest else []

    async def run():
        access = access_for(manager.PluginManager(home))
        if manifest:
            access.generation.package.manifest["tools"] = tools
            access.host.rebuild_tools()
        runtime = RuntimeExecutionPort(_owners=access)
        app = FastAPI()
        app.include_router(router)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off", ws="none"))
        task = dict(owner_id="p", target_provider="codex", workdir=str(home),
                    target_model=f"provider/test-source/api-abcdef123456--{model}")

        async def progress(_):
            pass

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            monkeypatch.setenv("PA_SAFETY_HOOK_URL", f"http://127.0.0.1:{sock.getsockname()[1]}/internal/safety/pre-tool")
            srv = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if srv.done():
                        await srv
                        pytest.fail("Bridge unavailable")
                    await asyncio.sleep(0.01)
                turns = ["research", "follow-up", "background"]
                for seq, text in enumerate(turns, 1):
                    rid = str(uuid4())
                    if live:
                        session = runtime.live_session("p")
                        background = text == "background"
                        data = {"text": text, "request_id": rid}
                        event = {"event_keys": ["notice"], "delivery_id": "one"}
                        with session_input.incoming(access.generation.package, data, ["p"],
                                                    source="forge" if background else "user",
                                                    reference=event if background else None):
                            session.prepare(rid, text, event_keys=["notice"] if background else None)
                        session.confirm(rid, seq=seq, message_id=seq)
                        ticket = session.start([{"request_id": rid, "text": text}])
                        task["execution_id"] = ticket["execution_id"]
                    elif text != "background":
                        with session_input.incoming(access.generation.package, {"request_id": rid, "text": text}, ["p"]):
                            assert runtime.bind_session_input("p", rid, text)
                    result = await runtime.run_turn(
                        dict(task, request_id=rid, prompt=text, input_text=text), [], progress, asyncio.Event(),
                    )
                    if quota:
                        assert result.meta.get("failure_kind") == "quota_exhausted"
                        assert "额度已用完" in result.error and "private" not in result.error
                        assert (home / "attempts").read_text() == "x"
                        with session.finish(ticket["execution_id"]):
                            pass
                        return
                    assert not result.error and result.text == "fixture-ok", result
                    if live:
                        with session.finish(ticket["execution_id"]):
                            pass
                    if text == "background":
                        assert not result.meta.get("thread_id")
                        continue
                    tid = result.meta["thread_id"]
                    assert tid and tid == task.get("native_session_id", tid)
                    task.update(native_session_id=tid, require_session=True)
                calls = [json.loads(line) for line in (home / "calls.jsonl").read_text().splitlines()]
                replies = [call for call in calls if call["result"] is not None]
                assert len(replies) == 2, calls
                assert "subtask_id" in str(replies[0]["result"])
                assert "dispatch_subtask" in str(replies[0]["names"])
                assert "get_subtask_result" in str(replies[1]["names"])
                assert all("invoke_app_tool" not in str(call["names"]) for call in calls)
                assert len(access.list_tasks("p")) == 1 and not access.list_tasks("other")
                assert "dispatch_subtask" not in str(calls[-1]["names"])
                assert "inspect_project" not in str(calls[-1]["names"])
            finally:
                server.should_exit = True
                await srv

    imports = ["--import", "./tests/mock-upstream.mjs", "--import", Path(__file__).with_name("session-upstream.mjs").as_uri()]
    proc = subprocess.Popen(["node", *imports, "src/server.mjs"],
                            env=env, cwd=Path(os.environ["NEKO_TEST_GATEWAY"]))
    try:
        for _ in range(100):
            if (home / "models.json").exists():
                break
            assert proc.poll() is None
            time.sleep(.05)
        original = (home / "models.json").read_bytes()
        asyncio.run(asyncio.wait_for(run(), 40))
        assert (home / "models.json").read_bytes() == original
    finally:
        proc.terminate()
        proc.wait(5)
