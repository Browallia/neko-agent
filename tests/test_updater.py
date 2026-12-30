import gzip
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import sysconfig
import tarfile
import time
import venv
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import events, fs_security, storage
from backend.ops import (
    release,
    server_ctl,
    update_deploy,
    update_gate,
    updater,
    win_junction,
)
from backend.ops import server_runtime as runtime
from backend.version import DB_SCHEMA_VERSION, PROJECT_ROOT, VERSION, build_id

MAJOR, MINOR, _ = map(int, VERSION.split("."))
TARGET = f"{MAJOR}.{MINOR + 1}.0"
SHA = "f" * 40
posix_cutover = pytest.mark.skipif(
    sys.platform == "win32",
    reason="requires POSIX symlinks, signals, or shell launcher",
)


@pytest.mark.parametrize("release_meta,frontend_meta", [
    (None, "0.9.0+old-frontend"),
    (f"{VERSION}+release", f"{VERSION}+local-build"),
])
def test_build_id_matches_disk_for_unchanged_files(tmp_path, release_meta, frontend_meta):
    index = tmp_path / "frontend/dist/index.html"
    index.parent.mkdir(parents=True)
    index.write_text(f'<meta name="neko-build-id" content="{frontend_meta}">')
    if release_meta:
        (tmp_path / "RELEASE_META.json").write_text(json.dumps({
            "version": VERSION, "build_id": release_meta,
        }))
    expected = release_meta or f"{VERSION}+{hashlib.sha256(index.read_bytes()).hexdigest()[:12]}"
    assert build_id(tmp_path) == build_id(tmp_path, disk=True) == expected


def archive_bytes(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, value in files.items():
            member = tarfile.TarInfo(name)
            if value is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "../escape"
                archive.addfile(member)
            else:
                member.size = len(value)
                member.mode = 0o755 if name == "start.sh" else 0o644
                archive.addfile(member, io.BytesIO(value))
    return data.getvalue()


def manifest_for(data=b"archive", *, deps=b"requirements", commit=SHA, schema=2):
    url = f"{release.RELEASES}/download/v{TARGET}/neko-agent-v{TARGET}.tar.gz"
    digest = hashlib.sha256(data).hexdigest()
    return {
        "schema_version": 1, "version": TARGET, "tag": f"v{TARGET}", "channel": "stable",
        "artifact": {"sha256": digest, "url": url, "size": len(data)},
        "tarball_url": url, "sha256": digest, "min_python": "3.11",
        "db_schema_version": schema, "deps_sha256": hashlib.sha256(deps).hexdigest(),
    }, {
        "version": TARGET, "git_sha": commit, "build_id": f"{TARGET}+{commit[:12]}",
        "db_schema_version": schema, "deps_sha256": hashlib.sha256(deps).hexdigest(),
    }


@pytest.mark.parametrize("bad_file", ["../escape", "/outside", "a/../../outside", "foo\\evil", ".venv/bin/x", "backend/link"])
def test_unpack_rejects_unsafe_files(tmp_path, bad_file):
    with pytest.raises(updater.UpdateError, match="unsafe"):
        release.unpack(archive_bytes({bad_file: None if bad_file.endswith("link") else b"x"}), tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("paths", [
    ["CON.txt"], ["dir/nul"], ["a:b"], ["trailing "], ["trailing."], ["a|b"],
    ["a\x01b"], ["LPT¹.txt"], [".VeNv/Scripts/python.exe"], ["Foo/a.py", "foo/a.py"],
    ["Foo/a.py", "foo/b.py"], ["dir/File.py", "dir/file.py"],
])
def test_windows_unpack_rejects_unsafe_names(tmp_path, monkeypatch, paths):
    monkeypatch.setattr(release, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(updater.UpdateError, match="unsafe"):
        release.unpack(archive_bytes(dict.fromkeys(paths, b"data")), tmp_path)


def test_windows_release_requires_powershell_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "sys", SimpleNamespace(platform="win32"))
    deps = b"fixture requirements"
    manifest, metadata = manifest_for(deps=deps)
    (tmp_path / "RELEASE_META.json").write_text(json.dumps(metadata))
    (tmp_path / "requirements.txt").write_bytes(deps)
    (tmp_path / "frontend/dist").mkdir(parents=True)
    (tmp_path / "frontend/dist/index.html").touch()
    (tmp_path / "start.sh").touch()
    with pytest.raises(updater.UpdateError, match="launcher"):
        release.validate_slot(tmp_path, manifest)
    (tmp_path / "start.ps1").touch()
    assert release.validate_slot(tmp_path, manifest) == metadata


def test_windows_preflight_isolates_env(tmp_path, monkeypatch):
    monkeypatch.setattr(update_deploy, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SYSTEMROOT", "fixture-systemroot")
    monkeypatch.setenv("PYTHONPATH", "fixture-source")
    monkeypatch.setenv("NEKO_TEST_SECRET", "fixture-secret")
    home = tmp_path / "runtime"
    home.mkdir()
    calls = []

    def run(argv, *, cwd, env, **kwargs):
        calls.append(argv)
        assert Path(cwd).parent == home
        assert env["SYSTEMROOT"] == "fixture-systemroot"
        for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "PERSONAL_AGENT_HOME"):
            assert env[name] == cwd
        assert env["PYTHONUTF8"] == "1"
        assert "NEKO_TEST_SECRET" not in env and "PYTHONPATH" not in env
        assert argv[1:4] == ["-I", "-X", "utf8"]

    monkeypatch.setattr(release, "run", run)
    manifest, _ = manifest_for()
    update_deploy.preflight(tmp_path, Path(sys.executable), manifest, home)
    assert len(calls) == 1 and not list(home.iterdir())


@pytest.mark.parametrize("xpc,policy", [
    ("application.com.googlecode.iterm2.123", "standalone"),
    ("application.com.microsoft.VSCode.456", "standalone"),
    ("org.example.neko", "requires_policy"), ("0", "standalone"),
])
def test_launch_policy_distinguishes_gui_terminal_from_launchd(tmp_path, monkeypatch, xpc, policy):
    for name in ("INVOCATION_ID", "SUPERVISOR_ENABLED", "KUBERNETES_SERVICE_HOST", "NEKO_RESTART_CMD", "NEKO_ROLLBACK_CMD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEKO_RESTART_MODE", "auto")
    monkeypatch.setenv("XPC_SERVICE_NAME", xpc)
    monkeypatch.setattr(runtime.process_control, "parent_process_name", lambda: "fixture")
    assert runtime.launch_policy(tmp_path) == (policy, [])


@pytest.mark.parametrize("blocked", [False, "timeout", "wrong-id"])
def test_windows_update_worker_handoff(tmp_path, monkeypatch, blocked):
    from threading import Event, Thread

    path = runtime.runtime_dir(tmp_path)
    root = tmp_path / "releases" / f"v{VERSION}"
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(updater, "HANDOFF_TIMEOUT", 0 if blocked == "timeout" else 2)
    updater.save(path, {"id": "one"}, "downloading")
    handoff = path / updater.HANDOFF
    runtime.write_json(handoff, {"pid": os.getpid(), "id": "two" if blocked == "wrong-id" else "one"})
    enter = Event()
    calls = []
    real_lock = runtime.lock_file

    def checked_lock(file):
        enter.set()
        return real_lock(file)

    def worker(rt, project, command, expected):
        calls.append((rt, project, command, expected))
        assert not handoff.exists()
        with pytest.raises(BlockingIOError):
            real_lock(rt / "update.lock")
        return 0

    monkeypatch.setattr(runtime, "lock_file", checked_lock)
    monkeypatch.setattr(updater, "worker", worker)
    args = ["reacquire", "apply", TARGET, str(root)]
    if blocked == "wrong-id":
        assert updater.worker_main(args) == 1
        assert not calls and not handoff.exists()
        return
    result = []
    with updater.lock(path, "update.lock"):
        enter.clear()
        thread = Thread(target=lambda: result.append(updater.worker_main(args)))
        thread.start()
        assert enter.wait(2)
        if blocked:
            thread.join(timeout=2)
        assert handoff.exists()
    thread.join(timeout=3)
    assert result == ([1] if blocked else [0])
    assert calls == ([] if blocked else [(path, root, "apply", TARGET)])
    assert handoff.exists() is bool(blocked)


def test_remove_slot_detaches_junctions_before_rmtree(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    slot = tmp_path / "slot"
    slot.mkdir()
    junctions = [slot / name for name in (".venv", "..venv.next.1", "..venv.prev.2")]
    for junction in junctions:
        junction.mkdir()
    monkeypatch.setattr(win_junction, "is_junction", lambda path: path in junctions and path.exists())
    rmtree = shutil.rmtree
    calls = []

    def remove(path):
        calls.append(path)
        assert not any(p.exists() for p in junctions)
        rmtree(path)

    monkeypatch.setattr(win_junction.shutil, "rmtree", remove)
    win_junction.remove_slot(slot)
    assert calls == [slot] and cache.is_dir() and not slot.exists()


@pytest.mark.parametrize("winerror,removed", [(32, True), (3, False)])
def test_rollback_cleanup_retries_only_transient_windows_errors(tmp_path, monkeypatch, winerror, removed):
    installation = tmp_path
    (installation / "current").mkdir()
    slot = installation / "releases" / f"v{TARGET}"
    slot.mkdir(parents=True)
    real_remove = win_junction.remove_slot
    calls = []

    def remove(path):
        calls.append(path)
        if len(calls) == 1:
            error = PermissionError()
            error.winerror = winerror
            raise error
        real_remove(path)

    monkeypatch.setattr(updater.process_control, "IS_WINDOWS", True)
    monkeypatch.setattr(updater.time, "sleep", lambda _: None)
    monkeypatch.setattr(win_junction, "remove_slot", remove)
    updater.cleanup_unapplied({"deploy_mode": "release_slot", "new": str(slot)})
    assert calls == [slot] * (2 if removed else 1)
    assert slot.exists() is not removed


def test_unpack_caps_entire_gzip_stream(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "MAX_EXPANDED", 1024)
    with pytest.raises(updater.UpdateError, match="size limit"):
        release.unpack(gzip.compress(b"x" * 2048), tmp_path)
    assert not list(tmp_path.iterdir())


def test_validates_official_origin_and_both_checksums(monkeypatch):
    manifest, _ = manifest_for()
    official = release.validate_manifest(manifest, release.DEFAULT_MANIFEST)
    assert official["release_notes_url"] == f"{release.RELEASES}/tag/v{TARGET}"
    assert official["highlights"] == []
    assert all(official[key] == value for key, value in manifest.items())
    url = "https://mirror.example" + manifest["artifact"]["url"].split("github.com")[1]
    mirror = {**manifest, "tarball_url": url, "artifact": {**manifest["artifact"], "url": url}}
    with pytest.raises(updater.UpdateError, match="URL"):
        release.validate_manifest(mirror, release.DEFAULT_MANIFEST)
    validated = release.validate_manifest(mirror, "https://mirror.example/manifest.json")
    assert validated["release_notes_url"] is None
    assert all(validated[key] == value for key, value in mirror.items())

    name = f"neko-agent-v{TARGET}.tar.gz"
    monkeypatch.setattr(release, "fetch", lambda *_: f"{'0' * 64}  {name}\n".encode())
    with pytest.raises(updater.UpdateError, match="SHA256SUMS"):
        release.artifact_bytes(manifest)
    monkeypatch.setattr(release, "fetch", lambda url, _: (
        f"{manifest['sha256']}  {name}\n".encode() if url.endswith("SHA256SUMS.txt") else b"damaged"
    ))
    with pytest.raises(updater.UpdateError, match="SHA-256"):
        release.artifact_bytes(manifest)


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "http://mirror.example/notes", "https://user@mirror.example/notes",
    "https://mirror.example:8080/notes", "https://mirror.example/notes\x7f", "https://mirror.example/notes\\evil",
    "https://mirror.example/long" + "x" * 4096, "https://mirror.example/\ud800", {},
])
def test_invalid_optional_notes_url_does_not_block_discovery(url):
    manifest, _ = manifest_for()
    clean = release.validate_manifest({**manifest, "release_notes_url": url}, "https://mirror.example/manifest.json")
    assert clean["release_notes_url"] is None
    assert clean["version"] == TARGET


def test_version_api_exposes_validated_release_and_live_disk_drift(monkeypatch, tmp_path):
    from backend.api.updates import Discovery

    monkeypatch.setattr(web.config, "ROOT", tmp_path / "data")
    monkeypatch.setattr(web.config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setenv("NEKO_UPDATE_ENABLED", "1")
    discovery = Discovery()
    monkeypatch.setitem(web.app.state._state, "update_discovery", discovery)
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 1234))
    version_url = "/api/version"
    initial = client.get(version_url).json()
    assert initial["latest_release"] is initial["disk_version"] is initial["disk_schema_version"] is None
    assert not initial["restart_required"] and not initial["schema_drift"]

    disk = tmp_path / "backend/version.py"
    disk.parent.mkdir()
    disk.write_text('VERSION = "01.0.0"\nraise RuntimeError("never execute this file")')
    assert client.get(version_url).json()["disk_version"] is None
    disk.write_text(f"VERSION = '{TARGET}'  # updated checkout\n"
                    f"DB_SCHEMA_VERSION = {DB_SCHEMA_VERSION + 1}  # migration\n"
                    "raise RuntimeError('never execute this file')")
    index = tmp_path / "frontend/dist/index.html"
    index.parent.mkdir(parents=True)
    index.write_text(f'<meta name="neko-build-id" content="{TARGET}+new">')
    manifest, _ = manifest_for()
    date = "2026-12-24T10:00:00Z"
    url = "https://mirror.example/notes"
    manifest.update(highlights=["<b>新功能</b>\x00\t**已上线** (#42)", "新功能 已上线", {}, "中" * 141,
                                *[f"补充 {i}" for i in range(8)]], published_at=date,
                    release_notes_url=url, breaking=True)
    assert release.validate_manifest(manifest, release.DEFAULT_MANIFEST)["release_notes_url"] is None
    monkeypatch.setenv("NEKO_UPDATE_MANIFEST_URL", "https://mirror.example/manifest.json")
    monkeypatch.setattr(release, "fetch", lambda *_, **__: (json.dumps(manifest).encode(), '"etag"'))
    checked = client.post("/api/system/update/check").json()
    assert client.get(version_url).json() == checked
    assert checked["current_version"] == VERSION
    assert checked["latest_version"] == checked["disk_version"] == TARGET
    # A future frontend meta tag is not a build of the running backend version.
    expected_disk_build = f"{VERSION}+{hashlib.sha256(index.read_bytes()).hexdigest()[:12]}"
    assert checked["disk_build_id"] == expected_disk_build and checked["build_drift"]
    assert checked["disk_schema_version"] == DB_SCHEMA_VERSION + 1 and checked["schema_drift"]
    assert checked["restart_required"] and checked["update_available"] and not checked["can_apply"]
    assert checked["latest_release"] == {
        "version": TARGET, "highlights": ["新功能 已上线", "中" * 139 + "…", "补充 0", "补充 1", "补充 2"],
        "published_at": date, "notes_url": url, "highlights_truncated": True,
        "breaking": True, "requires_manual_upgrade": False,
    }
    disk.write_text(f'VERSION = "{VERSION}"\nDB_SCHEMA_VERSION = {DB_SCHEMA_VERSION}\n')
    current = client.get(version_url).json()
    assert not current["restart_required"] and not current["schema_drift"]


