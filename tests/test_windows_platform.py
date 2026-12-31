"""Cross-platform and native Windows Phase 1 contract tests."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core import (
    auth_token,
    file_lock,
    fs_security,
    network_addresses,
    process_control,
)
from backend.ops import release, server_ctl, server_runner, update_deploy, win_junction
from backend.ops import server_runtime as runtime
from backend.runtime.adapters.copilot_windows import resolve_shim

windows = pytest.mark.skipif(sys.platform != "win32", reason="native Windows contract")


def test_file_lock_non_blocking_contention_and_release(tmp_path):
    lock_path = tmp_path / "phase1.lock"
    fd1 = file_lock.open_exclusive_lock_file(lock_path, blocking=False)
    try:
        with pytest.raises(BlockingIOError):
            file_lock.open_exclusive_lock_file(lock_path, blocking=False)
    finally:
        os.close(fd1)

    fd2 = file_lock.open_exclusive_lock_file(lock_path, blocking=False)
    os.close(fd2)


def test_windows_lock_uses_private_descriptor_without_reopening_new_file(tmp_path, monkeypatch):
    path = tmp_path / "test.lock"
    opened, protected = [], []

    def open_file(path, flags, **options):
        opened.append((flags, options))
        return os.open(path, flags, 0o600)

    with monkeypatch.context() as patch:
        patch.setattr(fs_security, "IS_WINDOWS", True)
        patch.setattr(fs_security, "open_regular_nofollow", open_file)
        patch.setattr(fs_security, "protect_private_fd", protected.append)
        patch.setattr(fs_security, "verify_private_path", lambda *args, **kwargs: None)
        first = file_lock.open_exclusive_lock_file(path)
        os.close(first)
        os.close(file_lock.open_exclusive_lock_file(path))
    assert opened == [
        (os.O_RDWR | os.O_CREAT | os.O_EXCL, {"write_dac": True, "share_delete": False}),
        (os.O_RDWR | os.O_CREAT | os.O_EXCL, {"write_dac": True, "share_delete": False}),
        (os.O_RDWR, {"share_delete": False}),
    ]
    assert protected == [first]


@windows
def test_file_lock_is_private_at_creation_and_never_reprotects_existing_file(tmp_path, monkeypatch):
    path = tmp_path / "private.lock"
    protect_fd = fs_security.protect_private_fd
    protected = []

    def check_then_protect(fd):
        # Before SetSecurityInfo, the creation-time DACL must already be protected.
        fs_security.verify_private_path(path, fd=fd, secret=True, protected=True)
        protected.append(fd)
        protect_fd(fd)

    monkeypatch.setattr(fs_security, "protect_private_fd", check_then_protect)
    fd = file_lock.open_exclusive_lock_file(path)
    try:
        with pytest.raises(PermissionError):
            fs_security.unlink_force(path)
    finally:
        os.close(fd)
    os.close(file_lock.open_exclusive_lock_file(path))
    assert protected == [fd]


@windows
def test_file_lock_does_not_follow_reparse_point(tmp_path):
    import _winapi

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "lock"
    _winapi.CreateJunction(str(target), str(link))
    with pytest.raises((OSError, ValueError)):
        file_lock.open_exclusive_lock_file(link)
    assert link.is_dir() and not list(target.iterdir())


def test_private_dir_and_file_fail_closed_verification(tmp_path):
    private_dir = fs_security.ensure_private_dir(tmp_path / "runtime")
    fs_security.verify_private_path(private_dir, secret=True, is_dir=True)

    secret_file = private_dir / "secret.txt"
    fs_security.atomic_write_text(secret_file, "top-secret\n", private=True)
    fs_security.verify_private_path(secret_file, secret=True, is_dir=False)

    if fs_security.IS_WINDOWS:
        # A regular file inherits even a private parent ACL, but secrets must have
        # their own protected DACL.
        unprotected = tmp_path / "inherited.txt"
        unprotected.write_text("value\n", encoding="utf-8")
        with pytest.raises(ValueError, match="overly permissive"):
            fs_security.verify_private_path(unprotected, secret=True, is_dir=False)
        fs_security.protect_private_path(unprotected, is_dir=False)
        fs_security.verify_private_path(unprotected, secret=True, is_dir=False)


@pytest.mark.parametrize("kind", ["absolute", "empty", "traversal", "nested_traversal", "nul"])
@pytest.mark.parametrize("writing", [False, True])
def test_confined_regular_rejects_invalid_relative_path_before_io(tmp_path, kind, writing):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"unchanged")
    relative = {
        "absolute": outside,
        "empty": Path("."),
        "traversal": Path("..", outside.name),
        "nested_traversal": Path("new", "..", outside.name),
        "nul": Path("new", "bad\0name"),
    }[kind]
    root = tmp_path / "workspace"
    root.mkdir()
    with pytest.raises(ValueError, match="Invalid relative path"), fs_security.open_confined_regular(
        root, relative, writing=writing, create_parents=True,
    ):
        pytest.fail("accepted an invalid relative path")
    assert outside.read_bytes() == b"unchanged"
    assert not list(root.iterdir())


def test_confined_regular_read_create_and_reject_directory_link(tmp_path):
    root, outside = tmp_path / "workspace", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    relative = Path("nested", "路径", "data.txt")
    with fs_security.open_confined_regular(root, relative, writing=True, create_parents=True) as stream:
        stream.write(b"ok")
    with fs_security.open_confined_regular(root, relative) as stream:
        assert stream.read() == b"ok"
    link = root / "link"
    if fs_security.IS_WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    for target in (Path("link", "new", "file"), Path("link", "file")):
        with pytest.raises(OSError), fs_security.open_confined_regular(
            root, target, writing=True, create_parents=True,
        ):
            pytest.fail("followed directory link")
    with pytest.raises(OSError), fs_security.open_confined_regular(
        link, Path("new", "file"), writing=True, create_parents=True,
    ):
        pytest.fail("followed root link")
    assert not list(outside.iterdir())


@windows
def test_confined_junction_swap_never_creates_outside(tmp_path):
    import _winapi
    from threading import Event

    root, outside = tmp_path / "root", tmp_path / "outside"
    entry, parked = root / "segment", root / "junction"
    entry.mkdir(parents=True)
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(parked))
    stop, swapped = Event(), Event()

    def swap():
        count = 0
        while not stop.is_set():
            backup = root / f"original-{count}"
            try:
                entry.rename(backup)
            except PermissionError:
                continue  # A pinned directory cannot be renamed.
            count += 1
            try:
                parked.rename(entry)
            except FileExistsError:
                continue  # The writer already recreated a real directory.
            swapped.set()
            time.sleep(0.0005)
            while True:
                try:
                    entry.rename(parked)
                    break
                except PermissionError:
                    time.sleep(0)
            try:
                backup.rename(entry)
            except FileExistsError:
                pass
            time.sleep(0.0005)
        return count

    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(swap)
        try:
            assert swapped.wait(5)
            written = rejected = 0
            for i in range(300):
                try:
                    with fs_security.open_confined_regular(
                        root, Path("segment", "nested", f"{i}.txt"), writing=True, create_parents=True,
                    ) as stream:
                        stream.write(b"inside")
                    written += 1
                except OSError:
                    rejected += 1
                time.sleep(0)
        finally:
            stop.set()
        assert task.result(timeout=5) > 1
    assert written and rejected
    assert not list(outside.iterdir())


def _set_test_dacl(path, extra_ace):
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    _, user, _ = fs_security._current_token_sids()
    sddl = f"D:P(A;;FA;;;{user}){extra_ace}"
    descriptor = ctypes.c_void_p()
    if not fs_security._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        fs_security._kernel32.LocalFree(descriptor)


@windows
def test_private_ntfs_rejects_inheritance_and_conditional_allow_ace(tmp_path):
    import ctypes

    path = fs_security.ensure_private_dir(tmp_path / "private") / "grant"
    path.write_bytes(b"private")
    with pytest.raises(ValueError, match="unprotected DACL"):
        fs_security.verify_private_path(path, secret=True)
    _set_test_dacl(path, "(XA;;FW;;;WD;(Member_of {SID(WD)}))")
    with pytest.raises(ValueError, match="ACE type 9"):
        fs_security.verify_private_path(path, secret=True)
    with os.fdopen(fs_security.open_regular_nofollow(path), "rb") as stream, pytest.raises(ValueError, match="ACE type 9"):
        fs_security.verify_trusted_executable_path(path, fd=stream.fileno())
    rc = fs_security._advapi32.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, None, None)
    if rc:
        raise ctypes.WinError(rc)
    try:
        with pytest.raises(ValueError, match="NULL DACL"):
            fs_security.verify_private_path(path, secret=True)
        with os.fdopen(fs_security.open_regular_nofollow(path), "rb") as stream, pytest.raises(ValueError):
            fs_security.verify_trusted_executable_path(path, fd=stream.fileno())
    finally:
        fs_security.protect_private_path(path)


@windows
@pytest.mark.parametrize(("target", "grant", "allowed"), [
    ("directory", "(A;OICIIO;GA;;;CO)", True),
    ("directory", "(A;OICI;GA;;;CO)", False),
    ("directory", "(A;;FR;;;CO)", False),
    ("file", "(A;OICIIO;GA;;;CO)", False),
    ("file", "(A;;FR;;;CO)", False),
    ("directory", "(A;OICIIO;FW;;;BU)", False),
    ("directory", "(A;;FW;;;BU)", False),
])
def test_trusted_executable_allows_only_inherit_only_creator_owner_on_directories(
    tmp_path, target, grant, allowed,
):
    folder = fs_security.ensure_private_dir(tmp_path / "bin")
    path = folder / "launcher.exe"
    fs_security.atomic_write_text(path, "stub", private=True)
    subject = folder if target == "directory" else path
    _set_test_dacl(subject, grant)
    expected = nullcontext() if allowed else pytest.raises(ValueError, match="Untrusted executable")
    try:
        with path.open("rb") as stream, expected:
            fs_security.verify_trusted_executable_path(path, fd=stream.fileno())
    finally:
        fs_security.protect_private_path(subject, is_dir=subject == folder)


def _npm_launcher(root):
    shim = root / "copilot.cmd"
    loader = root / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    loader.parent.mkdir(parents=True)
    loader.touch()
    shim.write_text("@echo off\n", encoding="utf-8")
    return shim, loader


@windows
def test_copilot_resolves_system_installed_node_on_path(tmp_path):
    executable = shutil.which("node")
    if not executable:
        pytest.skip("Node.js not installed")
    node = Path(executable)
    owner, _ = fs_security._inspect_windows_acl(node, None)
    if owner not in {fs_security._SYSTEM_SID, fs_security._ADMINS_SID, fs_security._TRUSTED_INSTALLER_SID}:
        pytest.skip("Node.js is not system-managed")
    shim, loader = _npm_launcher(tmp_path)
    assert list(map(Path, resolve_shim(shim, str(node.parent)))) == [node, loader]


@windows
@pytest.mark.parametrize(("owner", "trusted"), [
    ("S-1-5-18", True), ("S-1-5-32-544", True),
    ("S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", True),
    ("S-1-5-32-545", False),
])
def test_copilot_node_ownership_with_read_only_users(tmp_path, monkeypatch, owner, trusted):
    shim, loader = _npm_launcher(tmp_path)
    node = tmp_path / "node.exe"
    node.touch()
    inspect = fs_security._inspect_windows_acl

    def acl(path, fd, **options):
        if path == node:
            assert fd is not None and os.path.samestat(os.fstat(fd), node.stat())
            return owner, [("S-1-5-18", 0x1F01FF, 0), ("S-1-5-32-545", 0x1200A9, 0x10)]
        return inspect(path, fd, **options)

    monkeypatch.setattr(fs_security, "_inspect_windows_acl", acl)
    if trusted:
        assert resolve_shim(shim, "") == [str(node), str(loader)]
    else:
        with pytest.raises(ValueError, match="Untrusted executable"):
            resolve_shim(shim, "")


@windows
@pytest.mark.parametrize(("target", "trustee", "mask"), [
    ("node", "S-1-5-32-545", 0x2), ("node", "S-1-1-0", 0x40000000),
    ("node", "S-1-5-11", 0x40000), ("node", "S-1-3-0", 0x10000000),
    ("parent", "S-1-1-0", 0x40), ("loader", "S-1-5-32-545", 0x4),
])
def test_copilot_rejects_untrusted_install_writers(tmp_path, monkeypatch, target, trustee, mask):
    shim, loader = _npm_launcher(tmp_path)
    node = tmp_path / "node.exe"
    node.touch()
    untrusted = {"node": node, "parent": loader.parent, "loader": loader}[target]
    inspect = fs_security._inspect_windows_acl

    def acl(path, fd, **options):
        owner, grants = inspect(path, fd, **options)
        if path == untrusted:
            grants.append((trustee, mask, 0x10))
        return owner, grants

    monkeypatch.setattr(fs_security, "_inspect_windows_acl", acl)
    with pytest.raises(ValueError, match="Untrusted executable"):
        resolve_shim(shim, "")


@windows
def test_snapshot_polling_does_not_block_publication_or_revocation(tmp_path):
    path, ready, stop = (tmp_path / name for name in ("grant.json", "ready", "stop"))
    runtime.write_json(path, {"version": 0})
    reader = """
