import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.plugins.manager import PluginError, PluginManager
from backend.plugins.manifest import permission_diff, permission_surface

SOURCE = """
import os, subprocess, sys
from neko_plugin_sdk import PluginBase

class Plugin(PluginBase):
    def validate_config(self, config):
        if config.get('invalid'): raise ValueError('bad config')
    async def invoke_tool(self, name, args):
        if name == 'spin':
            while True: pass
        if name == 'crash': os._exit(3)
        if name == 'large': return {'text':'x' * (3 << 20)}
        if sys.platform == 'win32':
            exe = os.path.join(os.environ['SYSTEMROOT'], 'System32', 'cmd.exe')
            assert os.path.isfile(exe)
            try:
                subprocess.run([exe, '/c', 'exit'], check=True)
            except OSError:
                no_child = True
            else:
                no_child = False
        try:
            import backend.core.storage
        except ImportError:
            if sys.platform == 'win32':
                return {'ok': not os.getenv('HOST_TEST') and no_child, 'echo': args['data'],
                        'cwd': os.getcwd(), 'temp': os.getenv('TEMP'), 'profile': os.getenv('USERPROFILE')}
            return {'ok': not os.getenv('HOST_TEST') and not os.path.exists(args['path']), 'echo': args['data']}
        return {'ok': False}
"""


def test_permission_delta():
    grants = [
        "network:outbound:example.org",
        "process:spawn:echo",
        "runtime:invoke",
        "host:info",
        "events:subscribe:test",
    ]
    old = permission_surface({"permissions": ["host:info"]})
    delta = permission_diff(
        old, {"permissions": grants, "tools": [{"name": "example"}]}
    )
    assert set(delta) == (set(grants) - {"host:info"}) | {"tool:example::"}


@pytest.mark.usefixtures("require_bwrap")
def test_process_lifecycle(memory_trust_home, monkeypatch):
    _process_lifecycle(memory_trust_home, monkeypatch)


windows = pytest.mark.skipif(sys.platform != "win32", reason="native Windows process plugin")


