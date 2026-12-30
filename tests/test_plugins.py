"""Plugin host and application integration."""

import asyncio
import gzip
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tarfile
import time
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import tools
from backend.api import plugins as plugin_api
from backend.core import config, events, storage
from backend.knowledge import organizer, routines
from backend.plugins import daemon, docs, installer, manager, secrets
from backend.plugins.daemon import ServiceProcess, ServiceSupervisor
from backend.plugins.manifest import HOST_VERSION, load_manifest
from backend.plugins.sdk import NotificationMessage
from backend.runtime import app_mcp, runners, subtasks
from backend.safety.broker import get_approval_broker
from backend.safety.policy import get_policy_engine
from backend.version import VERSION

NOTIFIER = "neko-test-notifier"
KEY = "notifier-device-key-for-test-8475"
API = f"/api/plugins/{NOTIFIER}"
TEST_BUILTINS = Path(__file__).parent / "fixtures" / "plugins"
PACKAGE = TEST_BUILTINS / NOTIFIER


@pytest.fixture
def root(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    with storage.database() as db:
        db.execute("UPDATE schedules SET enabled=0")
        storage.write_settings(db, {"delivery_quiet_enabled": "false"})
    return tmp_path


@pytest.fixture
def bundled_notifier(monkeypatch):
    monkeypatch.setattr(manager, "BUILTINS", TEST_BUILTINS)


@pytest.mark.parametrize(
    "patch",
    [
        {"id": "../bark"},
        {"version": "01.2.3"},
        {"version": "1.2.3-01"},
        {"min_pa_version": "99.0.0"},
        {"runtime": {"type": "python_inproc", "entry": "../plugin:TestNotifier"}},
        {"permissions": ["secrets:own"]},
        {
            "config_schema": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "x-collapsed": "true"},
                },
            }
        },
        {
            "config_schema": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "x-secret": True,
                        "default": KEY,
                    }
                },
            }
        },
        {
            "config_schema": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "$ref": "https://example.invalid/schema",
                    }
                },
            }
        },
    ],
)
def test_manifest_contract(tmp_path, patch):
    manifest = load_manifest(PACKAGE)
    package = tmp_path / NOTIFIER
    package.mkdir()
    (package / "plugin.json").write_text(json.dumps(manifest | patch))
    with pytest.raises(ValueError):
        load_manifest(package)


def test_vault_permissions_and_symlink(root):
    vault = secrets.SecretStore(root)
    vault.write(NOTIFIER, {"device_key": KEY})
    path = root / "plugin_secrets" / f"{NOTIFIER}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert vault.read(NOTIFIER) == {"device_key": KEY}
    assert get_policy_engine().evaluate("read_file", {"path": str(path)}).level == "L3"
    path.unlink()
    target = root / "unrelated.json"
    target.write_text("{}")
    path.symlink_to(target)
    with pytest.raises(OSError):
        vault.read(NOTIFIER)
    with pytest.raises(OSError):
        vault.write(NOTIFIER, {"device_key": KEY})
    assert target.read_text() == "{}"


async def start_host(root, *, token=""):
    host = manager.PluginManager(root, token=token)
    await host.start()
    manager.set_host(host)
    return host


async def stop_host(host):
    manager.set_host(None)
    await host.close()


async def transport_for(host, handler):
    notifier = host.get(NOTIFIER).instance
    await notifier.client.aclose()
    notifier.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


WEBHOOK_ID = "neko-test-webhook"
WEBHOOK_API = f"/api/plugins/{WEBHOOK_ID}"
INGRESS = f"{WEBHOOK_API}/webhooks/ingest"
HOST_TOKEN = "Neko-host-70!e28a6d0c845b3f"
INGRESS_TOKEN = "webhook-70!e2504d0abc758f99"
HOST_AUTH = {"Authorization": f"Bearer {HOST_TOKEN}"}
INGRESS_AUTH = {"Authorization": f"Bearer {INGRESS_TOKEN}"}


@pytest.fixture
def webhook_source(tmp_path):
    source = tmp_path / WEBHOOK_ID
    source.mkdir()
    manifest = {
        "schema_version": "1.0",
        "id": WEBHOOK_ID,
        "name": "Webhook test plugin",
        "description": "Test generic ingress",
        "version": "1.0.0",
        "author": {"name": "Test"},
        "license": "MIT",
        "min_pa_version": "0.7.0",
        "runtime": {
            "type": "python_inproc",
            "entry": "plugin:Example",
            "timeout_sec": 1,
        },
        "capabilities": ["webhooks"],
        "permissions": ["http:webhook", "secrets:own"],
        "config_schema": {
            "type": "object",
            "properties": {
                "token": {"type": "string", "x-secret": True},
                "ordinary": {"type": "string"},
            },
        },
        "webhooks": [
            {
                "endpoint": "ingest",
                "methods": ["POST"],
                "auth": {"type": "bearer_secret", "secret_field": "token"},
                "max_body_bytes": 8,
                "handler": "handle_webhook",
            },
        ],
    }
    (source / "plugin.json").write_text(json.dumps(manifest))
    (source / "plugin.py").write_text(
        "import asyncio\n"
        "from fastapi import Response\n"
        "from backend.plugins.sdk import PluginBase, WebhookRequest\n"
        "class Example(PluginBase):\n"
        "    async def handle_webhook(self, req):\n"
        "        assert isinstance(req, WebhookRequest)\n"
        "        if req.body_bytes == b'timeout':\n"
        "            await asyncio.sleep(60)\n"
        "        token = self.ctx.secrets['token']\n"
        "        if req.body_bytes == b'raise':\n"
        "            raise RuntimeError(token)\n"
        "        if req.body_bytes == b'raw':\n"
        "            return Response(token)\n"
        "        return {'endpoint': req.endpoint, 'method': req.method,\n"
        "                'query_params': req.query_params, 'headers': req.headers_subset,\n"
        "                'body': req.body_bytes.decode(), 'client_ip': req.client_ip,\n"
        "                'nested': [{token: 'contains ' + token}]}\n"
    )
    return source


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("manifest", "webhooks", {}),
        ("manifest", "webhooks", [None]),
        ("manifest", "webhooks", []),
        ("manifest", "capabilities", []),
        ("manifest", "permissions", ["secrets:own"]),
        ("manifest", "permissions", ["http:webhook"]),
        ("manifest", "min_pa_version", "99.0.0"),
        ("webhook", "endpoint", "../ingest"),
        ("webhook", "endpoint", "a/b"),
        ("webhook", "endpoint", 1),
        ("webhook", "methods", "POST"),
        ("webhook", "methods", ["POST", "GET"]),
        ("webhook", "methods", ["POST", "POST"]),
        ("webhook", "handler", "on_unload"),
        ("webhook", "handler", "invoke_tool"),
        ("webhook", "handler", "validate_config"),
        ("webhook", "handler", "get_status_panel"),
        ("webhook", "handler", "other.handle"),
        ("webhook", "auth", {"type": "none", "secret_field": "token"}),
        ("webhook", "auth", {"type": "bearer_secret", "secret_field": "unknown"}),
        ("webhook", "auth", {"type": "bearer_secret", "secret_field": "ordinary"}),
        ("webhook", "auth", {"type": "bearer_secret", "secret_field": []}),
        (
            "webhook",
            "auth",
            {"type": "bearer_secret", "secret_field": "token", "extra": 1},
        ),
        ("webhook", "auth", None),
        ("webhook", "max_body_bytes", 10 * 1024 * 1024 + 1),
        ("webhook", "max_body_bytes", 0),
        ("webhook", "max_body_bytes", True),
        ("webhook", "rate_limit_per_min", 0),
        ("webhook", "rate_limit_per_min", 601),
        ("webhook", "rate_limit_per_min", 10_000_000),
        ("webhook", "rate_limit_per_min", 1.5),
        ("webhook", "rate_limit_per_min", True),
        ("webhook", "extra", True),
    ],
)
def test_webhook_manifest_rejects_invalid_declaration(
    webhook_source, section, field, value
):
    path = webhook_source / "plugin.json"
    manifest = json.loads(path.read_text())
    target = manifest if section == "manifest" else manifest["webhooks"][0]
    target[field] = value
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        load_manifest(webhook_source)


def test_webhook_manifest_limits_and_unique_endpoints(webhook_source):
    path = webhook_source / "plugin.json"
    manifest = load_manifest(webhook_source)
    hook = manifest["webhooks"][0]
    hook["max_body_bytes"] = 10 * 1024 * 1024
    hook["rate_limit_per_min"] = 600
    manifest["webhooks"].append(hook | {"endpoint": "other", "rate_limit_per_min": 1})
    path.write_text(json.dumps(manifest))
    assert load_manifest(webhook_source) == manifest

    manifest["webhooks"].append(hook)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="端点"):
        load_manifest(webhook_source)


async def activate_webhook(host, source, *, token=INGRESS_TOKEN):
    installed = await host.external("local", str(source))
    if token is not None:
        await host.configure(WEBHOOK_ID, {"token": token}, [])
    return await host.enable(WEBHOOK_ID, True, installed["fingerprint"], confirm=True)


