import asyncio
import ipaddress
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import auth_token, config, devices, network_addresses, storage
from backend.ops import server_ctl, server_runner
from backend.ops import server_runtime as runtime
from backend.plugins import daemon as plugin_daemon
from backend.plugins import manager as plugin_manager


def _reset_env(monkeypatch):
    for key in (
        "PERSONAL_AGENT_TOKEN",
        "AGENT_TOKEN",
        "AGENT_LAN",
        "NEKO_LOCAL_NO_AUTH",
        "NEKO_NO_BANNER",
        "HOST",
        "PORT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_resolve_master_token_auto_creation_permissions_and_plugin_strength(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    # Empty AGENT_TOKEN from .env.example must be treated as unset.
    monkeypatch.setenv("AGENT_TOKEN", "")
    cfg = auth_token.resolve_master_token(tmp_path)
    assert cfg.source == "auto"
    assert cfg.path == tmp_path / "token"
    assert len(cfg.value) >= 43
    mode = stat.S_IMODE(cfg.path.stat().st_mode)
    assert mode == 0o600
    # Re-reading returns the same token without regenerating.
    second = auth_token.resolve_master_token(tmp_path)
    assert second == cfg
    # Auto-generated token satisfies PluginManager strong token threshold.
    async def check_strength():
        host = plugin_manager.PluginManager(tmp_path, token=cfg.value)
        assert host.runtime_info.token_strength == "strong"
        assert host.runtime_info.bind_host == runtime.DEFAULT_HOST
        assert host.runtime_info.port == runtime.DEFAULT_PORT

    asyncio.run(check_strength())


def test_resolve_master_token_explicit_does_not_overwrite_disk_and_lan_legacy(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    auto_cfg = auth_token.resolve_master_token(tmp_path)

    monkeypatch.setenv("AGENT_TOKEN", "  explicit-secret-value  ")
    explicit_cfg = auth_token.resolve_master_token(tmp_path)
    assert explicit_cfg.source == "explicit"
    assert explicit_cfg.value == "explicit-secret-value"
    assert explicit_cfg.path is None
    # Disk token remains untouched.
    assert (tmp_path / "token").read_text(encoding="utf-8").strip() == auto_cfg.value

    monkeypatch.setenv("AGENT_TOKEN", "")
    monkeypatch.setenv("AGENT_LAN", "192.168.1.10/24")
    lan_cfg = auth_token.resolve_master_token(tmp_path)
    assert lan_cfg.source == "lan_legacy"
    assert lan_cfg.value == ""


def test_resolve_master_token_rejects_bad_permissions_symlink_and_empty_file(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    token_path = tmp_path / "token"
    token_path.write_text("secret-value\n", encoding="utf-8")
    os.chmod(token_path, 0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        auth_token.resolve_master_token(tmp_path)

    token_path.unlink()
    target = tmp_path / "real-token"
    target.write_text("secret-value\n", encoding="utf-8")
    os.chmod(target, 0o600)
    token_path.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        auth_token.resolve_master_token(tmp_path)

    token_path.unlink()
    token_path.write_text("   \n", encoding="utf-8")
    os.chmod(token_path, 0o600)
    with pytest.raises(ValueError, match="empty"):
        auth_token.resolve_master_token(tmp_path)


def test_resolve_master_token_concurrent_creation_race(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    barrier = threading.Barrier(6)
    results: list[str] = []
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait()
            results.append(auth_token.resolve_master_token(tmp_path).value)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(results) == 6
    assert len(set(results)) == 1


def test_assert_bind_security_blocks_unauthenticated_non_loopback():
    none_cfg = auth_token.TokenConfig("", "none", None)
    auth_token.assert_bind_security("127.0.0.1", none_cfg)
    auth_token.assert_bind_security("localhost", none_cfg)
    auth_token.assert_bind_security("::1", none_cfg)
    with pytest.raises(RuntimeError, match="Refusing to listen"):
        auth_token.assert_bind_security("0.0.0.0", none_cfg)
    with pytest.raises(RuntimeError, match="Refusing to listen"):
        auth_token.assert_bind_security("192.168.1.5", none_cfg)

    auto_cfg = auth_token.TokenConfig("strong-auto-token", "auto", Path("/tmp/token"))
    auth_token.assert_bind_security("0.0.0.0", auto_cfg)
    lan_cfg = auth_token.TokenConfig("", "lan_legacy", None)
    lan = web.trusted_lan("192.168.1.5/24")
    auth_token.assert_bind_security("0.0.0.0", lan_cfg, lan=lan)
    auth_token.assert_bind_security("192.168.1.5", lan_cfg, lan=lan)
    auth_token.assert_bind_security("192.168.1.99", lan_cfg, lan=lan)
    with pytest.raises(RuntimeError, match="outside configured AGENT_LAN"):
        auth_token.assert_bind_security("203.0.113.10", lan_cfg, lan=lan)
    with pytest.raises(RuntimeError, match="outside configured AGENT_LAN"):
        auth_token.assert_bind_security("10.0.0.5", lan_cfg, lan=lan)


@pytest.mark.parametrize("authorization", ["", "  ", "Bearer", "  bEaReR  ", "Bearer wrong", "Basic x"])
def test_empty_bearer_preserves_only_local_auto_bypass(monkeypatch, authorization):
    _reset_env(monkeypatch)
    monkeypatch.setattr(web, "TOKEN", "synthetic-master")
    monkeypatch.setattr(web, "_SYNCED_TOKEN", "synthetic-master")
    monkeypatch.setitem(web.app.state._state, "auth_token", auth_token.TokenConfig("synthetic-master", "auto"))
    client = TestClient(web.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 12345))
    headers = {"Authorization": authorization}
    empty = authorization.strip().lower() in {"", "bearer"}
    assert client.get("/api/version", headers=headers).status_code == (200 if empty else 401)
    assert client.get("/api/version", headers={**headers, "Via": "1.1 proxy"}).status_code == 401
    request = SimpleNamespace(
        app=web.app,
        client=SimpleNamespace(host="127.0.0.1"),
        url=SimpleNamespace(hostname="127.0.0.1"),
        headers={"authorization": authorization},
        state=SimpleNamespace(),
    )
    assert web.authorize_update(request) is empty
    monkeypatch.setenv("NEKO_LOCAL_NO_AUTH", "1")
    assert client.get("/api/version", headers=headers).status_code == 401
    assert web.authorize_update(request) is False


def test_four_mode_auth_matrix_proxy_headers_and_update_privilege(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    monkeypatch.setattr(web.app.state, "devices", registry, raising=False)
    monkeypatch.setattr(web, "LAN", None)
    auto_cfg = auth_token.resolve_master_token(tmp_path)
    old_token, old_synced, old_state = web.TOKEN, web._SYNCED_TOKEN, web.app.state.auth_token
    web.set_auth_token(auto_cfg)
    try:
        paired = registry.redeem(registry.issue()["code"], "Phone", "ios")
        device_headers = {"Authorization": f"Bearer {paired['token']}"}
        master_headers = {"Authorization": f"Bearer {auto_cfg.value}"}

        async def verify():
            # 1) auto mode, NEKO_LOCAL_NO_AUTH=0: loopback bypass allowed, LAN/proxy require auth
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 40000)),
                base_url="http://127.0.0.1:8000",
            ) as local:
                resp = await local.get("/api/devices")
                assert resp.status_code == 200
                assert resp.json()["token_source"] == "auto"
                # Same-netloc sensitive write allowed; cross-port local origin rejected.
                assert (await local.post(
                    "/api/devices/pair-code",
                    headers={"Origin": "http://127.0.0.1:8000"},
                )).status_code == 200
                assert (await local.post(
                    "/api/devices/pair-code",
                    headers={"Origin": "http://127.0.0.1:9999"},
                )).status_code == 403
                # Every proxy header disables local_request -> 401
                for hdr, val in (
                    ("Via", "1.1 caddy"),
                    ("CF-Connecting-IP", "203.0.113.5"),
                    ("True-Client-IP", "203.0.113.5"),
                    ("X-Cluster-Client-IP", "203.0.113.5"),
                    ("X-Real-IP", "203.0.113.5"),
                    ("X-Forwarded-For", "203.0.113.5"),
                    ("Forwarded", "for=203.0.113.5"),
                ):
                    blocked = await local.get("/api/devices", headers={hdr: val})
                    assert blocked.status_code == 401, hdr
                    assert blocked.headers["x-neko-auth"] == "invalid_token"
                # authorize_update: local bypass OK, master OK, device token REJECTED
                local_req = SimpleNamespace(
                    app=web.app,
                    client=SimpleNamespace(host="127.0.0.1"),
                    url=SimpleNamespace(hostname="127.0.0.1"),
                    headers={},
                    state=SimpleNamespace(device_id=None),
                )
                assert web.authorize_update(local_req) is True
                dev_req = SimpleNamespace(
                    app=web.app,
                    client=SimpleNamespace(host="127.0.0.1"),
                    url=SimpleNamespace(hostname="127.0.0.1"),
                    headers={"authorization": f"Bearer {paired['token']}"},
                    state=SimpleNamespace(device_id=paired["id"]),
                )
                assert web.authorize_update(dev_req) is False

            # LAN client without token -> 401; with device token -> 200
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("192.168.1.50", 40001)),
                base_url="http://192.168.1.10:8000",
            ) as lan_client:
                assert (await lan_client.get("/api/devices")).status_code == 401
                assert (await lan_client.get("/api/devices", headers=device_headers)).status_code == 200
                assert (await lan_client.get("/api/devices", headers=master_headers)).status_code == 200

            # 2) auto mode with NEKO_LOCAL_NO_AUTH=1: loopback also requires token
            monkeypatch.setenv("NEKO_LOCAL_NO_AUTH", "1")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 40002)),
                base_url="http://127.0.0.1:8000",
            ) as local:
                assert (await local.get("/api/devices")).status_code == 401
                assert (await local.get("/api/devices", headers=master_headers)).status_code == 200
                assert web.authorize_update(SimpleNamespace(
                    app=web.app,
                    client=SimpleNamespace(host="127.0.0.1"),
                    url=SimpleNamespace(hostname="127.0.0.1"),
                    headers={},
                    state=SimpleNamespace(device_id=None),
                )) is False

            # 3) explicit mode: loopback always requires token
            monkeypatch.delenv("NEKO_LOCAL_NO_AUTH", raising=False)
            web.set_auth_token(auth_token.TokenConfig("explicit-tok", "explicit", None))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 40003)),
                base_url="http://127.0.0.1:8000",
            ) as local:
                assert (await local.get("/api/devices")).status_code == 401
                resp = await local.get("/api/devices", headers={"Authorization": "Bearer explicit-tok"})
                assert resp.status_code == 200
                assert resp.json()["token_source"] == "explicit"

        asyncio.run(verify())
    finally:
        web.TOKEN = old_token
        web._SYNCED_TOKEN = old_synced
        web.app.state.auth_token = old_state


