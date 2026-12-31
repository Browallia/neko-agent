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
def client(tmp_path, monkeypatch, init_test_db):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(manager, "BUILTINS", tmp_path / "builtins")
    token = AUTH["Authorization"].split()[1]
    monkeypatch.setattr(web, "TOKEN", token)
    monkeypatch.setattr(web, "_SYNCED_TOKEN", token)
    monkeypatch.setitem(web.app.state._state, "auth_token", TokenConfig(token, "explicit"))
    init_test_db()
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
    monkeypatch.setitem(web.app.state._state, "auth_token", TokenConfig(web.TOKEN, "auto"))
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


TEXTURE = API + "/theme/assets/assets/grain.webp"
PACKAGE_CSS = b'''[data-neko-part="shell"] {
  background-image: theme-asset("assets/grain.webp");
}
[data-neko-part="md-root"] > p {
  font-family: "Pine", var(--neko-base-font-sans);
}'''
WEBP = b"RIFF\x00\x00\x00\x00WEBPexample"


def add_css(source, css=PACKAGE_CSS, *, path="styles/appearance.css", version="1.5.0"):
    manifest = json.loads(source.joinpath("plugin.json").read_bytes())
    manifest["min_pa_version"] = version
    manifest["theme"]["palettes"][0]["styles"] = path
    write_manifest(source, manifest)
    source.joinpath("styles").mkdir(exist_ok=True)
    source.joinpath("styles/appearance.css").write_bytes(css)
    source.joinpath("assets/grain.webp").write_bytes(WEBP)
    return source


def test_package_css_cached_metadata_css_only_assets_and_upgrade(client, tmp_path, monkeypatch):
    source = add_css(make_theme(tmp_path / "source" / THEME))
    installed = install(client, source)
    assert installed.status_code == 201, installed.text
    first = installed.json()["fingerprint"]
    assert enable(client, first).status_code == 200
    package = manager.host().get(THEME)
    assert package.instance is None and package.modules is None and is_package_active(package)

    # No AST reparse on either catalog, detail, config or assets.
    with monkeypatch.context() as patch:
        patch.setattr(theme_validator, "sanitize_stylesheets", lambda *a, **kw: pytest.fail("reparsed CSS"))
        theme = client.get("/api/plugins", headers=AUTH).json()["items"][0]["theme"]
        active = client.get("/api/plugins/themes", headers=AUTH).json()["items"][0]
        assert theme["has_custom_css"] and active["has_custom_css"]
        css = theme["palettes"][0]["custom_css"]
        assert css == active["palettes"][0]["custom_css"]
        assert css["assets"] == ["assets/grain.webp"] and css["bytes"] == len(PACKAGE_CSS)
        assert css["rule_count"] == 2 and len(css["config_hash"]) == 16
        assert "var(--neko-theme-css-asset-0, none)" in css["css"]
        assert "var(--neko-theme-font-0, var(--neko-base-font-sans))" in css["css"]
        assert theme["defaults"][0]["has_package_styles"]
        assert "custom_css" not in theme["defaults"][0] and "package_styles" not in theme
        assert "preview_css" not in theme["palettes"][0]
        details = client.get(API, headers=AUTH).json()["theme"]
        assert details["package_styles"] == {"styles/appearance.css": PACKAGE_CSS.decode()}
        assert "[data-neko-theme-preview]" in details["palettes"][0]["preview_css"]
        assert details["palettes"][0]["package_style_paths"] == ["styles/appearance.css"]
        assert client.get(TEXTURE).status_code == 401
        asset = client.get(TEXTURE, params={"fingerprint": first}, headers=AUTH)
        assert asset.status_code == 200 and asset.content == WEBP
        assert asset.headers["content-type"] == "image/webp" and asset.headers["vary"] == "Authorization"
        assert client.get(API + "/theme/assets/assets/private.png", headers=AUTH).status_code == 404
        assert client.get(API + "/theme/assets/styles/appearance.css", headers=AUTH).status_code == 404
        for delta in ({"custom_css": 'theme-asset("assets/private.png")'}, {"disable_package_styles": 1}):
            invalid = client.patch(API + "/config", headers=AUTH, json={"config": {"palettes": {"pine": delta}}})
            assert invalid.status_code == 400
        config = {"palettes": {"pine": {"disable_package_styles": True}}}
        disabled = client.patch(API + "/config", headers=AUTH, json={"config": config})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["theme"]["has_custom_css"]
        assert "custom_css" not in disabled.json()["theme"]["palettes"][0]
        assert disabled.json()["theme"]["palettes"][0]["tokens"] == theme["palettes"][0]["tokens"]
        assert disabled.json()["fingerprint"] == first

    reloaded = client.post(API + "/reload", headers=AUTH).json()
    assert reloaded["config"] == config
    assert "custom_css" not in reloaded["theme"]["palettes"][0]
    reenable = client.patch(API + "/config", headers=AUTH, json={"config": {"palettes": {}}})
    assert reenable.json()["theme"]["palettes"][0]["custom_css"] == css
    source.joinpath("styles/appearance.css").write_bytes(PACKAGE_CSS + b'\n[data-neko-part="shell"] { border-radius: 8px; }')
    updated = client.post(API + "/update", headers=AUTH).json()
    assert updated["fingerprint"] != first and updated["requires_trust"]
    assert client.get(TEXTURE, headers=AUTH).status_code == 404
    assert enable(client, updated["fingerprint"]).status_code == 200
    assert client.get(TEXTURE, headers=AUTH, params={"fingerprint": first}).status_code == 409


