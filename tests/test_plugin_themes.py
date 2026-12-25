"""Manifest, lifecycle and authenticated snapshots for declarative theme plugins."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import config, storage
from backend.core.auth_token import TokenConfig
from backend.plugins import installer, manager, theme_validator
from backend.plugins.manifest import load_manifest
from backend.plugins.models import is_package_active, is_package_ready

THEME = "neko-theme-pine"
API = f"/api/plugins/{THEME}"
ASSET = API + "/theme/assets/assets/pine.png"
AUTH = {"Authorization": "Bearer theme-test-explicit-master-token"}
PNG = b"\x89PNG\r\n\x1a\n" + b"example"
NOTIFIER = Path(__file__).parent / "fixtures/plugins/neko-test-notifier"


def write_manifest(path, manifest):
    (path / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")


def make_theme(path, **fields):
    path.mkdir(parents=True)
    assets = path / "assets"
    assets.mkdir()
    (assets / "pine.png").write_bytes(PNG)
    (assets / "serif.woff2").write_bytes(b"wOF2example")
    (assets / "private.png").write_bytes(PNG)
    manifest = {
        "schema_version": "2.0",
        "id": THEME,
        "name": "松风手账",
        "version": "1.0.0",
        "description": "米纸与松针绿",
        "author": {"name": "Test"},
        "license": "MIT",
        "min_pa_version": "1.4.0",
        "runtime": {"type": "static_theme"},
        "capabilities": ["theme"],
        "permissions": [],
        "theme": {
            "palettes": [
                {
                    "id": "pine",
                    "name": "松风手账",
                    "tokens": {"light": {"--accent-primary": "#276b5b"}},
                    "assets": {"avatar": "assets/pine.png"},
                    "fonts": [
                        {
                            "family": "Pine",
                            "src": "assets/serif.woff2",
                            "weight": "400 700",
                        }
                    ],
                    "thinking": {"lines": ["正在理思路…"]},
                }
            ]
        },
    }
    write_manifest(path, manifest | fields)
    return path


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(manager, "BUILTINS", tmp_path / "builtins")
    monkeypatch.setattr(web, "TOKEN", AUTH["Authorization"].split()[1])
    storage.init()
    with storage.database() as db:
        db.execute("UPDATE schedules SET enabled=0")
    with TestClient(web.app) as app_client:
        yield app_client


def install(client, source):
    return client.post(
        "/api/plugins/install",
        json={"kind": "local", "location": str(source)},
        headers=AUTH,
    )


def enable(client, fingerprint):
    return client.post(API + "/enable", json={"fingerprint": fingerprint}, headers=AUTH)


def test_lifecycle_trust_config_restart_and_update(client, tmp_path):
    source = make_theme(tmp_path / "source" / THEME)
    original_tools = manager.schemas()
    result = install(client, source)
    assert result.status_code == 201, result.text
    installed = result.json()
    assert installed["status"] == "disabled" and installed["requires_trust"]
    assert client.get("/api/plugins/themes", headers=AUTH).json() == {"items": []}
    assert client.post(API + "/enable", headers=AUTH).status_code == 409
    first = installed["fingerprint"]
    assert enable(client, "0" * 64).status_code == 409
    assert enable(client, first).json()["status"] == "active"
    package = manager.host().get(THEME)
    assert is_package_active(package) and not is_package_ready(package)
    assert (
        package.instance
        is package.modules
        is package.worker
        is package.http_client
        is None
    )
    assert package.module_name == ""
    assert manager.schemas() == original_tools

    overrides = {
        "pine": {
            "extends": "hearth",
            "tokens": {
                "shared": {"--font-sans": "serif", "--radius-md": "8px"},
                "light": {"--accent-primary": "#888888"},
            },
            "assets": {"avatar": None},
            "thinking": {"lines": ["正在预览…"]},
        }
    }
    body = {"config": {"palettes": overrides}}
    configured = client.patch(API + "/config", json=body, headers=AUTH)
    assert configured.status_code == 200, configured.text
    palette = configured.json()["theme"]["palettes"][0]
    assert palette["extends"] == "hearth" and palette["assets"] == {}
    assert palette["thinking"]["lines"] == ["正在预览…"]
    assert palette["contrast_warnings"][0]["ratio"] < 4.5
    for mode in ("light", "dark"):
        assert palette["tokens"][mode]["--font-sans"] == "serif"
        assert palette["tokens"][mode]["--radius-md"] == "8px"
    assert configured.json()["fingerprint"] == first
    reloaded = client.post(API + "/reload", headers=AUTH).json()
    assert reloaded["config"]["palettes"] == overrides
    assert reloaded["theme"]["palettes"] == [palette]
    assert client.get("/api/plugins/themes", headers=AUTH).json()["items"][0][
        "palettes"
    ] == [palette]

    bad = {
        "config": {
            "palettes": {"pine": {"tokens": {"light": {"--text-primary": "#fffefa"}}}}
        }
    }
    failed = client.patch(API + "/config", json=bad, headers=AUTH)
    assert failed.status_code == 400 and "2.0:1" in failed.json()["detail"]
    assert (
        client.patch(
            API + "/config", json={"config": {"palettes": {"pine": None}}}, headers=AUTH
        ).status_code
        == 400
    )
    assert (
        client.patch(
            API + "/config",
            json={
                "config": {
                    "palettes": {"pine": {"assets": {"avatar": "assets/private.png"}}}
                }
            },
            headers=AUTH,
        ).status_code
        == 400
    )
    assert manager.host().get(THEME).config["palettes"] == overrides

    source.joinpath("assets/pine.png").write_bytes(PNG + b"new")
    updated = client.post(API + "/update", headers=AUTH).json()
    assert updated["fingerprint"] != first
    assert not updated["enabled"] and updated["requires_trust"]
    assert updated["config"]["palettes"] == overrides
    assert enable(client, updated["fingerprint"]).status_code == 200
    assert client.post(API + "/disable", headers=AUTH).json()["status"] == "disabled"
    assert client.get(ASSET, headers=AUTH).status_code == 404
    assert client.get("/api/plugins/themes", headers=AUTH).json() == {"items": []}
    assert client.delete(API, headers=AUTH).status_code == 204
    assert THEME not in manager.host().packages
    assert manager.schemas() == original_tools


@pytest.mark.parametrize("explicit_light", [False, True])
def test_default_swatches_include_theme_tokens(tmp_path, explicit_light):
    source = make_theme(tmp_path / THEME)
    manifest = load_manifest(source)
    base = manifest["theme"]["palettes"][0]
    base["tokens"]["shared"] = {"--bg-user-bubble": "#8f9a91"}
    base["tokens"]["dark"] = {"--accent-primary": "#add6b9"}
    explicit = ["#111111", "#222222", "#333333"]
    if explicit_light:
        base["swatches"] = {"light": explicit}
    palettes = theme_validator.normalize_theme(manifest["theme"])
    palette = theme_validator.compile_theme(palettes, {})[0]
    inherited = theme_validator.builtin_palettes()[palette["extends"]]
    assert palette["swatches"] == {
        "light": explicit if explicit_light else [
            inherited["light"]["--bg-canvas"], "#8f9a91", "#276b5b"
        ],
        "dark": [inherited["dark"]["--bg-canvas"], "#8f9a91", "#add6b9"],
    }


def test_official_theme_and_assets_available_on_first_start_after_upgrade(client):
    host = manager.host()
    source = make_theme(host.builtins / THEME)
    installed = client.post(API + "/install", headers=AUTH)
    assert installed.status_code == 201, installed.text
    old = installed.json()["fingerprint"]
    assert enable(client, old).status_code == 200

    manifest = load_manifest(source)
    write_manifest(source, manifest | {"version": "1.1.0"})
    source.joinpath("assets/pine.png").write_bytes(PNG + b"upgraded")
    # Run the normal startup scan (including builtin replacement and discovery) once.
    client.portal.call(host.start)
    upgraded = host.get(THEME)
    assert upgraded.official and not upgraded.approved and is_package_active(upgraded)
    assert upgraded.fingerprint != old
    themes = client.get("/api/plugins/themes", headers=AUTH).json()["items"]
    assert [(theme["plugin_id"], theme["fingerprint"]) for theme in themes] == [
        (THEME, upgraded.fingerprint)
    ]
    asset = client.get(ASSET, params={"fingerprint": upgraded.fingerprint}, headers=AUTH)
    assert asset.status_code == 200 and asset.content == PNG + b"upgraded"
    assert client.get(ASSET, params={"fingerprint": old}, headers=AUTH).status_code == 409


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": "1.0"},
        {"tools": []},
        {"api": {}},
        {"permissions": ["network:outbound"]},
        {"capabilities": ["theme", "api"]},
        {"runtime": {"type": "static_theme", "entry": "plugin:Example"}},
        {"runtime": {"type": "static_theme", "timeout_sec": 1}},
    ],
)
def test_theme_manifest_rejects_executable_capabilities(tmp_path, changes):
    source = make_theme(tmp_path / THEME, **changes)
    with pytest.raises(ValueError):
        load_manifest(source)


@pytest.mark.parametrize(
    ("token", "value"),
    [
        ("--accent-primary", "url(https://example.invalid/img)"),
        ("--accent-primary", "#000000;"),
        ("--accent-primary", "#000000}"),
        ("--accent-primary", "</style>"),
        ("--accent-primary", r"\23 000000"),
        ("--accent-primary", "#000000 !important"),
        ("--accent-primary", "#000000\n"),
        ("--touch", "0px"),
        ("--safe-area-top", "0px"),
        ("--chart-series-deep", "#276b5b"),
        ("--radius-md", "9999px"),
        ("--text-primary", "#fffefa"),
    ],
)
def test_tokens_reject_invalid_values(tmp_path, token, value):
    source = make_theme(tmp_path / THEME)
    manifest = load_manifest(source)
    manifest["theme"]["palettes"][0]["tokens"]["light"][token] = value
    write_manifest(source, manifest)
    with pytest.raises(ValueError, match="Token|对比度"):
        load_manifest(source)


@pytest.mark.parametrize(
    "mutation", ["svg", "oversize", "total", "symlink", "symlink_dir", "python"]
)
def test_package_rejects_bad_assets(client, tmp_path, mutation):
    source = make_theme(tmp_path / "source" / THEME)
    image = source / "assets/pine.png"
    if mutation == "svg":
        image.write_bytes(b"<svg></svg>")
    elif mutation == "oversize":
        image.write_bytes(PNG + b"x" * (1024 * 1024))
    elif mutation == "total":
        (source / "large.txt").write_bytes(b"x" * (8 * 1024 * 1024))
    elif mutation == "python":
        (source / "plugin.py").write_text("raise SystemExit")
    else:
        target = tmp_path / "elsewhere"
        if mutation == "symlink":
            image.rename(target)
            image.symlink_to(target)
        else:
            image.parent.rename(target)
            image.parent.symlink_to(target, target_is_directory=True)
    response = install(client, source)
    assert response.status_code == 400, response.text


def test_assets_auth_magic_headers_and_snapshot(client, tmp_path):
    source = make_theme(tmp_path / "source" / THEME)
    item = install(client, source).json()
    assert enable(client, item["fingerprint"]).status_code == 200
    assert client.get(ASSET).status_code == 401
    assert (
        client.get(ASSET, headers={"Authorization": "Bearer wrong"}).status_code == 401
    )
    asset = client.get(ASSET, params={"fingerprint": item["fingerprint"]}, headers=AUTH)
    assert asset.content == PNG and asset.headers["content-type"] == "image/png"
    assert asset.headers["x-content-type-options"] == "nosniff"
    assert asset.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert asset.headers["vary"] == "Authorization"
    assert asset.headers["cache-control"] == "no-store"
    for path in (
        "assets/private.png",
        "assets/%2e%2e/plugin.json",
        "assets/../plugin.json",
        "assets/%5cpine.png",
    ):
        assert (
            client.get(API + "/theme/assets/" + path, headers=AUTH).status_code == 404
        )
    assert (
        client.get(ASSET, params={"fingerprint": "wrong"}, headers=AUTH).status_code
        == 409
    )
    assert (
        client.get(API + "/theme/assets/assets/serif.woff2", headers=AUTH).headers[
            "content-type"
        ]
        == "font/woff2"
    )

    code = client.post("/api/devices/pair-code", headers=AUTH).json()["code"]
    paired = client.post(
        "/api/devices/pair", json={"code": code, "name": "Phone", "platform": "ios"}
    ).json()["token"]
    assert (
        client.get(ASSET, headers={"Authorization": f"Bearer {paired}"}).content == PNG
    )
    installed_path = manager.host().get(THEME).source / "assets/pine.png"
    installed_path.unlink()
    installed_path.symlink_to(source / "assets/private.png")
    assert client.get(ASSET, headers=AUTH).content == PNG
    assert client.post(API + "/reload", headers=AUTH).status_code == 404
    assert client.get(ASSET, headers=AUTH).status_code == 404


def test_loopback_asset_token_cannot_authenticate_other_routes(
    client, tmp_path, monkeypatch
):
    assert (
        client.post("/api/plugins/themes/local-token", headers=AUTH).status_code == 403
    )
    source = make_theme(tmp_path / "source" / THEME)
    assert (
        enable(client, install(client, source).json()["fingerprint"]).status_code == 200
    )
    monkeypatch.setattr(web, "_SYNCED_TOKEN", web.TOKEN)
    monkeypatch.setattr(web.app.state, "auth_token", TokenConfig(web.TOKEN, "auto"))
    with TestClient(
        web.app, base_url="http://localhost", client=("127.0.0.1", 50000)
    ) as local:
        assert local.get(ASSET).status_code == 401
        token = local.post("/api/plugins/themes/local-token").json()["token"]
        auth = {"Authorization": f"Bearer {token}"}
        assert local.get(ASSET, headers=auth).content == PNG
        assert local.get("/api/plugins", headers=auth).status_code == 401
        assert (
            local.get(
                ASSET, headers=auth | {"X-Forwarded-For": "192.0.2.1"}
            ).status_code
            == 401
        )


@pytest.mark.parametrize(
    "legacy,extra_file", [(True, False), (True, True), (False, False), (False, True)]
)
def test_python_fingerprint_keeps_original_formula(
    client, tmp_path, legacy, extra_file
):
    source = tmp_path / NOTIFIER.name
    shutil.copytree(NOTIFIER, source, ignore=shutil.ignore_patterns("__pycache__"))
    if not legacy:
        manifest = load_manifest(source)
        manifest.update(schema_version="2.0", min_pa_version="1.4.0")
        write_manifest(source, manifest)
    if extra_file:
        source.joinpath("README.md").write_text("original digest extension")
    manifest = load_manifest(source)
    files = installer.package_files(source)
    entry = "plugin.py"
    expected = hashlib.sha256(
        json.dumps(manifest, sort_keys=True).encode() + b"\0" + files[entry]
    )
    extra = sorted(files.keys() - {entry, "plugin.json"})
    if extra:
        expected = hashlib.sha256(b"NEKO-PLUGIN-V2\0" + expected.digest())
    for name in extra:
        expected.update(
            b"\0" + name.encode() + b"\0" + hashlib.sha256(files[name]).digest()
        )
    assert manager.host().read_package(source).fingerprint == expected.hexdigest()


def test_baseline_colors_match_stylesheet():
    import re

    css = (Path(__file__).parents[1] / "frontend/src/styles/tokens.css").read_text()
    # Chart-only slots live in CSS, not in the static theme token contract.
    chart_slots = {
        "--chart-series-deep",
        "--chart-series-mid",
        "--chart-series-accent",
        "--chart-series-warm",
    }
    for palette, modes in theme_validator.builtin_palettes().items():
        blocks = [
            (selector, body)
            for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
            if f'.theme-swatches[data-palette="{palette}"]' in selector
        ]
        assert len(blocks) == 2
        for mode, (selector, body) in zip(("light", "dark"), blocks, strict=True):
            assert ('data-resolved-theme="dark"' in selector) == (mode == "dark")
            colors = {
                name: value
                for name, value in re.findall(r"(--[\w-]+):\s*(#[\da-f]{6});", body)
                if name not in chart_slots
            }
            assert colors == modes[mode]