def test_startup_diagnostics_redacts_disk_token_and_probe_reads_disk_token(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    cfg = auth_token.resolve_master_token(tmp_path)
    assert auth_token.read_probe_token(tmp_path) == cfg.value
    log = tmp_path / "server.log"
    log.write_text(f"startup failed with leaked {cfg.value} in trace\n", encoding="utf-8")
    lines = server_ctl.startup_diagnostics(log, 0, root=tmp_path)
    assert cfg.value not in "\n".join(lines)
    assert "[已脱敏]" in "\n".join(lines)


def test_startup_banner_never_prints_master_token_and_non_tty_is_single_line(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    fake_app = SimpleNamespace(state=SimpleNamespace(devices=registry))
    cfg = auth_token.resolve_master_token(tmp_path)
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: [
        ("eth0", ipaddress.ip_address("192.168.1.25")),
    ])
    monkeypatch.setattr(plugin_manager, "_host", None)

    tty_text = server_runner.format_startup_output(
        fake_app, host="0.0.0.0", port=8000, token_cfg=cfg, interactive=True,
    )
    assert cfg.value not in tty_text
    assert "http://192.168.1.25:8000/?pair=" in tty_text
    assert any(ch in tty_text for ch in ("█", "▀", "▄"))
    assert "server_ctl pair" in tty_text

    non_tty_text = server_runner.format_startup_output(
        fake_app, host="0.0.0.0", port=8000, token_cfg=cfg, interactive=False,
    )
    assert cfg.value not in non_tty_text
    assert "\n" not in non_tty_text
    assert "auth=auto" in non_tty_text
    assert "lan_reachable=true" in non_tty_text
    assert "pair=" not in non_tty_text


def test_control_socket_pair_action_issues_code_and_endpoints(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    rt = runtime.runtime_dir(tmp_path)
    started_at = runtime.timestamp()
    sock_path = Path("/tmp") / f"neko-pair-test-{os.getpid()}.sock"
    sock_path.unlink(missing_ok=True)
    server_record = {
        "host": "0.0.0.0",
        "port": 8000,
        "pid": os.getpid(),
        "started_at": started_at,
        "control_socket": str(sock_path),
    }
    runtime.write_json(rt / "server.json", server_record)
    fake_app = SimpleNamespace(state=SimpleNamespace(
        devices=registry,
        device_auth=lambda: (True, None),
        server_launch={"host": "0.0.0.0", "port": 8000},
    ))
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: [
        ("eth0", ipaddress.ip_address("192.168.1.25")),
    ])
    monkeypatch.setattr(plugin_manager, "_host", None)

    async def run_control():
        server = await asyncio.start_unix_server(
            lambda r, w: server_ctl.handle_control(rt, ("standalone", []), r, w, app=fake_app),
            path=str(sock_path),
        )
        try:
            reply = await asyncio.to_thread(server_ctl.request, server_record, {"action": "pair"})
            assert reply["status"] == "ok"
            assert len(reply["code"]) == 8
            assert reply["ttl_seconds"] == 600
            assert reply["endpoints"][0]["url"] == "http://192.168.1.25:8000/"
            pair_url = server_ctl.format_pair_url("https://proxy.example.com/neko/", reply["code"])
            assert pair_url == f"https://proxy.example.com/neko/?pair={reply['code']}"
        finally:
            server.close()
            await server.wait_closed()
            sock_path.unlink(missing_ok=True)

    asyncio.run(run_control())


def test_import_backend_app_has_zero_disk_write_side_effect(tmp_path):
    isolated_home = tmp_path / "isolated-home"
    isolated_home.mkdir(mode=0o700)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_TOKEN", "PERSONAL_AGENT_TOKEN", "AGENT_LAN"}
    }
    env["PERSONAL_AGENT_HOME"] = str(isolated_home)
    env["AGENT_HOME"] = str(isolated_home)
    result = subprocess.run(
        [sys.executable, "-c", "import backend.app"],
        cwd=str(runtime.PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not (isolated_home / "token").exists()


def test_create_private_token_file_rejects_symlink_parent(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        auth_token.resolve_master_token(link_dir)
    assert not (real_dir / "token").exists()


def test_health_and_build_header_respect_local_no_auth_and_explicit_mode(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(web, "LAN", None)
    auto_cfg = auth_token.resolve_master_token(tmp_path)
    old_token, old_synced, old_state = web.TOKEN, web._SYNCED_TOKEN, web.app.state.auth_token
    old_withheld = getattr(web.app.state, "update_withheld", False)
    web.app.state.update_withheld = False
    sensitive_fields = {"pid", "started_at", "busy_reasons", "active_chat", "active_subtasks", "build_id"}
    try:
        async def verify():
            # auto mode, NEKO_LOCAL_NO_AUTH=0: loopback receives details + X-Neko-Build
            web.set_auth_token(auto_cfg)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 41001)),
                base_url="http://127.0.0.1:8000",
            ) as local:
                resp = await local.get("/api/health")
                assert resp.status_code == 200
                assert "pid" in resp.json()
                assert "x-neko-build" in resp.headers

                # auto mode, NEKO_LOCAL_NO_AUTH=1: unauthenticated loopback gets minimal status only
                monkeypatch.setenv("NEKO_LOCAL_NO_AUTH", "1")
                unauth = await local.get("/api/health")
                assert unauth.status_code == 200
                assert unauth.json() == {"status": "ok"}
                assert sensitive_fields.isdisjoint(unauth.json())
                assert "x-neko-build" not in unauth.headers

                authed = await local.get("/api/health", headers={"Authorization": f"Bearer {auto_cfg.value}"})
                assert authed.status_code == 200
                assert "pid" in authed.json()
                assert "x-neko-build" in authed.headers

                # explicit mode: unauthenticated loopback gets minimal status only
                monkeypatch.delenv("NEKO_LOCAL_NO_AUTH", raising=False)
                web.set_auth_token(auth_token.TokenConfig("explicit-health-tok", "explicit", None))
                exp_unauth = await local.get("/api/health")
                assert exp_unauth.status_code == 200
                assert exp_unauth.json() == {"status": "ok"}
                assert sensitive_fields.isdisjoint(exp_unauth.json())
                assert "x-neko-build" not in exp_unauth.headers

                exp_authed = await local.get(
                    "/api/health", headers={"Authorization": "Bearer explicit-health-tok"},
                )
                assert exp_authed.status_code == 200
                assert "pid" in exp_authed.json()
                assert "x-neko-build" in exp_authed.headers

        asyncio.run(verify())
    finally:
        web.TOKEN = old_token
        web._SYNCED_TOKEN = old_synced
        web.app.state.auth_token = old_state
        web.app.state.update_withheld = old_withheld


def test_update_endpoints_reject_device_tokens_and_bad_origin_end_to_end(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    monkeypatch.setattr(web.app.state, "devices", registry, raising=False)
    monkeypatch.setattr(web, "LAN", None)
    auto_cfg = auth_token.resolve_master_token(tmp_path)
    old_token, old_synced, old_state = web.TOKEN, web._SYNCED_TOKEN, web.app.state.auth_token
    old_withheld = getattr(web.app.state, "update_withheld", False)
    web.app.state.update_withheld = False
    web.set_auth_token(auto_cfg)
    try:
        paired = registry.redeem(registry.issue()["code"], "Phone", "ios")
        device_headers = {"Authorization": f"Bearer {paired['token']}"}

        async def verify():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web.app, client=("127.0.0.1", 41002)),
                base_url="http://127.0.0.1:8000",
            ) as client:
                for path in ("/api/system/update/check", "/api/system/update/apply", "/api/system/update/cancel"):
                    resp = await client.post(path, headers=device_headers)
                    assert resp.status_code == 403, (path, resp.status_code, resp.text)

                # Local bypass write with untrusted Origin is rejected by authorize() with 403.
                for bad_origin in ("https://evil.example", "http://127.0.0.1:9999"):
                    resp = await client.post(
                        "/api/system/update/check",
                        headers={"Origin": bad_origin},
                    )
                    assert resp.status_code == 403, (bad_origin, resp.status_code)

        asyncio.run(verify())
    finally:
        web.TOKEN = old_token
        web._SYNCED_TOKEN = old_synced
        web.app.state.auth_token = old_state
        web.app.state.update_withheld = old_withheld