def test_webhook_sync_handler_rejected_at_load(root, webhook_source):
    entry = webhook_source / "plugin.py"
    entry.write_text(
        "from backend.plugins.sdk import PluginBase\n"
        "class Example(PluginBase):\n"
        "    def handle_webhook(self, req):\n"
        "        return {}\n"
    )

    async def scenario():
        host = await start_host(root)
        try:
            result = await activate_webhook(host, webhook_source)
            assert result["status"] == "degraded"
            assert host.get(WEBHOOK_ID).instance is None
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_webhook_auth_isolation_headers_redaction_and_lifecycle(
    root, webhook_source, monkeypatch
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            assert host.runtime_info.token_strength == "strong"
            await activate_webhook(host, webhook_source, token=None)
            transport = httpx.ASGITransport(app=web.app, client=("203.0.113.7", 12345))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 503
                for weak in ("x" * 23, HOST_TOKEN):
                    await host.configure(WEBHOOK_ID, {"token": weak}, [])
                    assert (
                        await client.post(INGRESS, headers=INGRESS_AUTH)
                    ).status_code == 503
                boundary = INGRESS_TOKEN[:24]
                assert len(boundary) == 24
                await host.configure(WEBHOOK_ID, {"token": boundary}, [])
                response = await client.post(
                    INGRESS, headers={"X-Plugin-Token": boundary}
                )
                assert response.status_code == 200
                assert boundary not in response.text
                await host.configure(WEBHOOK_ID, {"token": INGRESS_TOKEN}, [])

                for headers in (
                    {},
                    HOST_AUTH,
                    {"Authorization": "Basic invalid"},
                    [
                        ("Authorization", "Bearer invalid"),
                        ("Authorization", f"Bearer {INGRESS_TOKEN}"),
                    ],
                ):
                    response = await client.post(INGRESS, headers=headers)
                    assert response.status_code == 401
                    assert response.headers["WWW-Authenticate"] == "Bearer"
                    assert "X-Neko-Auth" not in response.headers
                assert (
                    await client.get("/api/messages", headers=HOST_AUTH)
                ).status_code == 200
                assert (
                    await client.get("/api/messages", headers=INGRESS_AUTH)
                ).status_code == 401
                response = await client.post(
                    WEBHOOK_API + "/disable", headers=INGRESS_AUTH
                )
                assert response.status_code == 401
                for path in (
                    WEBHOOK_API + "/webhooks/../disable",
                    WEBHOOK_API + "/webhooks/%2e%2e/disable",
                    WEBHOOK_API + "/webhooks/%2e%2e",
                    WEBHOOK_API + "/webhooks/ingest%2F..%2F..%2Fdisable",
                ):
                    response = await client.post(path, headers=INGRESS_AUTH)
                    # The frontend fallback can reject an unmatched POST with 405.
                    assert response.status_code in (401, 404, 405), path
                assert (
                    await client.get(INGRESS, headers=INGRESS_AUTH)
                ).status_code in (404, 405)
                assert (
                    await client.post(
                        WEBHOOK_API + "/webhooks/unknown", headers=INGRESS_AUTH
                    )
                ).status_code == 404

                response = await client.post(
                    INGRESS,
                    params={"source": "test"},
                    content=b"body",
                    headers=INGRESS_AUTH
                    | {
                        "X-Plugin-Token": INGRESS_TOKEN,
                        "Cookie": "secret-cookie",
                        "Proxy-Authorization": "secret-proxy",
                        "X-Api-Key": "secret-api",
                        "X-Forwarded-For": "198.51.100.1",
                        "Content-Type": "text/plain",
                    },
                )
                assert response.status_code == 200, response.text
                result = response.json()
                assert result == {
                    "endpoint": "ingest",
                    "method": "POST",
                    "query_params": {"source": "test"},
                    "headers": {
                        "accept": "*/*",
                        "content-type": "text/plain",
                        "user-agent": client.headers["user-agent"],
                    },
                    "body": "body",
                    "client_ip": "203.0.113.7",
                    "nested": [{"[已脱敏]": "contains [已脱敏]"}],
                }
                assert response.headers["Cache-Control"] == "no-store"
                assert (
                    await client.post(
                        INGRESS, headers={"X-Plugin-Token": INGRESS_TOKEN}
                    )
                ).status_code == 200
                assert (
                    await client.post(WEBHOOK_API + "/disable", headers=HOST_AUTH)
                ).status_code == 200
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 409
                assert (
                    await client.delete(WEBHOOK_API, headers=HOST_AUTH)
                ).status_code == 204
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 404
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_webhook_stream_size_and_rotation(root, webhook_source, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                assert (
                    await client.post(
                        INGRESS, headers=INGRESS_AUTH, content=b"123456789"
                    )
                ).status_code == 413

                async def never_read():
                    pytest.fail("body was read before authentication")
                    yield b"unreachable"

                response = await client.post(INGRESS, content=never_read())
                assert response.status_code == 401

                async def overflow():
                    yield b"1234"
                    yield b"56789"
                    pytest.fail("body read continued after overflow")

                response = await client.post(
                    INGRESS, headers=INGRESS_AUTH, content=overflow()
                )
                assert response.status_code == 413
                assert response.request.headers.get("content-length") is None

                for length in ("10000000000", "9" * 5000):
                    response = await client.post(
                        INGRESS,
                        headers=INGRESS_AUTH | {"Content-Length": length},
                        content=never_read(),
                    )
                    assert response.status_code == 413

                response = await client.post(
                    INGRESS,
                    headers=INGRESS_AUTH | {"Content-Length": "1"},
                    content=overflow(),
                )
                assert response.status_code == 413

                async def exact_limit():
                    yield b"1234"
                    yield b"5678"

                response = await client.post(
                    INGRESS, headers=INGRESS_AUTH, content=exact_limit()
                )
                assert (
                    response.status_code == 200
                    and response.json()["body"] == "12345678"
                )

                async def rotate_mid_upload():
                    yield b"1234"
                    await host.configure(
                        WEBHOOK_ID, {"token": "rotated-" + INGRESS_TOKEN}, []
                    )
                    yield b"5678"

                response = await client.post(
                    INGRESS, headers=INGRESS_AUTH, content=rotate_mid_upload()
                )
                assert response.status_code == 401
        finally:
            await stop_host(host)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("operation", "admin_status", "ingress_status"),
    [
        (None, None, 408),
        ("disable", 200, 409),
        ("reload", 200, 409),
        ("uninstall", 204, 409),
    ],
)
def test_webhook_stalled_body(
    root, webhook_source, monkeypatch, operation, admin_status, ingress_status
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    if operation is None:
        monkeypatch.setattr(plugin_api, "WEBHOOK_BODY_TIMEOUT", 0.05)

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            package = host.get(WEBHOOK_ID)
            started = asyncio.Event()
            released = asyncio.Event()

            async def stalled_body():
                yield b"1234"
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    released.set()

            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                    upload = tasks.create_task(
                        client.post(
                            INGRESS, headers=INGRESS_AUTH, content=stalled_body()
                        )
                    )
                    await started.wait()
                    (reader,) = package.calls
                    if operation == "uninstall":
                        result = await client.delete(WEBHOOK_API, headers=HOST_AUTH)
                        assert result.status_code == admin_status
                    elif operation:
                        result = await client.post(
                            f"{WEBHOOK_API}/{operation}", headers=HOST_AUTH
                        )
                        assert result.status_code == admin_status
                    response = await upload
                    assert response.status_code == ingress_status
                    assert released.is_set()
                    assert reader.done() and reader.cancelled() == bool(operation)
                    assert not package.calls and package.failures == 0
        finally:
            await stop_host(host)

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["reload", "uninstall", "update"])
def test_webhook_rate_bucket_reset(root, webhook_source, monkeypatch, operation):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    path = webhook_source / "plugin.json"
    manifest = load_manifest(webhook_source)
    manifest["webhooks"][0]["rate_limit_per_min"] = 1
    manifest["webhooks"].append(manifest["webhooks"][0] | {"endpoint": "other"})
    path.write_text(json.dumps(manifest))

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            other_key = ("other-plugin", "ingest", True)
            assert host.reserve_webhook(*other_key[:2], 1, authenticated=True) == 0
            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 429
                other = WEBHOOK_API + "/webhooks/other"
                assert (
                    await client.post(other, headers=INGRESS_AUTH)
                ).status_code == 200
                assert (await client.post(other)).status_code == 401
                if operation == "reload":
                    response = await client.post(
                        WEBHOOK_API + "/reload", headers=HOST_AUTH
                    )
                    assert response.status_code == 200
                elif operation == "uninstall":
                    response = await client.delete(WEBHOOK_API, headers=HOST_AUTH)
                    assert response.status_code == 204
                    await activate_webhook(host, webhook_source)
                else:
                    unchanged = await client.post(
                        WEBHOOK_API + "/update", headers=HOST_AUTH
                    )
                    assert unchanged.status_code == 200 and unchanged.json()["enabled"]
                    assert (
                        await client.post(INGRESS, headers=INGRESS_AUTH)
                    ).status_code == 429
                    manifest["version"] = "1.0.1"
                    path.write_text(json.dumps(manifest))
                    updated = await client.post(
                        WEBHOOK_API + "/update", headers=HOST_AUTH
                    )
                    assert updated.status_code == 200 and not updated.json()["enabled"]
                    await host.enable(
                        WEBHOOK_ID, True, updated.json()["fingerprint"], confirm=True
                    )
                assert list(host.webhook_buckets) == [other_key]
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_webhook_unauthenticated_limit_does_not_consume_authenticated_quota(
    root, webhook_source, monkeypatch
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                bad_auth = {"Authorization": "Bearer invalid"}
                for _ in range(60):
                    response = await client.post(INGRESS, headers=bad_auth)
                    assert response.status_code == 401
                    assert response.headers["WWW-Authenticate"] == "Bearer"
                response = await client.post(INGRESS, headers=bad_auth)
                assert response.status_code == 429
                assert int(response.headers["Retry-After"]) > 0
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_webhook_concurrent_endpoint_rate_limits_and_expiry(
    root, webhook_source, monkeypatch
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    now = 100.0
    monkeypatch.setattr(
        manager, "time", SimpleNamespace(monotonic=lambda: now, time=time.time)
    )
    path = webhook_source / "plugin.json"
    manifest = load_manifest(webhook_source)
    hook = manifest["webhooks"][0]
    hook["rate_limit_per_min"] = 3
    manifest["webhooks"].append(hook | {"endpoint": "other", "rate_limit_per_min": 1})
    path.write_text(json.dumps(manifest))

    async def scenario():
        nonlocal now
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                other = WEBHOOK_API + "/webhooks/other"
                assert (await client.post(other)).status_code == 401
                now = 110.0
                responses = await asyncio.gather(
                    *(client.post(INGRESS, headers=INGRESS_AUTH) for _ in range(8))
                )
                assert (
                    sorted(item.status_code for item in responses)
                    == [200] * 3 + [429] * 5
                )
                assert (
                    await client.post(other, headers=INGRESS_AUTH)
                ).status_code == 200
                response = await client.post(other, headers=INGRESS_AUTH)
                assert response.status_code == 429
                assert response.headers["Retry-After"] == "60"
                now = 160.0
                response = await client.post(other, headers=INGRESS_AUTH)
                assert response.status_code == 429
                assert response.headers["Retry-After"] == "10"
                assert (WEBHOOK_ID, "other", False) not in host.webhook_buckets
                response = await client.post(INGRESS, headers=INGRESS_AUTH)
                assert response.status_code == 429
                assert response.headers["Retry-After"] == "10"
                now = 170.0
                assert (
                    await client.post(other, headers=INGRESS_AUTH)
                ).status_code == 200
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_webhook_timeout_circuit_and_recovery(
    root, webhook_source, monkeypatch, caplog
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            await activate_webhook(host, webhook_source)
            transport = httpx.ASGITransport(app=web.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH, content=b"raise")
                ).status_code == 502
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
                assert host.get(WEBHOOK_ID).failures == 0

                response = await client.post(
                    INGRESS, headers=INGRESS_AUTH, content=b"raw"
                )
                assert response.status_code == 502
                assert INGRESS_TOKEN not in response.text
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200

                for i in range(1, 6):
                    response = await client.post(
                        INGRESS, headers=INGRESS_AUTH, content=b"timeout"
                    )
                    assert response.status_code == 502
                    assert INGRESS_TOKEN not in response.text
                    assert host.get(WEBHOOK_ID).failures == i
                    assert not host.get(WEBHOOK_ID).calls
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 409
                assert (
                    await client.post(WEBHOOK_API + "/reload", headers=HOST_AUTH)
                ).status_code == 200
                assert (
                    await client.post(INGRESS, headers=INGRESS_AUTH)
                ).status_code == 200
        finally:
            await stop_host(host)

    asyncio.run(scenario())
    assert INGRESS_TOKEN not in caplog.text


def test_approved_plugin_call_consumes_token_without_codex_access(root, monkeypatch):
    from unittest.mock import Mock

    from backend.safety.broker import ApprovalGrant

    name = "plugin__neko-post-reader__get_sensitive_summary"
    package = SimpleNamespace(official=False, manifest={"permissions": []})
    binding = (package, {"name": "get_sensitive_summary", "risk_level": "L2"}, object())
    invoke = Mock(return_value={"ok": True})
    host = SimpleNamespace(binding=lambda candidate: binding if candidate == name else None, invoke_sync=invoke)
    monkeypatch.setattr(manager, "host", lambda: host)
    broker = get_approval_broker()
    approve = Mock(return_value=ApprovalGrant(True, "approved", token="once"))
    consume = Mock(return_value=True)
    monkeypatch.setattr(broker, "request_and_wait_sync", approve)
    monkeypatch.setattr(broker, "verify_and_consume_token", consume)

    assert tools.execute_tool(name, {}, {}, plugin_only=True)[0]
    decision = approve.call_args.args[1]
    assert decision.level == "L2"
    consume.assert_called_once_with("once", decision.fingerprint, payload={})
    invoke.assert_called_once_with(name, {}, binding)


@pytest.mark.parametrize(
    ("name", "metadata", "approval_required"),
    [
        ("get_summary", {"risk_level": "L0"}, False),
        ("recovery_analysis", {"risk_level": "L0"}, False),
        ("list_workouts", {"risk_level": "L0"}, False),
        ("send_ios_notification", {"risk_level": "L0", "side_effect": "none"}, True),
        ("manage_goals", {"risk_level": "L0"}, True),
        ("get_sensitive_summary", {"risk_level": "L2"}, True),
        ("get_remote_summary", {"risk_level": "L0", "uses_network": True}, True),
        ("get_and_refresh", {"risk_level": "L1", "side_effect": "external_write"}, True),
    ],
)
@pytest.mark.parametrize("permission", ["network:outbound:*", "network:private", "network:loopback"])
def test_outbound_plugin_tools_request_approval_by_tool(
    root, monkeypatch, name, metadata, approval_required, permission,
):
    if permission == "network:loopback":
        approval_required = metadata["risk_level"] == "L2" or metadata.get("side_effect") == "external_write"
    qualified_name = f"plugin__neko-post-reader__{name}"
    package = SimpleNamespace(
        official=False, manifest={"permissions": [permission]},
    )
    binding = (package, {"name": name, **metadata}, object())
    invocations = []
    approvals = []

    def invoke(name, args, selected):
        assert selected == binding
        invocations.append((name, args))
        return {"ok": True}

    def request_approval(name, decision, **kwargs):
        approvals.append((name, decision))
        return SimpleNamespace(approved=False, reason="测试拒绝")

    host = SimpleNamespace(
        binding=lambda candidate: binding if candidate == qualified_name else None,
        invoke_sync=invoke,
    )
    monkeypatch.setattr(manager, "host", lambda: host)
    broker = get_approval_broker()
    monkeypatch.setattr(broker, "request_and_wait_sync", request_approval)

    ok, result, _, _ = tools.execute_tool(qualified_name, {}, {}, plugin_only=True)
    if approval_required:
        assert not ok and result["safety_denied"]
        [(requested, decision)] = approvals
        assert requested == qualified_name and decision.level == "L2"
        assert "插件工具" in decision.summary
        assert not invocations
    else:
        assert ok and result["ok"]
        assert not approvals
        assert invocations == [(qualified_name, {})]


def test_notifier_api_and_mcp(root, monkeypatch, caplog, bundled_notifier):
    monkeypatch.setattr(web, "TOKEN", "test-token")

    async def mock(request):
        assert request.url.path == "/push" and request.url.host == "notifier.invalid"
        payload = json.loads(request.content)
        assert payload["device_key"] == KEY and KEY not in str(request.url)
        assert KEY not in payload["body"]
        requests.append(payload)
        if payload["title"] == "失败":
            return httpx.Response(403, json={"message": KEY})
        return httpx.Response(200, json={"code": 200})

    requests = []
    portal = TestClient(
        web.app, base_url="http://127.0.0.1", client=("127.0.0.1", 41000)
    )
    with portal as client:
        auth = {"Authorization": "Bearer test-token"}
        response = client.get(API)
        assert response.status_code == 401
        items = client.get("/api/plugins", headers=auth).json()["items"]
        assert len(items) == 1 and not items[0]["enabled"]
        assert not manager.schemas()
        invalid = client.patch(API + "/config", json={"unexpected": KEY}, headers=auth)
        assert invalid.status_code == 422 and KEY not in invalid.text
        invalid = client.patch(
            API + "/config",
            json={"config": {"server_url": "http://not-local.invalid"}},
            headers=auth,
        )
        assert invalid.status_code == 400
        saved = client.patch(
            API + "/config",
            json={
                "config": {
                    "device_key": KEY,
                    "default_group": "Test",
                },
            },
            headers=auth,
        )
        assert saved.status_code == 200 and KEY not in saved.text
        assert saved.json()["config"]["device_key"] == ""
        assert saved.json()["config"]["device_key_configured"] is True
        assert KEY not in (root / "plugin_data" / NOTIFIER / "config.json").read_text()
        assert secrets.redact(KEY) == KEY
        response = client.post(API + "/enable", headers=auth)
        assert secrets.redact(KEY) != KEY
        assert response.json()["status"] == "active"
        client.portal.call(transport_for, manager.host(), mock)

        names = {item.name for item in app_mcp.list_mcp_tools({})}
        assert (
            "search_tools" in names
            and "invoke_app_tool" in names
            and "send_test_notification" not in names
        )
        found = app_mcp.execute_mcp_call("search_tools", {"query": "给手机发提醒"}, {})
        assert "send_test_notification" in {item["name"] for item in found["tools"]}

        action = client.post(API + "/actions/test_connection", headers=auth)
        assert action.headers["Cache-Control"] == "no-store"
        assert action.json()["ok"] and requests[-1]["title"] == "Test notification"

        bridge = app_mcp.PLUGIN_BRIDGE_PATH
        discovery = {"operation": "discover"}
        assert client.post(bridge, json=discovery).status_code == 403
        internal = {"X-PA-Safety-Secret": get_approval_broker().hook_secret}
        assert client.post(bridge, json=discovery, headers=internal).json()["schemas"]
        invocation = {
            "operation": "invoke",
            "name": "send_test_notification",
            "arguments": {"title": "失败", "body": KEY},
        }
        result = client.post(bridge, json=invocation, headers=internal)
        assert not result.json()["ok"] and KEY not in result.text
        ctx = {"plugin_only": True, "turn": {"subtask_id": 3, "attempt": 1}}
        assert app_mcp.execute_mcp_call(
            "invoke_app_tool",
            {
                "name": "send_test_notification",
                "arguments": {"title": "手机提醒", "body": KEY},
            },
            ctx,
        )["ok"]
        assert requests[-1]["group"] == "Test" and requests[-1]["body"] == "[已脱敏]"
        assert (
            tools.execute_tool("send_test_notification", {"title": "缺少正文"}, {})[0]
            is False
        )

        response = client.post(API + "/disable", headers=auth)
        assert response.json()["status"] == "disabled"
        assert not manager.schemas()
        assert (
            client.post(API + "/actions/test_connection", headers=auth).status_code
            == 409
        )
        client.patch(API + "/config", json={"config": {"device_key": ""}}, headers=auth)
        assert client.get(API, headers=auth).json()["config"]["device_key_configured"]
        client.patch(
            API + "/config", json={"clear_secrets": ["device_key"]}, headers=auth
        )
        assert not client.get(API, headers=auth).json()["config"][
            "device_key_configured"
        ]
        assert not (root / "plugin_secrets" / f"{NOTIFIER}.json").exists()
    assert KEY not in caplog.text


def test_subtask_hook_dedup_and_lifecycle(root, monkeypatch, bundled_notifier):
    monkeypatch.setattr(
        subtasks.semantic_router, "classify_subtask_completion", lambda _: None
    )
    monkeypatch.setattr(organizer, "submit_subtask_wiki", lambda _: None)
    messages = []

    async def handler(request):
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200})

    async def scenario():
        host = await start_host(root)
        try:
            await host.configure(NOTIFIER, {"device_key": KEY}, [])
            await host.enable(NOTIFIER, True)
            await transport_for(host, handler)
            with storage.database() as db:
                mid = db.execute(
                    "INSERT INTO messages(content,created_at,reply,archived) VALUES (?,?,'',0)",
                    ("后台请求", "2026-12-18T12:00:00"),
                ).lastrowid
                tid = db.execute(
                    """INSERT INTO subtasks(message_id,title,prompt,status,created_at,target_provider,target_model)
                       VALUES (?,?,?,'running',?,'codex','default')""",
                    (mid, "后台核验", "核验内容", "2026-12-18T12:00:00"),
                ).lastrowid
            await asyncio.to_thread(
                subtasks.finish,
                tid,
                1,
                "done",
                "完成结果",
                None,
                None,
                {"duration_ms": 31000},
            )
            await asyncio.wait_for(host.get(NOTIFIER).queue.join(), 1)
            assert len(messages) == 1 and "后台核验" in messages[0]["title"]
            events.emit_domain_event(
                "subtask.completed",
                {
                    "subtask_id": tid,
                    "attempt": 1,
                    "title": "后台核验",
                    "duration_sec": 31,
                },
            )
            events.emit_domain_event(
                "subtask.completed",
                {
                    "subtask_id": tid + 1,
                    "title": "快速任务",
                    "duration_sec": 10,
                },
            )
            await asyncio.sleep(0)
            await asyncio.wait_for(host.get(NOTIFIER).queue.join(), 1)
            assert len(messages) == 1
            duplicate = NotificationMessage(
                "a", "b", dedup_key=f"subtask.completed:{tid}:1"
            )
            assert (await host.notify_user(duplicate))[
                0
            ].skipped_reason == "gate:dedup_24h"
            await host.reload(NOTIFIER)
            assert host.get(NOTIFIER).enabled and host.schemas()
            await host.uninstall(NOTIFIER)
            assert not host.schemas()
        finally:
            await stop_host(host)
        again = await start_host(root)
        try:
            assert NOTIFIER not in again.packages
        finally:
            await stop_host(again)

    asyncio.run(scenario())


def test_morning_events_emitted_after_commit(root):
    async def scenario():
        received = []
        ready = asyncio.Event()

        def capture(event, payload):
            received.append((event, payload))
            if len(received) == 3:
                ready.set()

        remove = events.add_listener("*", capture)
        try:
            with storage.database() as db:
                sid = db.execute(
                    "INSERT INTO schedules(kind,at) VALUES ('morning','08:00')"
                ).lastrowid
                mid = db.execute(
                    "INSERT INTO messages(content,created_at,reply,archived) VALUES (?,?,'',0)",
                    ("提醒我检查测试", "2026-12-18T12:00:00"),
                ).lastrowid
                db.execute(
                    "INSERT INTO tasks(source_msg_id,status) VALUES (?, 'todo')", (mid,)
                )
                db.execute("""INSERT INTO decision_echoes(decision_quote,due_date,created_at,space_slug)
                              VALUES ('复盘判断','2026-12-17','2026-12-16',NULL)""")
            await asyncio.to_thread(
                routines.run, sid, True, datetime.fromisoformat("2026-12-18T12:00")
            )
            await asyncio.wait_for(ready.wait(), 1)
            assert [name for name, _ in received] == [
                "todo.due",
                "echo.due",
                "briefing.morning",
            ]
            assert received[0][1]["task_id"] == mid
            with storage.database() as db:
                assert db.execute(
                    "SELECT last_run FROM schedules WHERE id=?", (sid,)
                ).fetchone()[0]
        finally:
            remove()

    asyncio.run(scenario())


def test_subtask_tools_and_native_context(root, monkeypatch, bundled_notifier):
    async def scenario():
        host = await start_host(root)
        try:
            await host.configure(NOTIFIER, {"device_key": KEY}, [])
            await host.enable(NOTIFIER, True)
            await transport_for(
                host, lambda req: httpx.Response(200, json={"code": 200})
            )
            registry = runners.ToolRegistry()
            runners.mount_plugin_tools(registry)
            find = {
                "function": {"name": "search_tools", "arguments": {"query": "iOS 提醒"}}
            }
            assert (
                json.loads(await registry.execute(find))["tools"][0]["name"]
                == "send_test_notification"
            )
            call = {
                "function": {
                    "name": "invoke_app_tool",
                    "arguments": {
                        "name": "send_test_notification",
                        "arguments": {"title": "提醒", "body": "正文"},
                    },
                }
            }
            assert json.loads(await registry.execute(call))["ok"]

            async def runner(task, *args, **kwargs):
                setup = task["_plugin_mcp"]
                ctx_file = Path(setup["app_mcp_context"])
                assert (
                    json.loads(await asyncio.to_thread(ctx_file.read_text))["turn"][
                        "subtask_id"
                    ]
                    == 2
                )
                assert "search_tools" in {
                    item.name for item in app_mcp.list_mcp_tools({"plugin_only": True})
                }
                secret_file = Path(setup["safety_secret_file"])
                secret_info = await asyncio.to_thread(secret_file.stat)
                assert secret_info.st_mode & 0o777 == 0o600
                assert secret_info.st_size > 0
                return SimpleNamespace(file=ctx_file, secret_file=secret_file)

            monkeypatch.setattr(runners, "run_codex", runner)
            result = await runners.run_subtask(
                {"target_provider": "codex", "id": 2, "attempt": 1},
                [],
                None,
                asyncio.Event(),
            )
            assert not result.file.exists()
            assert not result.secret_file.exists()
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_main_chat_discovers_plugin_without_adding_core_schema(
    root, monkeypatch, bundled_notifier
):
    from backend.agent import agent

    storage.set_settings({"web_search_mode": "off"})
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived)
               VALUES ('给手机发提醒','',datetime('now'),0)"""
        ).lastrowid
        turn = storage.fetch_turn(db, mid)
    calls = []
    rounds = []

    async def mock_push(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200})

    def mock_round(provider, model, messages, schemas, *args, **kwargs):
        names = {schema["function"]["name"] for schema in schemas or []}
        rounds.append(names)
        if len(rounds) == 1:
            assert "search_tools" in names and "send_test_notification" not in names
            name, arguments = "search_tools", {"query": "给手机发提醒"}
        elif len(rounds) == 2:
            assert "send_test_notification" in names
            name, arguments = (
                "send_test_notification",
                {"title": "主聊提醒", "body": "记得查看"},
            )
        else:
            yield {"round_end": {"content": "已提交提醒。", "tool_calls": []}}
            return
        yield {
            "round_end": {
                "content": "",
                "tool_calls": [
                    {
                        "id": str(len(rounds)),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            }
        }

    monkeypatch.setattr(agent.runtime_chat, "stream_round", mock_round)

    async def scenario():
        host = await start_host(root)
        try:
            await host.configure(NOTIFIER, {"device_key": KEY}, [])
            await host.enable(NOTIFIER, True)
            await transport_for(host, mock_push)
            output = await asyncio.to_thread(
                lambda: list(agent.run_turn(turn, "给手机发提醒", "ollama", "test"))
            )
            assert len(rounds) == 3
            assert "已提交提醒" in next(
                event["finish"]["reply"] for event in output if "finish" in event
            )
            assert len(calls) == 1 and calls[0]["title"] == "主聊提醒"
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_modified_builtin_requires_local_enable(root, bundled_notifier):
    async def scenario():
        host = await start_host(root)
        try:
            await host.configure(NOTIFIER, {"device_key": KEY}, [])
            await host.enable(NOTIFIER, True)
            source = host.get(NOTIFIER).source / "plugin.py"
            with source.open("a") as file:
                file.write("\n# Modified local package\n")
            reloaded = await host.reload(NOTIFIER)
            assert reloaded["trust_level"] == "local" and not reloaded["enabled"]
            assert reloaded["requires_trust"]
            assert host.schemas() == []
            enabled = await host.enable(NOTIFIER, True)
            assert enabled["status"] == "active" and not enabled["requires_trust"]
            assert not (await host.enable(NOTIFIER, False))["requires_trust"]
            assert not (await host.reload(NOTIFIER))["requires_trust"]
            await host.enable(NOTIFIER, True)
            assert host.schemas()[0]["function"]["name"].startswith("plugin__")
            assert (await host.reload(NOTIFIER))["enabled"]
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_previously_enabled_bundle_remains_enabled_after_unbundling(
    root, monkeypatch, bundled_notifier
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    with TestClient(web.app) as client:
        assert (
            client.patch(
                API + "/config",
                headers=HOST_AUTH,
                json={"config": {"device_key": KEY, "default_group": "Existing"}},
            ).status_code
            == 200
        )
        previous = client.post(API + "/enable", headers=HOST_AUTH).json()
        assert previous["status"] == "active"

    monkeypatch.setattr(manager, "BUILTINS", root / "no-bundles")
    with TestClient(web.app) as client:
        current = client.get(API, headers=HOST_AUTH).json()
        assert current["status"] == "active" and not current["requires_trust"]
        assert current["fingerprint"] == previous["fingerprint"]
        assert current["config"]["default_group"] == "Existing"
        assert current["config"]["device_key_configured"]
        assert manager.schemas()[0]["function"]["name"] == (
            f"plugin__{NOTIFIER}__send_test_notification"
        )


def test_install_bundled_plugin_after_uninstall(root, monkeypatch, bundled_notifier):
    monkeypatch.setattr(web, "TOKEN", "test-token")
    auth = {"Authorization": "Bearer test-token"}
    with TestClient(
        web.app, base_url="http://127.0.0.1", client=("127.0.0.1", 41000)
    ) as client:
        assert client.get("/api/plugins", headers=auth).json()["available"] == []
        assert client.post(API + "/install", headers=auth).status_code == 409
        saved = client.patch(
            API + "/config",
            headers=auth,
            json={
                "config": {"device_key": KEY, "default_group": "保留分组"},
            },
        )
        assert saved.status_code == 200
        assert client.delete(API, headers=auth).status_code == 204
        assert not (root / "plugin_secrets" / f"{NOTIFIER}.json").exists()
        catalog = client.get("/api/plugins", headers=auth).json()
        assert catalog["items"] == []
        assert [item["id"] for item in catalog["available"]] == [NOTIFIER]

        response = client.post(API + "/install", headers=auth)
        assert response.status_code == 201
        installed = response.json()
        assert (
            installed["trust_level"] == "official" and installed["status"] == "disabled"
        )
        assert installed["config"]["default_group"] == "保留分组"
        assert not installed["config"]["device_key_configured"]
        assert client.get("/api/plugins", headers=auth).json()["available"] == []
        assert (
            client.post("/api/plugins/not-bundled/install", headers=auth).status_code
            == 404
        )


def test_disable_cancels_pushes_detaches_hooks_and_invalidates_old_tools(
    root, bundled_notifier
):
    from backend.plugins.manager import PluginError

    notice = {
        "echo_id": 31,
        "due_date": "2026-12-18",
        "decision_quote": "检查隔离",
    }

    with storage.database() as db:
        db.executemany(
            "INSERT INTO decision_echoes(id,decision_quote,due_date,created_at) VALUES (?,?,?,?)",
            ((eid, notice["decision_quote"], notice["due_date"], notice["due_date"]) for eid in (31, 32, 33)),
        )

    async def scenario():
        host = await start_host(root)
        started = asyncio.Event()
        requests = []
        cancelled = []
        delivered = []

        async def blocked_push(request):
            requests.append(json.loads(request.content)["title"])
            if len(requests) == 2:
                started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(True)

        def mocked_push(request):
            payload = json.loads(request.content)
            assert payload["device_key"] == KEY
            assert payload["group"] == "保留配置"
            delivered.append(payload)
            return httpx.Response(200, json={"code": 200})

        try:
            assert not events.has_domain_listeners()
            assert not host.schemas()
            await host.configure(
                NOTIFIER,
                {
                    "device_key": KEY,
                    "default_group": "保留配置",
                },
                [],
            )
            assert not events.has_domain_listeners()
            await host.enable(NOTIFIER, True)
            package = host.get(NOTIFIER)
            assert events.has_domain_listeners()
            old = package.instance
            old_binding = host.binding("send_test_notification")
            await transport_for(host, blocked_push)
            events.emit_domain_event("echo.due", notice)
            manual = asyncio.create_task(host.action(NOTIFIER, "test_connection"))
            await asyncio.wait_for(started.wait(), 1)
            events.emit_domain_event("echo.due", {**notice, "echo_id": 32})

            state = await asyncio.wait_for(host.enable(NOTIFIER, False), 1)
            assert state["status"] == "disabled"
            assert state["config"]["device_key_configured"]
            assert state["config"]["device_key"] == ""
            assert state["config"]["default_group"] == "保留配置"
            assert len(requests) == len(cancelled) == 2 and old.client.is_closed
            assert not events.has_domain_listeners()
            assert package.instance is package.worker is None
            assert not package.calls and package.queue.empty()
            assert not host.schemas() and host.binding("send_test_notification") is None
            assert "send_test_notification" not in str(
                app_mcp._search_secondary_tools("提醒", set())
            )
            assert await host.notify_user(NotificationMessage("测试", "关闭期间")) == []
            assert secrets.redact(KEY) == KEY
            with pytest.raises(PluginError, match="插件已停用"):
                await manual

            events.emit_domain_event("echo.due", {**notice, "echo_id": 33})
            await host.enable(NOTIFIER, True)
            await transport_for(host, mocked_push)
            assert events.has_domain_listeners() and package.instance is not old
            assert host.binding("send_test_notification")
            with pytest.raises(PluginError, match="停用或重载"):
                await host.invoke(
                    "send_test_notification",
                    {"title": "测试", "body": "旧调用"},
                    old_binding,
                )
            stale = await old.ctx.deliver_with_dedup(
                old, NotificationMessage("测试", "旧实例")
            )
            assert stale.skipped_reason == "disabled"
            await asyncio.sleep(0)
            assert not delivered

            events.emit_domain_event("echo.due", notice)
            await asyncio.sleep(0)
            await asyncio.wait_for(package.queue.join(), 1)
            assert (
                len(delivered) == 1 and delivered[0]["body"] == notice["decision_quote"]
            )
        finally:
            await stop_host(host)
        assert not events.has_domain_listeners()

    asyncio.run(scenario())


def test_host_runs_with_disabled_or_no_installed_plugins(
    root, monkeypatch, caplog, bundled_notifier
):
    import logging

    monkeypatch.setattr(web, "TOKEN", "test-token")
    auth = {"Authorization": "Bearer test-token"}
    connection = dict(base_url="http://127.0.0.1", client=("127.0.0.1", 41000))
    for uninstall in (True, False):
        with TestClient(web.app, **connection) as client:
            installed = client.get("/api/plugins", headers=auth).json()["items"]
            assert [item["status"] for item in installed] == (
                ["disabled"] if uninstall else []
            )
            assert client.get("/api/context", headers=auth).status_code == 200
            assert client.get("/api/messages", headers=auth).status_code == 200
            assert not events.has_domain_listeners()
            assert not manager.schemas()
            with storage.database() as db:
                assert (
                    db.execute("SELECT count(*) FROM plugin_delivery_log").fetchone()[0]
                    == 0
                )
            if uninstall:
                assert client.delete(API, headers=auth).status_code == 204
    assert all(record.levelno < logging.ERROR for record in caplog.records)


EXTERNAL = "neko-plugin-example"


def external_source(folder):
    folder.mkdir()
    (folder / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "id": EXTERNAL,
                "name": "External test plugin",
                "description": "Test status and config",
                "version": "1.0.0",
                "author": {"name": "Test"},
                "license": "MIT",
                "min_pa_version": "0.6.0",  # Exercise 0.6.0 package compatibility.
                "runtime": {"type": "python_inproc", "entry": "plugin:Example"},
                "capabilities": ["service", "ui_slots"],
                "permissions": [
                    "host:info",
                    "secrets:own",
                    "storage:own",
                    "process:spawn:pa-test",
                ],
                "config_schema": {
                    "type": "object",
                    "required": ["needed"],
                    "properties": {
                        "needed": {"type": "string", "x-collapsed": True},
                        "credential": {"type": "string", "x-secret": True},
                    },
                },
                "ui_slots": [
                    {"slot": "settings.status_card", "renderer": "status_panel"},
                    {
                        "slot": "settings.panel",
                        "actions": [
                            {
                                "id": "health",
                                "label": "Health",
                                "requires_configured": False,
                            },
                            {"id": "normal", "label": "Normal"},
                        ],
                    },
                ],
            }
        )
    )
    (folder / "plugin.py").write_text(
        "from backend.plugins.sdk import PluginBase, ActionResult\n"
        "from .helper import SUMMARY\n"
        "class Example(PluginBase):\n"
        "    async def health(self):\n"
        "        return ActionResult(True, self.ctx.host_info.token_strength)\n"
        "    async def on_config_changed(self, old, new):\n"
        "        self.saved = new.get('needed', '')\n"
        "    def get_status_panel(self):\n"
        "        return {'summary': SUMMARY, 'saved': getattr(self, 'saved', ''), "
        "'logs': [self.ctx.secrets.get('credential', '')], "
        "'setup_guide': {'steps': [{'id': 'copy', 'title': 'Copy', 'copy_items': "
        "[{'label': 'Example', 'value': self.ctx.secrets.get('credential', '')}]}]}}\n"
    )
    (folder / "helper.py").write_text("SUMMARY = 'version one'\n")
    return folder


def archive(source, *, bad_member=None):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w:gz") as package:
        for child in source.iterdir():
            package.add(
                child, arcname=f"owner-neko-deadbeef/plugins/{EXTERNAL}/{child.name}"
            )
        if bad_member:
            package.addfile(bad_member)
    return result.getvalue()


def test_external_install_update_and_trust_api(root, monkeypatch):
    source = external_source(root / "source")
    token = "test-bearer-value"
    monkeypatch.setattr(web, "TOKEN", token)
    # Lifespan keeps the previously resolved app token across TestClients.
    monkeypatch.setattr(
        web.app.state, "auth_token", web.auth_token.TokenConfig(token, "explicit"),
        raising=False,
    )
    auth = {"Authorization": f"Bearer {token}"}
    api = f"/api/plugins/{EXTERNAL}"

    with TestClient(web.app) as client:
        body = {"kind": "local", "location": str(source)}
        assert client.post("/api/plugins/install", json=body).status_code == 401
        response = client.post("/api/plugins/install", headers=auth, json=body)
        assert response.status_code == 201, response.text
        first = response.json()
        assert first["update_source"] == "local" and first["requires_trust"]
        assert not first["enabled"] and first["status_panel"] is None
        assert (
            client.post("/api/plugins/install", headers=auth, json=body).status_code
            == 409
        )
        assert client.post(api + "/enable", headers=auth).status_code == 409
        confirm = {"fingerprint": first["fingerprint"]}
        response = client.post(api + "/enable", headers=auth, json=confirm)
        assert response.json()["status_panel"]["summary"] == "version one"
        assert client.post(api + "/actions/normal", headers=auth).status_code == 409
        action = client.post(api + "/actions/health", headers=auth).json()
        assert action["ok"] and action["message"] == "weak"
        response = client.patch(
            api + "/config",
            headers=auth,
            json={
                "config": {"credential": KEY, "needed": "retained"},
            },
        )
        assert response.json()["status_panel"]["saved"] == "retained"
        step = response.json()["status_panel"]["setup_guide"]["steps"][0]
        assert step["copy_items"][0]["value"] == "[已脱敏]"
        assert (
            response.json()["manifest"]["config_schema"]["properties"]["needed"][
                "x-collapsed"
            ]
            is True
        )
        assert KEY not in response.text and token not in response.text

        # A broken update leaves the previous instance active.
        original = (source / "plugin.json").read_text()
        (source / "plugin.json").write_text("{}")
        assert client.post(api + "/update", headers=auth).status_code == 400
        assert client.get(api, headers=auth).json()["enabled"]
        (source / "plugin.json").write_text(original)
        entry_path = source / "plugin.py"
        old_entry = entry_path.read_text()
        entry_path.write_text("not valid Python code")
        assert client.post(api + "/update", headers=auth).status_code == 400
        assert client.get(api, headers=auth).json()["enabled"]
        entry_path.write_text(old_entry)
        assert client.post(api + "/update", headers=auth).json()["enabled"]

        # Changing a relative module invalidates the entry point's existing approval.
        (source / "helper.py").write_text("SUMMARY = 'version two'\n")
        updated = client.post(api + "/update", headers=auth).json()
        assert updated["fingerprint"] != first["fingerprint"]
        assert updated["requires_trust"] and not updated["enabled"]
        assert updated["config"]["needed"] == "retained"
        assert updated["config"]["credential_configured"]
        assert (
            client.post(api + "/enable", headers=auth, json=confirm).status_code == 409
        )
        installed = root / "plugins" / EXTERNAL
        assert installed.is_dir()
        # A runtime load uses the reviewed bytes even if the disk copy changes.
        (installed / "helper.py").write_text("SUMMARY = 'unreviewed'\n")
        confirm = {"fingerprint": updated["fingerprint"]}
        response = client.post(api + "/enable", headers=auth, json=confirm)
        assert response.json()["status_panel"]["summary"] == "version two"

    with TestClient(web.app) as client:
        reloaded = client.get(api, headers=auth).json()
        assert not reloaded["enabled"] and reloaded["requires_trust"]
        assert client.delete(api, headers=auth).status_code == 204
        assert not installed.exists()
        assert not (root / "plugin_secrets" / f"{EXTERNAL}.json").exists()
        assert (root / "plugin_data" / EXTERNAL / "config.json").is_file()


def test_registry_and_github_package_selection(root, monkeypatch):
    source = external_source(root / "source")
    tarball = archive(source)
    tar_path = root / "releases" / "plugin.tar.gz"
    tar_path.parent.mkdir()
    tar_path.write_bytes(tarball)
    registry = root / "registry.json"
    entry = {
        "id": EXTERNAL,
        "name": "Example",
        "latest_version": "1.0.0",
        "download_url": tar_path.relative_to(root).as_posix(),
        "sha256": "0" * 64,
    }

    def save_index():
        registry.write_text(json.dumps({"registry_version": "1.0", "plugins": [entry]}))

    save_index()

    def github_download(url, limit):
        assert url == "https://api.github.com/repos/owner/neko-plugins/tarball"
        assert limit == installer.MAX_DOWNLOAD
        return tarball

    monkeypatch.setattr(installer, "download", github_download)

    async def scenario():
        host = await start_host(root)
        try:
            assert HOST_VERSION == VERSION
            assert (await host.registry(str(registry)))[0]["id"] == EXTERNAL
            with pytest.raises(ValueError, match="SHA-256"):
                await host.external("registry", str(registry), EXTERNAL)
            assert not (host.directory / EXTERNAL).exists()
            entry["sha256"] = hashlib.sha256(tarball).hexdigest()
            save_index()
            result = await host.external("registry", str(registry), EXTERNAL)
            assert result["update_source"] == "registry" and not result["enabled"]
            await host.uninstall(EXTERNAL)
            result = await host.external(
                "github", "https://github.com/owner/neko-plugins"
            )
            assert result["update_source"] == "github" and result["requires_trust"]
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_plugin_catalog_default_registry_and_override(root, monkeypatch):
    monkeypatch.setenv("PERSONAL_AGENT_PLUGIN_REGISTRY", " ")
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    with TestClient(web.app) as client:
        response = client.get("/api/plugins", headers=HOST_AUTH)
        assert response.status_code == 200
        assert response.json() == {
            "items": [],
            "available": [],
            "default_registry_url": (
                "https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json"
            ),
        }
        monkeypatch.setenv(
            "PERSONAL_AGENT_PLUGIN_REGISTRY", " https://mirror.example/registry.json "
        )
        assert (
            client.get("/api/plugins", headers=HOST_AUTH).json()["default_registry_url"]
            == "https://mirror.example/registry.json"
        )


def test_registry_preview_is_read_only_and_marks_installed(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    source = external_source(root / "source")
    tarball = archive(source)
    digest = hashlib.sha256(tarball).hexdigest()
    index = root / "registry.json"
    entry = {
        "id": EXTERNAL,
        "name": "Example",
        "description": "Preview description",
        "latest_version": "1.0.0",
        "min_pa_version": "0.6.0",
        "download_url": "dist/example.tar.gz",
        "sha256": digest.upper(),
    }
    index.write_text(json.dumps({"registry_version": "1.0", "plugins": [entry]}))
    body = {"location": str(index)}
    with TestClient(web.app) as client:
        assert client.post("/api/plugins/registry", json=body).status_code == 401
        response = client.post("/api/plugins/registry", headers=HOST_AUTH, json=body)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        expected = {
            "id": EXTERNAL,
            "name": "Example",
            "description": "Preview description",
            "version": "1.0.0",
            "latest_version": "1.0.0",
            "min_pa_version": "0.6.0",
            "sha256": digest,
            "installed": False,
        }
        assert response.json() == [expected]
        assert not (root / "plugins" / EXTERNAL).exists()

        archive_path = root / entry["download_url"]
        archive_path.parent.mkdir()
        archive_path.write_bytes(tarball)
        response = client.post(
            "/api/plugins/install",
            headers=HOST_AUTH,
            json={"kind": "registry", "location": str(index), "plugin_id": EXTERNAL},
        )
        assert response.status_code == 201, response.text
        plugin = response.json()
        assert plugin["requires_trust"] and not plugin["enabled"]
        enable = f"/api/plugins/{EXTERNAL}/enable"
        assert client.post(enable, headers=HOST_AUTH).status_code == 409
        assert (
            client.post(
                enable, headers=HOST_AUTH, json={"fingerprint": "0" * 64}
            ).status_code
            == 409
        )
        assert client.post(
            enable, headers=HOST_AUTH, json={"fingerprint": plugin["fingerprint"]}
        ).json()["enabled"]
        response = client.post("/api/plugins/registry", headers=HOST_AUTH, json=body)
        assert response.json() == [
            expected | {
                "installed": True,
                "installed_version": "1.0.0",
                "newer_version_available": False,
            }
        ]
        assert (
            client.delete(f"/api/plugins/{EXTERNAL}", headers=HOST_AUTH).status_code
            == 204
        )
        response = client.post("/api/plugins/registry", headers=HOST_AUTH, json=body)
        assert response.json() == [expected]


def test_registry_preview_rejects_unsafe_sources(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    monkeypatch.setattr(
        installer.public_network.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("127.0.0.1", 443))],
    )

    def reject_connection(*args, **kwargs):
        pytest.fail("registry preview connected to a prohibited address")

    monkeypatch.setattr(installer.public_network.http.client, "HTTPSConnection", reject_connection)
    symlink = root / "linked.json"
    symlink.symlink_to(root / "plugins")
    fifo = root / "index.pipe"
    os.mkfifo(fifo)
    with TestClient(web.app) as client:
        for location in (
            "registry.json",
            str(symlink),
            str(fifo),
            str(root),
            "file:///etc/hosts",
            "http://public.example/registry.json",
            "https://public.example/registry.json?auth=token",
            "https://private.example/registry.json",
        ):
            response = client.post(
                "/api/plugins/registry", headers=HOST_AUTH, json={"location": location}
            )
            assert response.status_code == 400, location
        assert response.json()["detail"] == "插件下载源禁止访问非公开地址"


def test_remote_registry_preview_fetches_only_index_and_install_resolves_archive(
    root, monkeypatch
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    tarball = archive(external_source(root / "source"))
    location = installer.DEFAULT_PLUGIN_REGISTRY_URL
    calls = []

    def download(url, limit):
        calls.append((url, limit))
        if url == location:
            return json.dumps(
                {
                    "registry_version": "1.0",
                    "plugins": [
                        {
                            "id": EXTERNAL,
                            "latest_version": "1.0.0",
                            "download_url": "dist/example.tar.gz",
                            "sha256": hashlib.sha256(tarball).hexdigest(),
                        }
                    ],
                }
            ).encode()
        return tarball

    monkeypatch.setattr(installer, "download", download)
    with TestClient(web.app) as client:
        body = {"location": location}
        response = client.post("/api/plugins/registry", headers=HOST_AUTH, json=body)
        assert response.json()[0]["id"] == EXTERNAL
        assert calls == [(location, 1024 * 1024)]
        response = client.post(
            "/api/plugins/install",
            headers=HOST_AUTH,
            json=body | {"kind": "registry", "plugin_id": EXTERNAL},
        )
        assert response.status_code == 201, response.text
        assert calls[1:] == [
            (location, 1024 * 1024),
            (
                "https://raw.githubusercontent.com/Browallia/neko-plugins/main/dist/example.tar.gz",
                installer.MAX_DOWNLOAD,
            ),
        ]


def test_official_registry_import_pins_source_and_preview_digest(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    monkeypatch.setenv("PERSONAL_AGENT_PLUGIN_REGISTRY", str(root / "ignored.json"))
    source = external_source(root / "source")
    tarball = archive(source)
    digest = hashlib.sha256(tarball).hexdigest()
    location = installer.DEFAULT_PLUGIN_REGISTRY_URL
    archive_url = "https://raw.githubusercontent.com/Browallia/neko-plugins/main/dist/example.tar.gz"
    metadata = {
        "author": {"name": "Bazaar author"},
        "permissions": [],
        "capabilities": ["preview-only"],
    }
    entry = {
        "id": EXTERNAL,
        "latest_version": "1.0.0",
        "download_url": "dist/example.tar.gz",
        "sha256": digest,
        **metadata,
    }
    calls = []
    archive_bytes = tarball

    def download(url, limit):
        calls.append(url)
        if url == location:
            return json.dumps({"registry_version": "1.0", "plugins": [entry]}).encode()
        assert url == archive_url
        return archive_bytes

    monkeypatch.setattr(installer, "download", download)
    path = "/api/plugins/registry"
    install = "/api/plugins/install"
    body = {"source": "official", "plugin_id": EXTERNAL, "sha256": digest}
    with TestClient(web.app) as client:
        origin = {"Origin": "https://browallia.github.io"}
        response = client.get(path, headers=origin)
        assert response.status_code == 401
        assert "access-control-allow-origin" not in response.headers
        assert client.post(install, headers=origin, json=body).status_code == 401
        for bad in (
            body | {"source": "custom"}, body | {"location": str(root)},
            body | {"kind": "archive"}, body | {"kind": "local"},
            body | {"plugin_id": "../example"}, body | {"sha256": ""},
        ):
            assert client.post(install, headers=HOST_AUTH, json=bad).status_code == 422
        assert calls == []

        response = client.get(path, headers=HOST_AUTH)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        preview, = response.json()
        assert {key: preview[key] for key in metadata} == metadata
        assert not preview["installed"] and "download_url" not in preview
        assert calls == [location]
        assert not (root / "plugins" / EXTERNAL).exists()

        entry["sha256"] = "0" * 64
        response = client.post(install, headers=HOST_AUTH, json=body)
        assert response.status_code == 400 and "SHA-256" in response.json()["detail"]
        assert calls == [location, location]  # An index change needs a fresh preview, not a download.
        entry["sha256"] = digest
        archive_bytes = b"not the previewed archive"
        response = client.post(install, headers=HOST_AUTH, json=body)
        assert response.status_code == 400 and "SHA-256" in response.json()["detail"]
        assert calls[-2:] == [location, archive_url]
        assert not (root / "plugins" / EXTERNAL).exists()

        archive_bytes = tarball
        response = client.post(install, headers=HOST_AUTH, json=body)
        assert response.status_code == 201, response.text
        plugin = response.json()
        assert plugin["requires_trust"] and not plugin["enabled"]
        manifest = json.loads((source / "plugin.json").read_text())
        assert plugin["manifest"]["permissions"] == manifest["permissions"]
        assert plugin["manifest"]["capabilities"] == manifest["capabilities"]
        assert client.post(f"/api/plugins/{EXTERNAL}/enable", headers=HOST_AUTH).status_code == 409

        entry["latest_version"] = "1.1.0-rc.1"
        preview, = client.get(path, headers=HOST_AUTH).json()
        assert preview["installed"] and preview["installed_version"] == "1.0.0"
        assert preview["newer_version_available"]


def test_local_archive_install(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    path = root / "package.tar.gz"
    path.write_bytes(archive(external_source(root / "source")))
    with TestClient(web.app) as client:
        body = {"kind": "archive", "location": path.name}
        assert (
            client.post(
                "/api/plugins/install", headers=HOST_AUTH, json=body
            ).status_code
            == 400
        )
        body["location"] = str(path)
        response = client.post("/api/plugins/install", headers=HOST_AUTH, json=body)
        assert response.status_code == 201, response.text
        plugin = response.json()
        assert plugin["update_source"] == "archive"
        assert plugin["requires_trust"] and not plugin["enabled"]
    with TestClient(web.app) as client:
        assert (
            client.get(f"/api/plugins/{EXTERNAL}", headers=HOST_AUTH).json()[
                "update_source"
            ]
            == "archive"
        )


@pytest.fixture
def install_index(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", "test-plugin-install-token")
    directory = root / "index"
    directory.mkdir()
    registry = directory / "registry.json"

    def install(download_url, content):
        registry.write_text(
            json.dumps(
                {
                    "registry_version": "1.0",
                    "plugins": [
                        {
                            "id": EXTERNAL,
                            "latest_version": "1.0.0",
                            "download_url": download_url,
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    ],
                }
            )
        )
        with TestClient(web.app, raise_server_exceptions=False) as client:
            response = client.post(
                "/api/plugins/install",
                headers={"Authorization": "Bearer test-plugin-install-token"},
                json={
                    "kind": "registry",
                    "location": str(registry),
                    "plugin_id": EXTERNAL,
                },
            )
        assert not (root / "plugins" / EXTERNAL).exists()
        return response

    return directory, install


@pytest.mark.parametrize(
    "url",
    ["../other.tar.gz", "/etc/hosts", "escape/other.tar.gz", "dir\\plugin.tar.gz", "."],
)
def test_local_registry_rejects_unsafe_download_path(root, install_index, url):
    index, install = install_index
    tarball = archive(external_source(root / "source"))
    (root / "other.tar.gz").write_bytes(tarball)
    (index / "escape").symlink_to(root, target_is_directory=True)

    response = install(url, tarball)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "本地插件下载地址必须位于索引目录内"


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        (b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x00\x07", zlib.error),
        (b"not gzip", gzip.BadGzipFile),
        (gzip.compress(b"test archive")[:-1], EOFError),
    ],
)
def test_plugin_install_rejects_invalid_gzip(install_index, content, cause):
    index, install = install_index
    path = index / "broken.tar.gz"
    path.write_bytes(content)

    with pytest.raises(installer.SourceError) as error:
        installer.archive_files(content)
    assert isinstance(error.value.__cause__, cause)
    response = install(path.name, content)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "无效的 tar.gz 插件包"


@pytest.mark.parametrize("name", [
    "C:note.txt", "C:/note.txt", "pkg/report.txt:stream", "pkg/AUX.txt",
    "pkg/LpT1/docs.txt", "pkg/COM¹.txt", "pkg/conin$", "pkg/NUL .txt",
    "pkg/notes.", "pkg/dir /notes.txt",
])
def test_archive_rejects_windows_unsafe_components_on_all_platforms(name):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive_file:
        archive_file.addfile(tarfile.TarInfo(name))
    with pytest.raises(installer.SourceError, match="无效路径"):
        installer.archive_files(data.getvalue())


def test_stage_rejects_files_outside_destination(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    escaped = tmp_path / "escape.txt"
    # Exercise stage's containment check separately from the package parser.
    monkeypatch.setattr(installer, "pick_package", lambda *_: (EXTERNAL, {str(escaped): b"x"}))
    with pytest.raises(installer.SourceError, match="位于安装目录内"):
        installer.stage(tmp_path, "local", str(source), EXTERNAL)
    assert not escaped.exists()


def test_installer_rejects_archive_escape_links_and_private_dns(tmp_path, monkeypatch):
    source = external_source(tmp_path / "source")
    for name, member_type in [
        ("../outside", tarfile.REGTYPE),
        ("pkg/link", tarfile.SYMTYPE),
    ]:
        member = tarfile.TarInfo(name)
        member.type = member_type
        if member.issym():
            member.linkname = "/etc/passwd"
        with pytest.raises(ValueError, match="插件压缩包"):
            installer.archive_files(archive(source, bad_member=member))

    (source / "link").symlink_to(source / "plugin.py")
    with pytest.raises(OSError):
        installer.package_files(source)

    monkeypatch.setattr(
        installer.public_network.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (0, 0, 0, "", ("168.63.129.16", 443)),
        ],
    )
    with pytest.raises(ValueError, match="非公开地址"):
        installer.download("https://example.org/registry.json", 500)


@pytest.mark.parametrize(
    "close_error", [RuntimeError, TimeoutError, asyncio.CancelledError]
)
def test_close_runtime_cleans_plugin_imports_on_service_failure(
    root, monkeypatch, close_error
):
    source = external_source(root / "source")

    async def fail_close(self):
        raise close_error

    async def scenario():
        host = await start_host(root)
        try:
            installed = await host.external("local", str(source), EXTERNAL)
            await host.enable(EXTERNAL, True, installed["fingerprint"])
            package = host.get(EXTERNAL)
            finder = package.modules
            namespace = finder.namespace
            names = [namespace, namespace + ".plugin", namespace + ".helper"]
            assert finder in sys.meta_path and all(
                name in sys.modules for name in names
            )
            monkeypatch.setattr(ServiceSupervisor, "close", fail_close)

            with pytest.raises(close_error):
                await host.enable(EXTERNAL, False)
            assert finder not in sys.meta_path
            assert all(name not in sys.modules for name in names)
            assert package.modules is None and package.services is None
        finally:
            await stop_host(host)

    asyncio.run(scenario())


def test_supervisor_close_isolates_watch_errors_and_bounds_kill_wait(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(daemon, "SERVICE_CLOSE_TIMEOUT", 0.02)
    monkeypatch.setattr(daemon, "WATCHDOG_REAP_TIMEOUT", 0.02)

    class Watchdog:
        def __init__(self, *, fails=False):
            self.stdin = SimpleNamespace(close=self.close_pipe)
            self.fails = fails
            self.pipe_closed = False
            self.killed = False
            self.returncode = None
            self.reap_started = False

        def close_pipe(self):
            self.pipe_closed = True

        def kill(self):
            self.killed = True

        async def wait(self):
            if self.killed:
                self.reap_started = True
            elif self.fails:
                raise RuntimeError("watch failed")
            await asyncio.Future()

    async def scenario():
        supervisor = ServiceSupervisor([], tmp_path, dict, lambda: None)
        watchdogs = [Watchdog(fails=True), Watchdog()]
        for watchdog in watchdogs:
            process = ServiceProcess(watchdog)
            supervisor.processes[process] = asyncio.create_task(
                supervisor.watch(process)
            )

        await asyncio.wait_for(supervisor.close(), 1)
        assert supervisor.closed and not supervisor.processes
        assert all(
            watchdog.pipe_closed and watchdog.killed and watchdog.reap_started
            for watchdog in watchdogs
        )

    asyncio.run(scenario())


def test_supervisor_validates_binary_override_and_accepts_symlink(tmp_path):
    binary = "pa-override-test"
    executable = tmp_path / "versioned-binary"
    executable.write_text(f"#!{sys.executable}\nraise SystemExit(17)\n")
    executable.chmod(0o700)
    link = tmp_path / binary
    link.symlink_to(executable)

    async def scenario():
        supervisor = ServiceSupervisor([binary], tmp_path / "data", dict, lambda: None)
        try:
            with pytest.raises(ValueError, match="无权"):
                await supervisor.spawn(executable.name, binary_path=str(executable))
            with pytest.raises(ValueError, match="文件名"):
                await supervisor.spawn(binary, binary_path=str(executable))
            with pytest.raises(ValueError, match="绝对路径"):
                await supervisor.spawn(binary, binary_path=link.name)

            process = await supervisor.spawn(binary, binary_path=str(link))
            assert await asyncio.wait_for(process.wait(), 5) == 17

            executable.chmod(0o600)
            with pytest.raises(ValueError, match="普通可执行文件"):
                await supervisor.spawn(binary, binary_path=str(link))
            executable.unlink()
            with pytest.raises(ValueError, match="普通可执行文件"):
                await supervisor.spawn(binary, binary_path=str(link))
        finally:
            await asyncio.wait_for(supervisor.close(), 5)

    asyncio.run(scenario())


def test_supervisor_secret_scope_returncode_and_group_stop(
    tmp_path, monkeypatch, capfd
):
    executable = tmp_path / "pa-test"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "if sys.argv[1] == 'check':\n"
        "    print(os.environ['SERVICE_TOKEN'], flush=True)\n"
        "    assert os.environ['SERVICE_TOKEN'] == 'runtime-only-secret'\n"
        "    assert 'AGENT_TOKEN' not in os.environ\n"
        "    assert 'OTHER_CREDENTIAL' not in os.environ\n"
        "    sys.exit(17)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "Path('pending').write_text(f'{os.getpid()} {child.pid}')\n"
        "Path('pending').rename('pids')\n"
        "while True: time.sleep(1)\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_TOKEN", "host-only-secret")
    monkeypatch.setenv("OTHER_CREDENTIAL", "another-host-secret")

    async def scenario():
        directory = tmp_path / "data"
        changes = []
        supervisor = ServiceSupervisor(
            ["pa-test"],
            directory,
            lambda: {"credential": "runtime-only-secret"},
            lambda: changes.append(True),
        )
        try:
            with pytest.raises(ValueError, match="无权"):
                await supervisor.spawn("sh")
            with pytest.raises(ValueError, match="参数禁止"):
                await supervisor.spawn("pa-test", ["runtime-only-secret"])
            result = await supervisor.spawn(
                "pa-test",
                ["check"],
                secret_env={"SERVICE_TOKEN": "credential"},
            )
            assert await result.wait() == 17 and result.returncode == 17
            running = await supervisor.spawn("pa-test", ["run"])
            async with asyncio.timeout(5):
                while not (directory / "pids").is_file():  # noqa: ASYNC110
                    await asyncio.sleep(0.02)
            pids = [int(pid) for pid in (directory / "pids").read_text().split()]
            assert (
                len(pids) == 2 and os.getpgid(pids[0]) == os.getpgid(pids[1]) == pids[0]
            )
        finally:
            await asyncio.wait_for(supervisor.close(), 5)
        assert running.returncode == 128 + signal.SIGTERM
        assert len(changes) == 4
        assert all(not process_running(pid) for pid in pids)

    asyncio.run(scenario())
    captured = capfd.readouterr()
    assert "runtime-only-secret" not in captured.out + captured.err


def process_running(pid):
    if sys.platform.startswith("linux"):
        path = Path(f"/proc/{pid}/stat")
        try:
            return path.read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_supervisor_reclaims_service_after_host_sigkill(tmp_path):
    marker = tmp_path / "pid"
    service = tmp_path / "pa-orphan-test"
    service.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "Path(sys.argv[1] + '.tmp').write_text(str(os.getpid()))\n"
        "Path(sys.argv[1] + '.tmp').rename(sys.argv[1])\n"
        "while True: time.sleep(1)\n"
    )
    service.chmod(0o700)
    host = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import asyncio
import sys
from pathlib import Path
from backend.plugins.daemon import ServiceSupervisor

async def main():
    supervisor = ServiceSupervisor(["pa-orphan-test"], Path(sys.argv[1]), dict, lambda: None)
    await supervisor.spawn("pa-orphan-test", [sys.argv[2]])
    await asyncio.sleep(60)

asyncio.run(main())
""",
            str(tmp_path / "data"),
            str(marker),
        ],
        env={**os.environ, "PATH": str(tmp_path)},
    )
    pid = None
    try:
        deadline = time.monotonic() + 5
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int(marker.read_text())
        assert process_running(pid)
        host.kill()
        host.wait(timeout=5)
        deadline = time.monotonic() + 5
        while process_running(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not process_running(pid)
    finally:
        if host.poll() is None:
            host.kill()
            host.wait(timeout=5)
        if pid and process_running(pid):
            os.kill(pid, signal.SIGKILL)


def test_plugin_download_pins_public_addresses_across_redirects(monkeypatch):
    connections = []
    hosts = {"registry.example": "8.8.8.8", "archive.example": "1.1.1.1"}

    class HTTPSConnection:
        def __init__(self, host, timeout):
            self.host = host
            self.timeout = timeout

        def request(self, method, path, headers):
            assert method == "GET" and path
            self._create_connection((self.host, 443), self.timeout, None)

        def getresponse(self):
            if self.host == "registry.example":
                return SimpleNamespace(
                    status=302,
                    getheader=lambda _: "https://archive.example/package.tar.gz",
                )
            return SimpleNamespace(status=200, read=lambda _: b"archive")

        def close(self):
            pass

    monkeypatch.setattr(installer.public_network.http.client, "HTTPSConnection", HTTPSConnection)
    monkeypatch.setattr(
        installer.public_network.socket,
        "getaddrinfo",
        lambda host, *_args, **_kwargs: [(0, 0, 0, "", (hosts[host], 443))],
    )
    monkeypatch.setattr(
        installer.public_network.socket,
        "create_connection",
        lambda address, *_: connections.append(address),
    )
    assert (
        installer.download("https://registry.example/registry.json", 30) == b"archive"
    )
    assert connections == [("8.8.8.8", 443), ("1.1.1.1", 443)]

    hosts["archive.example"] = "127.0.0.1"
    with pytest.raises(ValueError, match="非公开地址"):
        installer.download("https://registry.example/registry.json", 30)
    assert connections[-1] == ("8.8.8.8", 443)


@pytest.mark.parametrize(
    "decl",
    [
        {"entry": "../README.md"},
        {"entry": "docs/.private/guide.md"},
        {"entry": "docs//guide.md"},
        {"entry": "docs/%2e%2e/guide.md"},
        {"entry": "docs\\guide.md"},
        {"entry": "docs/guide.html"},
        {"entry": "/docs/guide.md"},
        {"entry": "docs/guide.md", "topics": [{}] * 13},
        {"entry": "docs/guide.md", "quick_links": [{}] * 9},
        {
            "entry": "docs/guide.md",
            "topics": [
                {
                    "id": "topic",
                    "title": "Topic",
                    "path": "docs/topic.md",
                    "match_config": {"unknown": ["on"]},
                }
            ],
        },
        *[
            {"entry": "docs/guide.md", "quick_links": [{"label": "Open", "url": url}]}
            for url in (
                "http://example.org/",
                "https://user:pass@example.org/",
                "https://example.org/\nunsafe",
                "https://example.org:invalid/",
            )
        ],
    ],
)
def test_invalid_docs_declarations(tmp_path, decl):
    source = tmp_path / NOTIFIER
    source.mkdir()
    manifest = json.loads((PACKAGE / "plugin.json").read_bytes())
    (source / "plugin.json").write_text(json.dumps({**manifest, "docs": decl}))
    with pytest.raises(ValueError):
        load_manifest(source)


@pytest.mark.parametrize(
    "field, action",
    [
        ({"x-widget": "segmented"}, {}),
        ({"x-required-when": {"mode": ["unknown"]}}, {}),
        ({"x-required-when": {"missing": ["one"]}}, {}),
        ({"x-tier": "secondary"}, {}),
        ({}, {"tier": "advanced"}),
        ({}, {"x-visible-when": {"mode": "one"}}),
        ({}, {"visible_when": {"device_key": ["private"]}}),
    ],
)
def test_invalid_plugin_ui_declarations(tmp_path, field, action):
    source = tmp_path / NOTIFIER
    source.mkdir()
    manifest = json.loads((PACKAGE / "plugin.json").read_bytes())
    manifest["config_schema"]["properties"].update(
        {
            "mode": {"type": "string", "enum": ["one", "two"]},
            "optional": {"type": "string", **field},
        }
    )
    manifest["ui_slots"][0]["actions"][0].update(action)
    (source / "plugin.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        load_manifest(source)


@pytest.mark.parametrize(
    ("kind", "path", "limit", "error"),
    [
        ("local", "docs/nested/tutorial.md", docs.MAX_DOC_BYTES, "文档大小超限"),
        ("archive", "docs/assets/画面.PNG", docs.MAX_ASSET_BYTES, "文档图片大小超限"),
        ("builtin", "docs/assets/画面.PNG", docs.MAX_ASSET_BYTES, "文档图片大小超限"),
    ],
)
def test_plugin_install_rejects_oversized_tutorial_file(
    root, monkeypatch, kind, path, limit, error
):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    source_dir = root / "source"
    source_dir.mkdir()
    source = external_source(source_dir / EXTERNAL)
    target = source / path
    target.parent.mkdir(parents=True)
    tarball = root / "package.tar.gz"
    if kind == "builtin":
        monkeypatch.setattr(manager, "BUILTINS", source.parent)
        target.write_bytes(b"a" * (limit + 1))

    def install(client, size):
        target.write_bytes(b"a" * size)
        if kind == "builtin":
            return client.post(f"/api/plugins/{EXTERNAL}/install", headers=HOST_AUTH)
        location = source
        if kind == "archive":
            tarball.write_bytes(archive(source))
            location = tarball
        return client.post(
            "/api/plugins/install",
            headers=HOST_AUTH,
            json={"kind": kind, "location": str(location)},
        )

    with TestClient(web.app) as client:
        rejected = install(client, limit + 1)
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == f"{error}：{path}（最多 {limit // 1024} KiB）"
        assert not (root / "plugins" / EXTERNAL).exists()
        accepted = install(client, limit)
        assert accepted.status_code == 201, accepted.text


def test_docs_routes_read_authenticated_snapshot_and_validate_images(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    source = root / "source" / NOTIFIER
    source.mkdir(parents=True)
    for original in PACKAGE.iterdir():
        if original.is_file():
            (source / original.name).write_bytes(original.read_bytes())
    readme = source / "README.md"
    readme.write_text("Legacy help " + KEY, encoding="utf-8")
    manifest_path = source / "plugin.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["config_schema"]["properties"].update(
        {
            "mode": {
                "type": "string",
                "enum": ["one", "two"],
                "default": "one",
                "x-widget": "segmented",
            },
            "optional": {
                "type": "string",
                "default": "",
                "x-tier": "primary",
                "x-required-when": {"mode": ["two"]},
            },
        }
    )
    manifest_path.write_text(json.dumps(manifest))
    files = {
        "docs/index.md": b"# Tutorial\n![screen](assets/sample.webp)",
        "docs/mode.md": b"# Mode",
        "templates/sample.md": b"# Template",
        "docs/invalid.md": b"\xff",
        "docs/assets/sample.webp": b"RIFF\x04\x00\x00\x00WEBPVP8 ",
        "docs/assets/sample.png": b"\x89PNG\r\n\x1a\n",
        "docs/assets/sample.jpg": b"\xff\xd8\xff",
        "docs/assets/sample.jpeg": b"\xff\xd8\xff",
        "docs/assets/fake.png": b"<svg/>",
        "docs/assets/fake.webp": b"RIFFxxxxWAVEVP8 ",
        "docs/assets/screen one.png": b"\x89PNG\r\n\x1a\n",
        "docs/assets/中文.png": b"\x89PNG\r\n\x1a\n",
        "docs/assets/100%.png": b"\x89PNG\r\n\x1a\n",
        "docs/assets/icon.svg": b"<svg/>",
        "outside.png": b"\x89PNG\r\n\x1a\n",
    }
    for path, data in files.items():
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    auth = {"Authorization": f"Bearer {HOST_TOKEN}"}

    async def scenario():
        host = await start_host(root, token=HOST_TOKEN)
        try:
            legacy = await host.external("local", str(source), NOTIFIER)
            assert legacy["has_docs"] and legacy["docs_meta"]["entry"] == "README.md"
            await host.configure(NOTIFIER, {"device_key": KEY}, [])
            transport = httpx.ASGITransport(app=web.app, client=("203.0.113.7", 12345))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                assert (await client.get(API + "/docs")).status_code == 401
                assert (
                    await client.get(API + "/docs/assets/docs/assets/sample.webp")
                ).status_code == 401
                old = await client.get(API + "/docs", headers=auth)
                assert old.json()["content"] == "Legacy help [已脱敏]"
                assert old.json()["base_dir"] == ""
                manifest["docs"] = {
                    "entry": "docs/index.md",
                    "topics": [
                        {
                            "id": "mode",
                            "title": "Mode",
                            "path": "docs/mode.md",
                            "match_config": {"mode": ["two"]},
                        }
                    ],
                }
                manifest_path.write_text(json.dumps(manifest))
                state = await host.external(None, None, NOTIFIER, update=True)
                assert state["fingerprint"] != legacy["fingerprint"]
                assert state["docs_meta"]["topics"][0]["id"] == "mode"
                assert state["missing"] == []
                assert (await host.configure(NOTIFIER, {"mode": "two"}, []))[
                    "missing"
                ] == ["optional"]
                assert (await host.configure(NOTIFIER, {"optional": " "}, []))[
                    "missing"
                ] == ["optional"]
                assert (await host.configure(NOTIFIER, {"optional": "set"}, []))[
                    "missing"
                ] == []
                package = host.get(NOTIFIER)
                # Simulate an installation from before the package limits were enforced.
                (package.source / "docs/oversized.md").write_bytes(
                    b"a" * (docs.MAX_DOC_BYTES + 1)
                )
                (package.source / "docs/assets/large.png").write_bytes(
                    b"a" * (docs.MAX_ASSET_BYTES + 1)
                )
                package = await host.discover(NOTIFIER)
                with pytest.raises(TypeError):
                    package.files["docs/index.md"] = b"replaced"
                (package.source / "docs/index.md").write_text("changed on disk")
                snapshot_asset = package.source / "docs/assets/sample.webp"
                snapshot_asset.unlink()
                snapshot_asset.symlink_to(source / "outside.png")

                response = await client.get(API + "/docs", headers=auth)
                assert response.json()["content"] == files["docs/index.md"].decode()
                assert response.json()["base_dir"] == "docs"
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-content-type-options"] == "nosniff"
                assert (
                    await client.get(API + "/docs?topic=mode", headers=auth)
                ).json()["title"] == "Mode"
                for path, status in [
                    ("templates/sample.md", 200),
                    ("docs/oversized.md", 413),
                    ("docs/invalid.md", 422),
                    ("plugin.json", 404),
                    ("docs/../README.md", 404),
                    ("docs/%2e%2e/README.md", 404),
                ]:
                    assert (
                        await client.get(
                            API + "/docs", params={"path": path}, headers=auth
                        )
                    ).status_code == status
                for extension, media_type in [
                    ("webp", "image/webp"),
                    ("png", "image/png"),
                    ("jpg", "image/jpeg"),
                    ("jpeg", "image/jpeg"),
                ]:
                    path = f"docs/assets/sample.{extension}"
                    image = await client.get(API + "/docs/assets/" + path, headers=auth)
                    assert image.content == files[path]
                    assert image.headers["content-type"] == media_type
                    assert image.headers["content-disposition"] == "inline"
                    assert image.headers["x-content-type-options"] == "nosniff"
                    assert image.headers["cache-control"] == "no-store"
                    assert "sandbox" in image.headers["content-security-policy"]
                for encoded, name in [
                    ("screen%20one.png", "screen one.png"),
                    ("%E4%B8%AD%E6%96%87.png", "中文.png"),
                    ("100%25.png", "100%.png"),
                ]:
                    prefix = "docs/assets/"
                    image = await client.get(
                        API + "/docs/assets/" + prefix + encoded, headers=auth
                    )
                    assert image.status_code == 200
                    assert image.content == files[prefix + name]
                for path, status in [
                    ("docs/assets/fake.png", 415),
                    ("docs/assets/fake.webp", 415),
                    ("docs/assets/large.png", 413),
                    ("docs/assets/icon.svg", 404),
                    ("docs/assets/missing.webp", 404),
                    ("docs/assets/%2e%2e/index.md", 404),
                    ("docs/assets/%2E%2E%2Fassets/sample.png", 404),
                    ("docs/assets%5Csample.png", 404),
                    ("docs/%252e%252e/outside.png", 404),
                    ("%2Fdocs/assets/sample.webp", 404),
                    ("/docs/assets/sample.webp", 404),
                    ("outside.png", 404),
                ]:
                    assert (
                        await client.get(API + "/docs/assets/" + path, headers=auth)
                    ).status_code == status
        finally:
            await stop_host(host)

    asyncio.run(scenario())
