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
        assert local.main_selectable("copilot") is True
        assert local.is_known_provider("copilot") is True

        class Plugin:
            async def get_runtime_providers(self):
                return [Dummy("auto"), Dummy("codex"), Dummy("copilot"), good]

        def package(pid):
            return SimpleNamespace(id=pid, manifest={}, timeout=1)

        await local.sync_plugin(package("first"), Plugin())
        assert local.get("copilot") is None
        assert local.plugin_routes() == {"example": ["sample"]}
        await asyncio.gather(*(local.refresh_provider("example") for _ in range(5)))
        assert good.calls == 2 and set(local.snapshot()) == {"example"}
        await local.sync_plugin(package("second"), Plugin())
        assert local.get("example").plugin_id == "first"
        good.fail = True
        await local.refresh_provider("example")
        assert local.get(
            "example"
        ).health.status == "degraded" and local.available_routes() == {
            "example": ["sample"]
        }
        await local.refresh_provider("example")
        calls = good.calls
        assert local.get("example").retry_at > 0
        await local.refresh_provider("example")
        assert good.calls == calls
        await local.close(local.detach("first"))
        assert not local.snapshot() and good.closed

    asyncio.run(run())


@pytest.mark.parametrize("shutdown", [True, False])
def test_unload_preserves_thread_bindings_only_on_shutdown(memory_trust_home, monkeypatch, shutdown):
    from backend.plugins import manager

    local = RuntimeProviderRegistry()
    monkeypatch.setattr(manager, "runtime_registry", local)
    package = manager.Package({"id": "example", "runtime": {"type": "python_inproc"}},
                              memory_trust_home, False, {}, "", True, {}, {})
    provider = Dummy("example-model")

    class Plugin:
        async def get_runtime_providers(self):
            return [provider]

    async def scenario():
        await local.sync_plugin(package, Plugin())
        bindings = {storage.native_thread_key(provider.pid, field): value
                    for field, value in (("id", "native-thread"), ("key", "matching-key"))}
        other = storage.native_thread_key("other-profile", "id")
        storage.set_settings({**bindings, other: "other-thread"})
        await PluginManager(memory_trust_home).unload(package, shutdown=shutdown)
        assert provider.closed and local.get(provider.pid) is None
        latest = storage.get_settings()
        assert {k: latest[k] for k in bindings if k in latest} == (bindings if shutdown else {})
        assert latest[other] == "other-thread"

    asyncio.run(scenario())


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
            state = await manager.external(
                "local", str(Path(repo) / "plugins" / plugin), plugin
            )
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
            assert registry.plugin_routes(main=True)[pid] == ["sample"]
            assert preferences.parse(f"- 写代码：{pid} sample")["code"] == (
                pid,
                "sample",
            )
            # Subtask-only providers have an independent default, not a main-chat route.
            worker = entry | {
                "id": "worker-gw",
                "allow_main_chat": False,
                "model_discovery": {
                    "mode": "static_list",
                    "static_models": ["one", "two"],
                },
            }
            assert (await invoke("upsert", {"entry": worker}))["ok"]
            settings.update_settings(
                settings.SettingsPatch(provider_models={"worker-gw": "two"})
            )
            assert subtasks.resolve("worker-gw") == ("worker-gw", "two")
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
            assert storage.get_settings()["codex_main_thread_id"] == ""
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
            from backend.app import continuation_reply

            turn = {}
            assert (
                not list(continuation_reply(turn))
                and "已停用" in turn["_continuation_error"]
            )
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


def test_retire_interrupts_and_joins_paused_stream():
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
                    try:
                        await asyncio.Event().wait()
                    finally:
                        assert cancel.is_set()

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
        assert local.get_adapter("my-model") is None and finished.is_set()
        with pytest.raises(asyncio.CancelledError):
            await anext(stream)
        await asyncio.wait_for(finished.wait(), 1)

    asyncio.run(run())


@pytest.mark.parametrize("replace_entry", [False, True])
def test_detach_during_shared_refresh(replace_entry):
    async def run():
        local = RuntimeProviderRegistry()
        entered = asyncio.Event()
        package = SimpleNamespace(id="flight-test", manifest={}, timeout=2)
        provider = Dummy("flight")

        class Plugin:
            async def get_runtime_providers(self):
                return [provider]

        async def stalled():
            entered.set()
            await asyncio.Event().wait()

        await local.sync_plugin(package, Plugin())
        provider.list_models = stalled
        waiters = [
            asyncio.create_task(local.refresh_provider("flight")) for _ in range(2)
        ]
        await entered.wait()
        if replace_entry:
            provider = Dummy("flight")
            await local.sync_plugin(package, Plugin())
            assert all(h.available for h in await asyncio.gather(*waiters))
        else:
            retired = await asyncio.to_thread(local.detach, package.id)
            await local.close(retired)
            assert all(
                isinstance(e, KeyError)
                for e in await asyncio.gather(*waiters, return_exceptions=True)
            )
        await local.remove_plugin(package.id)
        assert not local._pollers and not local._refreshes

    asyncio.run(run())