def test_server_ctl_pair_refuses_loopback_without_override_and_rejects_credential_url(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    with pytest.raises(server_ctl.RestartError, match="credentials"):
        server_ctl.format_pair_url("https://user:pass@proxy.example.com/neko/", "ABCDEF23")
    with pytest.raises(server_ctl.RestartError, match="credentials"):
        server_ctl.format_pair_url("https://user@proxy.example.com/", "ABCDEF23")

    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    rt = runtime.runtime_dir(tmp_path)
    started_at = runtime.timestamp()
    sock_path = Path("/tmp") / f"neko-pair-loopback-{os.getpid()}.sock"
    sock_path.unlink(missing_ok=True)
    server_record = {
        "host": "127.0.0.1",
        "port": 8000,
        "pid": os.getpid(),
        "started_at": started_at,
        "control_socket": str(sock_path),
    }
    runtime.write_json(rt / "server.json", server_record)
    fake_app = SimpleNamespace(state=SimpleNamespace(
        devices=registry,
        device_auth=lambda: (True, None),
        server_launch={"host": "127.0.0.1", "port": 8000},
    ))
    monkeypatch.setattr(plugin_manager, "_host", None)

    async def run_control():
        server = await asyncio.start_unix_server(
            lambda r, w: server_ctl.handle_control(rt, ("standalone", []), r, w, app=fake_app),
            path=str(sock_path),
        )
        try:
            with pytest.raises(server_ctl.RestartError, match="bound to loopback"):
                await asyncio.to_thread(server_ctl.request, server_record, {"action": "pair"})
            # No pairing code was issued or consumed.
            assert len(registry._codes) == 0

            # Providing has_override_url or code_only allows issuing.
            reply = await asyncio.to_thread(
                server_ctl.request, server_record, {"action": "pair", "has_override_url": True},
            )
            assert reply["status"] == "ok"
            assert len(reply["code"]) == 8
            assert len(registry._codes) == 1
        finally:
            server.close()
            await server.wait_closed()
            sock_path.unlink(missing_ok=True)

    asyncio.run(run_control())


def test_startup_banner_loopback_lan_legacy_and_graceful_degradation(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    registry = devices.Devices()
    registry.load()
    fake_app = SimpleNamespace(state=SimpleNamespace(devices=registry))
    cfg = auth_token.resolve_master_token(tmp_path)
    monkeypatch.setattr(plugin_manager, "_host", None)

    # Loopback bind: no pairing code issued, no QR rendered.
    loopback_text = server_runner.format_startup_output(
        fake_app, host="127.0.0.1", port=8000, token_cfg=cfg, interactive=True,
    )
    assert "Bound to loopback" in loopback_text
    assert "Pair URL:" not in loopback_text
    assert len(registry._codes) == 0

    # lan_legacy branch
    lan = web.trusted_lan("192.168.1.25/24")
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: [
        ("eth0", ipaddress.ip_address("192.168.1.25")),
    ])
    lan_text = server_runner.format_startup_output(
        fake_app, host="0.0.0.0", port=8000,
        token_cfg=auth_token.TokenConfig("", "lan_legacy", None), lan=lan, interactive=True,
    )
    assert "Legacy AGENT_LAN mode is active" in lan_text
    assert "Pair URL:" not in lan_text

    # Missing segno degrades gracefully to text link.
    def fail_qr(_data):
        raise ModuleNotFoundError("No module named 'segno'")

    monkeypatch.setattr(server_runner, "render_terminal_qr", fail_qr)
    degraded_qr = server_runner.format_startup_output(
        fake_app, host="0.0.0.0", port=8000, token_cfg=cfg, interactive=True,
    )
    assert "QR Code:    (unavailable" in degraded_qr
    assert "Pair URL:   http://192.168.1.25:8000/?pair=" in degraded_qr

    # DeviceError (e.g. 64-device limit) degrades gracefully.
    def fail_issue():
        raise devices.DeviceError("最多可配对 64 台设备", 409)

    monkeypatch.setattr(registry, "issue", fail_issue)
    degraded_limit = server_runner.format_startup_output(
        fake_app, host="0.0.0.0", port=8000, token_cfg=cfg, interactive=True,
    )
    assert "Could not issue startup pairing code" in degraded_limit


def test_server_startup_swallows_on_started_exception(tmp_path, monkeypatch):
    called = []

    async def fake_super_startup(self, sockets=None):
        self.started = True

    async def fake_resume(_path):
        return None

    monkeypatch.setattr(server_runner.uvicorn.Server, "startup", fake_super_startup)
    monkeypatch.setattr(server_ctl, "resume_external", fake_resume)
    sock_path = Path("/tmp") / f"neko-startup-guard-{os.getpid()}.sock"
    sock_path.unlink(missing_ok=True)

    def boom():
        called.append(True)
        raise RuntimeError("banner failure")

    srv = server_runner.Server(
        server_runner.uvicorn.Config(web.app, host="127.0.0.1", port=0),
        sock_path, tmp_path, ("standalone", []), on_started=boom, app_obj=web.app,
    )

    async def run():
        await srv.startup()
        control = getattr(srv, "control", None)
        if control is not None:
            control.close()
            await control.wait_closed()
        sock_path.unlink(missing_ok=True)

    asyncio.run(run())
    assert called == [True]


def test_lifespan_fallback_resolves_auto_token_and_enforces_bind_security(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setattr(web.config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "LAN", None)
    old_token, old_synced, old_state = web.TOKEN, web._SYNCED_TOKEN, web.app.state.auth_token
    old_launch = getattr(web.app.state, "server_launch", None)
    web.TOKEN = ""
    web._SYNCED_TOKEN = ""
    web.app.state.auth_token = None
    web.app.state.server_launch = None

    async def noop_async(*_args, **_kwargs):
        return None

    async def sleep_forever(*_args, **_kwargs):
        await asyncio.sleep(3600)

    monkeypatch.setattr(web.agy_catalog, "warmup", lambda: None)
    monkeypatch.setattr(web.preferences, "read", lambda: None)
    monkeypatch.setattr(web.subtasks, "recover", lambda: None)
    monkeypatch.setattr(web.continuations, "recover", lambda: None)
    monkeypatch.setattr(web.routines, "scheduler", sleep_forever)
    monkeypatch.setattr(web.routines, "todo_scheduler", sleep_forever)
    monkeypatch.setattr(web.subtasks, "worker", sleep_forever)
    monkeypatch.setattr(web.embeddings, "worker", sleep_forever)
    monkeypatch.setattr(web, "continuation_worker", sleep_forever)
    monkeypatch.setattr(web.app.state.update_discovery, "poll", sleep_forever)
    monkeypatch.setattr(plugin_manager.PluginManager, "start", noop_async)
    monkeypatch.setattr(plugin_manager.PluginManager, "close", noop_async)
    monkeypatch.setattr(web.providers, "shutdown", noop_async)
    try:
        async def run():
            async with web.lifespan(web.app):
                assert web.app.state.auth_token.source == "auto"
                assert web.app.state.auth_token.path == tmp_path / "token"
                assert (tmp_path / "token").exists()

        asyncio.run(run())
    finally:
        web.TOKEN = old_token
        web._SYNCED_TOKEN = old_synced
        web.app.state.auth_token = old_state
        web.app.state.server_launch = old_launch


def test_plugin_daemon_blocks_auto_disk_master_token_in_spawn_args(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    cfg = auth_token.resolve_master_token(tmp_path)
    binary = "true"
    assert shutil.which(binary) is not None

    async def verify():
        supervisor = plugin_daemon.ServiceSupervisor(
            [binary], tmp_path / "plugin-data", dict, lambda: None,
        )
        with pytest.raises(ValueError, match="进程参数禁止包含凭证"):
            await supervisor.spawn(binary, args=(f"--token={cfg.value}",))
        await supervisor.close()

    asyncio.run(verify())


def test_server_ctl_internal_calls_pass_root_from_runtime_path(tmp_path, monkeypatch):
    _reset_env(monkeypatch)
    rt = runtime.runtime_dir(tmp_path)
    seen_probe_roots = []
    seen_diag_roots = []
    record = {
        "pid": 12345,
        "started_at": "old-start",
        "host": "0.0.0.0",
        "port": 8000,
        "log_file": str(tmp_path / "server.log"),
        "argv": [sys.executable, "-c", "import sys; sys.exit(1)"],
        "cwd": str(tmp_path),
    }
    runtime.write_json(rt / "server.json", {**record, "pid": 12346, "started_at": "new-start"})

    def fake_probe(client, server, root=None):
        seen_probe_roots.append(root)
        return {"pid": server["pid"], "started_at": server["started_at"], "version": "1.0.0"}

    monkeypatch.setattr(server_ctl, "probe", fake_probe)
    assert server_ctl.replacement(None, rt, record, 1) == 12346
    assert seen_probe_roots == [tmp_path]

    runtime.write_json(
        rt / "restart_status.json",
        {
            "id": "r1",
            "status": "verifying",
            "old_pid": 12345,
            "old_started_at": "old-start",
            "verify_by": 9_999_999_999,
        },
    )
    server_ctl.reconcile_status(rt)
    assert seen_probe_roots == [tmp_path, tmp_path]

    def fake_diag(log_path, offset, root=None):
        seen_diag_roots.append(root)
        return ["tail"]

    monkeypatch.setattr(server_ctl, "startup_diagnostics", fake_diag)
    state = {"id": "r2", "old_pid": 12345, "old_started_at": "old-start"}
    with pytest.raises(server_ctl.RestartError):
        server_ctl.start_replacement(None, rt, record, state, 2)
    assert seen_diag_roots == [tmp_path]


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("PUT", "/api/settings", {"include_profile_in_cloud": False}),
        ("POST", "/api/plugins/install", {"source": "demo"}),
        ("POST", "/api/plugins/demo/enable", None),
        ("PATCH", "/api/plugins/demo/config", {"values": {}}),
        ("DELETE", "/api/plugins/demo", None),
        ("POST", "/api/approvals/req-1/resolve", {"decision": "allow"}),
        ("POST", "/api/providers/deepseek/key", {"api_key": "synthetic-key"}),
        ("DELETE", "/api/providers/deepseek/key", None),
        ("POST", "/api/chat/send", {"text": "hello", "provider": "local"}),
        ("POST", "/api/subtasks", {"prompt": "check", "target_provider": "auto"}),
        ("POST", "/api/tasks", {"title": "todo"}),
        ("PATCH", "/api/messages/1", {"content": "edited"}),
        ("POST", "/api/devices/pair-code", None),
        ("POST", "/api/system/update/check", None),
    ],
)
def test_local_bypass_enforces_strict_same_netloc_on_all_write_endpoints(
    tmp_path, monkeypatch, method, path, payload
):
    _reset_env(monkeypatch)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web.providers, "check_deepseek", lambda key=None: {"status": "invalid", "error": "mock"})
    monkeypatch.setattr(web.updates_api.release, "discover", lambda etag="": (None, etag))
    storage.init()
    auto_cfg = auth_token.resolve_master_token(tmp_path)
    old_token, old_synced, old_state = web.TOKEN, web._SYNCED_TOKEN, web.app.state.auth_token
    web.set_auth_token(auto_cfg)
    try:
        client = TestClient(web.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 43210))
        kwargs = {"json": payload} if payload is not None else {}

        for bad_origin in (
            "http://127.0.0.1:5173",
            "http://127.0.0.1:9999",
            "http://localhost:8000",
            "https://127.0.0.1:8000",
            "https://evil.example",
        ):
            resp = client.request(method, path, headers={"Origin": bad_origin}, **kwargs)
            assert resp.status_code == 403, (method, path, bad_origin, resp.status_code)
            assert resp.json() == {"detail": "请求来源不受信任"}

        ref_resp = client.request(method, path, headers={"Referer": "http://127.0.0.1:5173/app"}, **kwargs)
        assert ref_resp.status_code == 403, (method, path, ref_resp.status_code)

        # Same-origin local browser request passes authorize() (may return 2xx/4xx from handler, never 403 CSRF).
        same = client.request(method, path, headers={"Origin": "http://127.0.0.1:8000"}, **kwargs)
        assert same.status_code != 403 or same.json().get("detail") != "请求来源不受信任"

        # Non-browser local API call without Origin/Referer passes authorize().
        direct = client.request(method, path, **kwargs)
        assert direct.status_code != 403 or direct.json().get("detail") != "请求来源不受信任"

        # Token-authenticated request passes authorize() even with a different Origin header.
        authed = client.request(
            method,
            path,
            headers={
                "Authorization": f"Bearer {auto_cfg.value}",
                "Origin": "http://127.0.0.1:5173",
            },
            **kwargs,
        )
        assert authed.status_code != 403 or authed.json().get("detail") != "请求来源不受信任"
    finally:
        web.TOKEN = old_token
        web._SYNCED_TOKEN = old_synced
        web.app.state.auth_token = old_state
