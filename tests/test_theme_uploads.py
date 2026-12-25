"""Real API round trips and private bitmap storage invariants."""

import json
import os
import struct
import time
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_plugin_themes import API, ASSET, AUTH, THEME, enable, install, make_theme
from test_plugin_themes import client as client

from backend import app as web
from backend.core.auth_token import TokenConfig
from backend.plugins import theme_uploads as uploads
from backend.plugins.models import PluginError

BASE = API + "/theme/uploads"
AVATAR = (Path(__file__).parents[1] / "frontend/src/assets/avatar.png").read_bytes()
WEBP = (Path(__file__).parents[1] / "frontend/src/assets/tide/coast-day.webp").read_bytes()


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width=1, height=1, *, extra=b"", pad=0):
    dimensions = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", dimensions) + extra
            + (chunk(b"tEXt", b"Comment\0" + b"X" * pad) if pad else b"")
            + chunk(b"IDAT", zlib.compress(b"\0\xff\xff\xff")) + chunk(b"IEND", b""))


def post(client, data, purpose="slot", *, name="本地图片.png", auth=AUTH):
    return client.post(BASE, headers=auth, files={"file": (name, data, "image/png")}, data={"purpose": purpose})


def wallpaper(ref):
    light = {"image": ref, "veil": 72, "blur": 4, "fit": "cover", "position": "center"}
    return {"mode": "shared", "scope": "chat", "surface_opacity": 88, "light": light, "dark": light | {"veil": 78}}


def config(client, override):
    return client.patch(API + "/config", headers=AUTH, json={"config": {"palettes": {"pine": override}}})


@pytest.fixture
def source(client, tmp_path):
    source = make_theme(tmp_path / "source" / THEME)
    assert install(client, source).status_code == 201
    return source


@pytest.mark.parametrize(("data", "purpose", "status"), [
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "slot", 400),
    (b"<html>not a bitmap</html>", "slot", 400),
    (b"GIF89a\x01\x00\x01\x00\x00\x00\x00", "slot", 400),
    (png(extra=chunk(b"acTL", bytes(8))), "slot", 400),
    (png() + b"<html>", "slot", 400),
    (png()[:-1], "slot", 400),
    (png(4097, 1), "slot", 422),
    (png(65535, 65535), "wallpaper", 422),
    (png(pad=uploads.SLOT_BYTES), "slot", 413),
    (png(pad=uploads.WALLPAPER_BYTES), "wallpaper", 413),
])
def test_upload_rejects_misleading_extensions_animation_limits_and_bad_containers(client, source, data, purpose, status):
    assert post(client, data, purpose).status_code == status
    assert client.get(BASE, headers=AUTH).json()["items"] == []


def test_dynamic_webp_rejected():
    vp8x = b"VP8X\x0a\0\0\0\x02" + bytes(9)
    with pytest.raises(PluginError, match="静态"):
        uploads.validate(b"RIFF" + struct.pack("<I", 4 + len(vp8x)) + b"WEBP" + vp8x, "slot", "example.webp")


