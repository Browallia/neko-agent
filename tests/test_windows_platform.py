"""Cross-platform and native Windows Phase 1 contract tests."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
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
from backend.ops import server_ctl, server_runner
from backend.ops import server_runtime as runtime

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


def test_private_dir_and_file_fail_closed_verification(tmp_path):
    private_dir = fs_security.ensure_private_dir(tmp_path / "runtime")
    fs_security.verify_private_path(private_dir, secret=True, is_dir=True)

    secret_file = private_dir / "secret.txt"
    fs_security.atomic_write_text(secret_file, "top-secret\n", private=True)
    fs_security.verify_private_path(secret_file, secret=True, is_dir=False)

    if fs_security.IS_WINDOWS:
        # Newly created file in pytest tmp_path inherits broader ACLs (SYSTEM/Admins/etc.)
        # and must be rejected fail-closed before protect_private_path is applied.
        unprotected = tmp_path / "inherited.txt"
        unprotected.write_text("value\n", encoding="utf-8")
        with pytest.raises(ValueError, match="overly permissive"):
            fs_security.verify_private_path(unprotected, secret=True, is_dir=False)
        fs_security.protect_private_path(unprotected, is_dir=False)
        fs_security.verify_private_path(unprotected, secret=True, is_dir=False)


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


@windows
def test_private_ntfs_rejects_inheritance_and_conditional_allow_ace(tmp_path):
    import ctypes
    from ctypes import wintypes

    path = fs_security.ensure_private_dir(tmp_path / "private") / "grant"
    path.write_bytes(b"private")
    with pytest.raises(ValueError, match="unprotected DACL"):
        fs_security.verify_private_path(path, secret=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    _, user, _ = fs_security._current_token_sids()
    sddl = f"D:P(A;;FA;;;{user})(XA;;FR;;;WD;(Member_of {{SID(WD)}}))"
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
    with pytest.raises(ValueError, match="ACE type 9"):
        fs_security.verify_private_path(path, secret=True)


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
def test_windows_file_tools_do_not_advertise_or_run_an_unsandboxed_command(tmp_path):
    from backend.runtime import local_tools

    tools = local_tools.LocalTools(tmp_path, env={})
    registry = tools.register_into(local_tools.ToolRegistry())
    assert "run_command" not in registry.names()
    assert all(item["function"]["name"] != "run_command" for item in local_tools.TOOLS)
    with pytest.raises(PermissionError, match="Windows"):
        asyncio.run(tools.run_command_result("echo should-not-run"))
    tools.write_file("sub/data.txt", "before")
    tools.edit_file("sub/data.txt", "before", "after")
    assert (tmp_path / "sub" / "data.txt").read_text(encoding="utf-8") == "after"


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


def test_install_ps1_rejects_windows_path_traversal_and_reserved_names(tmp_path):
    """P0 regression: Windows installer unpack() must reject drive letters, backslashes, and reserved names."""
    import io
    import tarfile

    ps1 = (runtime.PROJECT_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
    start = ps1.index("$script = @'\n") + len("$script = @'\n")
    end = ps1.index("\n'@\n\n$script | & $pythonCmd.Source")
    ns: dict = {}
    exec(compile(ps1[start:end], "install.ps1", "exec"), ns)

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
    import json

    from backend.plugins.daemon import ServiceSupervisor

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

    # 1. Start with capture_output=True + clean supervisor.close() reaps child and grandchild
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
            pids = json.loads(raw.decode("utf-8"))
            assert process_control.process_alive(pids["child"])
            assert process_control.process_alive(pids["grandchild"])
        finally:
            await sup.close()
        return pids

    pids1 = asyncio.run(run_start_stop())
    assert _wait_dead(pids1["child"]), f"child {pids1['child']} survived clean stop"
    assert _wait_dead(pids1["grandchild"]), f"grandchild {pids1['grandchild']} survived clean stop"

    # 2. Abrupt host exit (hard kill of parent process) triggers watchdog EOF to reap child and grandchild
    pid_file = tmp_path / "abrupt_pids.json"
    host_script = tmp_path / "abrupt_host.py"
    host_script.write_text(
        "import asyncio, json, sys\n"
        "from pathlib import Path\n"
        "from backend.plugins.daemon import ServiceSupervisor\n"
        "async def main():\n"
        "    worker, pid_out, svc_dir, exe_name = sys.argv[1:5]\n"
        "    sup = ServiceSupervisor((exe_name,), Path(svc_dir), lambda: {}, lambda: None)\n"
        "    proc = await sup.spawn(exe_name, (worker,), binary_path=sys.executable, capture_output=True)\n"
        "    line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)\n"
        "    Path(pid_out).write_bytes(line)\n"
        "    print('READY', flush=True)\n"
        "    await asyncio.Future()\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    host_proc = subprocess.Popen(
        [
            sys.executable,
            str(host_script),
            str(worker_script),
            str(pid_file),
            str(tmp_path / "svc2"),
            exe_name,
        ],
        cwd=str(runtime.PROJECT_ROOT),
        env={**os.environ, "PYTHONPATH": str(runtime.PROJECT_ROOT)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert host_proc.stdout is not None
        ready_line = host_proc.stdout.readline().strip()
        assert ready_line == "READY", host_proc.stderr.read() if host_proc.stderr else ""
        pids2 = json.loads(pid_file.read_text(encoding="utf-8"))
        assert process_control.process_alive(pids2["child"])
        assert process_control.process_alive(pids2["grandchild"])
        # Abruptly terminate the host process (simulating crash / TerminateProcess)
        host_proc.kill()
        host_proc.wait(timeout=5)
        assert _wait_dead(pids2["child"]), f"child {pids2['child']} survived abrupt host exit"
        assert _wait_dead(pids2["grandchild"]), f"grandchild {pids2['grandchild']} survived abrupt host exit"
    finally:
        if host_proc.poll() is None:
            host_proc.kill()
            host_proc.wait(timeout=5)