def test_css_only_image_local_token(client, tmp_path, monkeypatch):
    source = add_css(make_theme(tmp_path / "source" / THEME))
    fingerprint = install(client, source).json()["fingerprint"]
    assert enable(client, fingerprint).status_code == 200
    monkeypatch.setattr(web, "_SYNCED_TOKEN", web.TOKEN)
    monkeypatch.setitem(web.app.state._state, "auth_token", TokenConfig(web.TOKEN, "auto"))
    with TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as local:
        assert local.get(TEXTURE).status_code == 401
        token = local.post("/api/plugins/themes/local-token").json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert local.get(TEXTURE, params={"fingerprint": fingerprint}, headers=headers).content == WEBP
        assert local.get(API + "/theme/assets/assets/private.png", headers=headers).status_code == 404


@pytest.mark.parametrize("path", ["styles/../a.css", "assets/a.css", "styles/a.js", "styles/x%2f.css", [], ["styles/a.css"] * 2, ["styles/a.css"] * 3, None, 1])
def test_css_manifest_invalid_paths(client, tmp_path, path):
    source = add_css(make_theme(tmp_path / "source" / THEME), path=path)
    assert install(client, source).status_code == 400


@pytest.mark.parametrize("failure", ["min-version", "missing-css", "invalid-css", "missing-texture", "magic", "texture-size"])
def test_css_install_fails_closed(client, tmp_path, failure):
    source = add_css(make_theme(tmp_path / "source" / THEME),
                     version="1.4.0" if failure == "min-version" else "1.5.0")
    if failure == "missing-css":
        source.joinpath("styles/appearance.css").unlink()
    elif failure == "invalid-css":
        source.joinpath("styles/appearance.css").write_bytes(PACKAGE_CSS + b"\n@layer neko.guard {}")
    elif failure == "missing-texture":
        source.joinpath("assets/grain.webp").unlink()
    elif failure == "magic":
        source.joinpath("assets/grain.webp").write_bytes(PNG)
    elif failure == "texture-size":
        source.joinpath("assets/grain.webp").write_bytes(WEBP + b" " * (1024 * 1024))
    failed = install(client, source)
    assert failed.status_code == 400, failed.text
    assert THEME not in manager.host().packages


def test_package_css_resource_quota_boundaries(tmp_path):
    source = add_css(make_theme(tmp_path / "source" / THEME))
    manifest = load_manifest(source)
    palette = manifest["theme"]["palettes"][0]
    palette["styles"] = ["styles/appearance.css", "styles/other.css"]
    palette["assets"] = {slot: f"assets/slot-{n}.png" for n, slot in enumerate(theme_validator.IMAGE_SLOTS[:15])}
    files = {path: PNG for path in palette["assets"].values()}
    files["assets/serif.woff2"] = b"wOF2sample"
    files["styles/appearance.css"] = b"".join(
        f'[data-neko-part="shell"] {{ background: theme-asset("assets/css-{n}.png"); }}'.encode()
        for n in range(16)
    )
    for n in range(16):
        files[f"assets/css-{n}.png"] = PNG
    files["styles/other.css"] = b""

    def validate():
        return theme_validator.validate_files(theme_validator.normalize_theme(manifest["theme"]), files)

    assert len(validate()) == 32
    slot = theme_validator.IMAGE_SLOTS[15]
    palette["assets"][slot] = "assets/additional.png"
    files["assets/additional.png"] = PNG
    with pytest.raises(ValueError, match="32 个资源"):
        validate()
    del palette["assets"][slot]
    limit = 64 * 1024 - len(files["styles/appearance.css"])
    files["unused.css"] = b" " * limit
    assert len(validate()) == 32
    files["unused.css"] += b" "
    with pytest.raises(ValueError, match="64 KiB"):
        validate()