@pytest.mark.parametrize("status,target,visible", [
    ("failed", "0.0.0", False), ("failed", VERSION, False),
    ("cancelled", VERSION, False), ("rolled_back", VERSION, False),
    ("interrupted", VERSION, False), ("rolled_back", TARGET, True),
    ("interrupted", TARGET, True), ("failed", TARGET, True),
    ("failed", None, True), ("draining", VERSION, True), ("verified", VERSION, True),
])
def test_version_api_filters_stale_transactions(monkeypatch, tmp_path, status, target, visible):
    monkeypatch.setattr(web.config, "ROOT", tmp_path)
    monkeypatch.setattr(web, "TOKEN", "")
    tx = {"status": status, "target_version": target, "error": "test"}
    runtime.write_json(runtime.runtime_dir(tmp_path) / update_gate.TRANSACTION, tx)
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 1234))
    assert client.get("/api/version").json()["pending_update"] == (tx if visible else {})
    assert updater.status(tmp_path / "runtime") == tx


@pytest.mark.parametrize("key", ["release_notes", "summary"])
def test_legacy_mirror_notes_use_plain_text_rules(key):
    manifest, _ = manifest_for()
    manifest[key] = "- [详情](https://example.test/path_(v2)) by @dev in https://example.test/pull/1\n- ![badge](https://example.test/badge)"
    manifest["published_at"] = {"invalid": True}
    clean = release.validate_manifest(manifest, "https://mirror.example/manifest.json")
    assert clean["highlights"] == ["详情"]
    assert clean["published_at"] is None


def test_discovery_rejects_nonpublic_url_before_connect(monkeypatch):
    monkeypatch.setenv("NEKO_UPDATE_MANIFEST_URL", "https://127.0.0.1/manifest.json")
    with pytest.raises(release.public_network.PublicNetworkError, match="非公开"):
        release.discover()
    monkeypatch.setenv("NEKO_UPDATE_MANIFEST_URL", "http://example.org/manifest.json")
    with pytest.raises(release.public_network.PublicNetworkError, match="HTTPS"):
        release.discover()


