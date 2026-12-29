import asyncio
import json
import os
import secrets
import shutil
import stat
import subprocess
import tomllib
from dataclasses import replace

import pytest

from backend.core import config, storage
from backend.plugins.manager import PluginManager
from backend.plugins.sdk import CodexProfileSpec, ModelDescriptor
from backend.plugins.secrets import ScopedVault, SecretStore, redact
from backend.runtime import runners, task_workspace
from backend.runtime.codex_profiles import HostCodexProfileFactory
from backend.runtime.provider_registry import registry


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    sentinel = home / ".codex" / "config.toml"
    sentinel.parent.mkdir()
    sentinel.write_text("unchanged")
    root = tmp_path / "data"
    root.mkdir()
    vault = ScopedVault(SecretStore(root), "example-plugin")
    return HostCodexProfileFactory(root, "example-plugin", vault), sentinel, vault


def spec(**changes):
    return replace(
        CodexProfileSpec("example-profile", "Example", "https://example.com/v1"),
        **changes,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"base_url": "http://example.com"},
        {"base_url": "https://user:pw@example.com"},
        {"custom_headers": {"X-Label": "a\r\nb"}},
        {"custom_headers": {"Authorization": "invalid"}},
        {"profile_id": "../escape"},
    ],
)
def test_reject_unsafe_profile(setup, changes):
    with pytest.raises(ValueError):
        setup[0].create_adapter(spec(**changes))


def test_catalog_and_symlink_guards(tmp_path, setup):
    factory, _, _ = setup
    path = tmp_path / "large.json"
    path.write_bytes(bytes(2097153))
    for catalog in (path, tmp_path / "link.json"):
        if catalog != path:
            catalog.symlink_to(path)
        with pytest.raises(ValueError):
            factory.create_adapter(spec(model_catalog_path=str(catalog)))
    (factory.root / "runtime").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        factory.create_adapter(spec())


def test_profile_preserves_only_valid_input_modalities(setup, tmp_path):
    catalog = tmp_path / "source.json"
    entries = {
        "vision": ["text", "image", "text", "audio"],
        "text-only": ["text"],
        "empty": [],
        "wrong-type": "image",
        "invalid": ["image", {}],
        "unknown-modality": ["video"],
    }
    catalog.write_text(json.dumps({"models": [
        {"slug": slug, "input_modalities": value} for slug, value in entries.items()
    ] + [{"slug": "undeclared"}, {"slug": "not-selected", "input_modalities": ["text"]}]}))
    # Legacy callers set the positional bool from the old catalog key, not from
    # input_modalities. The Codex source declaration remains authoritative.
    models = (
        ModelDescriptor("vision", "", (), None, None, False),
        ModelDescriptor("text-only", "", (), None, None, True),
        *(ModelDescriptor(slug) for slug in (*entries.keys(), "undeclared")
          if slug not in ("vision", "text-only")),
    )
    factory, _, _ = setup
    runner = factory.create_adapter(spec(
        model_catalog_path=catalog, models=models, default_model="text-only",
    ))
    generated = json.loads((runner.profile.codex_home / "models_catalog.json").read_text())
    assert {item["slug"]: item.get("input_modalities") for item in generated["models"]} == {
        "vision": ["text", "image", "audio"], "text-only": ["text"],
        **dict.fromkeys(("empty", "wrong-type", "invalid", "unknown-modality", "undeclared")),
    }
    assert runner.profile.model_vision == {"vision": True, "text-only": False}
    with pytest.raises(TypeError):
        runner.profile.model_vision["text-only"] = True
    for slug in ("vision", "empty", "wrong-type", "invalid", "unknown-modality", "undeclared", "missing"):
        assert runner.supports_vision(slug) is True
    for slug in ("text-only", "default", ""):
        assert runner.supports_vision(slug) is False