import json, os, sys, time
from pathlib import Path
from backend.core import fs_security
from backend.ops import server_runtime
from backend.runtime.app_mcp import _read_secure_file
path, ready, stop = map(Path, sys.argv[1:])
deadline = time.monotonic() + 20
reads = 0
with os.fdopen(fs_security.open_regular_nofollow(path), "rb") as held:
    ready.touch()
    while not stop.exists() and time.monotonic() < deadline:
        try:
            assert isinstance(server_runtime.read_json(path)["version"], int)
            assert isinstance(json.loads(_read_secure_file(path))["version"], int)
            reads += 1
        except FileNotFoundError:
            pass
    assert json.load(held) == {"version": 0}
assert reads > 0 and stop.exists(), reads
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", reader, str(path), str(ready), str(stop)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        for i in range(1, 80):
            runtime.write_json(path, {"version": i})
            if i % 3 == 0:
                fs_security.unlink_force(path)
        fs_security.unlink_force(path)
        assert not path.exists()
    finally:
        stop.touch()
        output, _ = proc.communicate(timeout=10)
    assert proc.returncode == 0, output


@windows
def test_resident_failed_revocation_does_not_clear_memory(tmp_path):
    from contextlib import AsyncExitStack

    from backend.runtime.adapters.resident_common import ResidentMcpHandle

    slot = ResidentMcpHandle(tmp_path, AsyncExitStack(), context={"active": True}, transport_token="test")
    runtime.write_json(slot.context_path, slot.context)
    fs_security.atomic_write_text(slot.secret_path, "test-secret", private=True)
    with slot.context_path.open("rb"), pytest.raises(PermissionError):
        slot.revoke()
    assert slot.context and slot.transport_token and slot.context_path.exists()
    slot.revoke()
    assert slot.context is None and not slot.transport_token
    assert not slot.context_path.exists() and not slot.secret_path.exists()


@windows
def test_staged_media_survives_cleanup_until_commit(memory_trust_home):
    from backend.core import media, storage

    root = memory_trust_home
    workspace = root / "outputs"
    workspace.mkdir(exist_ok=True)
    source = workspace / "picture.gif"
    source.write_bytes(bytes.fromhex("47494638396103000400800000"))
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('test','',?,0)",
            (runtime.timestamp(),),
        ).lastrowid
    with media.stage_image(
        source.name, allowed_roots={workspace: workspace}, workdir=workspace,
    ) as image:
        staged = image.directory / image.temporary
        orphan = image.directory / (".import-" + "a" * 32)
        orphan.touch()
        old = time.time() - 600
        for path in (staged, orphan):
            os.utime(path, (old, old))
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(media.cleanup).result(timeout=5)
        assert staged.exists() and not orphan.exists()
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            media.commit_image(db, image, message_id=mid)
    assert (root / "media" / image.relative).read_bytes() == source.read_bytes()
    assert not list(image.directory.glob(".import-*"))


def test_loopback_control_channel_with_acl_secret(tmp_path):
    rt = runtime.runtime_dir(tmp_path)
    secret = "0123456789abcdef0123456789abcdef"
    secret_file = rt / "control.secret"
    fs_security.atomic_write_text(secret_file, secret + "\n", private=True)

    started_at = runtime.timestamp()
    stopped: list[bool] = []
    fake_app = SimpleNamespace(
        state=SimpleNamespace(
            devices=SimpleNamespace(issue=lambda: {"code": "ABCD1234", "ttl_seconds": 600}),
            device_auth=lambda: (True, None),
            server_launch={"host": "0.0.0.0", "port": 8000},
        )
    )

    async def scenario():
        server = await asyncio.start_server(
            lambda r, w: server_ctl.handle_control(
                rt,
                ("standalone", []),
                r,
                w,
                app=fake_app,
                control_secret=secret,
                on_stop=lambda: stopped.append(True),
            ),
            host="127.0.0.1",
            port=0,
        )
        try:
            port = server.sockets[0].getsockname()[1]
            record = {
                "host": "0.0.0.0",
                "port": 8000,
                "pid": os.getpid(),
                "started_at": started_at,
                "control_host": "127.0.0.1",
                "control_port": port,
                "control_secret_file": str(secret_file),
            }
            runtime.write_json(rt / "server.json", record)

            # Valid secret succeeds
            reply = await asyncio.to_thread(
                server_ctl.request, record, {"action": "pair", "code_only": True}
            )
            assert reply["status"] == "ok"
            assert reply["code"] == "ABCD1234"

            # Wrong secret is rejected fail-closed
            wrong_secret = rt / "wrong.secret"
            fs_security.atomic_write_text(wrong_secret, "wrong\n", private=True)
            bad_record = {**record, "control_secret_file": str(wrong_secret)}
            with pytest.raises(server_ctl.RestartError, match="unauthorized"):
                await asyncio.to_thread(
                    server_ctl.request, bad_record, {"action": "pair", "code_only": True}
                )
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_process_identity_and_job_object_cleanup():
    ident = process_control.process_identity(os.getpid())
    assert ident is not None
    assert process_control.process_alive(os.getpid()) is True

    job = process_control.ProcessJob()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **process_control.subprocess_isolation_kwargs(),
    )
    try:
        if process_control.IS_WINDOWS:
            assert job.assign(child.pid)
        assert process_control.process_alive(child.pid)
        process_control.terminate_process_tree(child.pid, job=job, force=True)
        child.wait(timeout=5)
        assert not process_control.process_alive(child.pid)
    finally:
        job.close()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@windows
def test_windows_workspace_command_and_file_tools(tmp_path, monkeypatch):
    from backend.runtime import local_tools

    monkeypatch.setenv("HOST_TEST_TOKEN", "not-for-the-child")
    tools = local_tools.LocalTools(tmp_path)
    registry = tools.register_into(local_tools.ToolRegistry())
    assert "run_command" in registry.names()
    assert any(item["function"]["name"] == "run_command" for item in local_tools.TOOLS)
    code, output = asyncio.run(tools.run_command_result("Write-Output '中文 🐈'"))
    assert code == 0 and output.splitlines() == ["中文 🐈"]
    code, output = asyncio.run(tools.run_command_result(
        "Write-Output $env:USERPROFILE; Write-Output $env:TEMP; "
        "if (Test-Path Env:HOST_TEST_TOKEN) { throw 'ambient token' }"
    ))
    profile, temp = map(Path, output.splitlines())
    assert code == 0 and profile != Path.home() and temp != Path(os.environ["TEMP"])
    assert profile.parent == temp.parent and not temp.parent.exists()
    tools.write_file("sub/data.txt", "before")
    tools.edit_file("sub/data.txt", "before", "after")
    assert (tmp_path / "sub" / "data.txt").read_text(encoding="utf-8") == "after"


@windows
def test_windows_command_cwd_rejects_drive_root_and_junctions(tmp_path):
    from backend.runtime.local_tools import LocalTools

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    inside = workspace / "inside"
    inside.mkdir()
    tools = LocalTools(workspace)
    with pytest.raises(PermissionError):
        LocalTools(Path(workspace.anchor))
    with pytest.raises(PermissionError):
        tools.path("..", command_cwd=True)
    for name, target in (("external", outside), ("internal", inside)):
        link = workspace / name
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
        with pytest.raises(PermissionError):
            tools.path(name, command_cwd=True)
        with pytest.raises(PermissionError):
            LocalTools(link)