def test_wal_snapshot_and_offline_restore(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    db = tmp_path / "agent.sqlite3"
    snapshot = tmp_path / "backup.sqlite3"
    assert storage.schema_version() == DB_SCHEMA_VERSION
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("CREATE TABLE test_backup (value TEXT)")
        writer.execute("INSERT INTO test_backup VALUES ('committed in WAL')")
        writer.commit()
        writer.execute("INSERT INTO test_backup VALUES ('uncommitted')")
        assert db.with_name("agent.sqlite3-wal").stat().st_size
        storage.backup_database(snapshot)
        with closing(sqlite3.connect(snapshot)) as backup:
            assert backup.execute("SELECT value FROM test_backup").fetchall() == [("committed in WAL",)]
            assert backup.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        writer.rollback()
        writer.execute(f"PRAGMA user_version={DB_SCHEMA_VERSION + 1}")
        writer.execute("DELETE FROM test_backup")
        writer.commit()

    with pytest.raises(RuntimeError, match="newer"):
        storage.init()
    storage.restore_database(snapshot, db)
    assert storage.schema_version() == DB_SCHEMA_VERSION
    with closing(sqlite3.connect(db)) as restored:
        assert restored.execute("SELECT value FROM test_backup").fetchone() == ("committed in WAL",)
    if fs_security.IS_WINDOWS:
        fs_security.verify_private_path(snapshot, secret=True)
    else:
        assert snapshot.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("creator", ["venv", "uv", "virtualenv", "module"])
def test_prepare_venv_uses_first_creator_with_working_pip(tmp_path, monkeypatch, creator):
    path = tmp_path / "venv"
    requirements = tmp_path / "requirements.txt"
    python = str(path / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
    creates = {
        "venv": [sys.executable, "-m", "venv", str(path)],
        "uv": ["/tools/uv", "venv", "--python", sys.executable, "--seed", str(path)],
        "virtualenv": [
            "/tools/virtualenv", "-p", sys.executable,
            "--no-periodic-update", "--no-setuptools", "--no-wheel", str(path),
        ],
        "module": [
            sys.executable, "-m", "virtualenv", "--no-periodic-update", "--no-setuptools", "--no-wheel", str(path),
        ],
    }
    first = None
    attempted = []
    probed = []
    verified = []
    pip_commands = []

    def which(tool):
        probed.append(tool)
        return f"/tools/{tool}" if creator != "module" or tool != "virtualenv" else None

    def run(argv, **kwargs):
        nonlocal first
        assert kwargs["capture_output"]
        if argv[0] == python:
            if argv == [python, "-I", "-m", "pip", "--version"]:
                verified.append(first)
                if first != creator:
                    raise subprocess.CalledProcessError(1, argv, stderr="No module named pip")
            else:
                pip_commands.append(argv)
        else:
            first = next(name for name, command in creates.items() if command == argv)
            attempted.append(first)
            path.mkdir()  # Any directory left by a previous creator would fail this test.
            if first == "venv" and creator != first:
                raise subprocess.CalledProcessError(1, argv, output="ensurepip is not available")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(release.shutil, "which", which)
    monkeypatch.setattr(release.subprocess, "run", run)
    assert release.prepare_venv(path, requirements) == Path(python)
    expected = {
        "venv": ["venv"], "uv": ["venv", "uv"],
        "virtualenv": ["venv", "uv", "virtualenv"], "module": ["venv", "uv", "module"],
    }[creator]
    assert attempted == expected
    assert probed == ["uv", "virtualenv"][: len(expected) - 1]
    assert verified == (expected if creator == "venv" else expected[1:])
    assert pip_commands == [[python, "-m", "pip", "install", "-r", str(requirements)], [python, "-m", "pip", "check"]]
    assert (path / ".neko-ready").is_file()


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("wheel 0.48.0 requires packaging, which is not installed.", "pip check found a missing dependency"),
        ("example 1.2 has requirement package[extra]>=2, but you have package 1.0.",
         "pip check found an incompatible dependency version"),
        ("unrecognized diagnostic", "exit status 1"),
    ],
)
def test_command_diagnostic_for_pip_check(output, expected):
    exc = subprocess.CalledProcessError(1, ["python", "-m", "pip", "check"], output=output)
    assert release.command_diagnostic(exc) == expected


def test_run_logs_bounded_diagnostics_without_subprocess_secrets(monkeypatch, caplog):
    environment = {"COMPANY_SETTING": "private-environment-value"}
    credentials = "https://index-user:index-pass@example.invalid/simple?token=private-query"
    argv = ["/tmp/cache/bin/python", "-m", "pip", "check"]

    def fail(*args, **kwargs):
        assert kwargs["env"] == environment
        raise subprocess.CalledProcessError(
            1, argv,
            stderr=f"Looking in indexes: {credentials}\nAuthorization: Bearer private-header",
            output=f"{environment['COMPANY_SETTING']}\n{'x' * 12000}\n"
                   "wheel 0.48.0 requires packaging, which is not installed.",
        )

    monkeypatch.setattr(release.subprocess, "run", fail)
    with pytest.raises(release.UpdateError) as error:
        release.run(argv, env=environment, operation="pip check")
    assert str(error.value) == "python command failed during update (pip check found a missing dependency)"
    assert len(caplog.records) == 1
    assert caplog.records[0].getMessage() == (
        "pip check failed during update (exit status 1; stderr: unrecognized output; "
        "stdout: pip check found a missing dependency)"
    )


def test_run_logs_timeout_and_startup_failure(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise next(failures)

    argv = ["python"]
    failures = iter([
        subprocess.TimeoutExpired(argv, 1, stderr=b"\xffcertificate verify failed"),
        FileNotFoundError(2, "sensitive error message", "/private/command/path"),
    ])
    monkeypatch.setattr(release.subprocess, "run", fail)
    with pytest.raises(release.UpdateError, match=r"python command failed during update \(timed out\)"):
        release.run(argv, timeout=1)
    with pytest.raises(release.UpdateError, match=r"python command failed during update \(No such file or directory\)"):
        release.run(argv)
    assert [record.getMessage() for record in caplog.records] == [
        "python failed during update (timed out; stderr: TLS certificate verification failed)",
        "python failed during update (No such file or directory)",
    ]


@posix_cutover
def test_failed_venv_creation_is_cleaned_up_and_reaches_version_api(tmp_path, monkeypatch):
    home = tmp_path / "data"
    runtime_dir = runtime.runtime_dir(home)
    installation = tmp_path / "install"
    root = installation / "releases" / f"v{VERSION}"
    root.mkdir(parents=True)
    (root / "RELEASE_META.json").write_text("{}")
    (installation / "current").symlink_to(root)
    requirements = b""
    manifest, metadata = manifest_for(deps=requirements)
    package = archive_bytes({
        "start.sh": b"#!/bin/sh", "frontend/dist/index.html": b"<html>test</html>",
        "RELEASE_META.json": json.dumps(metadata).encode(), "requirements.txt": requirements,
    })
    path = installation / "venvs" / manifest["deps_sha256"]
    server = {
        "pid": 123, "started_at": "test", "project_root": str(root),
        "python_executable": sys.executable, "argv": [sys.executable], "policy": ["standalone"],
    }
    credential = "https://name:fake-password@example.invalid"
    messages = iter([
        {"output": f"{path}: ensurepip is not\navailable.\n{credential}"},
        {"stderr": f"{credential} {'x' * 12000}\nerror: Failed to download pip"},
        {"stderr": f"{path}: Permission denied"},
        {"stderr": f"{sys.executable}: No module named virtualenv"},
    ])

    def fail(argv, **kwargs):
        path.mkdir()
        (path / "partial").touch()
        raise subprocess.CalledProcessError(1, argv, **next(messages))

    monkeypatch.setattr(web.config, "ROOT", home)
    monkeypatch.setattr(release, "discover", lambda: (manifest, ""))
    monkeypatch.setattr(release, "artifact_bytes", lambda _: package)
    monkeypatch.setattr(release.shutil, "which", lambda tool: f"/tools/{tool}")
    monkeypatch.setattr(release.subprocess, "run", fail)
    monkeypatch.setattr(updater, "active_server", lambda _: server)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {**server, "version": VERSION})
    monkeypatch.setattr(server_ctl, "request", lambda *_: None)
    updater.save(runtime_dir, {"id": "test-venv"}, "downloading")
    assert updater.worker(runtime_dir, root, "apply", TARGET) == 1
    assert next(messages, None) is None
    assert not path.exists()
    assert not list(root.parent.glob(".neko-update-*.tmp"))

    tx = update_gate.transaction(runtime_dir)
    monkeypatch.setattr(web, "TOKEN", "")
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 1234))
    response = client.get("/api/version")
    assert response.status_code == 200
    pending = response.json()["pending_update"]
    assert pending == {"status": "failed", "target_version": TARGET, "error": tx["error"]}
    error = pending["error"]
    for diagnostic in (
        "python3-venv", "ensurepip is unavailable", "network or download failure",
        "permission denied", "Python module virtualenv is unavailable",
    ):
        assert diagnostic in error
    assert len(error) < 600
    assert str(path) not in error
    assert credential not in error