def test_bearer_scope_device_and_preflight(client, source, monkeypatch):
    create = post(client, AVATAR)
    endpoint = BASE + "/" + create.json()["item"]["id"]
    for method, url in (("GET", endpoint), ("GET", BASE), ("POST", BASE), ("DELETE", endpoint)):
        result = client.request(method, url)
        assert result.status_code == 401
        assert result.headers["www-authenticate"] == "Bearer"
    assert client.get(endpoint, params={"token": web.TOKEN}).status_code == 401
    assert client.post(BASE, headers=AUTH | {"content-length": str(uploads.BODY_BYTES + 1)}).status_code == 413
    assert client.post(BASE, headers=AUTH | {"transfer-encoding": "chunked"}).status_code == 411
    assert client.post(BASE, headers=AUTH | {"content-type": "multipart/form-data; boundary=x"}, content=b"--x\r\nINVALID").status_code == 400
    read = client.get(endpoint, headers=AUTH)
    assert read.content == AVATAR  # User-owned uploads are readable with the package disabled/unapproved.
    assert read.headers["cache-control"] == "no-store"
    assert read.headers["vary"] == "Authorization"
    assert read.headers["x-content-type-options"] == "nosniff"
    assert read.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert read.headers["content-type"] == "image/png"
    devices = web.app.state.devices
    paired = devices.redeem(devices.issue()["code"], "Phone", "ios")
    assert client.get(endpoint, headers={"Authorization": "Bearer " + paired["token"]}).content == AVATAR
    monkeypatch.setitem(web.app.state._state, "auth_token", TokenConfig(web.TOKEN, "auto"))
    monkeypatch.delenv("NEKO_LOCAL_NO_AUTH", raising=False)
    local = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    assert local.post("/api/plugins/themes/local-token", headers={"origin": "http://localhost:99"}).status_code == 403
    mint = local.post("/api/plugins/themes/local-token").json()
    asset_auth = {"Authorization": "Bearer " + mint["token"]}
    manage_auth = {"Authorization": "Bearer " + mint["upload_token"]}
    assert local.get(endpoint).status_code == 401
    assert local.get(endpoint, headers=asset_auth).content == AVATAR
    assert local.get(endpoint, headers=manage_auth).status_code == 401
    assert local.get(BASE, headers=manage_auth).status_code == 200
    assert post(local, WEBP, auth=asset_auth).status_code == 401
    assert post(local, WEBP, auth=manage_auth | {"origin": "http://localhost:9"}).status_code == 403
    assert post(local, WEBP, auth=manage_auth).status_code == 201
    assert local.delete(endpoint, headers=asset_auth).status_code == 401
    assert local.get("/api/plugins?theme_upload_preflight=true", headers=manage_auth).status_code == 401
    assert local.get(endpoint, headers=asset_auth | {"X-Forwarded-For": "192.0.2.1"}).status_code == 401
    assert local.get(BASE, headers=manage_auth | {"X-Forwarded-For": "192.0.2.1"}).status_code == 401
    assert local.delete(endpoint, headers=manage_auth).status_code == 200


def test_upload_compile_dedup_delete_and_package_fingerprint(client, tmp_path, source):
    package = tmp_path / "data/plugins" / THEME
    stored = tmp_path / "data/plugin_data" / THEME / "theme_uploads"
    before = {p.relative_to(package): p.read_bytes() for p in package.rglob("*") if p.is_file()}
    fingerprint = client.get(API, headers=AUTH).json()["fingerprint"]
    assert enable(client, fingerprint).status_code == 200
    first = post(client, AVATAR, name="../secret-password.png")
    assert first.status_code == 201, first.text
    item = first.json()["item"]
    assert item["name"] == "本地图片"
    assert "sha256" not in item
    assert sorted(p.name for p in (stored / "blobs").iterdir()) == [item["id"]]
    assert (stored.stat().st_mode & 0o777, (stored / "blobs" / item["id"]).stat().st_mode & 0o777) == (0o700, 0o600)
    again = post(client, AVATAR, "wallpaper", name="new.png")
    assert again.status_code == 200 and again.json()["deduplicated"]
    assert again.json()["item"] == item
    ref = item["ref"]
    override = {"assets": {"avatar": ref}, "wallpaper": wallpaper(ref), "textures": {"bubbles": {"blur": 4, "light": 28, "shadow": 7, "edge": "tide", "paper": False}}}
    saved = config(client, override)
    assert saved.status_code == 200, saved.text
    assert saved.json()["theme"]["palettes"][0]["wallpaper"] == wallpaper(ref)
    assert "uploads" not in client.get("/api/plugins/themes", headers=AUTH).json()["items"][0]
    assert client.get(ASSET, headers=AUTH).status_code == 200
    endpoint = BASE + "/" + item["id"]
    referenced = client.delete(endpoint, headers=AUTH)
    assert referenced.status_code == 409
    assert set(referenced.json()["references"][0]["places"]) == {"avatar", "wallpaper_light", "wallpaper_dark"}
    assert client.delete(endpoint + "?force=1", headers=AUTH).status_code == 200
    assert client.get(endpoint, headers=AUTH).status_code == 404
    assert not list((stored / "blobs").iterdir())
    detail = client.get(API, headers=AUTH).json()
    assert detail["fingerprint"] == fingerprint
    assert detail["theme"]["overrides"]["pine"]["textures"] == override["textures"]
    assert detail["theme"]["palettes"][0]["assets"]["avatar"] == "assets/pine.png"
    assert detail["theme"]["palettes"][0]["wallpaper"]["light"]["image"] is None
    assert {p.relative_to(package): p.read_bytes() for p in package.rglob("*") if p.is_file()} == before


