"""Real API round trips and private bitmap storage invariants."""

import json
import os
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient
from test_plugin_themes import API, ASSET, AUTH, THEME, enable, install, make_theme
from test_plugin_themes import client as client

from backend import app as web
from backend.core.auth_token import TokenConfig
from backend.plugins import manager
from backend.plugins import theme_uploads as uploads
from backend.plugins.models import PluginError

BASE = API + "/theme/uploads"
PROGRESSIVE = (Path(__file__).parent / "fixtures/theme-uploads/progressive.jpg").read_bytes()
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


def test_progressive_jpeg_with_marker_like_exif_round_trips(client, source):
    assert b"\xff\xc2" in PROGRESSIVE and PROGRESSIVE.count(b"\xff\xda") > 1
    # Metadata contains apparent end/frame markers; they are not part of the stream.
    exif = b"Exif\0\0\xff\xd9\xff\xc0\0\x0b\x08\0\x01\0\x01\x01\x01\x11\0"
    data = PROGRESSIVE[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + PROGRESSIVE[2:]
    response = post(client, data, name="progressive.jpg")
    assert response.status_code == 201, response.text
    item = response.json()["item"]
    assert (item["mime"], item["width"], item["height"]) == ("image/jpeg", 16, 12)
    assert client.get(f"{BASE}/{item['id']}", headers=AUTH).content == data


def riff_chunk(kind, data):
    return kind + struct.pack("<I", len(data)) + data + b"\0" * (len(data) % 2)


def webp_container(*chunks):
    payload = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def webp_frame():
    pos = 12
    while pos + 8 <= len(WEBP):
        size = struct.unpack_from("<I", WEBP, pos + 4)[0]
        end = pos + 8 + size + size % 2
        if WEBP[pos:pos + 4] in (b"VP8 ", b"VP8L"):
            return WEBP[pos:end]
        pos = end
    raise AssertionError("expected one static WebP frame")


@pytest.mark.parametrize("data", [
    pytest.param(PROGRESSIVE[:-1], id="truncated-jpeg"),
    pytest.param(PROGRESSIVE + b"trailing", id="trailing-jpeg"),
    pytest.param(webp_container(webp_frame(), riff_chunk(b"ANIM", bytes(6))), id="webp-anim-chunk"),
    pytest.param(webp_container(webp_frame(), riff_chunk(b"ANMF", bytes(16))), id="webp-anmf-chunk"),
    pytest.param(webp_container(riff_chunk(b"VP8X", bytes(10)), webp_frame()), id="webp-canvas-frame-mismatch"),
])
def test_upload_rejects_malformed_jpeg_and_webp(client, source, data):
    assert post(client, data).status_code == 400
    assert client.get(BASE, headers=AUTH).json()["items"] == []


def test_concurrent_same_image_upload_writes_one_item(client, source, tmp_path, monkeypatch):
    barrier = Barrier(2, timeout=5)
    validate = uploads.validate

    def validate_together(*args):
        item = validate(*args)
        barrier.wait()
        return item

    monkeypatch.setattr(uploads, "validate", validate_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post, client, AVATAR, name=f"cat-{i}.png") for i in range(2)]
        responses = [future.result(timeout=10) for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 201]
    first, second = [response.json() for response in responses]
    assert first["deduplicated"] != second["deduplicated"]
    assert first["item"] == second["item"]
    assert client.get(BASE, headers=AUTH).json()["items"] == [first["item"]]
    store = tmp_path / "data/plugin_data" / THEME / "theme_uploads"
    assert list((store / "blobs").iterdir()) == [store / "blobs" / first["item"]["id"]]