def sealed_cache(venvs, deps):
    cache = venvs / hashlib.sha256(deps).hexdigest()
    if sys.platform == "win32":
        venv.EnvBuilder(with_pip=False).create(cache)
        # Reuse CI's installed packages without copying or downloading any wheels.
        (cache / "Lib/site-packages/fixture.pth").write_text(
            sysconfig.get_paths()["purelib"] + "\n", encoding="utf-8",
        )
        (cache / ".neko-ready").touch()
        return cache
    (cache / "bin").mkdir(parents=True)
    (cache / "pyvenv.cfg").write_text(
        f"home = {Path(sys._base_executable).parent}\ninclude-system-site-packages = false\n",
    )
    packages = cache / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    packages.parent.mkdir(parents=True)
    packages.symlink_to(sysconfig.get_paths()["purelib"], target_is_directory=True)
    (cache / "bin/python").symlink_to(sys.executable)
    (cache / "bin/python3").symlink_to("python")
    (cache / ".neko-ready").touch()
    return cache


def test_stage_publish_switch_and_reuse_dependencies(tmp_path, monkeypatch):
    root = tmp_path / "releases" / f"v{VERSION}"
    root.mkdir(parents=True)
    (root / "RELEASE_META.json").write_text("{}")
    current = tmp_path / "current"
    deps = b"test dependencies"
    if sys.platform == "win32":
        (root / "start.ps1").touch()
        (root / "requirements.txt").write_bytes(deps)
        cache = sealed_cache(tmp_path / "venvs", deps + b"interpreter identity")
        win_junction.create_junction(root / ".venv", cache)
        win_junction.create_junction(current, root)
    else:
        current.symlink_to(root)
        cache = sealed_cache(tmp_path / "venvs", deps)
    manifest, metadata = manifest_for(deps=deps)
    package = archive_bytes({
        "start.sh": b"#!/bin/sh", "start.ps1": b"exit 0", "frontend/dist/index.html": b"<html>test</html>",
        "RELEASE_META.json": json.dumps(metadata).encode(), "requirements.txt": deps,
    })
    monkeypatch.setattr(release, "artifact_bytes", lambda _: package)
    monkeypatch.setattr(release, "run", lambda *_, **__: pytest.fail("installed dependencies again"))
    monkeypatch.setattr(update_deploy, "preflight", lambda *_: None)
    tx, build = update_deploy.stage(root, tmp_path, manifest, "test")
    assert build == metadata["build_id"]
    assert (Path(tx["new"]) / ".venv").resolve() == cache
    assert current.resolve() == root
    update_deploy.switch(tx, forward=True)
    assert current.resolve() == Path(tx["new"])
    update_deploy.switch(tx, forward=False)
    assert current.resolve() == root


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_git_fast_forward_and_dirty_checkout_preservation(tmp_path):
    remote = tmp_path / "upstream"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    git(remote, "config", "user.email", "dev@example.test")
    git(remote, "config", "user.name", "Test")
    (remote / "tracked").write_text("old")
    (remote / ".gitignore").write_text("*.tmp\nfrontend/dist/\n")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "old")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", str(remote), str(checkout))
    old = git(checkout, "rev-parse", "HEAD")
    (remote / "tracked").write_text("new")
    git(remote, "commit", "-am", "new")
    git(remote, "tag", f"v{TARGET}")
    new = git(remote, "rev-parse", "HEAD")
    manifest, metadata = manifest_for(commit=new)

    (checkout / "tracked").write_text("local edit")
    with pytest.raises(updater.UpdateError, match="local changes"):
        update_deploy.git_head(checkout)
    assert (checkout / "tracked").read_text() == "local edit"
    git(checkout, "restore", "tracked")
    assert update_deploy.git_target(checkout, old, manifest, metadata) == new
    staging = checkout / "frontend/update.tmp"
    candidate = staging / "release/frontend/dist"
    candidate.mkdir(parents=True)
    (candidate / "index.html").write_text("new frontend")
    dist = checkout / "frontend/dist"
    dist.mkdir()
    (dist / "index.html").write_text("old frontend")
    tx = {
        "root": str(checkout), "deploy_mode": "git", "old": old, "new": new,
        "staging": str(staging), "had_dist": True, "python": sys.executable,
    }
    if sys.platform == "win32":
        for forward in (True, False):
            with pytest.raises(updater.UpdateError, match="git pull --ff-only"):
                update_deploy.switch(tx, forward=forward)
    else:
        update_deploy.switch(tx, forward=True)
        assert git(checkout, "rev-parse", "HEAD") == new
        assert (dist / "index.html").read_text() == "new frontend"
        update_deploy.switch(tx, forward=False)
    assert git(checkout, "rev-parse", "HEAD") == old
    assert (dist / "index.html").read_text() == "old frontend"

    with pytest.raises(updater.UpdateError, match="already at"):
        update_deploy.git_target(checkout, new, manifest, metadata)
    assert update_deploy.git_target(checkout, new, manifest, metadata, allow_current_commit=True) == new
    git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "diverged")
    with pytest.raises(updater.UpdateError, match="已分叉"):
        update_deploy.git_target(checkout, update_deploy.git_head(checkout), manifest, metadata)
    git(checkout, "reset", "--hard", new)
    git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "ahead")
    with pytest.raises(updater.UpdateError, match="已领先"):
        update_deploy.git_target(checkout, update_deploy.git_head(checkout), manifest, metadata)
    git(remote, "reset", "--hard", old)
    with pytest.raises(updater.UpdateError, match="上游分支不包含"):
        update_deploy.git_target(checkout, new, manifest, metadata, allow_current_commit=True)


@pytest.mark.parametrize("rollback", [False, True])
def test_quiesce_uses_runtime_parent_for_both_health_probes(monkeypatch, tmp_path, rollback):
    root = tmp_path / "custom-data"
    path = root / "runtime"
    path.mkdir(parents=True)
    monkeypatch.setenv("NEKO_LOCAL_NO_AUTH", "1")
    server = {"pid": 10, "started_at": "a"}
    client = object()
    calls = []

    def wait_idle(actual_client, old, timeout, *, cancelled, root, lease=None):
        assert actual_client is client
        assert old is server
        assert not cancelled()
        if lease is not None:
            lease.renew()
        calls.append((timeout, root))
        return True

    def request(old, payload):
        assert old is server
        calls.append(payload)

    monkeypatch.setattr(server_ctl, "wait_idle", wait_idle)
    monkeypatch.setattr(server_ctl, "request", request)
    updater.quiesce(client, path, {"id": "test"}, server, rollback=rollback)
    assert calls == [
        {"action": "drain", "id": "test", "enabled": True, "ttl": server_ctl.DRAIN_TTL},
        (updater.WAIT_IDLE, root),
        {"action": "quiesce", "id": "test", "enabled": True},
        {"action": "drain", "id": "test", "enabled": False},
        (updater.TIMEOUT, root),
    ]


@pytest.mark.parametrize("reason", ["briefing", "dreaming", "waiting_approval"])
def test_update_waits_for_busy_reasons(monkeypatch, reason):
    server = {"pid": 10, "started_at": "a", "active_chat": False, "active_subtasks": 0}
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {**server, "busy_reasons": [reason]})
    assert not server_ctl.wait_idle(None, server, 0)
    monkeypatch.setattr(server_ctl, "probe", lambda *_: {**server, "busy_reasons": []})
    assert server_ctl.wait_idle(None, server, 0)


def test_version_api_requires_explicit_update_authority(monkeypatch, tmp_path):
    monkeypatch.setattr(web.config, "ROOT", tmp_path)
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", web.trusted_lan("192.168.1.1/24"))
    remote = TestClient(web.app, base_url="http://192.168.1.1", client=("192.168.1.2", 1234))
    assert remote.get("/api/version").status_code == 200
    for action in ("update/check", "update/apply", "update/cancel", "restart", "restart/cancel"):
        assert remote.post(f"/api/system/{action}").status_code == 403
    local = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 1234))
    with events.activity("briefing"):
        health = local.get("/api/health")
    assert health.headers["X-Neko-Build"] == web.app.state.build_id
    assert "briefing" in health.json()["busy_reasons"]
    monkeypatch.setenv("NEKO_UPDATE_READONLY", "1")
    assert local.post("/api/system/update/cancel").status_code == 403
    assert local.post("/api/system/restart").status_code == 403
    assert not (tmp_path / "runtime").exists()


