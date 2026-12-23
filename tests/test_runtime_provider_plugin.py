import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from backend.agent import preferences, tools
from backend.api import settings
from backend.core import config, storage
from backend.plugins.manager import FAILURE_LIMIT, PluginManager
from backend.plugins.manifest import load_manifest
from backend.plugins.sdk import (
    FunctionRuntimeAdapter,
    ModelDescriptor,
    ProviderDescriptor,
    ProviderHealth,
)
from backend.runtime import subtasks
from backend.runtime.provider_registry import RuntimeProviderRegistry, registry


@pytest.mark.parametrize(
    "spec,perms",
    [
        ({}, []),
        ({"supports_codex_profile": True}, ["runtime:provider"]),
        ({"max_instances": 33}, ["runtime:provider"]),
        ({}, ["runtime:provider", "process:spawn:codex"]),
    ],
)
def test_manifest_guards(tmp_path, spec, perms):
    package = tmp_path / "example-plugin"
    package.mkdir()
    manifest = dict(
        id=package.name,
        schema_version="1.0",
        name="Example",
        description="Example",
        version="0.1.0",
        author={"name": "Example"},
        license="MIT",
        min_pa_version="1.1.0",
        runtime={"type": "python_inproc", "entry": "plugin:Plugin"},
        capabilities=["runtime_provider", "service"],
        permissions=perms,
        runtime_providers=spec,
    )
    (package / "plugin.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        load_manifest(package)


class Dummy:
    def __init__(self, pid):
        self.pid, self.calls, self.closed, self.fail = pid, 0, False, False

    def descriptor(self):
        return ProviderDescriptor(self.pid, "Example")

    async def list_models(self):
        self.calls += 1
        if self.fail:
            raise OSError
        return [ModelDescriptor("sample")]

    async def health_check(self):
        return ProviderHealth(True, "ready")

    def create_runner(self):
        return FunctionRuntimeAdapter(self.pid, lambda *_: None, self.health_check)

    async def aclose(self):
        self.closed = True


def test_conflicts_singleflight_and_last_good():
    async def run():
        local = RuntimeProviderRegistry()
        good = Dummy("example")

        class Plugin:
            async def get_runtime_providers(self):
                return [Dummy("auto"), Dummy("codex"), good]

        def package(pid):
            return SimpleNamespace(id=pid, manifest={}, timeout=1)

        await local.sync_plugin(package("first"), Plugin())
        await asyncio.gather(*(local.refresh_provider("example") for _ in range(5)))
        assert good.calls == 1 and set(local.snapshot()) == {"example"}
        await local.sync_plugin(package("second"), Plugin())
        assert local.get("example").plugin_id == "first"
        good.fail = True
        await local.refresh_provider("example")
        assert local.get(
            "example"
        ).health.status == "degraded" and local.available_routes() == {
            "example": ["sample"]
        }
        await local.close(local.detach("first"))
        assert not local.snapshot() and good.closed

    asyncio.run(run())


def test_custom_plugin_dispatch_lifecycle(tmp_path, monkeypatch):
    repo = os.getenv("NEKO_TEST_PLUGIN_REPO")
    if not repo:
        pytest.skip(
            "set NEKO_TEST_PLUGIN_REPO to a checkout of the companion plugin registry"
        )
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert payload["model"] == "sample"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            frame = {
                "choices": [
                    {
                        "delta": {"content": "A verified answer."},
                        "finish_reason": "stop",
                    }
                ]
            }
            self.wfile.write(f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode())

    async def scenario(port):
        manager = PluginManager(tmp_path, builtins=tmp_path / "empty")
        await manager.start()
        plugin = "neko-plugin-custom-providers"
        try:
            state = await manager.external("local", str(Path(repo) / "plugins" / plugin), plugin)
            await manager.enable(plugin, True, state["fingerprint"], confirm=True)
            package = manager.get(plugin)
            assert package.instance is not None
            pid = "example-gateway"
            entry = dict(
                id=pid,
                protocol="openai-chat",
                base_url=f"http://127.0.0.1:{port}/v1",
                model_discovery={"mode": "static_list", "static_models": ["sample"]},
            )

            async def invoke(name, args):
                name = f"plugin__{plugin}__custom_provider_{name}"
                return await manager.invoke(name, args, manager.binding(name))

            assert (await invoke("upsert", {"entry": entry}))["ok"]
            await registry.refresh_provider(pid)
            assert preferences.parse(f"- 写代码：{pid} sample")["code"] == (
                pid,
                "sample",
            )
            storage.set_settings({"codex_main_thread_id": "builtin-session"})
            api = FastAPI()
            api.include_router(settings.router)
            api.include_router(subtasks.api)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://test"
            ) as client:
                response = await client.put(
                    "/api/settings",
                    json={
                        "main_provider": pid,
                        "default_subtask_provider": pid,
                        "provider_models": {pid: "sample"},
                    },
                )
                assert response.status_code == 200, response.text
                public = response.json()
                assert (
                    await client.put("/api/settings", json={"main_provider": "absent"})
                ).status_code == 422
                assert (
                    await client.post(
                        "/api/subtasks",
                        json={"prompt": "test", "target_provider": "absent"},
                    )
                ).status_code == 400
                assert (
                    await client.post(
                        "/api/subtasks",
                        json={
                            "prompt": "test",
                            "target_provider": pid,
                            "target_model": "sample",
                        },
                    )
                ).is_success
            assert (
                public["effective_model"] == "sample"
                and public["providers"][pid]["origin"] == "plugin"
            )
            assert storage.get_settings()["codex_main_thread_id"] == "builtin-session"
            task = subtasks.from_chat("/dispatch " + pid + " hello", "auto")
            assert task.target_provider == pid
            claimed = subtasks.claim()
            await subtasks.execute(claimed)
            with storage.database() as db:
                row = db.execute(
                    "select * from subtasks where id=?", (claimed["id"],)
                ).fetchone()
                assert row["status"] == "done", row["error"]
                assert json.loads(row["runner_meta"])["plugin_id"] == plugin
            with storage.database() as db:
                mid = db.execute(
                    "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work','test','',?,0)",
                    (subtasks.now(),),
                ).lastrowid
            ok, payload, _, row = tools.execute_tool(
                "dispatch_subtask",
                {"prompt": "verify", "target_provider": pid},
                {"id": mid, "domain": "work"},
            )
            assert (
                ok
                and payload["target_provider"] == pid
                and row["target_model"] == "sample"
            )
            for _ in range(FAILURE_LIMIT):
                manager.note_result(package, False)
            assert pid not in subtasks.routes()
            with pytest.raises(HTTPException):
                settings.update_settings(settings.SettingsPatch(main_provider=pid))
            await manager.reload(plugin)
            await registry.refresh_provider(pid)
            assert (await invoke("delete", {"id": pid}))["ok"]
            assert pid not in registry.known_provider_ids()
            await manager.uninstall(plugin)
        finally:
            await manager.close()

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            asyncio.run(scenario(server.server_port))
        finally:
            server.shutdown()
            thread.join()


def test_retire_does_not_interrupt_active_stream():
    from backend.runtime.adapters.base import RuntimeEvent, RuntimeTurn

    async def run():
        local = RuntimeProviderRegistry()
        finished = asyncio.Event()

        class Active(Dummy):
            async def get_runtime_providers(self):
                return [self]

            def create_runner(self):
                async def stream(turn, cancel):
                    yield RuntimeEvent("delta", "first")
                    yield RuntimeEvent("delta", "second")

                return FunctionRuntimeAdapter(self.pid, stream, self.health_check)

            async def aclose(self):
                finished.set()

        await local.sync_plugin(
            SimpleNamespace(id="example-plugin", manifest={}, timeout=1),
            Active("my-model"),
        )
        stream = local.get_adapter("my-model").stream(RuntimeTurn([]))
        assert (await anext(stream)).value == "first"
        await local.remove_plugin("example-plugin")
        assert local.get_adapter("my-model") is None and not finished.is_set()
        assert [event.value async for event in stream] == ["second"]
        await asyncio.wait_for(finished.wait(), 1)

    asyncio.run(run())
