import asyncio
import ipaddress
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from backend import app as web
from backend.core import auth_token, devices, network_addresses, storage
from backend.ops import server_ctl, server_runner
from backend.ops import server_runtime as runtime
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
    auth_token.assert_bind_security("0.0.0.0", lan_cfg, lan=web.trusted_lan("192.168.1.5/24"))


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