@pytest.mark.parametrize("command", [
    "Invoke-Expression 'Write-Output ignored'", "pwsh -EncodedCommand YQ==", "reg.exe DELETE HKCU",
    "icacls .", "certutil -urlcache", "Remove-Item -Recurse C:/", "rd /s C:/Windows",
    "format C:", "format.com D:", "Format-Volume -DriveLetter D",
    "rm -Recurse $env:USERPROFILE", "rmdir ~", "Start-Process something -Verb RunAs",
    "Get-Content .\\sec`rets.json", "Get-Content native\\copilot\\config.json",
    "Get-Content .docker\\config.json", "Get-Content .azure\\config", "Get-Content audit/safety.jsonl",
    "Get-Content .\\nested\\.env", "Get-Content 'spaced folder\\.ENV'",
    "Get-Content '{agent_root}/private-file'",
])
def test_windows_command_danger_and_credential_checks(memory_trust_home, tmp_path, monkeypatch, command):
    from backend.runtime.local_tools import LocalTools

    tools = LocalTools(tmp_path)
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    for folder in ("nested", "spaced folder"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / (".ENV" if folder.startswith("spaced") else ".env")).write_text("APP_TOKEN=test-fixture")
    with pytest.raises(PermissionError):
        tools._validate_command(command.format(agent_root=memory_trust_home), tmp_path)


@pytest.mark.parametrize("script", [
    "Get-Process | Format-Table", "Get-Process | Format-List", "Get-Date -Format yyyy",
    "git log --format=%H", "git format-patch", "ruff format", "npm run format", "str.format()",
])
def test_windows_command_allows_nondisk_formatting(tmp_path, script):
    from backend.runtime._windows_command import validate_windows_command

    validate_windows_command(script, (), tmp_path)


def test_windows_command_preflight_and_env(tmp_path, monkeypatch):
    import base64

    from backend.runtime import _windows_command as command

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pwsh.exe").touch()
    trusted = tmp_path / "system"
    trusted.mkdir()
    (trusted / "pwsh.exe").touch()
    monkeypatch.delenv("SYSTEMROOT", raising=False)
    assert command.resolve_powershell(workspace, os.pathsep.join(map(str, (workspace, trusted)))) == str(trusted / "pwsh.exe")
    with pytest.raises(PermissionError):
        command.resolve_powershell(workspace, str(workspace))
    script = "Write-Output '中文 🐈'"
    argv = command.build_powershell_argv("pwsh.exe", script)
    assert argv[1:-1] == ["-NoProfile", "-NonInteractive", "-NoLogo", "-EncodedCommand"]
    body = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert body.endswith(script)
    assert "try { [Console]::OutputEncoding = $OutputEncoding } catch {}" in body
    assert "[Console]::InputEncoding" not in body
    with pytest.raises(ValueError):
        command.build_powershell_argv("pwsh.exe", "a" * 8193)
    with pytest.raises(ValueError):
        command.build_powershell_argv("pwsh.exe", "🐈" * 8192)
    with command.private_scratch() as root:
        fs_security.verify_private_path(root, secret=True, is_dir=True)
        env = command.build_windows_env({"Path": "tools", "Gh_ToKeN": "fixture", "HOME": "real-home"}, root)
        assert env["PATH"] == "tools" and "GH_TOKEN" not in env
        assert env["USERPROFILE"] == env["HOME"] == str(root / "home")
        assert env["TEMP"] == env["TMP"] == str(root / "tmp")
    assert not root.exists()


def test_windows_private_scratch_retries_transient_cleanup_failure(monkeypatch):
    from backend.runtime import _windows_command as command

    delays = []
    cleanup = command.tempfile.TemporaryDirectory.cleanup

    def flaky_cleanup(scratch):
        if len(delays) < 3:
            raise PermissionError("temporary file is still in use")
        cleanup(scratch)

    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    monkeypatch.setattr(command, "sleep", delays.append)
    monkeypatch.setattr(command.tempfile.TemporaryDirectory, "cleanup", flaky_cleanup)
    with command.private_scratch() as root:
        assert root.is_dir()
    assert delays == [0.05, 0.1, 0.2] and not root.exists()


@pytest.mark.parametrize(("script", "level"), [("Write-Output 'hello'", "L0"), ("git commit -m 'fixture'", "L1")])
def test_windows_standard_command_uses_exact_one_time_approval(memory_trust_home, tmp_path, monkeypatch, script, level):
    from backend.core import storage
    from backend.runtime import local_tools
    from backend.safety.broker import ApprovalBroker
    from backend.safety.policy import PolicyEngine, SafetyContext, safety_context

    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    monkeypatch.setattr(storage, "web_search_settings", lambda: SimpleNamespace(full_access=False))
    policy = PolicyEngine()
    broker = ApprovalBroker(policy)
    monkeypatch.setattr("backend.safety.policy.get_policy_engine", lambda: policy)
    monkeypatch.setattr("backend.safety.broker.get_approval_broker", lambda: broker)
    calls = []

    async def run_command(command, **kwargs):
        calls.append(command)
        return "finished"

    tools = local_tools.LocalTools(tmp_path)
    monkeypatch.setattr(tools, "run_command", run_command)
    registry = tools.register_into(local_tools.ToolRegistry())
    args = {"command": script, "cwd": "."}
    ctx = SafetyContext(workdir=str(tools.base))
    with safety_context(ctx):
        baseline = policy.evaluate("run_command", args, cwd=str(tools.base))
    assert baseline.level == level
    if level == "L1":
        assert baseline.suggested_rule is not None
    call = {"function": {"name": "run_command", "arguments": args}}

    request = broker.request_and_wait

    async def confirm(name, decision, **kwargs):
        assert decision.level == "L1" and decision.suggested_rule is None
        assert decision.preview == args["command"]
        assert decision.fingerprint == baseline.fingerprint
        assert decision.canonical_resource == baseline.canonical_resource
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        create_pending = broker._create_pending_record

        def capture(*args, **kwargs):
            record = create_pending(*args, **kwargs)
            loop.call_soon_threadsafe(ready.set_result, record)
            return record

        monkeypatch.setattr(broker, "_create_pending_record", capture)
        approval = asyncio.create_task(request(name, decision, **kwargs))
        pending = await asyncio.wait_for(ready, 5)
        assert not calls
        assert pending["command_preview"] == args["command"]
        with pytest.raises(ValueError):
            broker.resolve(pending["id"], "rule")
        broker.resolve(pending["id"], "once")
        grant = await approval
        tokens.append(grant.token)
        return grant

    tokens = []
    monkeypatch.setattr(broker, "request_and_wait", confirm)
    with safety_context(ctx):
        assert "finished" in asyncio.run(registry.execute(call))
    assert calls == [args["command"]]
    assert not broker.verify_and_consume_token(tokens[0], baseline.fingerprint, action="run_command",
                                              payload=args, attempt=None, resource=baseline.canonical_resource)


def test_windows_host_probe_executes_fixed_argv_without_shell(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from backend.agent import checks

    exe = str(tmp_path / "sample.exe")
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    monkeypatch.setattr(checks, "configured", lambda: {("sample.exe", "version"): exe})
    monkeypatch.setenv("HOST_TEST_TOKEN", "host-fixture")
    calls = []

    @asynccontextmanager
    async def launch(argv, cwd, env, **kwargs):
        calls.append(Path(cwd))
        assert argv == [exe, "--version"] and "HOST_TEST_TOKEN" not in env
        assert env["TEMP"] == str(Path(cwd) / "tmp")
        reader = asyncio.StreamReader()
        reader.feed_data(b"Sample 1.0\n")
        reader.feed_eof()

        async def wait():
            return 0

        yield SimpleNamespace(stdin=SimpleNamespace(close=lambda: None), stdout=reader, wait=wait)

    monkeypatch.setattr(checks, "managed_process", launch)
    for result in (checks.check_cli("sample.exe", "version"), asyncio.run(checks.watch_probe("sample.exe", "version"))):
        assert result["ok"] and result["output"] == "Sample 1.0"
    assert len(calls) == 2 and not any(path.exists() for path in calls)


@windows
@pytest.mark.parametrize("cancel", [False, True])
def test_windows_command_reaps_descendants(tmp_path, cancel):
    from backend.runtime.local_tools import LocalTools

    pid_file = tmp_path / "pid.txt"
    exe = getattr(sys, "_base_executable", sys.executable).replace("'", "''")
    child_args = "-c \"import time; time.sleep(60)\""
    # A noninteractive PowerShell process launches a child that would outlive it
    # in the absence of a Job, and reports that child's PID before waiting.
    command = (f"$p = Start-Process -FilePath '{exe}' -ArgumentList '{child_args}' -PassThru; "
               "$p.Id | Set-Content pid.txt; Start-Sleep -Seconds 60")

    async def scenario():
        token = asyncio.Event()
        task = asyncio.create_task(LocalTools(tmp_path).run_command_result(
            command, timeout_sec=12 if cancel else 4, cancel_event=token,
        ))
        async with asyncio.timeout(10):
            while not task.done():
                if pid_file.exists() and pid_file.stat().st_size:
                    break
                await asyncio.sleep(0.02)
        if cancel:
            assert not task.done()
            token.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)[0] is None
        pid = int(pid_file.read_text().strip())
        assert not process_control.process_alive(pid)

    asyncio.run(scenario())


@windows
def test_resident_rss_counts_windows_working_set():
    from backend.runtime.adapters import resident_common

    rss, _ = asyncio.run(resident_common.resources({os.getpid()}))
    assert rss > 0


_FAST_FORK = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         stdout=sys.stdout, stderr=sys.stderr)
print(os.getpid(), child.pid, flush=True)
if sys.argv[1] == "wait":
    time.sleep(30)
"""


@windows
@pytest.mark.parametrize("leader_exits", [False, True], ids=["fast-fork-cancel", "leader-exits-first"])
def test_managed_job_kills_fast_descendants_and_bounds_pipe_cleanup(tmp_path, leader_exits):
    from backend.runtime.adapters.process import managed_process

    async def scenario():
        ready = asyncio.Event()
        pids = []

        async def run():
            executable = sys._base_executable if leader_exits else sys.executable
            async with managed_process(
                [executable, "-c", _FAST_FORK, "exit" if leader_exits else "wait"],
                str(tmp_path), capture_stderr=True,
            ) as proc:
                line = await asyncio.wait_for(proc.stdout.readline(), 5)
                leader, child = map(int, line.split())
                pids.extend({proc.pid, leader, child})
                assert child in proc._neko_job.process_ids()
                if leader_exits:
                    async with asyncio.timeout(5):
                        while proc.returncode is None:  # noqa: ASYNC110
                            await asyncio.sleep(0.01)
                    assert proc.returncode == 0 and process_control.process_alive(child)
                ready.set()
                if not leader_exits:
                    await asyncio.Future()

        task = asyncio.create_task(run())
        await asyncio.wait_for(ready.wait(), 8)
        start = time.monotonic()
        if leader_exits:
            await asyncio.wait_for(task, 3)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        assert time.monotonic() - start < 3
        assert pids and not any(process_control.process_alive(pid) for pid in pids)

    asyncio.run(scenario())


@windows
@pytest.mark.parametrize("writers", [(1, 2), (2,)], ids=["both-pipes", "stderr-only"])
def test_managed_cleanup_does_not_require_pipe_eof(tmp_path, writers):
    import _winapi

    from backend.runtime.adapters.process import managed_process

    # Hold copies of the child's two writers in the test process, outside its
    # Job. Even terminating every member of the Job cannot produce EOF here.
    code = """
