import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from threading import Lock

import pytest

from backend.core import config, fs_security, storage
from backend.core.storage_acl import prepare_data_root, verify_database

_DB_NAME = "agent.sqlite3"
_SIDECARS = ("-wal", "-shm", "-journal")


@pytest.fixture(scope="session")
def _storage_template(tmp_path_factory):
    """Build once, on first use in each worker (including a serial session)."""
    root = tmp_path_factory.mktemp("storage-template") / "agent"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage, "ROOT", root)
        patch.setattr(storage, "MEM", root / "memory")
        storage.init()

    path = root / _DB_NAME
    # Close the last connection before copying. Never unlink a live journal:
    # any leftover sidecar means this isn't a complete standalone snapshot.
    with closing(sqlite3.connect(path)) as db:
        busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert not busy and not any(os.path.lexists(root / (_DB_NAME + s)) for s in _SIDECARS)
    path.chmod(stat.S_IREAD)
    try:
        yield root
    finally:
        # Clear the Windows read-only attribute so pytest can remove the file.
        path.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.fixture
def init_test_db(request, tmp_path):
    """Opt-in for clean DB setup only. Init behavior is tested via storage.init()."""
    lock = Lock()

    # Resolve the session fixture on the pytest thread, before returning the
    # callable. Init/security tests do not need to build a template.
    real_init = request.node.get_closest_marker("real_storage_init")
    template = None if real_init else request.getfixturevalue("_storage_template")

    def initialize():
        with lock:
            root = storage.ROOT.resolve()
            assert root.is_relative_to(tmp_path.resolve()), "expected a per-test data root"
            path = storage.ROOT / _DB_NAME
            if (
                template is None
                or storage.MEM != storage.ROOT / "memory"
                or any(os.path.lexists(p) for p in (
                    storage.MEM, path, *(path.with_name(path.name + s) for s in _SIDECARS)
                ))
            ):
                storage.init()
                return

            # On NTFS files inherit the destination's protected DACL; copy2
            # copies file data and basic metadata, not the source's ACL.
            prepare_data_root(storage.ROOT)
            shutil.copytree(template / "memory", storage.MEM)
            shutil.copy2(template / _DB_NAME, path)
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
            verify_database(path)

    return initialize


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
def batch_a_home(monkeypatch, tmp_path, init_test_db):
    from backend import app as web
    from backend.core import devices

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(web, "LAN", None)
    monkeypatch.setattr(web, "TOKEN", "batch-test-master")
    for attr in ("chat_scheduler", "chat_execution", "chat_lock", "doctor"):
        monkeypatch.setitem(web.app.state._state, attr, None)
    init_test_db()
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
def memory_trust_home(monkeypatch, tmp_path, init_test_db):
    home = tmp_path / "agent"
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(home))
    monkeypatch.setattr(config, "ROOT", home)
    monkeypatch.setattr(storage, "ROOT", home)
    monkeypatch.setattr(storage, "MEM", home / "memory")
    init_test_db()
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
