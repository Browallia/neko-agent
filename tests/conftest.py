import os
import shutil
import subprocess
import sys

import pytest

from backend.core import config, fs_security


@pytest.fixture(autouse=True)
def isolate_local_runtimes(monkeypatch, tmp_path):
    if fs_security.IS_WINDOWS:
        fs_security.protect_private_path(tmp_path, is_dir=True)
    for name in ("CODEX_BIN", "CLAUDE_BIN", "COPILOT_BIN", "AGY_BIN", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(config, name, "")
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(config, "USE_DEEPSEEK", False)
    monkeypatch.setenv("PERSONAL_AGENT_CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("PERSONAL_AGENT_COPILOT_HOME", str(tmp_path / "copilot-home"))


@pytest.fixture
def batch_a_home(monkeypatch, tmp_path):
    from backend import app as web
    from backend.core import devices, storage

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(web, "LAN", None)
    monkeypatch.setattr(web, "TOKEN", "batch-test-master")
    for attr in ("chat_scheduler", "chat_execution", "chat_lock", "doctor"):
        monkeypatch.setitem(web.app.state._state, attr, None)
    storage.init()
    registry = devices.Devices()
    registry.load()
    monkeypatch.setitem(web.app.state._state, "devices", registry)
    return tmp_path


@pytest.fixture
def batch_a_client(batch_a_home):
    import httpx

    from backend import app as web

    def client(token="batch-test-master", *, peer="127.0.0.1", host="localhost"):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app, client=(peer, 40500)),
            base_url=f"http://{host}",
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    return client


@pytest.fixture
def memory_trust_home(monkeypatch, tmp_path):
    from backend.core import storage

    home = tmp_path / "agent"
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(home))
    monkeypatch.setattr(config, "ROOT", home)
    monkeypatch.setattr(storage, "ROOT", home)
    monkeypatch.setattr(storage, "MEM", home / "memory")
    storage.init()
    return home


@pytest.fixture(scope="session")
def require_bwrap():
    """An installed bwrap may still be blocked by the runner's namespace policy."""
    binary = shutil.which("bwrap")
    if sys.platform != "linux" or not binary:
        pytest.skip("Linux bubblewrap unavailable")
    probe = subprocess.run(
        [binary, "--unshare-all", "--ro-bind", "/", "/", "--", "true"],
        capture_output=True, text=True, timeout=10, env={**os.environ, "LC_ALL": "C"},
    )
    if probe.returncode:
        reason = probe.stderr.strip()
        if any(msg in reason.lower() for msg in ("operation not permitted", "permission denied", "no permissions to create")):
            pytest.skip(f"runner denies bubblewrap namespaces: {reason}")
        pytest.fail(f"bubblewrap probe failed ({probe.returncode}): {reason}")