import _winapi, msvcrt, sys
parent = _winapi.OpenProcess(0x40, False, int(sys.argv[1]))
try:
    print(*[_winapi.DuplicateHandle(_winapi.GetCurrentProcess(), msvcrt.get_osfhandle(fd),
                                    parent, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
            for fd in map(int, sys.argv[2:])], flush=True)
finally:
    _winapi.CloseHandle(parent)
"""

    async def scenario():
        copies = []

        def close_writers():
            while copies:
                _winapi.CloseHandle(copies.pop())

        guard = asyncio.get_running_loop().call_later(6, close_writers)
        try:
            async with managed_process(
                [sys._base_executable, "-c", code, str(os.getpid()), *map(str, writers)],
                str(tmp_path), capture_stderr=True,
            ) as proc:
                copies.extend(map(int, (await asyncio.wait_for(proc.stdout.readline(), 3)).split()))
                assert len(copies) == len(writers)
                start = time.monotonic()
            assert time.monotonic() - start < 3
            assert proc.returncode is not None and proc._transport.is_closing()
        finally:
            guard.cancel()
            close_writers()

    asyncio.run(scenario())


@windows
def test_failed_job_assignment_never_runs_child_and_reaps_unassigned_tree(tmp_path, monkeypatch):
    from backend.runtime.adapters.process import (
        managed_process,
        terminate_process_group,
    )

    marker = tmp_path / "ran"
    killed = []
    terminate = process_control._win32_terminate_tree

    def track(pid):
        killed.append(pid)
        terminate(pid)

    monkeypatch.setattr(process_control, "_win32_terminate_tree", track)
    monkeypatch.setattr(process_control._kernel32, "AssignProcessToJobObject", lambda *_: False)

    async def scenario():
        start = time.monotonic()
        async with asyncio.timeout(3):
            with pytest.raises(OSError, match="assign suspended"):
                async with managed_process(
                    [sys.executable, "-c", "import pathlib; pathlib.Path('ran').touch()"], str(tmp_path),
                ):
                    pytest.fail("resumed before Job assignment")
        assert time.monotonic() - start < 3
        assert killed and not process_control.process_alive(killed[0])
        assert not marker.exists()

        # An already running, unbound tree must also be reaped bottom-up.
        proc = await asyncio.create_subprocess_exec(
            sys._base_executable, "-c", _FAST_FORK, "wait", stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, **process_control.subprocess_isolation_kwargs(),
        )
        proc._neko_job = process_control.ProcessJob()
        try:
            leader, child = map(int, (await asyncio.wait_for(proc.stdout.readline(), 5)).split())
            assert not proc._neko_job.assign(leader)
        finally:
            await asyncio.wait_for(terminate_process_group(proc), 3)
        assert leader in killed
        assert not process_control.process_alive(leader)
        assert not process_control.process_alive(child)

    asyncio.run(scenario())


@windows
@pytest.mark.parametrize("already_closed", [True, False], ids=["before-launch", "before-resume"])
def test_watchdog_never_runs_child_after_eof_with_delayed_reader(monkeypatch, already_closed):
    from backend.plugins import _service_watchdog as watchdog

    # The stdin reader gets no CPU time during startup. Only the synchronous
    # probes can see that the host closed its end of the real pipe.
    monkeypatch.setattr(watchdog.threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(process_control._kernel32, "ResumeThread", lambda _: pytest.fail("resumed after EOF"))
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb") as host:
        monkeypatch.setattr(sys, "stdin", stdin)
        pids = []
        if already_closed:
            host.close()
            monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("launched after EOF"))
        else:
            owner = process_control._kernel32.GetProcessIdOfThread

            def close_during_thread_lookup(thread):
                pid = owner(thread)
                pids.append(pid)
                host.close()
                return pid

            monkeypatch.setattr(process_control._kernel32, "GetProcessIdOfThread", close_during_thread_lookup)
        assert watchdog.main([sys.executable, "-c", "pass"]) == 0
        if not already_closed:
            assert len(pids) == 1 and not process_control.process_alive(pids[0])


@windows
def test_watchdog_assignment_failure_reaps_suspended_child(tmp_path):
    code = """
import sys
from backend.core import process_control
from backend.plugins import _service_watchdog
process_control._kernel32.AssignProcessToJobObject = lambda *_: False
terminate = process_control._win32_terminate_tree
def track(pid):
    print(pid, flush=True)
    terminate(pid)
process_control._win32_terminate_tree = track
sys.exit(_service_watchdog.main([sys.executable, '-c', "import pathlib; pathlib.Path('ran').touch()"]))
"""
    with subprocess.Popen(
        [sys.executable, "-c", code], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(runtime.PROJECT_ROOT)},
    ) as watchdog:
        assert watchdog.wait(timeout=8) == 127
        child = int(watchdog.stdout.read())
    assert not process_control.process_alive(child)
    assert not (tmp_path / "ran").exists()


def test_windows_interface_addresses_and_pairing(monkeypatch):
    if sys.platform == "win32":
        addrs = network_addresses.interface_addresses()
        assert isinstance(addrs, list)
        for name, addr in addrs:
            assert isinstance(name, str)
            assert isinstance(addr, (ipaddress.IPv4Address, ipaddress.IPv6Address))

    # Virtual/proxy adapter prefixes (including Windows vEthernet/WSL/Clash) are filtered out.
    monkeypatch.setattr(
        network_addresses,
        "interface_addresses",
        lambda: [
            ("vEthernet (WSL)", ipaddress.ip_address("172.24.0.1")),
            ("FlClash", ipaddress.ip_address("198.18.0.1")),
            ("WLAN", ipaddress.ip_address("192.168.1.25")),
        ],
    )
    endpoints = network_addresses.pairing_addresses(
        {"host": "0.0.0.0", "port": 8000}, token=True
    )
    assert endpoints["lan_reachable"] is True
    assert endpoints["endpoints"] == [
        {"url": "http://192.168.1.25:8000/", "label": "192.168.1.25:8000", "scope": "lan"}
    ]


def test_master_token_lifecycle_cross_platform(tmp_path, monkeypatch):
    for key in ("PERSONAL_AGENT_TOKEN", "AGENT_TOKEN", "AGENT_LAN"):
        monkeypatch.delenv(key, raising=False)
    cfg = auth_token.resolve_master_token(tmp_path)
    assert cfg.source == "auto"
    assert cfg.path == tmp_path / "token"
    assert len(cfg.value) >= 43
    fs_security.verify_private_path(cfg.path, secret=True, is_dir=False)
    assert auth_token.resolve_master_token(tmp_path) == cfg


def test_server_runner_startup_uses_loopback_control_on_windows(tmp_path, monkeypatch):
    if not fs_security.IS_WINDOWS:
        pytest.skip("Windows loopback control server test")
    from backend import app as web

    async def fake_super_startup(self, sockets=None):
        self.started = True

    async def fake_resume(_path):
        return None

    monkeypatch.setattr(server_runner.uvicorn.Server, "startup", fake_super_startup)
    monkeypatch.setattr(server_ctl, "resume_external", fake_resume)
    monkeypatch.setitem(web.app.state._state, "server_launch", {"host": "127.0.0.1", "port": 0})
    srv = server_runner.Server(
        server_runner.uvicorn.Config(web.app, host="127.0.0.1", port=0),
        None,
        tmp_path,
        ("standalone", []),
        app_obj=web.app,
        control_secret="test-secret",
    )

    async def run():
        await srv.startup()
        assert srv.control is not None
        assert web.app.state.server_launch["control_port"] > 0
        srv.control.close()
        await srv.control.wait_closed()

    asyncio.run(run())


def test_real_server_runner_startup_health_pair_and_graceful_stop(tmp_path):
    """End-to-end smoke test: boot real server_runner, query /api/health, issue pair code via control channel, stop cleanly."""
    import json
    import socket

    import httpx

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    home = tmp_path / "home"
    env = {
        **os.environ,
        "PERSONAL_AGENT_HOME": str(home),
        "AGENT_HOME": str(home),
        "NEKO_NO_BANNER": "1",
        "PYTHONUTF8": "1",
        "AGY_BIN": "",
        "CODEX_BIN": "",
        "CLAUDE_BIN": "",
        "DEEPSEEK_API_KEY": "",
    }
    env.pop("AGENT_TOKEN", None)
    env.pop("PERSONAL_AGENT_TOKEN", None)
    env.pop("AGENT_LAN", None)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "backend.ops.server_runner",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--timeout-graceful-shutdown",
            "5",
        ],
        cwd=str(runtime.PROJECT_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **process_control.subprocess_isolation_kwargs(),
    )
    try:
        server_json = home / "runtime" / "server.json"
        deadline = time.monotonic() + 20
        health = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read().decode("utf-8", errors="replace") if proc.stdout else ""
                pytest.fail(f"server_runner exited early ({proc.returncode}): {out}")
            if server_json.is_file():
                try:
                    with httpx.Client(timeout=1.5, trust_env=False) as client:
                        resp = client.get(f"http://127.0.0.1:{port}/api/health")
                        if resp.status_code == 200 and resp.json().get("status") == "ok":
                            health = resp.json()
                            break
                except httpx.HTTPError:
                    pass
            time.sleep(0.15)
        assert health is not None, "server_runner did not become healthy in time"
        assert process_control.is_same_or_descendant(health["pid"], proc.pid)

        # Issue pairing code over the real control channel via server_ctl CLI
        pair_res = subprocess.run(
            [sys.executable, "-m", "backend.ops.server_ctl", "pair", "--code-only", "--json"],
            cwd=str(runtime.PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert pair_res.returncode == 0, pair_res.stderr
        pair_data = json.loads(pair_res.stdout)
        assert len(pair_data["code"]) == 8

        # Trigger graceful stop through the control channel
        record = runtime.read_json(server_json)
        runtime.write_json(
            home / "runtime" / "restart_status.json",
            {
                "id": "smoke-stop",
                "status": "stopping",
                "old_pid": record["pid"],
                "old_started_at": record["started_at"],
            },
        )
        stop_reply = server_ctl.request(record, {"action": "stop", "id": "smoke-stop"})
        assert stop_reply == {"status": "stopping"}
        proc.wait(timeout=15)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            process_control.terminate_process_tree(proc.pid, force=True)
            proc.wait(timeout=5)


@windows
def test_external_manager_restart_handoff_and_authenticated_service_stop(tmp_path):
    """Act as the external manager, never allowing the helper to spawn its own server."""
    import shlex
    import socket

    import httpx

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    home = tmp_path / "data"
    signal = tmp_path / "restart requested"
    env = {
        **os.environ, "PERSONAL_AGENT_HOME": str(home), "NEKO_NO_BANNER": "1",
        "NEKO_SERVICE_MANAGER": "winsw", "PYTHONUTF8": "1",
        "NEKO_RESTART_CMD": shlex.join([
            sys.executable, "-c", "import sys,pathlib; pathlib.Path(sys.argv[1]).touch()", str(signal),
        ]),
    }
    for key in ("AGENT_TOKEN", "PERSONAL_AGENT_TOKEN", "AGENT_LAN", "NEKO_ROLLBACK_CMD"):
        env.pop(key, None)
    common = {"cwd": runtime.PROJECT_ROOT, "env": env, "stdin": subprocess.DEVNULL}
    ctl = [sys.executable, "-m", "backend.ops.server_ctl"]
    processes = []
    registration = home / "runtime" / "server.json"

    def start():
        proc = subprocess.Popen([
            sys.executable, "-m", "backend.ops.server_runner", "--host", "127.0.0.1",
            "--port", str(port), "--timeout-graceful-shutdown", "5",
        ], **common, stdout=subprocess.DEVNULL, **process_control.subprocess_isolation_kwargs())
        processes.append(proc)
        deadline = time.monotonic() + 20
        with httpx.Client(timeout=1, trust_env=False) as client:
            while time.monotonic() < deadline and proc.poll() is None:
                if registration.is_file():
                    record = runtime.read_json(registration)
                    health = server_ctl.probe(client, record, home)
                    if runtime.same_instance(health, record):
                        assert record["policy"][0] == "hook" and record["managed_by"] == "external"
                        assert process_control.is_same_or_descendant(record["pid"], proc.pid)
                        return proc, record["pid"]
                time.sleep(0.1)
        pytest.fail(f"server failed to start: {proc.poll()}")

    def stop(proc):
        subprocess.run([*ctl, "service-stop"], **common, check=True, timeout=10)
        assert proc.wait(timeout=10) == 0
        assert not registration.exists()

    try:
        first, old_pid = start()
        restart = subprocess.Popen(
            [*ctl, "restart", "--wait-idle", "12", "--timeout", "20"], **common,
            stdout=subprocess.PIPE, text=True,
        )
        processes.append(restart)
        deadline = time.monotonic() + 20
        while not signal.exists() and restart.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert signal.exists(), server_ctl.restart_status(home / "runtime")
        assert first.poll() is None
        stop(first)
        replacement, new_pid = start()
        output, _ = restart.communicate(timeout=25)
        status = json.loads(output.splitlines()[-1])
        assert restart.returncode == 0 and status["status"] == "verified", status
        assert status["old_pid"] == old_pid != new_pid == status["new_pid"]
        assert not (home / "runtime" / "restart.handoff.json").exists()
        stop(replacement)
    finally:
        for proc in processes:
            if proc.poll() is None:
                process_control.terminate_process_tree(proc.pid, force=True)
                proc.wait(timeout=5)


def test_create_private_temp_file_has_owner_only_acl_before_write(tmp_path):
    """P0 regression: private temp file must already have restricted ACL/mode at creation time."""
    fd, temp_path = fs_security.create_private_temp_file(tmp_path, prefix=".sec-")
    try:
        # Verify ACL/mode BEFORE writing a single byte of secret data.
        fs_security.verify_private_path(temp_path, fd=fd, secret=True, is_dir=False)
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"secret-payload")
            handle.flush()
    finally:
        fs_security.unlink_force(temp_path)


def test_terminate_process_tree_falls_back_when_job_not_assigned(monkeypatch):
    """P1 regression: an unassigned or empty ProcessJob must never skip TerminateProcess fallback."""
    if not fs_security.IS_WINDOWS:
        pytest.skip("Windows ProcessJob fallback test")
    job = process_control.ProcessJob()
    try:
        assert not job.contains(999999)
        killed: list[int] = []
        monkeypatch.setattr(process_control, "_win32_terminate_pid", killed.append)
        process_control.terminate_process_tree(999999, job=job, force=True)
        assert killed == [999999]
    finally:
        job.close()


def _windows_installer():
    ps1 = (runtime.PROJECT_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
    start = ps1.index("$script = @'\n") + len("$script = @'\n")
    end = ps1.index("\n'@\n", start)
    ns: dict = {}
    exec(compile(ps1[start:end], "install.ps1", "exec"), ns)
    return ns


def _powershell(command, *args, check=True):
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", command, *args],
        env={
            **os.environ, "PYTHONUTF8": "1", "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        },
        cwd=runtime.PROJECT_ROOT, text=True, encoding="utf-8", errors="replace",
        capture_output=True, timeout=90, check=False,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


@windows
def test_start_ps1_treats_brackets_spaces_and_unicode_literally(tmp_path, monkeypatch):
    root = tmp_path / "work[1] 本地"
    for directory in ("backend/ops", "frontend/src", "frontend/dist", ".tools/bin"):
        (root / directory).mkdir(parents=True)
    (root / "frontend" / "dist" / "index.html").touch()
    (root / "start.ps1").write_bytes((runtime.PROJECT_ROOT / "start.ps1").read_bytes())
    (root / "backend" / "__init__.py").touch()
    (root / "backend" / "ops" / "server_runner.py").write_text(
        "import os, pathlib\n"
        "root = pathlib.Path.cwd()\n"
        "assert pathlib.Path(os.environ['PATH'].split(os.pathsep)[0]) == root / '.tools' / 'bin'\n"
        "(root / 'started').touch()\n", encoding="utf-8",
    )
    monkeypatch.setenv("NEKO_TEST_ROOT", str(root))
    _powershell("-Command", r"""
$ErrorActionPreference = 'Stop'
function npm { throw 'Unexpected frontend build' }
& (Join-Path $env:NEKO_TEST_ROOT 'start.ps1')
exit $LASTEXITCODE
""")
    assert (root / "started").is_file()


@windows
def test_install_ps1_skips_store_alias_and_broken_python(tmp_path, monkeypatch):
    alias = tmp_path / "WindowsApps"
    broken = tmp_path / "broken"
    for directory in (alias, broken):
        directory.mkdir()
        (directory / "python.exe").touch()
    root = tmp_path / "work[1] 🐈"
    monkeypatch.setenv("NEKO_TEST_ROOT", str(root))
    monkeypatch.setenv("NEKO_TEST_PATH", os.pathsep.join(map(str, (alias, broken, Path(sys.executable).parent))))
    result = _powershell("-Command", r"""
$env:PATH = $env:NEKO_TEST_PATH
& .\scripts\install.ps1 -DryRun -InstallDir $env:NEKO_TEST_ROOT
exit $LASTEXITCODE
""")
    assert f"Install directory: {root}" in result.stdout


def test_install_venv_cache_tracks_interpreter_path_and_version(tmp_path, monkeypatch):
    ns = _windows_installer()
    interpreter = SimpleNamespace(executable=str(tmp_path / "python.exe"), version_info=(3, 11, 0))
    monkeypatch.setitem(ns, "sys", interpreter)
    key = ns["venv_cache_key"]
    first = key("deps")
    interpreter.version_info = (3, 11, 1)
    upgraded = key("deps")
    interpreter.executable = str(tmp_path / "second" / "python.exe")
    assert len({first, upgraded, key("deps"), key("other-deps")}) == 4


def test_install_ps1_rejects_windows_path_traversal_and_reserved_names(tmp_path):
    """P0 regression: Windows installer unpack() must reject drive letters, backslashes, and reserved names."""
    import io
    import tarfile

    ns = _windows_installer()

    for bad_name in ("C:/outside/evil.txt", r"..\outside\evil.txt", "sub/CON.txt", "sub/file.. "):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name=bad_name)
            info.size = 4
            tar.addfile(info, io.BytesIO(b"evil"))
        archive = tmp_path / "bad.tar.gz"
        archive.write_bytes(buf.getvalue())
        dest = tmp_path / "out"
        dest.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match="unsafe|escapes"):
            ns["unpack"](archive, dest)


@pytest.fixture
def short_install_root():
    import tempfile

    # Leave room for a 64-character dependency hash and pip packages on
    # hosts without the Windows long-path policy enabled.
    with tempfile.TemporaryDirectory(dir=runtime.PROJECT_ROOT, prefix="install & ") as folder:
        yield Path(folder)


@windows
def test_powershell_offline_install_lock_and_interrupted_swap_recovery(tmp_path, short_install_root):
    import hashlib
    import io
    import tarfile

    ns = _windows_installer()
    root = short_install_root
    tag = "v1.0.0"
    archive = tmp_path / f"neko-agent-{tag}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, content in (("start.ps1", b"exit 0"), ("requirements.txt", b"")):
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    url = "https://release.example/" + archive.name
    manifest = {
        "schema_version": 1, "tag": tag, "version": tag[1:], "min_python": "3.11",
        "deps_sha256": hashlib.sha256(b"").hexdigest(), "tarball_url": url, "sha256": digest,
        "artifact": {"url": url, "size": archive.stat().st_size, "sha256": digest},
    }
    (tmp_path / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "SHA256SUMS.txt").write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    install = ["-File", r".\scripts\install.ps1", "-InstallDir", str(root), "-Archive", str(archive)]
    with ns["install_lock"](root):
        blocked = _powershell(*install, check=False)
        assert blocked.returncode and "installation lock" in blocked.stderr
        assert not (root / "releases").exists()
    _powershell(*install)
    current = root / "current"
    slot = root / "releases" / tag
    assert ns["_junction"](current) and current.resolve() == slot
    python = current / ".venv" / "Scripts" / "python.exe"
    subprocess.run([python, "-I", "-c", "import sys; assert sys.version_info >= (3,11)"], check=True, timeout=10)
    current.rename(root / ".current.prev.42.interrupted")
    # Recovery must happen at startup, even when the next archive is unusable.
    failed = _powershell(*install[:-1], str(tmp_path / "missing.tar.gz"), check=False)
    assert failed.returncode and current.resolve() == slot and python.is_file()
    _powershell(*install)
    assert (current / "start.ps1").is_file()
    assert not list(root.glob(".current.prev.*"))

    # A venv may already contain python.exe when the installer is interrupted.
    # Referenced environments are left alone; once unused, rebuild at the same path.
    venv = (slot / ".venv").resolve()
    ready = venv / ".neko-ready"
    ready.unlink()
    sentinel = venv / "interrupted"
    sentinel.touch()
    failure = _powershell(*install, check=False)
    assert failure.returncode and "still references" in failure.stderr
    assert sentinel.exists() and python.is_file() and not ready.exists()
    os.rmdir(current)
    os.rmdir(slot / ".venv")
    _powershell(*install)
    assert ready.is_file() and not sentinel.exists()
    subprocess.run([python, "-I", "-c", "import sys; assert sys.prefix != sys.base_prefix"], check=True, timeout=10)

    # A complete marker is insufficient when the base installation disappeared.
    (venv / "pyvenv.cfg").write_text(f"home = {root / 'missing'}\n", encoding="utf-8")
    assert not ns["_venv_runs"](venv)
    _powershell(*install)
    repaired = (slot / ".venv").resolve()
    assert repaired != venv
    subprocess.run(
        [repaired / "Scripts" / "python.exe", "-I", "-c", "import sys; assert sys.prefix != sys.base_prefix and sys.version_info >= (3, 11)"],
        check=True,
        timeout=10,
    )
    assert ready.exists()  # No in-place deletion of a published environment.


@windows
def test_slot_switch_validates_before_and_after_publish_and_rolls_back(tmp_path, monkeypatch):
    ns = _windows_installer()
    current = tmp_path / "current"
    old, new = tmp_path / "old", tmp_path / "new"
    for slot in (old, new):
        (slot / ".venv" / "Scripts").mkdir(parents=True)
        (slot / "start.ps1").touch()
    (old / ".venv" / "Scripts" / "python.exe").touch()
    ns["_switch_junction_safely"](current, old)
    with pytest.raises(ValueError, match="Incomplete"):
        ns["_switch_junction_safely"](current, new)
    assert current.resolve() == old
    (new / ".venv" / "Scripts" / "python.exe").touch()
    usable = ns["_usable"]

    def invalidate_published(path, link):
        if path == current and current.resolve() == new:
            backups = list(tmp_path.glob(".current.prev.*"))
            assert len(backups) == 1 and backups[0].resolve() == old
            return False
        return usable(path, link)

    monkeypatch.setitem(ns, "_usable", invalidate_published)
    with pytest.raises(ValueError, match="verification failed"):
        ns["_switch_junction_safely"](current, new)
    assert current.resolve() == old
    assert not list(tmp_path.glob(".current.*"))


@windows
def test_powershell_nssm_previews_require_non_system_account(tmp_path, monkeypatch):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setenv("NEKO_TEST_ROOT", str(tmp_path))
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = $env:NEKO_TEST_ROOT
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$source = { param($account) & .\scripts\windows\install-service.ps1 -Manager nssm -RepoRoot $root -ServiceUser $account }
$release = { param($account) & .\scripts\install.ps1 -DryRun -InstallDir $root -Service nssm -ServiceUser $account }
foreach ($preview in @($source, $release)) {
    foreach ($bad in @('', '  ', 'LocalSystem', 'SYSTEM', 'NT AUTHORITY\SYSTEM', 'S-1-5-18')) {
        try { & $preview $bad | Out-Null }
        catch {
            if ($_.Exception.Message -notmatch 'LocalSystem') { throw }
            continue
        }
        throw "Unsafe NSSM service account accepted: '$bad'"
    }
}
@{user=$user; source=(& $source $user); release=((& $release $user) -join "`n")} | ConvertTo-Json -Compress
"""
    previews = json.loads(_powershell("-Command", script).stdout)
    account = f'nssm set neko-agent ObjectName "{previews["user"]}" "<REPLACE_WITH_SERVICE_PASSWORD>"'
    for key in ("source", "release"):
        commands = previews[key].splitlines()
        assert [line for line in commands if " ObjectName " in line] == [account]
        assert commands.index(account) < commands.index("nssm start neko-agent")


@windows
def test_powershell_winsw_and_task_definitions(tmp_path, monkeypatch):
    import _winapi

    root = tmp_path / "A&B"
    (root / ".venv").mkdir(parents=True)
    _winapi.CreateJunction(str(Path(sys.executable).parent), str(root / ".venv" / "Scripts"))
    monkeypatch.setenv("NEKO_TEST_ROOT", str(root))
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = $env:NEKO_TEST_ROOT
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$user = $identity.Name
$installer = '.\scripts\windows\install-service.ps1'
$params = @{RepoRoot=$root; AgentHome=(Join-Path $root 'data & logs'); ServiceUser=$user}
foreach ($bad in @('', 'LocalSystem', 'NT AUTHORITY\SYSTEM')) {
    $refused = $false
    try { & $installer -Manager winsw -RepoRoot $root -ServiceUser $bad | Out-Null }
    catch { $refused = $true }
    if (-not $refused) { throw 'Unsafe service account accepted' }
}
[xml]$service = & $installer -Manager winsw @params -BindHost 127.0.0.1 -Port 8111
[xml]$task = & $installer -Manager startup-task @params -TaskXml
$release = & .\scripts\install.ps1 -DryRun -InstallDir $root -Service winsw -ServiceUser $user
if ($LASTEXITCODE -ne 0) { throw 'Installer dry run failed' }
[xml]$example = ($release -join "`n").Substring(($release -join "`n").IndexOf('<service>'))
foreach ($config in @($service, $example)) {
    if ($config.service.serviceaccount.username -ne $user) { throw 'Wrong service account' }
    $acl = [Security.AccessControl.RawSecurityDescriptor]::new($config.service.securityDescriptor).DiscretionaryAcl
    $aces = @($acl | Where-Object { $_.SecurityIdentifier -eq $identity.User })
    # Exactly CC/LC/SW/RP/WP/LO/RC; no DC/SD/WD/WO or other service administration rights.
    if ($aces.Count -ne 1 -or $aces[0].AceType -ne 'AccessAllowed' -or $aces[0].AccessMask -ne 0x200BD) {
        throw "Unexpected service account permissions: $($config.service.securityDescriptor)"
    }
}
$launcher = & $installer -Manager startup-task @params
@{service=$service.OuterXml; example=$example.OuterXml; task=$task.Task.OuterXml; launcher=$launcher} | ConvertTo-Json -Compress
"""
    result = _powershell("-Command", script, check=False)
    assert result.returncode == 0, result.stderr
    definitions = json.loads(result.stdout)
    for key in ("service", "example"):
        service = ET.fromstring(definitions[key])
        assert "A&amp;B" in definitions[key]
        assert service.findtext("autoRefresh") == "false"
        assert service.findtext("serviceaccount/username")
        assert service.find("serviceaccount/password") is not None
        assert service.findtext("serviceaccount/allowservicelogon") == "true"
        assert service.findtext("serviceaccount/prompt") == "console"
        assert service.findtext("stoparguments") == "-m backend.ops.server_ctl service-stop"
        assert service.findtext("executable") == service.findtext("stopexecutable")
        env = {el.attrib["name"]: el.attrib["value"] for el in service.findall("env")}
        assert env["NEKO_SERVICE_MANAGER"] == "winsw"
        assert env.get("NEKO_RESTART_MODE") != "standalone"
        monkeypatch.setenv("NEKO_RESTART_CMD", os.path.expandvars(env["NEKO_RESTART_CMD"]))
        mode, argv = runtime.launch_policy(tmp_path)
        assert mode == "hook" and Path(argv[0]).is_file()
        assert argv[-1] == "Restart-Service -Name neko-agent -ErrorAction Stop"
    task = ET.fromstring(definitions["task"])
    assert task.find(".//{*}BootTrigger") is not None
    assert task.findtext(".//{*}RestartOnFailure/{*}Count") == "255"
    assert task.findtext(".//{*}RestartOnFailure/{*}Interval") == "PT1M"
    assert task.findtext(".//{*}Principal/{*}LogonType") == "Password"
    launcher = definitions["launcher"]
    assert launcher.index("while ($true)") < launcher.index("Set-Location -LiteralPath")
    assert "'rolling_back'" in launcher


@windows
def test_service_name_applies_to_winsw_restart_and_every_nssm_command(tmp_path, monkeypatch):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setenv("NEKO_TEST_ROOT", str(tmp_path))
    result = _powershell("-Command", r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$installer = '.\scripts\windows\install-service.ps1'
$params = @{RepoRoot=$env:NEKO_TEST_ROOT; ServiceUser=[Security.Principal.WindowsIdentity]::GetCurrent().Name}
foreach ($bad in @('', 'invalid name', 'bad&name', ('x' * 65), "bad`n")) {
    try { & $installer -Manager winsw @params -ServiceName $bad | Out-Null }
    catch [System.Management.Automation.ParameterBindingException] { continue }
    throw 'Unsafe service name accepted'
}
$name = 'Neko.test_2-b'
[xml]$service = & $installer -Manager winsw @params -ServiceName $name
$nssm = & $installer -Manager nssm @params -ServiceName $name
@{service=$service.OuterXml; nssm=$nssm} | ConvertTo-Json -Compress
""")
    data = json.loads(result.stdout)
    service = ET.fromstring(data["service"])
    name = "Neko.test_2-b"
    assert service.findtext("id") == name and name in service.findtext("name")
    restart = service.find("env[@name='NEKO_RESTART_CMD']").attrib["value"]
    assert f"Restart-Service -Name '{name}' -ErrorAction Stop" in restart
    commands = [line for line in data["nssm"].splitlines() if line.startswith("nssm ")]
    assert commands and all(line.split()[2] == name for line in commands)


