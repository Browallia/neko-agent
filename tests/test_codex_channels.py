import json

import httpx
import pytest

from backend.core import config
from backend.runtime import codex_catalog, codex_deepseek, quotas


@pytest.mark.parametrize(("name", "label"), [
    ("codex-exampleAPI", "ExampleAPI"), ("custom-bridge", "custom-bridge"), ("codex-", "codex-"),
])
def test_provider_channel_label(name, label):
    channels = {}
    codex_catalog._parse({"models": [{"slug": "gpt-4.1", "visibility": "list"}]}, channels, name)
    assert channels["gpt-4.1"] == {"channel": label, "kind": "provider"}


def test_channel_order_and_overrides(tmp_path, monkeypatch):
    catalog = tmp_path / "models.json"
    entries = [
        {"slug": slug, "visibility": "list", "api_source": {"label": label, "model": " base "}}
        for slug, label in [
            ("remote-a", " A "), ("shared", " "), ("remote-b", "B"),
            ("remote-c", "A"), ("own", None), ("long", "x" * 50),
        ]
    ]
    entries.append({"slug": "hidden", "visibility": "hide"})
    catalog.write_text(json.dumps({"models": entries}))
    provider = {"name": "sample", "model_catalog_json": str(catalog)}
    monkeypatch.setattr(config, "codex_provider", lambda: provider)
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "default")
    monkeypatch.setattr(codex_catalog, "_native_visible", lambda: {"native": ("low",), "shared": ()})
    meta = codex_catalog.channel_meta()
    assert meta["shared"] == {"channel": "sample", "kind": "provider"}
    assert meta["native"]["kind"] == "native"
    assert meta["remote-a"] == {"channel": "A", "kind": "api", "base_model": "base"}
    assert len(meta["long"]["channel"]) == 40
    assert "hidden" not in meta
    assert all(meta[key]["kind"] == "deepseek" for key in codex_deepseek.MODELS)
    choices = codex_catalog.choices()
    assert choices["default"] == ("low",)
    assert list(choices) == [
        "default", "shared", "own", "native", *codex_deepseek.MODELS,
        "remote-a", "remote-c", "remote-b", "long",
    ]
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "remote-b")
    assert list(codex_catalog.choices())[:2] == ["remote-b", "default"]


def test_quota_snapshot_isolation(monkeypatch):
    monkeypatch.setattr(quotas, "_cache", {})
    monkeypatch.setattr(config, "codex_provider", lambda: {"base_url": "http://localhost:9000/"})
    monkeypatch.setattr(quotas, "fetch", lambda key: {"rings": [{"percent": 70}]})
    ring = {"label": "Credits", "percent": 0, "remaining_percent": 0.1, "reset": "2030-01-01"}
    url = "http://127.0.0.1:9000/sources"
    payload = {
        "schemaVersion": 1,
        "provider": {"title": "Bridge", "status": "ready", "rings": [ring, None]},
        "sources": [
            {"id": "a", "title": "Balance", "status": "ready", "manage_url": url,
             "rings": [{"label": "USD", "amount": "12.50"}]},
            {"id": "b", "title": "Other", "status": "error", "manage_url": "https://example.org"},
            None,
        ],
    }

    def get(endpoint, **kwargs):
        assert endpoint == "http://localhost:9000/quotas"
        assert kwargs == {"timeout": 8, "trust_env": False}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", endpoint))

    monkeypatch.setattr(httpx, "get", get)
    cards = quotas.snapshots()
    assert cards["codex_provider"]["rings"] == [ring]
    assert cards["api_source:a"]["manage_url"] == url
    assert cards["api_source:a"]["rings"][0]["amount"] == "12.50"
    assert cards["api_source:b"]["badge_status"] == "error"
    assert "manage_url" not in cards["api_source:b"]
    assert not quotas.is_runner_quota_exhausted("codex")
    cards["codex"]["rings"][0]["percent"] = 0
    assert quotas.is_runner_quota_exhausted("codex")


@pytest.mark.parametrize("url", [
    "http://localhost:0/path", "http://localhost:65536/path", "http://localhost/path",
    "http://localhost:80@example.org/path", "http://127.0.0.1.example.org:80/path",
    "https://localhost:8080/path", "javascript:alert(1)",
])
def test_reject_unsafe_links(url):
    assert "manage_url" not in quotas._extra_card({"title": "test", "manage_url": url})


def test_missing_or_legacy_bridge(monkeypatch):
    monkeypatch.setattr(config, "codex_provider", lambda: None)
    assert quotas.custom_codex_quotas() == {}
    monkeypatch.setattr(config, "codex_provider", lambda: {"base_url": "http://localhost:9000"})
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(404))
    assert quotas.custom_codex_quotas() == {}