@pytest.fixture
def paired_restart_api(monkeypatch, tmp_path):
    from backend.api import updates
    from backend.core.devices import Devices

    state = web.app.state
    devices = Devices()
    path = runtime.runtime_dir(tmp_path)
    monkeypatch.setattr(web.config, "ROOT", tmp_path)
    monkeypatch.setattr(web.config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(web, "TOKEN", "test-host-token")
    monkeypatch.setitem(state._state, "devices", devices)
    monkeypatch.setattr(devices, "authenticate",
                        lambda token, **_: "dev_test" if token == "test-paired-token" else None)
    monkeypatch.setenv("NEKO_UPDATE_READONLY", "0")
    monkeypatch.delenv("NEKO_PAIRED_DEVICE_RESTART", raising=False)
    monkeypatch.setitem(state._state, "build_id", f"{VERSION}+source")
    monkeypatch.setitem(state._state, "last_paired_restart", float("-inf"))
    launch = {"policy": ["standalone", []], "managed_by": "standalone",
              "cwd": str(tmp_path), "python_executable": sys.executable}
    monkeypatch.setitem(state._state, "server_launch", launch)
    server = {**launch, "pid": os.getpid(), "started_at": state.started_at}
    runtime.write_json(path / "server.json", server)
    client = TestClient(web.app, headers={"Authorization": "Bearer test-paired-token"})
    return client, path, server, updates


@pytest.mark.parametrize("policy,pending,allowed", [
    (None, None, False), (None, "build", True), (None, "version", True),
    (None, "schema", True), (None, "deferred_busy", True), (None, "failed", True),
    (None, "foreign_failed", False), ("always", None, True), ("never", "schema", False),
])
def test_paired_restart_policies(paired_restart_api, monkeypatch, policy, pending, allowed):
    client, path, server, _ = paired_restart_api
    root = path.parent
    if policy:
        (root / "config.toml").write_text(f'[server]\npaired_device_restart = "{policy}"\n')
    if pending == "build":
        index = root / "frontend/dist/index.html"
        index.parent.mkdir(parents=True)
        index.write_text("New interface")
    if pending in {"schema", "version"}:
        disk = root / "backend/version.py"
        disk.parent.mkdir()
        disk.write_text(f"DB_SCHEMA_VERSION = {DB_SCHEMA_VERSION + 1}\n" if pending == "schema"
                        else f'VERSION = "{TARGET}"\n')
    if pending in {"deferred_busy", "failed", "foreign_failed"}:
        server_ctl.update(path, {
            "old_pid": server["pid"], "old_started_at": "old" if pending == "foreign_failed" else server["started_at"],
        }, "failed" if pending == "foreign_failed" else pending)

    async def schedule(_path, _server, _policy, options, *, app):
        assert app is web.app
        assert options["triggered_by"] == "device:dev_test"
        assert options["force"] is options["force_kill"] is False
        return {"status": "scheduled", "id": "test"}

    monkeypatch.setattr(server_ctl, "schedule", schedule)
    info = client.get("/api/version").json()
    assert info["can_restart"] == allowed
    assert info["restart_block_reason"] == (None if allowed else "auth")
    assert not info["can_apply"] and not info["can_check"]
    assert client.post("/api/system/restart").status_code == (202 if allowed else 403)
    assert client.post("/api/system/restart", json={"force": True}).status_code == 403
    assert client.post("/api/system/restart", json={"force_kill": True}).status_code == 403
    assert client.post("/api/system/update/apply").status_code == 403
    assert client.patch("/api/settings", json={"stt_base_url": "https://example.test"}).status_code == 403


def test_paired_restart_cooldown_audit_and_cancel(paired_restart_api, monkeypatch, caplog):
    client, path, server, updates = paired_restart_api
    (path.parent / "config.toml").write_text('[server]\npaired_device_restart = "never"\n')
    monkeypatch.setenv("NEKO_PAIRED_DEVICE_RESTART", "always")
    caplog.set_level("INFO", logger="uvicorn.error")
    wakes = []
    scheduler = type("Scheduler", (), {
        "kick": lambda self: wakes.append(True),
    })()
    monkeypatch.setitem(web.app.state._state, "chat_scheduler", scheduler)

    def spawn(*args, **kwargs):
        return SimpleNamespace(pid=0)

    monkeypatch.setattr(server_ctl.subprocess, "Popen", spawn)
    monkeypatch.setenv("NEKO_UPDATE_READONLY", "1")
    assert client.get("/api/version").json()["restart_block_reason"] == "readonly"
    assert client.post("/api/system/restart").status_code == 403
    monkeypatch.setenv("NEKO_UPDATE_READONLY", "0")
    monkeypatch.setitem(web.app.state._state, "server_launch", {"policy": ("requires_policy", [])})
    assert client.get("/api/version").json()["restart_block_reason"] == "requires_policy"
    assert client.post("/api/system/restart").status_code == 409
    monkeypatch.setitem(web.app.state._state, "server_launch", server)
    assert client.post("/api/system/restart", headers={"Authorization": "Bearer unpaired"}).status_code == 401

    @asynccontextmanager
    async def isolated_lifespan(app):
        yield

    monkeypatch.setattr(web.app.router, "lifespan_context", isolated_lifespan)
    with client:
        first = client.post("/api/system/restart")
        assert first.status_code == 202, first.text
        restart_id = first.json()["id"]
        try:
            assert server_ctl.restart_status(path)["triggered_by"] == "device:dev_test"
            assert client.post("/api/system/restart").status_code == 429
            monkeypatch.setenv("NEKO_PAIRED_DEVICE_RESTART", "when_pending")
            info = client.get("/api/version").json()
            assert not info["can_restart"] and info["can_cancel_restart"]
            assert client.post("/api/system/restart/cancel", json={"id": restart_id}).status_code == 202
            assert wakes == [True]
            assert f"Web restart scheduled id={restart_id} triggered_by=device:dev_test" in caplog.text
            assert f"Web restart cancelled id={restart_id} triggered_by=device:dev_test" in caplog.text
        finally:
            events.set_draining(restart_id, False)
        monkeypatch.setenv("NEKO_PAIRED_DEVICE_RESTART", "always")
        monkeypatch.setitem(web.app.state._state, "last_paired_restart", time.monotonic() - updates.PAIRED_RESTART_COOLDOWN)
        second = client.post("/api/system/restart")
        assert second.status_code == 202, second.text
        events.set_draining(second.json()["id"], False)


def test_paired_restart_schedule_failure_restores_cooldown(paired_restart_api, monkeypatch):
    client, _, _, _ = paired_restart_api
    monkeypatch.setenv("NEKO_PAIRED_DEVICE_RESTART", "always")

    async def fail_schedule(*args, **kwargs):
        raise server_ctl.RestartError("could not schedule")

    monkeypatch.setattr(server_ctl, "schedule", fail_schedule)
    assert client.post("/api/system/restart").status_code == 409
    assert web.app.state.last_paired_restart == float("-inf")

    async def schedule(*args, **kwargs):
        return {"status": "scheduled", "id": "retry"}

    monkeypatch.setattr(server_ctl, "schedule", schedule)
    assert client.post("/api/system/restart").status_code == 202


@pytest.mark.parametrize("source,policy", [("env", " ALWAYS "), ("config", " When_Pending ")])
def test_paired_restart_policy_normalizes_strings(paired_restart_api, monkeypatch, source, policy):
    client, path, _, _ = paired_restart_api
    if source == "env":
        monkeypatch.setenv("NEKO_PAIRED_DEVICE_RESTART", policy)
    else:
        (path.parent / "config.toml").write_text(f'[server]\npaired_device_restart = "{policy}"\n')
        disk = path.parent / "backend/version.py"
        disk.parent.mkdir()
        disk.write_text(f"DB_SCHEMA_VERSION = {DB_SCHEMA_VERSION + 1}\n")
    assert client.get("/api/version").json()["can_restart"]


def test_static_cache_and_build_headers(tmp_path):
    from fastapi import FastAPI

    from backend.api.versioned_static import VersionedStaticFiles

    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/main-Abc123_-.js").write_text("asset")
    (tmp_path / "index.html").write_text("index")
    (tmp_path / "sw.js").write_text("worker")
    (tmp_path / ".neko-release-meta.json").write_text("{}")
    app = FastAPI()
    app.mount("/", VersionedStaticFiles(directory=tmp_path, html=True))
    client = TestClient(app)
    for path in ("/", "/index.html", "/sw.js"):
        response = client.get(path)
        assert response.headers["Cache-Control"] == "no-cache, must-revalidate"
        cached = client.get(path, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304
        if path.endswith(".js"):
            assert "Content-Security-Policy" not in response.headers
        else:
            csp = response.headers["Content-Security-Policy"]
            assert cached.headers["Content-Security-Policy"] == csp
            assert "img-src 'self' blob: data:" in csp and "font-src 'self' blob: data:" in csp
            assert "style-src 'self' 'unsafe-inline'" in csp and "script-src" not in csp
    assert "immutable" in client.get("/assets/main-Abc123_-.js").headers["Cache-Control"]
    assert client.get("/.neko-release-meta.json").status_code == 404


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.05)
    pytest.fail("isolated process did not reach expected state")


@posix_cutover
@pytest.mark.parametrize("mode", ["standalone", "supervised", "hook"])
def test_manual_recovery_after_candidate_crash(tmp_path, monkeypatch, mode):
    home = tmp_path / "data"
    path = runtime.runtime_dir(home)
    # Keep the deliberately missing socket within sockaddr_un's size limit
    # even under a deeply nested checkout or an xdist worker's temp root.
    monkeypatch.chdir(tmp_path)
    missing_socket = os.path.relpath(path / "missing.sock", tmp_path)
    root = tmp_path / "checkout"
    dist = root / "frontend/dist"
    dist.mkdir(parents=True)
    index = dist / "index.html"
    index.write_text("candidate frontend")
    (root / ".gitignore").write_text("/frontend/dist/\n*.tmp/\n")
    git(root, "init", "-b", "main")
    git(root, "add", ".gitignore")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "target")
    target = git(root, "rev-parse", "HEAD")
    stage = root / "update.tmp"
    (stage / "release/frontend").mkdir(parents=True)
    (stage / "old-dist").mkdir()
    (stage / "old-dist/index.html").write_text("old frontend")

    monkeypatch.setattr(storage, "ROOT", home)
    db = home / "agent.sqlite3"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE documents (text TEXT)")
        connection.execute("INSERT INTO documents VALUES ('before update')")
        connection.execute("PRAGMA user_version=1")
    backup = updater.snapshot(path, {"id": "manual"}, "pre-upgrade")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE documents SET text='migrated'")
        connection.execute("PRAGMA user_version=2")

    # A live runner holds the real flock but has no usable control socket.
    # SIGKILL releases the flock without running registration's cleanup.
    child = subprocess.Popen([sys.executable, "-c", """
import os, signal, sys
from pathlib import Path
from backend.ops import server_runtime as runtime

home = Path(sys.argv[1])
path = runtime.runtime_dir(home)
fd = runtime.lock_file(path / "server.lock")
try:
    launch = {"control_socket": sys.argv[3], "managed_by": sys.argv[2]}
    with runtime.registration(home, launch, "candidate"):
        signal.pause()
finally:
    os.close(fd)
""", str(home), mode, missing_socket], cwd=PROJECT_ROOT)
    try:
        record = wait_for(lambda: updater.active_server(path))
        assert record["pid"] == child.pid
        tx = {
            "id": "manual", "root": str(root), "deploy_mode": "git", "old": target, "new": target,
            "git_already_at_target": True, "had_dist": True, "staging": str(stage),
            "old_server": {"pid": child.pid, "started_at": "old", "managed_by": mode},
            "policy": [mode, ["hook-must-not-run"]], "candidate_started": True, "backup_path": backup,
        }
        updater.save(path, tx, "failed", boot_blocked=True, withhold=True)
        updater.perform(path, root, tx, "rollback", None)
        still_blocked = update_gate.transaction(path)
        assert still_blocked["error"] == "update failed (FileNotFoundError)"
        assert still_blocked["boot_blocked"] and still_blocked["withhold"]
        assert updater.active_server(path) == record
        assert index.read_text() == "candidate frontend"
        assert storage.schema_version(db) == 2

        child.kill()
        assert child.wait(timeout=5) == -signal.SIGKILL
        assert updater.active_server(path) == record
        result = subprocess.run(
            [sys.executable, "-m", "backend.ops.updater", "rollback"], cwd=PROJECT_ROOT,
            env={**os.environ, "PERSONAL_AGENT_HOME": str(home)}, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 1, result.stderr  # Source still needs a manual checkout.
        restored = json.loads(result.stdout)
        assert restored["status"] == "failed" and "无法自动回退源码" in restored["rollback_error"]
        assert not restored["boot_blocked"] and not update_gate.withheld(path)
        assert not (path / "server.json").exists()
        assert not stage.exists()
        assert git(root, "rev-parse", "HEAD") == target
        assert index.read_text() == "old frontend"
        assert storage.schema_version(db) == 1
        with closing(sqlite3.connect(db)) as connection:
            assert connection.execute("SELECT text FROM documents").fetchone() == ("before update",)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.parametrize("lock_held", [False, True])
def test_in_place_recovery_preserves_changed_registration(tmp_path, monkeypatch, lock_held):
    path = runtime.runtime_dir(tmp_path)
    record = {"pid": os.getpid(), "started_at": "candidate", "managed_by": "external"}
    replacement = {**record, "started_at": "replacement"}
    runtime.write_json(path / "server.json", record)
    tx = {"id": "update", "restore_snapshot": False}
    updater.save(path, tx, "rolling_back", boot_blocked=True, withhold=True)
    switches = []

    def failed_stop(*args):
        runtime.write_json(path / "server.json", replacement)
        raise ConnectionRefusedError

    def switch(transaction, *, forward):
        with pytest.raises(BlockingIOError):
            runtime.lock_file(path / "server.lock")
        switches.append(forward)

    monkeypatch.setattr(updater, "stop", failed_stop)
    monkeypatch.setattr(updater, "TIMEOUT", 0)
    monkeypatch.setattr(update_deploy, "switch", switch)
    args = (path, tx, record, record, ["supervised", []], tmp_path / "agent.sqlite3")
    if lock_held:
        with updater.lock(path, "server.lock"), pytest.raises(updater.UpdateError, match="server.lock is held"):
            updater.recover_in_place(*args)
        assert not switches
        assert update_gate.transaction(path)["boot_blocked"] and update_gate.withheld(path)
    else:
        updater.recover_in_place(*args)
        assert switches == [False]
        assert not update_gate.transaction(path)["boot_blocked"] and not update_gate.withheld(path)
    assert updater.active_server(path) == replacement


@pytest.mark.slow
@pytest.mark.parametrize(("deployment", "mode", "failure"), [
    ("slot", "standalone", None), ("slot", "standalone", "candidate"), ("slot", "standalone", "crash"),
    *(pytest.param(deployment, mode, failure, marks=posix_cutover) for deployment, mode, failure in [
        ("slot", "supervised", "candidate"), ("slot", "hook", "candidate"),
        ("git", "standalone", None), ("git", "supervised", None),
        ("git", "standalone", "candidate"), ("git", "standalone", "before_stop"),
        ("git", "supervised", "candidate"), ("git", "hook", "candidate"),
        ("git", "standalone", "crash"),
    ]),
])
def test_real_update_and_rollback(tmp_path, monkeypatch, deployment, mode, failure):
    windows = sys.platform == "win32"
    fail = failure == "candidate"
    rolled_back = fail or failure == "crash"
    in_place = deployment == "git"
    # Leave enough time for cold imports in the isolated server processes.
    monkeypatch.setattr(updater, "TIMEOUT", 12)
    monkeypatch.setattr(server_ctl, "IDLE_SETTLE", 0.1)
    home = tmp_path / "data"
    path = runtime.runtime_dir(home)
    monkeypatch.setattr(storage, "ROOT", home)
    root = tmp_path / ("checkout" if in_place else f"releases/v{VERSION}")
    root.mkdir(parents=True)
    # Separate real server processes with different package versions.
    shutil.copytree(PROJECT_ROOT / "backend", root / "backend", ignore=shutil.ignore_patterns("__pycache__"))
    db = home / "agent.sqlite3"
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE documents (text TEXT)")
        connection.execute("INSERT INTO documents VALUES ('before update')")
        connection.commit()
    (home / "user-notes.txt").write_text("preserved outside release slots")
    deps = b"dependencies used by this test"
    target_schema = DB_SCHEMA_VERSION + 1
    manifest, target_meta = manifest_for(deps=deps, schema=target_schema)
    old_build = f"{VERSION}+{'1' * 12}"
    if in_place:
        current = root
        (root / "frontend/dist").mkdir(parents=True)
        (root / "frontend/src").mkdir()
        (root / "frontend/src/.gitkeep").touch()
        (root / "frontend/dist/index.html").write_text("old frontend")
        (root / ".gitignore").write_text("*.tmp\n__pycache__/\nfrontend/dist/\n.venv/\n")
        shutil.copy2(PROJECT_ROOT / "start.sh", root / "start.sh")
        cache = sealed_cache(path / "venvs", deps)
    else:
        (root / "RELEASE_META.json").write_text(json.dumps({"version": VERSION, "build_id": old_build}))
        current = tmp_path / "current"
        cache = sealed_cache(tmp_path / "venvs", deps)
        if windows:
            (root / "start.ps1").write_bytes((PROJECT_ROOT / "start.ps1").read_bytes())
            win_junction.create_junction(current, root)
        else:
            current.symlink_to(root)
    if windows:
        win_junction.create_junction(root / ".venv", cache)
    else:
        (root / ".venv").symlink_to(cache)
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]

    # Use the real controller and boot gate around a small app with a controllable
    # migration failure. Production storage/ASGI behavior is tested separately.
    fixture_app = """
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from fastapi import FastAPI
from backend.ops import server_runtime as runtime
from backend.version import VERSION, DB_SCHEMA_VERSION, build_id

@asynccontextmanager
async def lifespan(app):
    home = runtime.agent_home()
    with closing(sqlite3.connect(home / 'agent.sqlite3')) as db, db:
        db.execute(f'PRAGMA user_version={{DB_SCHEMA_VERSION}}')
        if DB_SCHEMA_VERSION == {target_schema}:
            db.execute("UPDATE documents SET text='migrated'")
    app.state.started = runtime.timestamp()
    app.state.build = build_id()
    with runtime.registration(home, app.state.server_launch, app.state.started):
        if {crash!r} and DB_SCHEMA_VERSION == {target_schema}:
            os._exit(17)  # Abrupt exit: no registration cleanup.
        yield

app = FastAPI(lifespan=lifespan, version=VERSION)

@app.get('/api/health')
def health():
    if {fail!r} and DB_SCHEMA_VERSION == {target_schema}:
        return {{'status': 'migration failed'}}
    return {{'status': 'ok', 'pid': os.getpid(), 'started_at': app.state.started,
            'version': VERSION, 'build_id': app.state.build, 'active_chat': False, 'active_subtasks': 0,
            'pythonpath': os.getenv('PYTHONPATH')}}
"""
    (root / "backend/app.py").write_text(fixture_app.format(fail=False, crash=False, target_schema=target_schema))
    version_source = (root / "backend/version.py").read_text()
    package = {
        file.relative_to(root).as_posix(): file.read_bytes()
        # The release ships runtime package data as well as Python sources.
        for file in (root / "backend").rglob("*") if file.suffix in {".py", ".json"} and file.is_file()
    }
    package.update({
        "start.sh": b"#!/bin/sh",
        "start.ps1": (PROJECT_ROOT / "start.ps1").read_bytes(),
        "frontend/dist/index.html": b"<html>candidate</html>",
        "RELEASE_META.json": json.dumps(target_meta).encode(),
        "requirements.txt": deps,
        "backend/app.py": fixture_app.format(fail=fail, crash=failure == "crash", target_schema=target_schema).encode(),
        "backend/version.py": version_source.replace(
            f'VERSION = "{VERSION}"', f'VERSION = "{TARGET}"',
        ).replace(f"DB_SCHEMA_VERSION = {DB_SCHEMA_VERSION}", f"DB_SCHEMA_VERSION = {target_schema}").encode(),
    })
    if in_place:
        git(root, "init", "-b", "main")
        git(root, "add", ".")
        git(root, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "old version")
        upstream = tmp_path / "upstream"
        git(tmp_path, "clone", str(root), str(upstream))
        git(root, "remote", "add", "origin", str(upstream))
        git(root, "fetch", "origin")
        git(root, "branch", "--set-upstream-to", "origin/main")
        for name in ("backend/app.py", "backend/version.py"):
            (upstream / name).write_bytes(package[name])
        git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-am", "release target")
        git(upstream, "tag", f"v{TARGET}")
        target_sha = git(upstream, "rev-parse", "HEAD")
        manifest, target_meta = manifest_for(deps=deps, commit=target_sha, schema=target_schema)
        package["RELEASE_META.json"] = json.dumps(target_meta).encode()

    if windows:
        # Inject only HTTP responses in the old checkout so the real detached
        # worker still validates the manifest and both checksums before staging.
        archive = archive_bytes(package)
        manifest, _ = manifest_for(archive, deps=deps, schema=target_schema)
        fixture = {
            release.DEFAULT_MANIFEST: json.dumps(manifest).encode(),
            manifest["tarball_url"]: archive,
            manifest["tarball_url"].rsplit("/", 1)[0] + "/SHA256SUMS.txt": (
                f'{manifest["sha256"]}  neko-agent-v{TARGET}.tar.gz\n'.encode()
            ),
        }
        for i, body in enumerate(fixture.values()):
            (home / f"response-{i}").write_bytes(body)
        with (root / "backend/ops/release.py").open("a", encoding="utf-8") as source:
            source.write(f"""

def fetch(url, limit, *, etag=None):
    from pathlib import Path
    data = (Path({str(home)!r}) / ('response-' + str({list(fixture)!r}.index(url)))).read_bytes()
    return (data, '') if url == DEFAULT_MANIFEST else data
""")
        monkeypatch.delenv("NEKO_UPDATE_MANIFEST_URL", raising=False)
        monkeypatch.setenv("NEKO_UPDATE_ENABLED", "1")
        monkeypatch.setenv("PYTHONPATH", str(current))
        monkeypatch.setenv("PYTHONSAFEPATH", "1")
    else:
        monkeypatch.setattr(release, "discover", lambda: (manifest, ""))
        monkeypatch.setattr(release, "artifact_bytes", lambda _: archive_bytes(package))
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(home))
    monkeypatch.setenv("NEKO_RESTART_MODE", mode if mode != "hook" else "auto")
    monkeypatch.delenv("NEKO_RESTART_CMD", raising=False)

    if mode == "hook":
        hook = tmp_path / "hook.py"
        hook_calls = tmp_path / "hook-calls"
        hook.write_text(f"""
import json, os, signal, subprocess, time
from pathlib import Path
with Path({str(hook_calls)!r}).open('a') as log:
    log.write('hook\\n')
record = Path({str(path / 'server.json')!r})
if record.exists():
    os.kill(json.loads(record.read_text())['pid'], signal.SIGTERM)
    while record.exists(): time.sleep(.02)
slot = Path({str(current)!r})
subprocess.Popen([str(slot / '.venv/bin/python'), '-m', 'backend.ops.server_runner', '--host', '127.0.0.1', '--port', {str(port)!r}],
                 cwd=slot, start_new_session=True)
""")
        monkeypatch.setenv("NEKO_RESTART_CMD", f"{sys.executable} {hook}")

    command = [str(release.venv_python(current / ".venv")), "-m", "backend.ops.server_runner",
               "--host", "127.0.0.1", "--port", str(port)]
    if in_place:
        command = ["sh", str(root / "start.sh"), "--host", "127.0.0.1", "--port", str(port)]
    if mode == "supervised":
        command = ["sh", "-c", 'while :; do (cd "$1" && shift && "$@"); sleep .15; done',
                   "supervisor", str(current), *command]
    if in_place and mode == "supervised" and fail:
        # Relaunch the failed candidate once, then stop restarting so the test can
        # inspect the restored live database before any new startup migrates it.
        command[2] = 'for attempt in 1 2; do (cd "$1" && shift && "$@"); sleep .15; done'
    initial = subprocess.Popen(command, cwd=current, **updater.process_control.subprocess_isolation_kwargs())
    candidate = tmp_path / "releases" / f"v{TARGET}"

    def run_updater(slot, action):
        # Invoke the real CLI from the selected slot, including manual rollback
        # with PYTHONSAFEPATH so a leaked candidate PYTHONPATH would win imports.
        python = release.venv_python(slot / ".venv")
        cwd = slot
        if windows and action == "rollback":
            # The Windows venv redirector has its own current directory and
            # stays alive until the CLI exits; don't let it pin the slot.
            python = python.resolve(strict=True)
            cwd = home
        return subprocess.run(
            [str(python), "-m", "backend.ops.updater", action],
            cwd=cwd, env={**os.environ, "PYTHONPATH": str(slot), "PYTHONSAFEPATH": "1"},
            capture_output=True, text=True, encoding="utf-8", timeout=105,
        )
    try:
        with httpx.Client(timeout=0.5, trust_env=False) as client:
            def running():
                server = updater.active_server(path)
                return server_ctl.probe(client, server) if server else None

            old = wait_for(running)
            assert old["version"] == VERSION
            if in_place:
                git(root, "pull", "--ff-only")  # Simulate a checkout brought ahead of the live process.
                if failure == "before_stop":
                    def fail_to_stop(*args, **kwargs):
                        raise updater.UpdateError("injected failure before stop")
                    monkeypatch.setattr(updater, "stop", fail_to_stop)
                original_git = update_deploy.git

                def git_without_move(repo, *args):
                    assert args[0] not in {"merge", "reset"}, args
                    return original_git(repo, *args)

                monkeypatch.setattr(update_deploy, "git", git_without_move)

            tx = {"id": "test-update"}
            if windows:
                invocation = run_updater(root, "apply")
                assert invocation.returncode == int(rolled_back), (invocation.stdout, invocation.stderr)
                assert not (path / updater.HANDOFF).exists()
            else:
                updater.perform(path, root, tx, "apply", TARGET)
            result = update_gate.transaction(path)
            if in_place:
                assert result.get("git_already_at_target") is True, result
                assert result["old"] == result["new"] == git(root, "rev-parse", "HEAD") == target_sha
                assert not result["boot_blocked"] and not update_gate.withheld(path)
                dist = root / "frontend/dist"
                if failure:
                    assert (dist / "index.html").read_text() == "old frontend"
                    with closing(sqlite3.connect(db)) as connection:
                        assert connection.execute("SELECT text FROM documents").fetchone() == ("before update",)
                    if failure == "before_stop":
                        assert result["status"] == "rolled_back", result
                        live = wait_for(running)
                        assert live["pid"] == old["pid"] and live["version"] == VERSION
                    else:
                        assert result["status"] == "failed", result
                        assert "无法自动回退源码" in result["rollback_error"]
                        assert updater.active_server(path) is None
                        assert Path(result["backup_path"]).is_file()
                        assert storage.schema_version(db) == DB_SCHEMA_VERSION
                        if mode == "hook":
                            assert hook_calls.read_text().splitlines() == ["hook"]
                        if failure == "crash":
                            assert "replacement exited with status" in result["error"]
                            assert not (path / "server.json").exists()
                    return

                assert result["status"] == "verified", result
                assert (dist / "index.html").read_text() == "<html>candidate</html>"
                assert (dist / ".neko-venv").resolve() == cache
                assert (Path(result["staging"]) / "old-dist/index.html").read_text() == "old frontend"
                live = wait_for(running)
                assert live["pid"] != old["pid"]
                assert live["version"] == TARGET and live["build_id"] == target_meta["build_id"]
                with pytest.raises(updater.UpdateError, match="不支持自动回退源码"):
                    updater.launch(path, root, "rollback", wait=True)
                assert wait_for(running)["pid"] == live["pid"]
                return
            assert result["status"] == ("rolled_back" if rolled_back else "verified"), result
            live = wait_for(running)
            assert live["pid"] != old["pid"]
            assert current.resolve().name == f"v{VERSION if rolled_back else TARGET}"
            assert live["version"] == (VERSION if rolled_back else TARGET)
            assert live["build_id"] == (old_build if rolled_back else target_meta["build_id"])
            assert storage.schema_version(db) == (DB_SCHEMA_VERSION if rolled_back else target_schema)
            with closing(sqlite3.connect(result["backup_path"])) as backup:
                assert backup.execute("SELECT text FROM documents").fetchone() == ("before update",)
            with closing(sqlite3.connect(db)) as connection:
                assert connection.execute("SELECT text FROM documents").fetchone() == (
                    "before update" if rolled_back else "migrated",
                )
            if not rolled_back:
                invocation = run_updater(candidate, "rollback")
                assert invocation.returncode == 0, (invocation.stdout, invocation.stderr)
                assert update_gate.transaction(path)["status"] == "rolled_back"
                assert Path(update_gate.transaction(path)["displaced_backup"]).exists()
            restored = wait_for(running)
            assert restored["version"] == VERSION and restored["build_id"] == old_build
            if mode == "standalone":
                assert Path(restored["pythonpath"]).resolve() == root.resolve()
            assert current.resolve() == root and not candidate.exists()
            assert storage.schema_version(db) == DB_SCHEMA_VERSION
            with closing(sqlite3.connect(db)) as connection:
                assert connection.execute("SELECT text FROM documents").fetchone() == ("before update",)
            assert release.venv_python(cache).is_file()
            assert (home / "user-notes.txt").read_text() == "preserved outside release slots"
            assert not update_gate.withheld(path)
    finally:
        server = updater.active_server(path)
        if windows:
            if server:
                with suppress(OSError, server_ctl.RestartError):
                    state = updater.restart_state(path, server)
                    server_ctl.request(server, {"action": "stop", "id": state["id"]})
                    wait_for(lambda: updater.active_server(path) is None)
            if initial.poll() is None:
                updater.process_control.terminate_process_tree(initial.pid, force=True)
            initial.wait(timeout=10)
        elif server:
            with suppress(ProcessLookupError):
                os.kill(server["pid"], signal.SIGTERM)
        # Reap an exited launcher first. On macOS killpg on a zombie can return EPERM.
        if not windows and initial.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(initial.pid, signal.SIGTERM)
        initial.wait(timeout=5)