@pytest.mark.parametrize("layout,policy,readonly,can_apply", [
    ("slot", "standalone", False, True),
    ("slot", "requires_policy", False, False),
    ("slot", "standalone", True, False),
    ("checkout", "standalone", False, False),
    ("copied", "standalone", False, False),
])
def test_windows_update_capabilities(tmp_path, monkeypatch, layout, policy, readonly, can_apply):
    from fastapi.testclient import TestClient

    from backend import app as web
    from backend.api.updates import Discovery
    from backend.ops import updater

    home = tmp_path / "data"
    root = tmp_path / ("releases/v1.0.0" if layout == "slot" else layout)
    root.mkdir(parents=True)
    current = tmp_path / "current"
    if not fs_security.IS_WINDOWS:
        monkeypatch.setattr(update_deploy, "sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(win_junction, "is_junction", lambda path: path == current and path.is_symlink())
    if layout == "checkout":
        (root / ".git").mkdir()
    elif layout == "slot":
        (root / "RELEASE_META.json").touch()
        (root / "start.ps1").touch()
        if fs_security.IS_WINDOWS:
            win_junction.create_junction(current, root)
        else:
            current.symlink_to(root)
    monkeypatch.setattr(web.config, "ROOT", home)
    monkeypatch.setattr(web.config, "PROJECT_ROOT", root)
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setenv("NEKO_UPDATE_ENABLED", "1")
    monkeypatch.setenv("NEKO_UPDATE_READONLY", str(int(readonly)))
    discovery = Discovery()
    discovery.latest = {"version": "999.0.0"}
    monkeypatch.setitem(web.app.state._state, "update_discovery", discovery)
    monkeypatch.setitem(web.app.state._state, "server_launch", {"policy": (policy, [])})
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 1234))
    info = client.get("/api/version").json()
    assert info["update_available"] and info["can_check"]
    assert info["can_restart"] is (not readonly and policy == "standalone")
    assert info["can_apply"] is can_apply
    if layout == "slot":
        assert info["deploy_mode"] == "release_slot"
        assert "update_block_reason" not in info and "manual_update_commands" not in info

        def launch(path, project, command, *, expected):
            assert (path, project, command, expected) == (home / "runtime", root, "apply", "999.0.0")
            return {"status": "downloading"}

        monkeypatch.setattr(updater, "launch", launch)
        assert client.post("/api/system/update/apply").status_code == (202 if can_apply else 403 if readonly else 409)
    else:
        assert info["deploy_mode"] == "external" and info["update_block_reason"] == "windows_manual"
        expected = "git pull --ff-only" if layout == "checkout" else "install.ps1"
        assert expected in info["manual_update_commands"][0]
        result = client.post("/api/system/update/apply")
        assert result.status_code == 409 and expected in result.json()["detail"]
        for command in ("apply", "rollback"):
            with pytest.raises(updater.UpdateError, match=expected):
                updater.launch(home / "runtime", root, command)
        assert not (home / "runtime").exists()