def test_force_delete_serializes_with_read_and_configure(client, source, monkeypatch):
    item = post(client, AVATAR).json()["item"]
    endpoint = f"{BASE}/{item['id']}"
    override = {"assets": {"avatar": item["ref"]}, "wallpaper": wallpaper(item["ref"]), "extends": "hearth"}
    assert config(client, override).status_code == 200
    deleting, release, reading, configuring = (Event() for _ in range(4))
    delete = uploads.delete
    host = manager.host()
    read = host.read_theme_upload
    configure = host.configure

    def pause_before_removing_blob(*args):
        deleting.set()
        assert release.wait(timeout=5)
        return delete(*args)

    async def track_read(*args):
        reading.set()
        return await read(*args)

    async def track_configure(*args):
        configuring.set()
        return await configure(*args)

    monkeypatch.setattr(uploads, "delete", pause_before_removing_blob)
    monkeypatch.setattr(host, "read_theme_upload", track_read)
    monkeypatch.setattr(host, "configure", track_configure)
    with ThreadPoolExecutor(max_workers=3) as pool:
        removal = pool.submit(client.delete, endpoint, params={"force": "1"}, headers=AUTH)
        try:
            assert deleting.wait(timeout=5)
            reader = pool.submit(client.get, endpoint, headers=AUTH)
            editor = pool.submit(config, client, override)
            assert reading.wait(timeout=5) and configuring.wait(timeout=5)
        finally:
            release.set()
        assert removal.result(timeout=5).status_code == 200
        assert reader.result(timeout=5).status_code == 404
        assert editor.result(timeout=5).status_code == 400
    detail = client.get(API, headers=AUTH).json()["theme"]
    assert item["ref"] not in json.dumps(detail)
    assert detail["overrides"]["pine"]["extends"] == "hearth"


def test_reupload_repairs_same_size_corrupted_blob(client, source, tmp_path):
    item = post(client, AVATAR).json()["item"]
    endpoint = f"{BASE}/{item['id']}"
    blob = tmp_path / "data/plugin_data" / THEME / "theme_uploads/blobs" / item["id"]
    blob.write_bytes(AVATAR[:-1] + bytes([AVATAR[-1] ^ 1]))
    assert client.get(endpoint, headers=AUTH).status_code == 404
    repaired = post(client, AVATAR)
    assert repaired.status_code == 201
    assert repaired.json()["item"]["id"] == item["id"]
    assert repaired.json()["deduplicated"] is False
    assert client.get(endpoint, headers=AUTH).content == AVATAR
    assert client.get(BASE, headers=AUTH).json()["items"] == [repaired.json()["item"]]


@pytest.mark.parametrize("preset", ["clean", "glass", "paper", "relief"])
def test_uploaded_split_wallpaper_and_texture_compile_independently(client, source, preset):
    from backend.plugins.theme_customization import texture_spec

    fingerprint = client.get(API, headers=AUTH).json()["fingerprint"]
    assert enable(client, fingerprint).status_code == 200
    light = post(client, WEBP, "wallpaper").json()["item"]["ref"]
    dark = post(client, PROGRESSIVE, "wallpaper", name="night.jpg").json()["item"]["ref"]
    picture = wallpaper(light) | {"mode": "split", "scope": "window"}
    picture["dark"]["image"] = dark
    spec = texture_spec()
    value = spec["presets"][preset]
    textures = {area: value | ({} if data["blur"] else {"blur": 0}) for area, data in spec["areas"].items()}
    override = {"wallpaper": picture, "textures": textures}
    saved = config(client, override)
    assert saved.status_code == 200, saved.text
    compiled = saved.json()["theme"]["palettes"][0]
    assert compiled["wallpaper"] == picture
    assert saved.json()["fingerprint"] == fingerprint
    if preset == "clean":
        assert "custom_css" not in compiled
    else:
        css = compiled["custom_css"]["css"]
        assert css.startswith("@layer neko.theme {")
        assert all(f':where(:root[data-resolved-theme="{mode}"])' in css for mode in ("light", "dark"))
        assert "!important" not in css and "--neko-wp-" not in css
        assert light not in css and dark not in css

    reloaded = client.post(API + "/reload", headers=AUTH).json()["theme"]
    assert reloaded["overrides"]["pine"] == override
    assert reloaded["palettes"][0] == compiled
    active = client.get("/api/plugins/themes", headers=AUTH).json()["items"][0]
    assert active["palettes"][0] == compiled
    # Removing the texture override restores the host fallback, not the wall to default.
    cleared = config(client, {"wallpaper": picture}).json()["theme"]["palettes"][0]
    assert cleared["wallpaper"] == picture and "custom_css" not in cleared