def test_upgrade_missing_blob_and_uninstall_isolation(client, source, tmp_path):
    item = post(client, WEBP, "wallpaper").json()["item"]
    override = {"assets": {"avatar": item["ref"]}, "wallpaper": wallpaper(item["ref"]), "extends": "hearth"}
    saved = config(client, override)
    assert saved.status_code == 200, saved.text
    store = tmp_path / "data/plugin_data" / THEME / "theme_uploads"
    file = store / "blobs" / item["id"]
    manifest = json.loads((source / "plugin.json").read_text())
    manifest["version"] = "1.1.0"
    (source / "plugin.json").write_text(json.dumps(manifest))
    update = client.post(API + "/update", headers=AUTH)
    assert update.status_code == 200, update.text
    assert update.json()["theme"]["overrides"]["pine"] == override
    assert file.read_bytes() == WEBP
    file.unlink()
    detail = client.post(API + "/reload", headers=AUTH).json()
    palette = detail["theme"]["palettes"][0]
    assert palette["extends"] == "hearth"
    assert palette["assets"]["avatar"] == "assets/pine.png"
    assert palette["wallpaper"]["light"]["image"] is None
    assert post(client, WEBP).status_code == 201
    assert client.delete(API + "?purge_uploads=false", headers=AUTH).status_code == 204
    assert file.exists()
    assert install(client, source).status_code == 201
    assert client.delete(API, headers=AUTH).status_code == 204
    assert not store.exists()
    assert store.parent.joinpath("config.json").exists()


def test_path_defense_symlinks_and_wallpaper_scope(client, tmp_path, source):
    item = post(client, png(pad=uploads.SLOT_BYTES), "wallpaper").json()["item"]
    assert config(client, {"assets": {"avatar": item["ref"]}}).status_code == 400
    assert config(client, {"assets": {"avatar": "user/../config.json"}}).status_code == 400
    assert config(client, {"wallpaper": wallpaper("user/../../secret.png")}).status_code == 400
    assert config(client, {"wallpaper": wallpaper(item["ref"]) | {"surface_opacity": 12}}).status_code == 400
    assert config(client, {"wallpaper": wallpaper(item["ref"])}).status_code == 200
    assert client.get(BASE + "/%2e%2e%2fconfig.json", headers=AUTH).status_code == 404
    assert client.delete(BASE + "/..%255cconfig.json", headers=AUTH).status_code == 404
    store = tmp_path / "data/plugin_data" / THEME / "theme_uploads"
    remote = tmp_path / "outside"
    remote.mkdir()
    target = remote / item["id"]
    blob = store / "blobs" / item["id"]
    blob.rename(target)
    blob.symlink_to(target)
    assert client.get(BASE + "/" + item["id"], headers=AUTH).status_code == 404
    blob.unlink()
    blob.parent.rmdir()
    blob.parent.symlink_to(remote, target_is_directory=True)
    assert client.get(BASE + "/" + item["id"], headers=AUTH).status_code == 404
    assert post(client, AVATAR).status_code == 400
    assert list(remote.iterdir()) == [target]
    assert client.delete(API, headers=AUTH).status_code == 204
    assert target.exists()


def test_private_quota_and_orphan_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_COUNT", 1)
    monkeypatch.setattr(uploads, "MAX_BYTES", 1024)
    monkeypatch.setattr(uploads, "GLOBAL_BYTES", 1024)
    first = png(pad=600)
    item = uploads.validate(first, "slot", "first.png")
    uploads.put(tmp_path, "first-theme", item, first)
    assert uploads.put(tmp_path, "first-theme", item, first)[-1]
    with pytest.raises(PluginError) as full:
        second = png(pad=601)
        uploads.put(tmp_path, "first-theme", uploads.validate(second, "slot", "second.png"), second)
    assert full.value.status == 413
    with pytest.raises(PluginError) as too_big:
        uploads.put(tmp_path, "second-theme", item, first)
    assert too_big.value.status == 413
    monkeypatch.setattr(uploads, "GLOBAL_BYTES", 2048)
    monkeypatch.setattr(uploads, "MAX_COUNT", 2)
    with pytest.raises(PluginError) as bytes_full:
        uploads.put(tmp_path, "first-theme", uploads.validate(second, "slot", "second.png"), second)
    assert bytes_full.value.status == 413
    blobs = tmp_path / "plugin_data/first-theme/theme_uploads/blobs"
    temporary = blobs / (".tmp-" + "0" * 32)
    temporary.write_bytes(b"partial")
    expired = time.time() - 400
    os.utime(temporary, (expired, expired))
    uploads.clean(tmp_path)
    assert not temporary.exists() and (blobs / item["id"]).exists()