@windows
def test_windows_live_junction_switch_recovery_and_shared_venv(tmp_path, monkeypatch):
    current = tmp_path / "current"
    old, new = [tmp_path / "releases" / tag for tag in ("v1.0.0", "v1.1.0")]
    cache = tmp_path / "venvs" / ("a" * 64)
    python = release.venv_python(cache)
    python.parent.mkdir(parents=True)
    python.write_bytes(b"shared interpreter sentinel")
    for slot in (old, new):
        slot.mkdir(parents=True)
        (slot / "start.ps1").touch()
        (slot / "RELEASE_META.json").touch()
        win_junction.create_junction(slot / ".venv", cache)
    win_junction.create_junction(current, old)
    assert update_deploy.deployment(old) == update_deploy.deployment(current) == "release_slot"
    win_junction.replace_junction(current, new)
    assert current.resolve() == new.resolve()
    # Simulate both an exception in the second rename and a hard interruption
    # between renames, with the old active link still parked alongside current.
    rename = Path.rename

    def fail_promotion(path, destination):
        if path.name.startswith(".current.next."):
            raise PermissionError("injected promotion failure")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_promotion)
        with pytest.raises(PermissionError, match="injected"):
            win_junction.replace_junction(current, old)
    assert current.resolve() == new.resolve()
    current.rename(tmp_path / ".current.prev.interrupted")
    win_junction.create_junction(tmp_path / ".current.next.interrupted", old)
    assert not current.exists()
    update_deploy.recover_current(tmp_path.resolve())
    assert current.resolve() == new.resolve()
    assert not list(tmp_path.glob(".current.*"))
    win_junction.replace_junction(current, old)
    win_junction.create_junction(new / "..venv.next.interrupted", cache)
    win_junction.create_junction(new / "..venv.prev.interrupted", cache)
    win_junction.remove_slot(new)
    assert not new.exists()
    assert (old / ".venv").resolve() == cache.resolve()
    assert python.read_bytes() == b"shared interpreter sentinel"