@pytest.mark.parametrize("missing", ["home", "config.toml", "models_catalog.json"])
def test_isolated_app_server(tmp_path, monkeypatch, setup, missing):
    monkeypatch.setattr(config, "codex_provider", lambda: pytest.fail("profile read host provider"))
    factory, sentinel, vault = setup
    stamp = sentinel.stat().st_mtime_ns
    secret = secrets.token_urlsafe(24)
    asyncio.run(vault.set("example", secret))
    with pytest.raises(ValueError):
        factory.create_adapter(spec(custom_headers={"X-Client-Label": secret}))
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    adapter = factory.create_adapter(
        spec(
            auth_mode="api_key",
            api_key_secret_name="example",
            header_secret_refs={"X-Access": "example"},
            models=(ModelDescriptor("sample"),),
            default_model="sample",
        )
    )
    home = adapter._codex_home()
    text = (home / "config.toml").read_text()
    conf = tomllib.loads(text)
    assert secret not in text and secret not in redact(secret)
    assert set(conf["shell_environment_policy"]["exclude"]) == {
        "NEKO_CODEX_PROFILE_KEY",
        "NEKO_CODEX_HDR_0",
    }
    assert (
        stat.S_IMODE(home.stat().st_mode) == 0o700
        and stat.S_IMODE((home / "config.toml").stat().st_mode) == 0o600
    )
    assert (
        json.loads((home / "models_catalog.json").read_text())["models"][0]["slug"]
        == "sample"
    )
    cli = tmp_path / "fake-codex"
    cli.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert 'OPENAI_API_KEY' not in os.environ and os.environ['NEKO_CODEX_PROFILE_KEY'] == os.environ['NEKO_CODEX_HDR_0']
assert os.environ['CODEX_HOME'].endswith('/example-plugin/example-profile')
home = Path(os.environ['CODEX_HOME'])
assert (home / 'config.toml').is_file() and (home / 'models_catalog.json').is_file()
for line in sys.stdin:
    m = json.loads(line)
    if 'id' not in m: continue
    method = m['method']
    if method == 'thread/start':
        assert m['params']['sandbox'] == 'read-only' and m['params']['modelProvider'] == 'custom'
        assert Path(m['params']['cwd']).resolve() == Path.cwd() == Path(__file__).resolve().parent
    result = {'thread/start':{'thread':{'id':'session'}}, 'account/read':{'requiresOpenaiAuth':False}, 'turn/start':{'turn':{'id':'turn'}}}.get(method,{})
    print(json.dumps({'id':m['id'],'result':result}),flush=True)
    if method == 'turn/start':
        for kind, data in [('item/agentMessage/delta',{'delta':'verified','itemId':'msg'}), ('item/completed',{'item':{'id':'s','type':'commandExecution','command':'pwd','status':'completed','exitCode':0}}), ('thread/tokenUsage/updated',{'tokenUsage':{'last':{'totalTokens':5,'inputTokens':4,'outputTokens':1}}}), ('turn/completed',{'turn':{'status':'completed'}})]:
            print(json.dumps({'method':kind,'params':{'threadId':'session','turnId':'turn',**data}}),flush=True)
""")
    cli.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(cli))

    def delete_profile_files():
        if missing == "home":
            shutil.rmtree(home)
        else:
            (home / missing).unlink()

    expected = {path.name: path.read_bytes() for path in home.iterdir()}

    async def run():
        delete_profile_files()
        assert (await adapter.probe_health()).status == "ready"
        assert {name: (home / name).read_bytes() for name in expected} == expected

        stamps = {name: (home / name).stat().st_mtime_ns for name in expected}
        assert (await adapter.probe_health()).available
        assert {name: (home / name).stat().st_mtime_ns for name in expected} == stamps

        delete_profile_files()

        async def progress(_):
            pass

        result = await runners.run_codex(
            {
                "target_provider": adapter.name,
                "target_model": "sample",
                "title": "test",
                "prompt": "test",
                "task_mode": "design",
                "workdir": str(tmp_path),
            },
            [],
            progress,
            asyncio.Event(),
            adapter=adapter,
        )
        assert result.text == "verified", result.error
        assert result.meta["thread_id"] == "session" and result.tokens == 5

    asyncio.run(run())
    assert sentinel.stat().st_mtime_ns == stamp and sentinel.read_text() == "unchanged"


def _sample_skill(root, name):
    skill = root / "skills" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Sample guide\n---\nSample instructions\n"
    )


def _native_workspace(tmp_path, monkeypatch, mode):
    """Use the host's actual worktree layout, with different committed and local instructions."""
    repo = tmp_path.resolve() / "test repository"
    repo.mkdir()
    monkeypatch.setattr(config, "ROOT", tmp_path.resolve() / "data")
    for key in os.environ.copy():
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True)

    git("init", "-q", "-b", "main")
    (repo / "AGENTS.md").write_text("baseline-project-guidance")
    _sample_skill(repo / ".agents", "project-skill")
    git("add", "AGENTS.md", ".agents")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    (repo / "AGENTS.md").write_text("uncommitted-project-guidance")
    if mode == "execute":
        return task_workspace.validate(task_workspace.prepare(str(repo), 17))
    return str(repo)