def test_cold_health_and_explicit_unavailability():
    async def run():
        local = RuntimeProviderRegistry()
        provider = Dummy("cold")

        class Plugin:
            async def get_runtime_providers(self):
                return [provider]

        async def cold_probe():
            await asyncio.sleep(
                5.1
            )  # Inside the app-server budget, outside the old shared 5s limit.
            return ProviderHealth(True, "ready")

        provider.health_check = cold_probe
        await local.sync_plugin(
            SimpleNamespace(id="cold-plugin", manifest={}, timeout=15), Plugin()
        )
        assert local.plugin_routes() == {"cold": ["sample"]}

        async def candidate():
            return (ModelDescriptor("unverified"),)

        async def unavailable():
            return ProviderHealth(False, "unavailable")

        provider.list_models = candidate
        provider.health_check = unavailable
        assert not (await local.refresh_provider("cold")).available
        assert not local.plugin_routes() and local.model("cold", "sample")
        await local.remove_plugin("cold-plugin")

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_stream_result_after_owner_loop_closed(fail):
    from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure
    from backend.runtime.provider_registry import ManagedAdapter

    class Provider(Dummy):
        def create_runner(self):
            async def stream(turn, cancel):
                if fail:
                    raise RuntimeFailure("expected")
                yield RuntimeEvent("delta", "ok")

            return FunctionRuntimeAdapter(self.pid, stream, self.health_check)

    async def register():
        adapter = ManagedAdapter(Provider("closed-loop"), lambda _: None)
        adapter.bind_runner()
        return adapter

    adapter = asyncio.run(register())

    async def consume():
        return [event.value async for event in adapter.stream(None)]

    if fail:
        with pytest.raises(RuntimeFailure, match="expected"):
            asyncio.run(consume())
    else:
        assert asyncio.run(consume()) == ["ok"]


def test_initial_probe_retry_and_cross_loop_refresh():
    async def run():
        owner = asyncio.get_running_loop()
        local = RuntimeProviderRegistry()
        probes = 0

        class Provider(Dummy):
            async def get_runtime_providers(self):
                return [self]

            async def health_check(self):
                nonlocal probes
                assert asyncio.get_running_loop() is owner
                probes += 1
                if probes == 1:
                    raise TimeoutError
                return ProviderHealth(True, "ready")

        await local.sync_plugin(
            SimpleNamespace(id="retry-plugin", manifest={}, timeout=2),
            Provider("example"),
        )
        assert local.plugin_routes()["example"] == ["sample"] and probes == 2
        health = await asyncio.to_thread(
            lambda: asyncio.run(local.refresh_provider("example"))
        )
        assert health.available and probes == 3
        await local.remove_plugin("retry-plugin")

    asyncio.run(run())


def test_live_auxiliary_consent_and_hints():
    from backend.plugins.sdk import ProviderCapabilities

    async def run():
        local = RuntimeProviderRegistry()
        provider = Dummy('sample-provider')
        caps = ProviderCapabilities()
        provider.descriptor = lambda: ProviderDescriptor(provider.pid, 'Sample', capabilities=caps)

        class Plugin:
            async def get_runtime_providers(self):
                return [provider]

        package = SimpleNamespace(id='sample-plugin', manifest={'runtime_providers': {'aux_priority': 3}}, timeout=1)
        await local.sync_plugin(package, Plugin())
        assert not local.auxiliary_routes() and local.main_selectable(provider.pid)
        caps = ProviderCapabilities(supports_auxiliary=True, aux_timeout_sec=2, cost_class='low', latency_class='fast')
        await local.sync_plugin(package, Plugin())
        assert local.auxiliary_routes() == {provider.pid: ['sample']}
        with local.remote_routes(local.routing_snapshot):
            remote = local.get_descriptor(provider.pid).capabilities
            assert (remote.aux_priority, remote.aux_timeout_sec, remote.cost_class, remote.latency_class) == (3, 2, 'low', 'fast')
        provider.fail = True
        await local.refresh_provider(provider.pid)
        await local.refresh_provider(provider.pid)
        assert not local.auxiliary_routes() and local.main_selectable(provider.pid)
        provider.fail = False
        await local.refresh_provider(provider.pid, force=True)
        assert local.auxiliary_routes()
        for _ in range(2):
            local.auxiliary_result(local.get(provider.pid), False)
        await local.refresh_provider(provider.pid)
        assert not local.auxiliary_routes()
        await local.refresh_provider(provider.pid, force=True)
        assert local.auxiliary_routes()
        await local.remove_plugin(package.id)

    asyncio.run(run())