@windows
def test_windows_dependency_cache_uses_base_python(short_install_root, monkeypatch):
    assert sys.prefix != sys.base_prefix  # The Windows CI job runs in its native venv.
    cache = short_install_root / "venvs" / ("a" * 64)
    requirements = short_install_root / "requirements.txt"
    requirements.touch()
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    python = release.prepare_venv(cache, requirements)
    cfg = dict(line.split(" = ", 1) for line in (cache / "pyvenv.cfg").read_text(encoding="utf-8").splitlines())
    assert Path(cfg["home"]).resolve() == Path(sys._base_executable).resolve().parent
    assert not Path(cfg["home"]).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert python.is_file() and (cache / ".neko-ready").is_file()


def test_build_release_includes_windows_launch_scripts():
    """P1 regression: Release packaging must include start.ps1 and Windows install/service scripts."""
    from scripts import build_release

    for rel in (
        "start.ps1",
        "scripts/install.ps1",
        "scripts/windows/install-service.ps1",
        "scripts/windows/neko-agent.winsw.xml",
    ):
        assert rel in build_release.RELEASE_PATHS
        assert (runtime.PROJECT_ROOT / rel).is_file()


def test_media_import_name_matches_windows_and_posix_staging():
    from backend.core import media

    assert media._IMPORT_NAME.fullmatch(".import-" + "a" * 32)
    assert media._IMPORT_NAME.fullmatch(".import-" + "a" * 32 + "-" + "0" * 16)
    assert not media._IMPORT_NAME.fullmatch(".import-short")


def test_handle_control_rejects_non_ascii_control_secret_cleanly(tmp_path):
    import json

    rt = tmp_path / "runtime"
    rt.mkdir()
    runtime.write_json(
        rt / "server.json",
        {"pid": os.getpid(), "started_at": "2026-01-01T00:00:00+00:00"},
    )

    class _FakeWriter:
        def __init__(self):
            self.chunks: list[bytes] = []
            self.closed = False

        def write(self, data: bytes):
            self.chunks.append(data)

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(
            json.dumps(
                {
                    "action": "status",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "control_secret": "非ASCII口令🔑",
                }
            ).encode("utf-8")
            + b"\n"
        )
        reader.feed_eof()
        writer = _FakeWriter()
        await server_ctl.handle_control(
            rt, ("standalone", []), reader, writer, control_secret="ascii-secret-123"
        )
        assert writer.closed is True
        reply = json.loads(b"".join(writer.chunks).decode("utf-8"))
        assert "unauthorized" in reply["error"]

    asyncio.run(scenario())


def test_server_ctl_handoff_active_tracks_live_helper_identity(tmp_path):
    rt = tmp_path / "runtime"
    rt.mkdir()
    ident = process_control.process_identity(os.getpid())
    if ident is None:
        pytest.skip("process_identity unavailable")
    runtime.write_json(
        rt / "restart.handoff.json",
        {"pid": os.getpid(), "identity": ident, "id": "tx-1"},
    )
    assert server_ctl._handoff_active(rt) is True
    runtime.write_json(
        rt / "restart.handoff.json",
        {"pid": os.getpid(), "identity": "wrong-identity", "id": "tx-1"},
    )
    assert server_ctl._handoff_active(rt) is False
    assert not (rt / "restart.handoff.json").exists()


def test_service_supervisor_windows_start_stop_and_abrupt_host_exit(tmp_path):
    """Real Windows ServiceSupervisor test: piped start, clean stop, and abrupt host exit reap full process tree."""
    from backend.plugins.daemon import ServiceSupervisor
    from backend.runtime.adapters.process import managed_process

    if not fs_security.IS_WINDOWS:
        pytest.skip("Windows ServiceSupervisor watchdog lifecycle test")

    worker_script = tmp_path / "service_child.py"
    worker_script.write_text(
        "import json, os, subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(json.dumps({'child': os.getpid(), 'grandchild': grandchild.pid}), flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    exe_name = Path(sys.executable).stem

    def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not process_control.process_alive(pid):
                return True
            time.sleep(0.05)
        return not process_control.process_alive(pid)

    def _reap_recorded(pids):
        for role in ("grandchild", "child"):
            pid = pids.get(role)
            if pid and process_control.process_alive(pid):
                process_control.terminate_process_tree(pid, force=True)
        assert all(_wait_dead(pid) for pid in pids.values())

    # 1. Start with capture_output=True + clean supervisor.close() reaps child and grandchild
    pids1 = {}

    async def run_start_stop():
        sup = ServiceSupervisor(
            allowed=(exe_name,),
            data_dir=tmp_path / "svc1",
            get_secrets=lambda: {},
            changed=lambda: None,
        )
        try:
            proc = await sup.spawn(
                exe_name,
                (str(worker_script),),
                binary_path=sys.executable,
                capture_output=True,
            )
            assert proc.stdout is not None
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
            pids1.update(json.loads(raw))
            assert process_control.process_alive(pids1["child"])
            assert process_control.process_alive(pids1["grandchild"])
        finally:
            await sup.close()

    try:
        asyncio.run(run_start_stop())
        assert _wait_dead(pids1["child"]), f"child {pids1['child']} survived clean stop"
        assert _wait_dead(pids1["grandchild"]), f"grandchild {pids1['grandchild']} survived clean stop"
    finally:
        _reap_recorded(pids1)

    # 2. Abrupt host exit (hard kill of parent process) triggers watchdog EOF to reap child and grandchild
    pids2 = {}
    host_script = tmp_path / "abrupt_host.py"
    host_script.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from backend.plugins.daemon import ServiceSupervisor\n"
        "async def main():\n"
        "    worker, svc_dir, exe_name = sys.argv[1:4]\n"
        "    sup = ServiceSupervisor((exe_name,), Path(svc_dir), lambda: {}, lambda: None)\n"
        "    proc = await sup.spawn(exe_name, (worker,), binary_path=sys.executable, capture_output=True)\n"
        "    line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)\n"
        "    print('READY', line.decode().strip(), flush=True)\n"
        "    await asyncio.Future()\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )

    async def run_abrupt_exit():
        # Kill the interpreter, not a venv launcher that may reap its own Job on exit.
        async with managed_process(
            [sys._base_executable, str(host_script), str(worker_script), str(tmp_path / "svc2"), exe_name],
            str(runtime.PROJECT_ROOT),
            env={**os.environ, "PYTHONPATH": str(runtime.PROJECT_ROOT), "__PYVENV_LAUNCHER__": sys.executable},
            capture_stderr=True, limit=4096,
        ) as host_proc:
            try:
                assert host_proc.stdout is not None
                try:
                    line = await asyncio.wait_for(host_proc.stdout.readline(), timeout=15)
                except TimeoutError:
                    pytest.fail(f"Timed out waiting for READY: {bytes(host_proc.stderr_tail)!r}")
                assert line.startswith(b"READY "), (line, bytes(host_proc.stderr_tail))
                pids2.update(json.loads(line.removeprefix(b"READY ")))
                assert process_control.process_alive(pids2["child"])
                assert process_control.process_alive(pids2["grandchild"])
            finally:
                if host_proc.returncode is None:
                    host_proc.kill()
                await asyncio.wait_for(host_proc.wait(), timeout=5)
            # Check the watchdog before the outer test Job's fallback cleanup.
            for role, pid in pids2.items():
                assert await asyncio.to_thread(_wait_dead, pid), f"{role} {pid} survived abrupt host exit"

    try:
        asyncio.run(run_abrupt_exit())
    finally:
        _reap_recorded(pids2)


def test_storage_upload_health_and_briefing_work_without_posix_open_flags(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from backend.core import config, storage
    from backend.knowledge import dreaming, dreaming_briefing, dreaming_health
    from backend.runtime import step_summary

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()

    # 1. Confined upload read + exact newline preservation in storage.write
    saved = storage.save_upload_file(1, "sample.bin", b"PNGDATA", attachment_id=1)
    assert storage.upload_path(saved) == Path(saved)
    with storage.open_upload(saved) as fh:
        assert fh.read() == b"PNGDATA"

    md_path = tmp_path / "note.md"
    storage.write(md_path, "---\ntitle: test\n---\n")
    assert md_path.read_bytes() == b"---\ntitle: test\n---\n"
    storage.write(md_path, "---\r\ntitle: crlf\r\n")
    assert md_path.read_bytes() == b"---\r\ntitle: crlf\r\n"

    # 2. dreaming_health works cleanly and ignores symlink/junction targets
    now = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    assert dreaming_health.check(now) == []

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "current").write_text("CRITICAL should be ignored\n", encoding="utf-8")
    if fs_security.IS_WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(outside), str(tmp_path / "logs"))
        _winapi.CreateJunction(str(outside), str(tmp_path / "uploads" / "linked"))
        assert dreaming_health.check(now) == []
        assert storage.upload_path(str(tmp_path / "uploads" / "linked" / "current")) is None
        with pytest.raises(OSError):
            with storage.open_upload(str(tmp_path / "uploads" / "linked" / "current")):
                pass

    # 3. dreaming_briefing loads on-disk report_day JSON without POSIX O_NOFOLLOW/O_NONBLOCK
    day = now.date().isoformat()
    report_path = storage.MEM / "dreams" / f"{day}.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps({
            "day": day,
            "headline": "Windows briefing loaded",
            "language": "en",
            "topics": [],
            "stats": {"active_topics": 0, "open_todos": 0},
        }),
        encoding="utf-8",
    )
    with storage.database() as db:
        dreaming.queue_summary(db, day, "", {"report_day": day}, [], [])
        cards = dreaming_briefing.hub_cards(db, now, ready=True)
    dream_cards = [card for card in cards if card["kind"] == "dreaming"]
    assert len(dream_cards) == 1 and dream_cards[0]["headline"] == "Windows briefing loaded"

    # 4. POSIX workdir normalization still works on Windows
    assert step_summary.normalize_path("/workspace/demo/private", "/workspace/demo") == "private"