@pytest.fixture
def native_mode(monkeypatch):
    monkeypatch.delenv("NEKO_PLUGIN_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("NEKO_PLUGIN_SANDBOX_REQUIRED", raising=False)
    monkeypatch.setattr("backend.plugins.process_runner.shutil.which", lambda *_: None)


@windows
@pytest.mark.usefixtures("native_mode")
def test_windows_process_lifecycle(memory_trust_home, monkeypatch):
    _process_lifecycle(memory_trust_home, monkeypatch, native=True)


def _process_lifecycle(memory_trust_home, monkeypatch, *, native=False):
    root = memory_trust_home
    monkeypatch.setenv("HOST_TEST", "private")
    marker = root / "private"
    marker.touch()
    package = root / "plugins" / "example-process"
    package.mkdir(parents=True, exist_ok=True)
    manifest = dict(
        id=package.name,
        name="Example",
        schema_version="1.0",
        description="Example",
        version="1.0.0",
        author={"name": "Tester"},
        license="MIT",
        min_pa_version="1.1.0",
        runtime={"type": "python_process", "entry": "plugin:Plugin", "timeout_sec": 5},
        capabilities=["tools"],
        permissions=[],
        tools=[
            dict(
                name="echo",
                description="Echo",
                risk_level="L0",
                exposure="secondary",
                parameters={"type": "object", "properties": {}},
            )
        ],
    )
    (package / "plugin.json").write_text(json.dumps(manifest))
    (package / "plugin.py").write_text(SOURCE)

    async def run():
        manager = PluginManager(root)
        await manager.start()
        p = manager.get(package.name)
        await manager.enable(p.id, True, p.fingerprint)

        data = "中文 🐈" if native else 42

        async def invoke(name):
            return await manager.perform(
                p,
                p.instance,
                p.instance.invoke_tool,
                name,
                {"path": str(marker), "data": data},
            )

        try:
            assert p.instance
            instance = p.instance
            echoed = await invoke("echo")
            if native:
                from backend.core import fs_security, process_control

                staging = await asyncio.to_thread(Path(instance.staging.name).resolve, strict=True)
                fs_security.verify_private_path(staging, secret=True, is_dir=True)
                assert Path(echoed.pop("cwd")) == staging
                assert Path(echoed.pop("temp")) == staging / "_tmp"
                assert echoed.pop("profile") is None
                await instance.on_unload()
                assert not process_control.process_alive(instance.proc.pid)
                assert not await asyncio.to_thread(staging.exists)
                await manager.reload(p.id)
                p = manager.get(package.name)
            assert echoed == {"ok": True, "echo": data}
            with pytest.raises(PluginError) as invalid:
                await manager.perform(
                    p, p.instance, p.instance.rpc, "validate_config", {"invalid": True}
                )
            assert invalid.value.status == 400 and not p.failures
            with pytest.raises(PluginError):
                await invoke("large")
            for name in ("crash", "spin"):
                if name == "spin":
                    # Keep the spin test fast without racing interpreter startup in CI.
                    p.manifest["runtime"]["timeout_sec"] = 1
                proc = p.instance.proc
                started = time.monotonic()
                task = asyncio.create_task(invoke(name))
                await asyncio.sleep(0.03)
                assert time.monotonic() - started < 0.5
                with pytest.raises(PluginError):
                    await task
                assert proc.returncode is not None and p.broken and not p.instance
                await manager.reload(p.id)
                p = manager.get(package.name)
                assert (await invoke("echo"))["ok"]
            manifest["permissions"] = ["host:info"]
            (package / "plugin.json").write_text(json.dumps(manifest))
            await manager.reload(p.id)
            p = manager.get(package.name)
            assert p.added_grants == ["host:info"] and not p.enabled
            with pytest.raises(PluginError):
                await manager.enable(p.id, True)
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.usefixtures("require_bwrap")
def test_process_runtime_provider(memory_trust_home):
    _process_runtime_provider(memory_trust_home)


@windows
@pytest.mark.usefixtures("native_mode")
def test_windows_process_runtime_provider(memory_trust_home):
    _process_runtime_provider(memory_trust_home)


def _process_runtime_provider(memory_trust_home):
    from backend.plugins.sdk import PluginHttpResponse, RuntimeTurn
    from backend.runtime.provider_registry import registry

    root = memory_trust_home
    package = root / "plugins" / "sample-engine"
    package.mkdir(parents=True, exist_ok=True)
    (package / "plugin.json").write_text(
        json.dumps(
            dict(
                id=package.name,
                name="Example",
                schema_version="1.0",
                description="Example",
                version="1.0.0",
                author={"name": "Tester"},
                license="MIT",
                min_pa_version="1.1.0",
                runtime=dict(
                    type="python_process", entry="plugin:Plugin", timeout_sec=3
                ),
                capabilities=["runtime_provider"],
                permissions=["runtime:provider", "network:outbound:example.org"],
            )
        )
    )
    (package / "plugin.py").write_text("""
import neko_plugin_sdk as sdk
class Plugin(sdk.PluginBase):
    async def get_runtime_providers(self): return [self]
    def descriptor(self): return sdk.ProviderDescriptor('test-process', 'Test')
    async def health_check(self): return sdk.ProviderHealth(True, 'ready')
    async def list_models(self): return [sdk.ModelDescriptor('fixture')]
    def create_runner(self): return self
    async def stream(self, turn, cancel):
        assert not turn.safety_hook_url and not turn.safety_secret_file
        yield sdk.RuntimeEvent('delta', turn.model)
        if turn.model == 'wait': await cancel.wait()
        if turn.model == 'long':
            import asyncio
            for i in range(5):
                await asyncio.sleep(.1)
                yield sdk.RuntimeEvent('delta', str(i))
        if turn.model == 'http': await self.ctx.http.get('https://example.org')
        assert str(sdk.PluginHttpStatusError(403, 'private')) == 'HTTP 403'
        yield sdk.RuntimeEvent('done')
    async def aclose(self): pass
""")

    async def run():
        manager = PluginManager(root)
        await manager.start()
        try:
            p = manager.get(package.name)
            await manager.enable(p.id, True, p.fingerprint)
            assert registry.plugin_routes()["test-process"] == ["fixture"]
            assert "test-process" not in registry.auxiliary_routes()
            turn = RuntimeTurn(
                [],
                model="fixture",
                safety_hook_url="private",
                safety_secret_file="private",
            )
            remote = (await p.instance.get_runtime_providers())[0]
            cancel = asyncio.Event()
            pending = remote.stream(RuntimeTurn([], model="wait"), cancel)
            assert (await anext(pending)).value == "wait"
            cancel.set()
            with pytest.raises(asyncio.CancelledError):
                await anext(pending)
            early = remote.stream(RuntimeTurn([], model="wait"), asyncio.Event())
            await anext(early)
            await early.aclose()
            p.manifest["runtime"]["timeout_sec"] = 0.3
            timed = remote.stream(RuntimeTurn([], model="wait"), asyncio.Event())
            await anext(timed)
            with pytest.raises(TimeoutError):
                await anext(timed)
            long = remote.stream(RuntimeTurn([], model="long"), asyncio.Event())
            assert len([event async for event in long]) == 7
            for interrupt in (True, False):
                started = asyncio.Event()

                async def blocked(*args, started=started, **kwargs):
                    started.set()
                    await asyncio.Event().wait()

                p.instance.ctx.http.request = blocked
                cancel = asyncio.Event()
                stream = remote.stream(RuntimeTurn([], model="http"), cancel)
                await anext(stream)
                next_packet = asyncio.create_task(anext(stream))
                await asyncio.wait_for(started.wait(), 1)
                if interrupt:
                    cancel.set()
                with pytest.raises(
                    asyncio.CancelledError if interrupt else TimeoutError
                ):
                    await next_packet
                assert not p.broken and not p.instance.closed
            async def http(method, url, **kwargs):
                assert (method, url) == ("GET", "https://example.org")
                return PluginHttpResponse(200, {}, b"ok", url)

            p.instance.ctx.http.request = http
            stream = remote.stream(RuntimeTurn([], model="http"), asyncio.Event())
            assert [event.kind async for event in stream] == ["delta", "done"]
            stream = registry.get_adapter("test-process").stream(turn)
            assert [(event.kind, event.value) async for event in stream] == [
                ("delta", "fixture"),
                ("done", None),
            ]
        finally:
            await manager.close()
        assert not registry.get("test-process")

    asyncio.run(run())


def test_sync_handler_quota(memory_trust_home):
    from backend.plugins.models import Package

    async def run():
        manager = PluginManager(memory_trust_home)
        instance = object()
        p = Package(
            {"id": "fixture", "runtime": {"max_concurrency": 1}},
            memory_trust_home,
            False,
            {},
            "test",
            True,
            {},
            {},
            instance=instance,
        )
        first = asyncio.create_task(manager.perform(p, instance, time.sleep, 0.15))
        await asyncio.sleep(0.02)
        assert not first.done()
        with pytest.raises(PluginError) as exceeded:
            await manager.perform(p, instance, dict)
        assert exceeded.value.status == 429
        await first
        with pytest.raises(PluginError):
            await manager.perform(p, instance, lambda: {"value": "x" * (3 << 20)})

    asyncio.run(run())


def test_narrowing_is_not_escalation():
    for broad in (
        "network:outbound",
        "network:outbound:*",
        "network:outbound:*.example.org",
    ):
        assert not permission_diff(
            [broad, "events:subscribe:task.*"],
            {
                "permissions": [
                    "network:outbound:api.example.org",
                    "events:subscribe:task.done",
                ]
            },
        )
    assert permission_diff(
        ["network:outbound:*.example.org"],
        {"permissions": ["network:outbound:example.org"]},
    )
    assert permission_diff(
        ["events:subscribe:task.done"], {"permissions": ["events:subscribe:task.*"]}
    )


def test_initialization_error_cleans_sdk_snapshot(tmp_path, monkeypatch):
    from backend.plugins import process_runner

    package = SimpleNamespace(files={}, manifest={}, actions=lambda: {}, approved=True)
    plugin = process_runner.ProcessPlugin(None, package, lambda _: None)
    root = Path(plugin.staging.name)

    def reject(*args):
        assert "from backend." not in (root / "neko_plugin_sdk.py").read_text()
        raise RuntimeError("unavailable")

    monkeypatch.setattr(process_runner, "_command", reject)
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(plugin.on_load())
    assert not root.exists() and plugin.closed


@pytest.mark.parametrize(("trusted", "escalation", "required", "image", "error"), [
    (False, False, "0", None, PermissionError),
    (True, True, "0", None, PermissionError),
    (True, False, "1", None, PermissionError),
    (True, False, "0", "example", RuntimeError),
    (True, False, "0", "", RuntimeError),
])
def test_windows_launch_never_downgrades(tmp_path, monkeypatch, trusted, escalation, required, image, error):
    from backend.plugins import process_runner

    monkeypatch.setattr(process_runner, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_runner.shutil, "which", lambda _: None)
    monkeypatch.setenv("NEKO_PLUGIN_SANDBOX_REQUIRED", required)
    if image is not None:
        monkeypatch.setenv("NEKO_PLUGIN_SANDBOX_IMAGE", image)
    else:
        monkeypatch.delenv("NEKO_PLUGIN_SANDBOX_IMAGE", raising=False)
    package = SimpleNamespace(files={}, manifest={}, actions=lambda: {}, approved=trusted, escalation=escalation)
    with pytest.raises(error):
        process_runner._command(tmp_path, "unused", package)
    plugin = process_runner.ProcessPlugin(None, package, lambda _: None)
    with pytest.raises(error):
        asyncio.run(plugin.on_load())
    assert plugin.proc is None and not os.path.exists(plugin.staging.name)


def test_native_plugin_uses_base_python_only_for_trusted_packages(tmp_path, monkeypatch):
    from backend.plugins import process_runner

    base = tmp_path / "python.exe"
    base.touch()
    monkeypatch.setattr(process_runner, "sys", SimpleNamespace(platform="win32", _base_executable=str(base)))
    monkeypatch.delenv("NEKO_PLUGIN_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("NEKO_PLUGIN_SANDBOX_REQUIRED", raising=False)
    official = SimpleNamespace(official=True, escalation=False)
    assert process_runner._command(tmp_path, "unused", official) == (
        [str(base), "-ISB", str(tmp_path / "worker.py")], None,
    )
    monkeypatch.setenv("NEKO_PLUGIN_SANDBOX_IMAGE", "-invalid/repo")
    monkeypatch.setattr(process_runner.shutil, "which", lambda _: "docker.exe")
    with pytest.raises(RuntimeError, match="image reference"):
        process_runner._command(tmp_path, "unused", official)