def test_cancel_is_bound_to_transaction_and_stage(tmp_path):
    path = runtime.runtime_dir(tmp_path)
    tx = {"id": "one"}
    updater.save(path, tx, "draining")
    assert updater.cancel(path) == {"status": "cancelling"}
    assert updater.cancelled(path, tx)
    updater.save(path, tx, "cutover")
    with pytest.raises(updater.UpdateError, match="no cancellable"):
        updater.cancel(path)
    updater.save(path, {"id": "two"}, "staged")
    assert not updater.cancelled(path, {"id": "two"})


def test_readonly_discovery_etag_and_cooldown(monkeypatch):
    import asyncio

    from backend.api.updates import Discovery

    monkeypatch.setenv("NEKO_UPDATE_ENABLED", "1")
    manifest, _ = manifest_for()
    calls = []

    def discover(etag):
        calls.append(etag)
        return (None, etag) if etag else (manifest, '"version-etag"')

    monkeypatch.setattr(release, "discover", discover)

    async def check():
        state = Discovery()
        await state.check()
        await state.check()
        assert state.latest is manifest
        assert calls == [""]
        state.checked_at = float("-inf")
        await state.check()
        assert calls == ["", '"version-etag"']
        assert state.latest is manifest

    asyncio.run(check())


def test_replacement_rejects_wrong_version_and_build(tmp_path, monkeypatch):
    path = runtime.runtime_dir(tmp_path)
    previous = {"pid": 11, "started_at": "before"}
    candidate = {"pid": 22, "started_at": "after"}
    runtime.write_json(path / "server.json", candidate)
    health = {**candidate, "version": VERSION, "build_id": "old"}
    monkeypatch.setattr(server_ctl, "probe", lambda *_: health)
    monkeypatch.setattr(server_ctl, "POLL", 0.001)
    with pytest.raises(server_ctl.RestartError, match="did not pass"):
        server_ctl.replacement(None, path, previous, 0.03, expected_version=TARGET)
    health["version"] = TARGET
    with pytest.raises(server_ctl.RestartError, match="did not pass"):
        server_ctl.replacement(None, path, previous, 0.03, expected_version=TARGET, expected_build="new")
    health["build_id"] = "new"
    assert server_ctl.replacement(None, path, previous, 0.03, expected_version=TARGET, expected_build="new") == 22