@windows
@pytest.mark.parametrize("unsafe_entry", ["root", "db", "wal", "upload_dir", "attachment"])
def test_windows_data_paths_fail_closed_before_startup(tmp_path, monkeypatch, unsafe_entry):
    from backend.core import storage

    root = tmp_path / "data"
    fs_security.ensure_private_data_root(root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    db = root / "agent.sqlite3"
    day = root / "uploads" / "day"
    day.mkdir(parents=True)
    attachment = day / "attachment.bin"
    sidecar = root / "agent.sqlite3-wal"
    for file in (db, sidecar, attachment):
        file.touch()
    target = {"root": root, "db": db, "wal": sidecar, "upload_dir": day, "attachment": attachment}[unsafe_entry]
    grant = "*S-1-5-32-545:(OI)(CI)R" if target.is_dir() else "*S-1-5-32-545:R"
    subprocess.run(["icacls.exe", str(target), "/grant", grant], check=True, capture_output=True)
    if unsafe_entry == "root":
        with pytest.raises(ValueError, match="not private"):
            runtime.runtime_dir(root)
        assert not (root / "runtime").exists()
    with pytest.raises(ValueError, match="not private"):
        storage.init()
    assert not storage.MEM.exists()


@windows
@pytest.mark.parametrize("disappears", [True, False])
def test_database_rechecks_busy_sidecar_and_still_rejects_unreadable_acl(tmp_path, monkeypatch, disappears):
    import ctypes

    from backend.core.storage_acl import verify_database

    path = tmp_path / "agent.sqlite3"
    sidecar = tmp_path / "agent.sqlite3-shm"
    sidecar.touch()
    inspect = fs_security._inspect_windows_acl

    def inspect_acl(entry, fd, **kwargs):
        if entry == sidecar:
            if disappears:
                sidecar.unlink()
            raise ctypes.WinError(5)
        return inspect(entry, fd, **kwargs)

    monkeypatch.setattr(fs_security, "_inspect_windows_acl", inspect_acl)
    if disappears:
        verify_database(path)
    else:
        with pytest.raises(ValueError, match="not private"):
            verify_database(path)


@windows
def test_windows_database_wal_and_attachments_inherit_private_dacl(tmp_path, monkeypatch):
    from backend.core import config, storage

    root = tmp_path / "data"
    # The parent's inheritable Users ACE must not reach the service data tree.
    subprocess.run(["icacls.exe", str(tmp_path), "/grant", "*S-1-5-32-545:(OI)(CI)R"],
                   check=True, capture_output=True)
    runtime.runtime_dir(root)
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    storage.init()
    config.router_workspace()
    with storage.database() as db:
        db.execute("CREATE TABLE test_acl (value TEXT)")
        db.execute("INSERT INTO test_acl VALUES ('private')")
        db.commit()
        upload = Path(storage.save_upload_file(1, "attachment.bin", b"private", attachment_id=1))
        _, user, _ = fs_security._current_token_sids()
        for path in (root / "agent.sqlite3", root / "agent.sqlite3-wal", root / "agent.sqlite3-shm", upload):
            owner, aces = fs_security._inspect_windows_acl(path, None, data=True)
            assert owner and {sid for sid, mask, _ in aces if mask} == {user}
    storage.init()  # Freshly created notes and upload directories must pass the next startup.


def test_windows_reaper_closes_job_and_transport_when_wait_is_cancelled(monkeypatch):
    from backend.runtime.adapters import process

    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    calls = []
    monkeypatch.setattr(process_control, "terminate_process_tree", lambda *a, **kw: calls.append("kill"))

    async def run():
        waiting = asyncio.Event()

        async def wait():
            waiting.set()
            await asyncio.Future()

        proc = SimpleNamespace(
            pid=1, returncode=None, wait=wait, stdin=None,
            _neko_job=SimpleNamespace(contains=lambda pid: True, close=lambda: calls.append("job")),
            _transport=SimpleNamespace(close=lambda: calls.append("transport")),
        )
        task = asyncio.create_task(process.terminate_process_group(proc))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == ["kill", "job", "transport"] and proc._neko_job is None

    asyncio.run(run())


def test_rejected_restart_handoff_releases_the_restart_lock(tmp_path, monkeypatch):
    path = runtime.runtime_dir(tmp_path)

    def failed_to_read_handoff(_path):
        raise PermissionError("handoff unavailable")

    monkeypatch.setattr(server_ctl, "_handoff_active", failed_to_read_handoff)
    with pytest.raises(PermissionError, match="handoff unavailable"):
        asyncio.run(server_ctl.schedule(path, {}, ("standalone", []), {}))
    os.close(runtime.lock_file(path / "restart.lock"))


def test_runner_closes_control_socket_if_serve_fails(tmp_path, monkeypatch):
    async def fail(self, sockets):
        self.control = await asyncio.start_server(self.handle_control, "127.0.0.1", 0)
        raise RuntimeError("resume check failed")

    monkeypatch.setattr(server_runner.uvicorn.Server, "serve", fail)
    server = server_runner.Server(server_runner.uvicorn.Config(lambda: None), None, tmp_path, ("standalone", []))
    with pytest.raises(RuntimeError, match="resume check failed"):
        asyncio.run(server.serve())
    assert server.control is None and server.loop is None


def test_install_quarantines_partial_venv_and_rebuilds_in_place(tmp_path, monkeypatch):
    installer = _windows_installer()
    target = tmp_path / "venvs" / "dependency-hash"
    python = target / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    (target / "stale").touch()
    quarantine = tmp_path / "staging"
    quarantine.mkdir()
    calls = []

    def fake_run(argv, *, check):
        assert check
        calls.append(argv)
        if len(calls) == 1:
            assert (quarantine / "interrupted-venv" / "stale").is_file()
            assert not target.exists()
            python.parent.mkdir(parents=True)
            python.touch()

    monkeypatch.setattr(subprocess, "run", fake_run)
    installer["prepare_venv"](target, tmp_path / "requirements.txt", quarantine=quarantine)
    assert calls[0][-1] == str(target) and all(call[0] == str(python) for call in calls[1:])
    assert (target / ".neko-ready").is_file()


@windows
def test_windows_network_poll_loads_ip_helper_only_once():
    script = """
import ctypes
loads = []
original = ctypes.WinDLL

def load(name, *args, **kwargs):
    if name == 'iphlpapi':
        loads.append(name)
    return original(name, *args, **kwargs)

ctypes.WinDLL = load
from backend.core import network_addresses
for _ in range(5):
    network_addresses.interface_addresses()
assert loads == ['iphlpapi'], loads
"""
    subprocess.run([sys.executable, "-c", script], cwd=runtime.PROJECT_ROOT, check=True, timeout=15)


def test_win_service_stop_releases_output_transport_after_timeout(monkeypatch):
    from backend.plugins import daemon

    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    monkeypatch.setattr(daemon, "SERVICE_CLOSE_TIMEOUT", 0.01)
    closed = []

    async def wait():
        await asyncio.Future()

    proc = SimpleNamespace(
        stdin=SimpleNamespace(close=lambda: closed.append("stdin")),
        wait=wait,
        _transport=SimpleNamespace(close=lambda: closed.append("transport")),
    )
    asyncio.run(daemon.ServiceProcess(proc).stop())
    assert closed == ["stdin", "transport"]


def test_self_bound_mcp_listener_closes_when_bind_fails(monkeypatch):
    from backend.runtime import app_mcp

    class Listener:
        def __enter__(self):
            return self

        def bind(self, addr):
            raise OSError("cannot bind")

        def __exit__(self, *exc):
            closed.append(True)

    closed = []
    with monkeypatch.context() as patch:
        async def run():
            patch.setattr(app_mcp.socket, "socket", lambda **kw: Listener())
            try:
                await app_mcp._serve_resident_http(None, None, None)
            finally:
                patch.undo()

        with pytest.raises(OSError, match="cannot bind"):
            asyncio.run(run())
    assert closed == [True]