def test_pr3_theme_fingerprint_is_unchanged(client, tmp_path):
    source = make_theme(tmp_path / THEME)
    # Unreferenced CSS remains inert; the old scalar-only package size contract is unchanged.
    source.joinpath("unused.css").write_bytes(b"x" * (64 * 1024 + 1))
    files = installer.package_files(source)
    manifest = load_manifest(source)
    expected = hashlib.sha256(b"NEKO-PLUGIN-STATIC-V1\0" + json.dumps(manifest, sort_keys=True).encode())
    for path in sorted(files.keys() - {"plugin.json"}):
        expected.update(b"\0" + path.encode() + b"\0" + hashlib.sha256(files[path]).digest())
    result = install(client, source).json()
    assert result["fingerprint"] == expected.hexdigest()
    assert not result["theme"]["has_custom_css"]
    assert "custom_css" not in result["theme"]["palettes"][0]


VALIDATE_STYLE = API + "/theme/validate-css"
GLASS = {"blur": 10, "light": 28, "shadow": 7, "edge": "tide", "paper": False}


def test_personal_styles_preview_save_reload_and_reset(client, tmp_path, monkeypatch):
    from backend.plugins import theme_customization

    source = add_css(make_theme(tmp_path / "source" / THEME))
    fingerprint = install(client, source).json()["fingerprint"]
    enabled = enable(client, fingerprint).json()
    base_css = enabled["theme"]["palettes"][0]["custom_css"]
    hand = '对话气泡 { box-shadow: 0 2px 8px #203c3322; }\n:root[data-resolved-theme="dark"] [data-neko-part="composer"] { background-color: #121f1b; }'
    args = dict(palette_id="pine", fingerprint=fingerprint, css=hand, textures={"bubbles": GLASS})
    assert client.post(VALIDATE_STYLE, json=args).status_code == 401
    assert client.post(VALIDATE_STYLE, headers=AUTH, json=args | {"fingerprint": "0" * 64}).status_code == 409
    response = client.post(VALIDATE_STYLE, headers=AUTH, json=args)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    preview = response.json()
    assert preview["ok"] and preview["assets"] == ["assets/grain.webp"]
    assert '[data-neko-theme-preview][data-resolved-theme="dark"]' in preview["hand_preview"]
    assert all(f'data-neko-part="bubble-{part}"' in preview["hand_preview"] for part in ("user", "assistant"))
    assert "var(--neko-theme-css-asset-0, none)" in preview["package_preview"]
    assert not client.get(API, headers=AUTH).json()["theme"]["overrides"]  # dry-run has no side effects

    def save(palettes):
        return client.patch(API + "/config", headers=AUTH, json={"config": {"palettes": palettes}})

    overrides = {"pine": {"textures": args["textures"], "custom_css": hand}}
    saved = save(overrides)
    assert saved.status_code == 200, saved.text
    effective = saved.json()["theme"]["palettes"][0]["custom_css"]
    css = effective["css"]
    assert css.count("@layer neko.theme") == 1
    assert css.index("var(--neko-theme-css-asset-0") < css.index("blur(10px)") < css.index("0 2px 8px")
    assert "data-neko-theme-preview" in css and "data-neko-protected" in css
    assert effective["config_hash"] != base_css["config_hash"]
    assert saved.json()["fingerprint"] == fingerprint
    with monkeypatch.context() as patch:
        patch.setattr(theme_customization, "sanitize_stylesheets", lambda *a, **kw: pytest.fail("reparsed styles on read"))
        active = client.get("/api/plugins/themes", headers=AUTH).json()["items"][0]
        assert "overrides" not in active and active["palettes"][0]["custom_css"] == effective
    reloaded = client.post(API + "/reload", headers=AUTH).json()
    assert reloaded["theme"]["overrides"] == overrides
    assert reloaded["theme"]["palettes"][0]["custom_css"] == effective
    switched = save({"pine": overrides["pine"] | {"disable_package_styles": True}}).json()["theme"]["palettes"][0]
    assert switched["custom_css"]["assets"] == [] and "blur(10px)" in switched["custom_css"]["css"]
    assert save({}).json()["theme"]["palettes"][0]["custom_css"] == base_css