def test_cli_status_missing_runtime_is_read_only(tmp_path):
    env = {**os.environ, "PERSONAL_AGENT_HOME": str(tmp_path), "NEKO_UPDATE_ENABLED": "0"}
    output = subprocess.check_output(
        [sys.executable, "-m", "backend.ops.updater", "status"],
        cwd=PROJECT_ROOT, env=env, text=True,
    )
    assert json.loads(output) == {"status": "idle"}
    assert not (tmp_path / "runtime").exists()


@pytest.mark.skipif(fs_security.IS_WINDOWS, reason="POSIX directory durability")
@pytest.mark.parametrize("operation", ["backup", "cutover"])
def test_publish_reports_directory_fsync_failure(tmp_path, monkeypatch, operation):
    import errno
    import stat

    from backend.ops import update_deploy

    real_fsync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "directory I/O failed")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    if operation == "backup":
        monkeypatch.setattr(storage, "ROOT", tmp_path)
        db_path = tmp_path / "agent.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE proof (value TEXT)")
        output = tmp_path / "snapshot.sqlite3"
        with pytest.raises(OSError, match="directory I/O failed") as exc:
            storage.backup_database(output)
        assert output.is_file()  # Rename succeeded; only directory fsync failed.
    else:
        before, after = (tmp_path / name for name in ("before", "after"))
        before.mkdir()
        after.mkdir()
        output = tmp_path / "current"
        output.symlink_to(before)
        with pytest.raises(OSError, match="directory I/O failed") as exc:
            update_deploy.replace_link(output, after)
        assert output.resolve() == after
    assert exc.value.errno == errno.EIO


@pytest.mark.skipif(fs_security.IS_WINDOWS, reason="POSIX directory durability")
def test_directory_fsync_only_tolerates_unsupported_filesystems(tmp_path, monkeypatch):
    import errno

    def unsupported(fd):
        raise OSError(errno.ENOTSUP, "not supported")

    monkeypatch.setattr(os, "fsync", unsupported)
    fs_security.fsync_dir(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs_security.fsync_dir(tmp_path / "missing")