@pytest.mark.parametrize("mode,development", [("design", False), ("execute", False), ("execute", True)])
def test_installed_codex_against_loopback(root_cli, setup, tmp_path, monkeypatch, mode, development):
    """Optional interoperability smoke; neither account login nor a cloud model is used."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    factory, sentinel, _ = setup
    workdir = _native_workspace(tmp_path, monkeypatch, mode)
    (sentinel.parent / "AGENTS.md").write_text("private-unselected-guidance")
    seen = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body["model"], body["input"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            item = {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "verified"}],
            }
            response = {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "output": [item],
                "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
            }
            for frame in [
                {
                    "type": "response.created",
                    "response": {**response, "output": [], "status": "in_progress"},
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "content": []},
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "item_id": "msg_1",
                    "delta": "verified",
                },
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": response},
            ]:
                self.wfile.write(
                    f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n".encode()
                )

    monkeypatch.setattr(config, "CODEX_BIN", root_cli)
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as upstream:
        worker = Thread(target=upstream.serve_forever)
        worker.start()
        try:
            adapter = factory.create_adapter(
                spec(
                    base_url=f"http://127.0.0.1:{upstream.server_port}/v1",
                    models=(ModelDescriptor("sample"),),
                    default_model="sample",
                )
            )
            home = adapter._codex_home()
            (home / "AGENTS.md").write_text("selected-user-guidance")
            _sample_skill(home, "selected-skill")

            async def run():
                assert (await adapter.probe_health()).available

                async def progress(_):
                    pass

                result = await runners.run_codex(
                    {
                        "title": "test",
                        "prompt": "test",
                        "workdir": workdir,
                        "_isolated_checkout": mode == "execute",
                        "task_mode": mode,
                        # The host binds every code/execute attempt to an isolated checkout.
                        "id": 33 if development else None,
                        "task_kind": "code",
                        "attempt": 1,
                        "target_provider": adapter.name,
                        "target_model": "sample",
                    },
                    [],
                    progress,
                    asyncio.Event(),
                    adapter=adapter,
                )
                assert result.text == "verified", result.error
                if development:
                    assert result.meta["sandbox"] == "workspace-write"

            if development:
                from backend.safety.policy import SafetyContext, safety_context

                ctx = SafetyContext(scope_type="subtask", subtask_id=33, subtask_attempt=1, workdir=workdir)
                with safety_context(ctx):
                    asyncio.run(asyncio.wait_for(run(), 30))
            else:
                asyncio.run(asyncio.wait_for(run(), 30))
            inputs = [items for path, model, items in seen if (path, model) == ("/v1/responses", "sample")]
            assert inputs and sentinel.read_text() == "unchanged"
            # Check the native model input, not a model's self-report of which files it read.
            messages = inputs[-1]
            user = json.dumps([m for m in messages if m.get("role") == "user"])
            assert "selected-user-guidance" in user
            context = json.dumps(messages)
            assert "selected-skill" in context and "project-skill" in context
            assert "private-unselected-guidance" not in context
            if mode == "execute":
                assert "baseline-project-guidance" in user
                assert "uncommitted-project-guidance" not in user
            else:
                assert "uncommitted-project-guidance" in user
                assert "baseline-project-guidance" not in user
        finally:
            upstream.shutdown()
            worker.join()


@pytest.fixture
def root_cli():
    if not (binary := os.getenv("NEKO_TEST_CODEX_BIN")):
        pytest.skip(
            "set NEKO_TEST_CODEX_BIN to opt into installed CLI interoperability tests"
        )
    return binary


@pytest.mark.parametrize(
    "changes",
    [
        {
            "custom_headers": {"X-Client": "ok"},
            "header_secret_refs": {"x-client": "ref"},
        },
        {"header_secret_refs": {"X-Client": "invalid ref"}},
        {"api_key_secret_name": "invalid/ref"},
        {"custom_headers": {"X-Session": "value"}},
        {"custom_headers": {"Signature": "value"}},
        {"custom_headers": {"X-Client": "  "}},
        {"custom_headers": {"X-Client": "x" * 16385}},
    ],
)
def test_profile_header_boundaries(setup, changes):
    with pytest.raises(ValueError):
        setup[0].create_adapter(spec(**changes))


def test_alias_ancestor_allowed_but_target_links_rejected(tmp_path, setup):
    from backend.runtime.provider_security import catalog

    factory, _, _ = setup
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    data = alias / "models.json"
    data.write_text('[{"id":"sample"}]')
    assert catalog(data) == [{"id": "sample"}]
    factory = HostCodexProfileFactory(alias / factory.root.name, factory.plugin_id)
    adapter = factory.create_adapter(spec(model_catalog_path=data))
    home = adapter._codex_home()
    assert stat.S_IMODE((home / "models_catalog.json").stat().st_mode) == 0o600
    (home / "config.toml").unlink()
    (home / "config.toml").symlink_to(data)
    with pytest.raises(ValueError, match="unsafe profile files"):
        adapter._env()
    with pytest.raises(ValueError):
        factory.create_adapter(spec())
    assert catalog(data) == [{"id": "sample"}]


def test_probe_failure_warns_without_child_output(tmp_path, monkeypatch, setup, caplog):
    factory, _, vault = setup
    registered_credential = secrets.token_urlsafe(24)
    unknown_credential = "arbitrary-unregistered-test-credential"
    asyncio.run(vault.set("example", registered_credential))
    adapter = factory.create_adapter(
        spec(auth_mode="api_key", api_key_secret_name="example")
    )
    cli = tmp_path / "fake-codex"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "print(os.environ['NEKO_CODEX_PROFILE_KEY'], file=sys.stderr)\n"
        f"print({unknown_credential!r}, file=sys.stderr)\n"
        "sys.exit(7)\n"
    )
    cli.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(cli))

    health = asyncio.run(adapter.probe_health())

    assert not health.available and health.status == "unavailable"
    assert "stage=initialize" in caplog.text
    assert "returncode=7 stderr_present=True" in caplog.text
    assert registered_credential not in caplog.text + health.detail
    assert unknown_credential not in caplog.text + health.detail


@pytest.mark.parametrize("action", ["close", "disable", "uninstall"])
def test_profile_directory_follows_plugin_lifecycle(tmp_path, monkeypatch, setup, action):
    factory, _, _ = setup
    monkeypatch.setattr(config, "ROOT", factory.root)
    monkeypatch.setattr(storage, "ROOT", factory.root)
    monkeypatch.setattr(storage, "MEM", factory.root / "memory")
    storage.init()
    source = tmp_path / factory.plugin_id
    source.mkdir()
    manifest = dict(
        id=factory.plugin_id,
        schema_version="1.0",
        name="Example",
        description="Example profile plugin",
        version="0.1.0",
        author={"name": "Example"},
        license="MIT",
        min_pa_version="1.1.0",
        runtime={"type": "python_inproc", "entry": "plugin:Plugin"},
        capabilities=["runtime_provider"],
        permissions=["runtime:provider", "runtime:codex_profile"],
        runtime_providers={"supports_codex_profile": True},
    )
    (source / "plugin.json").write_text(json.dumps(manifest))
    (source / "models.json").write_text('{"models":[{"slug":"sample","input_modalities":["text"]}]}')
    (source / "plugin.py").write_text("""from backend.plugins.sdk import (
    CodexProfileSpec, ModelDescriptor, PluginBase, ProviderCapabilities,
    ProviderDescriptor, ProviderHealth,
)

