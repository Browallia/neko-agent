import asyncio
import hashlib
import ipaddress
import json
import re
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from backend import app as web
from backend.api.events import stream_events
from backend.core import devices, network_addresses, storage
from backend.plugins import manager

MASTER = {"Authorization": "Bearer test-master"}
PREFIX = "/api/devices"


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "TOKEN", "test-master")
    monkeypatch.setattr(web, "LAN", None)
    monkeypatch.delenv("NEKO_PUBLIC_URL", raising=False)
    monkeypatch.setattr(manager, "_host", None)
    monkeypatch.setattr(web.app.state, "server_launch", {"host": "127.0.0.1", "port": 8123}, raising=False)
    storage.init()
    storage.init()
    registry = devices.Devices()
    registry.load()
    monkeypatch.setattr(web.app.state, "devices", registry, raising=False)
    return registry


def client(host="localhost", peer="127.0.0.1"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web.app, client=(peer, 40123)),
        base_url=f"http://{host}",
    )


def issue(service):
    return service.issue()["code"]


def test_pair_code_lifecycle_with_expiry_rotation_and_save_failure(service, monkeypatch):
    now = 1000
    monkeypatch.setattr(devices.time, "time", lambda: now)
    code = issue(service)
    assert re.fullmatch("[A-Z2-7]{8}", code)
    assert service.pair_status(code) == "pending"
    new = service.issue(replace_code=code)
    assert new["expires_at"] == now + 600
    assert service.pair_status(code) == "expired"
    code = new["code"]
    with storage.database() as db:
        db.execute("""CREATE TRIGGER reject_device BEFORE INSERT ON devices
                      BEGIN SELECT RAISE(FAIL, 'test rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
        service.redeem(code, "Phone", "ios")
    assert service.pair_status(code) == "pending"
    with storage.database() as db:
        db.execute("DROP TRIGGER reject_device")
    args = (code, "Phone", "ios")

    async def concurrent():
        return await asyncio.gather(
            asyncio.to_thread(service.redeem, *args),
            asyncio.to_thread(service.redeem, *args),
            return_exceptions=True,
        )

    results = asyncio.run(concurrent())
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(isinstance(result, devices.DeviceError) for result in results) == 1
    assert service.pair_status(code) == "used"
    expiring = issue(service)
    now += 600
    assert service.pair_status(expiring) == "expired"
    with pytest.raises(devices.DeviceError, match="已过期"):
        service.redeem(expiring, "Phone", "ios")
    now += 3600
    assert service.pair_status(code) == "expired"


def test_pair_auth_persistence_rename_and_revocation(service, monkeypatch):
    monkeypatch.setattr(devices, "PAIR_FAILURE_DELAY", 0)

    async def verify():
        async with client() as api:
            assert (await api.post(PREFIX + "/pair-code")).status_code == 401
            assert (await api.get(PREFIX)).status_code == 401
            issued = await api.post(PREFIX + "/pair-code", headers=MASTER)
            assert issued.headers["cache-control"] == "no-store"
            code = issued.json()["code"]

            def status(headers):
                return api.post(PREFIX + "/pair-code/status", headers=headers, json={"code": code})

            assert (await status({})).status_code == 401
            assert (await status(MASTER)).json() == {"status": "pending"}
            paired = await api.post(PREFIX + "/pair", json={"code": code, "name": "Phone", "platform": "ios"})
            assert paired.status_code == 200
            assert paired.headers["cache-control"] == "no-store"
            token = paired.json()["token"]
            device_id = paired.json()["id"]
            device_auth = {"Authorization": f"Bearer {token}", "X-Neko-Client-Id": "browser"}
            assert (await status(MASTER)).json() == {"status": "used"}
            assert (await api.post(PREFIX + "/pair", json={"code": code})).status_code == 400
            assert (await api.post(PREFIX + "/pair-code", headers=device_auth)).status_code == 200
            snapshot = (await api.get(PREFIX, headers=device_auth)).json()
            assert snapshot["token_source"] == "explicit"
            assert snapshot["current_key"] == f"dev:{device_id}"
            assert snapshot["devices"][0]["name"] == "Phone"
            assert "token_hash" not in snapshot["devices"][0]
            assert not snapshot["devices"][0]["online"]
            assert (await api.get("/api/context", headers=device_auth)).status_code == 200

            with storage.database() as db:
                stored = db.execute("SELECT token_hash, last_seen_at FROM devices").fetchone()
                assert stored["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
                db.execute("UPDATE devices SET last_seen_at=?", (stored["last_seen_at"] - 61,))
            loaded = devices.Devices()
            loaded.load()
            assert loaded.authenticate(token) == device_id
            with storage.database() as db:
                assert db.execute("SELECT last_seen_at FROM devices").fetchone()[0] >= stored["last_seen_at"]
            path = PREFIX + "/" + device_id
            assert (await api.patch(path, headers=MASTER, json={"alias": "随身手机"})).status_code == 204
            assert service.snapshot()["devices"][0]["alias"] == "随身手机"
            assert (await api.delete(path, headers=MASTER)).status_code == 204
            assert (await api.delete(path, headers=MASTER)).status_code == 404
            rejected = await api.get(PREFIX, headers=device_auth)
            assert rejected.status_code == 401 and rejected.headers["x-neko-auth"] == "invalid_token"
            loaded.load()
            assert loaded.authenticate(token) is None
            assert (await api.get(PREFIX, headers=MASTER)).json()["devices"] == []

    asyncio.run(verify())


def test_failed_pair_attempts_delay_and_bound_peer_and_global_rate(service, monkeypatch):
    monkeypatch.setattr(devices, "PAIR_ATTEMPTS_PER_PEER", 2)
    monkeypatch.setattr(devices, "PAIR_ATTEMPTS_GLOBAL", 3)
    code = issue(service)

    async def verify():
        async with client(peer="10.0.0.1") as first, client(peer="10.0.0.2") as second:
            start = time.monotonic()
            bad = await first.post(
                PREFIX + "/pair", content=b"{", headers={"Content-Type": "application/json"},
            )
            assert bad.status_code == 400
            assert time.monotonic() - start >= 0.49
            monkeypatch.setattr(devices, "PAIR_FAILURE_DELAY", 0)
            oversized = await first.post(PREFIX + "/pair", json={"code": "x" * 1024})
            assert oversized.status_code == 413
            retry = await first.post(PREFIX + "/pair", json={"code": code},
                                     headers={"X-Forwarded-For": "10.0.0.3"})
            assert retry.status_code == 429
            assert (await second.post(PREFIX + "/pair", json={"code": "AAAAAAAA"})).status_code == 400
        async with client(peer="10.0.0.3") as third:
            assert (await third.post(PREFIX + "/pair", json={"code": code})).status_code == 429
        assert service.pair_status(code) == "pending"

    asyncio.run(verify())


def test_no_token_preserves_loopback_and_trusted_lan_admission(service, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", web.trusted_lan("192.168.5.4/24"))
    monkeypatch.setitem(web.app.state.server_launch, "host", "0.0.0.0")
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: [
        ("eth0", ipaddress.ip_address("192.168.5.4")),
        ("eth1", ipaddress.ip_address("10.1.2.3")),
    ])

    async def verify():
        async with client() as local, client("192.168.5.4", "192.168.5.20") as lan:
            assert (await local.get(PREFIX)).status_code == 200
            assert (await local.get(PREFIX, headers={"X-Forwarded-For": "192.168.5.20"})).status_code == 403
            listing = (await lan.get(PREFIX)).json()
            assert listing["auth_mode"] == "lan"
            assert listing["token_source"] == "lan_legacy"
            assert [entry["url"] for entry in listing["endpoints"]] == ["http://192.168.5.4:8123/"]
            assert (await lan.post(PREFIX + "/pair-code", json={})).status_code == 400
            assert (await lan.post(PREFIX + "/pair", json={"code": "AAAAAAAA"})).status_code == 400
        async with client("192.168.5.4", "192.168.9.20") as unknown:
            assert (await unknown.get(PREFIX)).status_code == 403

    asyncio.run(verify())


def event_request(client_id, device_id=None):
    request = Request({
        "type": "http", "app": web.app,
        "headers": [(b"x-neko-client-id", client_id.encode()), (b"x-neko-client-name", b"Mac / Safari")],
    })
    request.state.device_id = device_id
    return request


def test_sse_dedup_refresh_grace_and_active_revocation(service, monkeypatch):
    monkeypatch.setattr(devices, "DISCONNECT_GRACE", 0.05)
    paired = service.redeem(issue(service), "Phone", "ios")

    async def verify():
        async def connect(browser, device=None, count=1):
            stream = (await stream_events(event_request(browser, device))).body_iterator
            frame = json.loads((await anext(stream)).removeprefix("data: "))
            assert frame["type"] == "sync" and frame["online_count"] == count
            return stream

        a = await connect("same-browser")
        b = await connect("same-browser")
        assert service.snapshot()["active_clients"][0]["tabs"] == 2
        await a.aclose()
        assert service.online_count() == 1
        await b.aclose()
        assert service.snapshot()["active_clients"][0]["tabs"] == 0
        refreshed = await connect("same-browser")
        await asyncio.sleep(0.06)
        assert service.online_count() == 1

        phone = await connect("distinct-a", paired["id"], count=2)
        second = await connect("distinct-b", paired["id"], count=2)
        assert service.snapshot()["devices"][0]["tabs"] == 2
        assert (await asyncio.to_thread(service.revoke, paired["id"])) is None
        for stream in (phone, second):
            frame = json.loads((await asyncio.wait_for(anext(stream), 1)).removeprefix("data: "))
            assert frame == {"type": "device_revoked"}
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        assert service.online_count() == 1
        await refreshed.aclose()
        await asyncio.sleep(0.06)
        assert service.online_count() == 0
        # A request previously authorized before revocation cannot enter a new stream.
        raced = (await stream_events(event_request("distinct-a", paired["id"]))).body_iterator
        assert json.loads((await anext(raced)).removeprefix("data: ")) == {"type": "device_revoked"}
        await raced.aclose()

    asyncio.run(verify())


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1"])
def test_loopback_never_enumerates_lan_but_keeps_remote_plugins(host, monkeypatch):
    panels = {
        "active": {"url": "https://connect.example.net/remote", "label": "Tunnel", "ephemeral": True},
        "disabled": {"url": "https://off.example.net/"},
        "unsafe": {"url": "https://user:password@bad.example.net/"},
        "local": {"url": "https://0x7f.0.0.0x1"},
        "query": {"url": "https://query.example.net/?secret=ignored"},
        "same": {"url": "https://connect.example.net/remote/"},
    }
    packages = {key: SimpleNamespace(id=key, enabled=key != "disabled") for key in panels}
    monkeypatch.setattr(manager, "_host", SimpleNamespace(
        packages=packages,
        public=lambda package: {"status_panel": {"access_url": panels[package.id]}},
    ))
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.delenv("NEKO_PUBLIC_URL", raising=False)
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: pytest.fail("loopback enumerated LAN"))
    result = network_addresses.pairing_addresses({"host": host, "port": 8123}, token=True)
    assert result["listen_restricted"] and not result["lan_reachable"]
    assert result["endpoints"] == [{
        "url": "https://connect.example.net/remote/", "scope": "remote",
        "label": "Tunnel", "ephemeral": True,
    }]


def test_address_filters_priorities_and_listener_family(monkeypatch):
    addresses = [
        ("wlan0", "192.168.1.10"), ("eth2", "10.1.2.3"), ("veth1", "172.17.0.1"),
        ("eth0", "169.254.1.2"), ("vmnet1", "192.168.2.1"), ("eth0", "198.18.1.2"),
        ("tailscale0", "100.64.0.1"), ("lo", "127.0.0.1"), ("eth0", "fe80::1"),
        ("eth0", "fd00::2"), ("eth0", "2001:db8::2"),
    ]
    monkeypatch.setattr(network_addresses, "interface_addresses", lambda: [
        (name, ipaddress.ip_address(ip)) for name, ip in addresses
    ])
    monkeypatch.setattr(manager, "_host", None)
    monkeypatch.delenv("NEKO_PUBLIC_URL", raising=False)
    lan = web.trusted_lan("192.168.1.10/24")
    ipv4 = network_addresses.pairing_addresses({"host": "0.0.0.0", "port": 8123}, token=True, lan=lan)
    assert [(entry["url"], entry["scope"]) for entry in ipv4["endpoints"]] == [
        ("http://192.168.1.10:8123/", "lan"), ("http://10.1.2.3:8123/", "lan"),
        ("http://100.64.0.1:8123/", "vpn"),
    ]
    ipv6 = network_addresses.pairing_addresses({"host": "::", "port": 8123}, token=True)
    assert [entry["url"] for entry in ipv6["endpoints"]] == ["http://[2001:db8::2]:8123/", "http://[fd00::2]:8123/"]
    specific = network_addresses.pairing_addresses({"host": "10.1.2.3", "port": 9000}, token=True)
    assert [entry["url"] for entry in specific["endpoints"]] == ["http://10.1.2.3:9000/"]