@pytest.mark.parametrize("hand", [
    "对话气泡 { color: red; }",  # includes a protected ancestor, even though one target is a leaf
    "输入框 { background: theme-asset('assets/pine.png'); }",
    "输入框 { backdrop-filter: blur(999px); }",
    "背景画布 { backdrop-filter: blur(8px); }",
    "选错位置 { background-color: red; }",
    "对话气泡 { background: red",
    "/* " + "字" * 5500 + " */",
])
def test_personal_styles_fail_closed_on_preview_and_write(client, tmp_path, hand):
    fingerprint = install(client, make_theme(tmp_path / THEME)).json()["fingerprint"]
    response = client.post(VALIDATE_STYLE, headers=AUTH, json={"palette_id": "pine", "fingerprint": fingerprint, "css": hand})
    assert response.status_code == 200, response.text
    diagnostic = response.json()
    assert diagnostic["ok"] is False and set(diagnostic) == {"ok", "diagnostic"}
    assert "CSS" not in diagnostic["diagnostic"]["message"]
    invalid = client.patch(API + "/config", headers=AUTH, json={"config": {"palettes": {"pine": {"custom_css": hand}}}})
    assert invalid.status_code == 400
    assert client.get(API, headers=AUTH).json()["theme"]["overrides"] == {}


def test_personal_styles_share_package_limits_and_validate_slider_values(client, tmp_path):
    package_css = b'[data-neko-part="sidebar"] { box-shadow: none; }\n' * 200
    fingerprint = install(client, add_css(make_theme(tmp_path / THEME), package_css)).json()["fingerprint"]
    for textures in ({"bubbles": GLASS}, {"canvas": GLASS}, {"cards": GLASS | {"blur": True}}):
        body = {"palette_id": "pine", "fingerprint": fingerprint, "textures": textures}
        assert client.post(VALIDATE_STYLE, headers=AUTH, json=body).json()["ok"] is False
    response = client.post(VALIDATE_STYLE, headers=AUTH, json=body | {
        "textures": {"bubbles": GLASS}, "disable_package_styles": True,
    })
    assert response.json()["ok"] is True


def test_combined_personal_styles_cannot_exceed_animation_limit(client, tmp_path):
    package_css = "\n".join(
        f"@keyframes fade{n} {{ from {{ color: red; }} to {{ color: blue; }} }}" for n in range(8)
    ).encode()
    fingerprint = install(client, add_css(make_theme(tmp_path / THEME), package_css)).json()["fingerprint"]
    args = {"fingerprint": fingerprint, "palette_id": "pine", "css": "@keyframes fade { from { color: red; } }"}
    assert client.post(VALIDATE_STYLE, headers=AUTH, json=args).json()["ok"] is False
    assert client.post(VALIDATE_STYLE, headers=AUTH, json=args | {"disable_package_styles": True}).json()["ok"] is True


@pytest.mark.parametrize("name", ["clean", "glass", "paper", "relief", "legacy"])
def test_texture_deltas_save_and_reload_without_translation(client, tmp_path, name):
    from backend.plugins.theme_customization import texture_spec

    spec = texture_spec()
    source = make_theme(tmp_path / THEME)
    fingerprint = install(client, source).json()["fingerprint"]
    enable(client, fingerprint)
    value = GLASS if name == "legacy" else spec["presets"][name]
    textures = {
        area: value | ({} if data["blur"] else {"blur": 0})
        for area, data in spec["areas"].items()
    }
    overrides = {"pine": {"textures": textures}}
    response = client.patch(
        API + "/config", headers=AUTH, json={"config": {"palettes": overrides}}
    )
    assert response.status_code == 200, response.text
    reloaded = client.post(API + "/reload", headers=AUTH).json()["theme"]
    assert reloaded["overrides"] == overrides
    css = reloaded["palettes"][0].get("custom_css")
    assert css == response.json()["theme"]["palettes"][0].get("custom_css")
    if name == "clean":
        assert css is None
    else:
        assert css["rule_count"] == 14
        assert css["bytes"] <= 5000
        assert {
            "glass": "blur(14px)",
            "legacy": "blur(10px)",
            "paper": "rgb(253 249 241 / 92%)",
            "relief": "0 10px 26px -5px rgb(0 0 0 / 38%)",
        }[name] in css["css"]


def test_expanding_legacy_sliders_does_not_use_up_saved_stylesheet_budget(
    client, tmp_path
):
    # Previously 198 package rules + 2 flat bubble rules were valid. The new
    # mode-specific rules and mobile inset must not invalidate that palette.
    package = b'[data-neko-part="sidebar"] { background-color: red; }\n' * 198
    source = add_css(make_theme(tmp_path / THEME), package)
    fingerprint = install(client, source).json()["fingerprint"]
    enable(client, fingerprint)
    overrides = {"pine": {"textures": {"bubbles": GLASS}}}
    saved = client.patch(
        API + "/config", headers=AUTH, json={"config": {"palettes": overrides}}
    )
    assert saved.status_code == 200, saved.text
    reloaded = client.post(API + "/reload", headers=AUTH).json()["theme"]
    assert reloaded["overrides"] == overrides
    assert reloaded["palettes"][0]["custom_css"]["rule_count"] == 204