from pathlib import Path

class Provider:
    def __init__(self, profiles):
        self.runner = profiles.create_adapter(
            CodexProfileSpec("example-profile", "Example", "https://example.com/v1",
                             model_catalog_path=Path(__file__).with_name("models.json"))
        )

    def descriptor(self):
        return ProviderDescriptor(
            self.runner.name, "Example",
            capabilities=ProviderCapabilities(execution_kind="codex_profile"),
        )

    async def list_models(self):
        return [ModelDescriptor("sample")]

    async def health_check(self):
        return ProviderHealth(True, "ready")

    def create_runner(self):
        return self.runner

    async def aclose(self):
        pass

class Plugin(PluginBase):
    async def get_runtime_providers(self):
        return [Provider(self.ctx.codex_profiles)]
""")

    async def run():
        manager = PluginManager(factory.root, builtins=tmp_path / "empty")
        await manager.start()
        try:
            state = await manager.external("local", str(source), factory.plugin_id)
            await manager.enable(
                factory.plugin_id, True, state["fingerprint"], confirm=True
            )
            entry = registry.get("example-profile")
            assert registry.supports_vision("example-profile", "sample") is False
            assert registry.supports_vision("example-profile", "unlisted") is True
            home = entry.provider.runner.profile.codex_home
            profile_config = home / "config.toml"
            assert profile_config.is_file()
            session = home / "test-session"
            session.write_text("session data")

            if action == "close":
                await manager.close()
                assert profile_config.is_file()
                assert session.read_text() == "session data"
            elif action == "disable":
                await manager.enable(factory.plugin_id, False)
                assert not home.exists()
            else:
                await manager.uninstall(factory.plugin_id)
                assert not home.exists()
            assert registry.get("example-profile") is None
        finally:
            await manager.close()

    asyncio.run(run())
