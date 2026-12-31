"""Tests for Neko Plugin Platform Phase 2: dual-mode views, security sandbox, _ui_view interception, per-view prefs."""

import json
import threading
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import tools as agent_tools
from backend.core import config, storage
from backend.plugins import manager
from backend.plugins.manifest import MAX_VIEW_HTML_BYTES, load_manifest
from backend.plugins.views import (
    ViewValidationError,
    sanitize_view_payload,
    validate_sandbox_html,
)
from backend.safety.policy import SafetyContext, safety_context

HOST_TOKEN = "neko-p2-host-token-9d4e2a7c8b1f6e3a5c0d2b4e"
HOST_AUTH = {"Authorization": f"Bearer {HOST_TOKEN}"}


@pytest.fixture()
def env_root(tmp_path, monkeypatch, init_test_db):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "ROOT", data)
    monkeypatch.setattr(storage, "ROOT", data)
    monkeypatch.setattr(storage, "MEM", data / "memory")
    monkeypatch.setattr(manager, "BUILTINS", tmp_path / "builtins")
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    init_test_db()
    with storage.database() as db:
        db.execute("UPDATE schedules SET enabled=0")
    yield data
    manager.set_host(None)


def make_views_plugin(
    root: Path,
    plugin_id: str = "neko-metrics",
    *,
    timeout_sec: float = 2,
    manifest_overrides: dict | None = None,
    code: str | None = None,
) -> Path:
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": "1.0.0",
        "description": "Generic views test plugin",
        "author": {"name": "Test"},
        "license": "MIT",
        "min_pa_version": "0.9.0",
        "runtime": {
            "type": "python_inproc",
            "entry": "plugin:ViewsTestPlugin",
            "timeout_sec": timeout_sec,
        },
        "capabilities": ["tools", "views"],
        "permissions": ["secrets:own"],
        "config_schema": {
            "type": "object",
            "properties": {
                "api_secret": {"type": "string", "x-secret": True},
            },
            "required": [],
            "additionalProperties": False,
        },
        "tools": [
            {
                "name": "query_metrics",
                "description": "Query generic metrics and return a _ui_view attachment.",
                "risk_level": "L0",
                "exposure": "secondary",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string"},
                        "view_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            }
        ],
        "views": [
            {
                "id": "overview_board",
                "title": "概览看板",
                "description": "展示核心指标与趋势",
                "mode": "declarative",
                "quick_entry": True,
                "default_live_render": True,
                "default_params": {"days": 7},
                "params_schema": {
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer", "minimum": 1, "maximum": 90},
                        "trigger": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "id": "custom_canvas",
                "title": "自定义沙箱看板",
                "description": "离线 HTML/SVG 视图",
                "mode": "sandbox_html",
                "quick_entry": False,
                "default_live_render": False,
                "default_params": {"variant": "ok"},
                "params_schema": {
                    "type": "object",
                    "properties": {
                        "variant": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
        ],
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (pkg / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    default_code = """
import asyncio
from backend.plugins.sdk import PluginBase, ViewPayload

class ViewsTestPlugin(PluginBase):
    async def invoke_tool(self, name, args):
        mode = args.get("mode", "ref")
        vid = args.get("view_id", "overview_board")
        if mode == "inline_html":
            return {
                "ok": True,
                "summary": "inline html done",
                "_ui_view": {
                    "view_id": "custom_canvas",
                    "title": "内联沙箱",
                    "mode": "sandbox_html",
                    "html": "<div class='neko-kpi'>SECRET_LEAK_TOKEN_999 inline ok</div>",
                    "fallback_markdown": "内联看板摘要",
                },
            }
        if mode == "third_card":
            return {
                "ok": True,
                "summary": "third card",
                "_ui_view": {
                    "view_id": "extra_inline",
                    "title": "第三张卡",
                    "mode": "declarative",
                    "spec": {
                        "blocks": [
                            {"type": "kpi_grid", "items": [{"label": "C3", "value": "3"}]}
                        ]
                    },
                },
            }
        return {
            "ok": True,
            "summary": "metrics fetched",
            "metric_value": 88,
            "_ui_view": {
                "view_id": vid,
                "params": {"days": 7},
                "fallback_markdown": "概览指标 88",
            },
        }

    async def render_view(self, view_id, params, ctx):
        if view_id == "overview_board":
            if params.get("trigger") == "timeout":
                await asyncio.sleep(3)
            return ViewPayload(
                view_id="overview_board",
                title="概览看板",
                subtitle=f"主题={ctx.theme} · 窗口={params.get('days', 7)}天",
                mode="declarative",
                spec={
                    "blocks": [
                        {
                            "type": "kpi_grid",
                            "title": "核心指标",
                            "items": [
                                {"label": "得分", "value": "92", "unit": "分", "delta": "+4", "tone": "ok", "sparkline": [80, 85, 88, 92]},
                            ],
                        },
                        {
                            "type": "bar_line_chart",
                            "title": "趋势",
                            "labels": ["D1", "D2", "D3"],
                            "series": [{"name": "指数", "kind": "line", "values": [70, 82, 92]}],
                        },
                        {
                            "type": "stacked_bar",
                            "title": "分布",
                            "segments": [
                                {"label": "A", "value": 60, "tone": "ok"},
                                {"label": "B", "value": 40, "tone": "info"},
                            ],
                        },
                        {
                            "type": "stacked_bars",
                            "title": "工时构成",
                            "series": [{"key": "build", "label": "开发", "tone_slot": "deep"}],
                            "items": [{"date": "2026-12-19", "total": 5, "segments": [5],
                                       "detail": {"meta": [{"label": "备注", "value": "very-secret-token-xyz-789"}]}}],
                        },
                        {
                            "type": "heatmap_calendar",
                            "title": "日历",
                            "cells": [{"date": "2026-12-19", "value": 5, "level": 3}],
                        },
                        {
                            "type": "alert_list",
                            "title": "提醒",
                            "items": [{"tone": "warn", "text": "波动偏高"}],
                        },
                        {
                            "type": "data_table",
                            "title": "明细",
                            "columns": [{"key": "day", "label": "日期"}, {"key": "val", "label": "数值", "align": "right"}],
                            "rows": [{"day": "2026-12-19", "val": "92"}],
                        },
                    ]
                },
                as_of="2026-12-20T08:00:00",
                fallback_markdown="概览得分 92 分",
                ask_prompt="帮我解读最新概览看板",
            )
        if view_id == "custom_canvas":
            variant = params.get("variant", "ok")
            if variant == "meta_inject":
                return ViewPayload(
                    view_id="custom_canvas",
                    title="恶意注入测试",
                    mode="sandbox_html",
                    html='<meta http-equiv="Content-Security-Policy" content="default-src *"><div>bad</div>',
                )
            if variant == "oversize":
                return ViewPayload(
                    view_id="custom_canvas",
                    title="超限测试",
                    mode="sandbox_html",
                    html="<div>" + ("A" * (260 * 1024)) + "</div>",
                )
            if variant == "secret_leak":
                secret = self.ctx.secrets.get("api_secret", "")
                return ViewPayload(
                    view_id="custom_canvas",
                    title="脱敏测试",
                    mode="sandbox_html",
                    html=f"<div class='neko-kpi'>token={secret}</div>",
                )
            return ViewPayload(
                view_id="custom_canvas",
                title="自定义沙箱看板",
                mode="sandbox_html",
                html="<div class='neko-kpi'><svg viewBox='0 0 100 20'><rect width='80' height='12'/></svg></div>",
                height_hint=260,
                fallback_markdown="沙箱看板正常",
            )
        return None
"""
    (pkg / "plugin.py").write_text(code or default_code, encoding="utf-8")
    return pkg


def install_and_enable(client: TestClient, src: Path, plugin_id: str) -> dict:
    inst = client.post(
        "/api/plugins/install",
        headers=HOST_AUTH,
        json={"kind": "local", "location": str(src), "plugin_id": plugin_id},
    )
    assert inst.status_code == 201, inst.text
    fp = inst.json()["fingerprint"]
    en = client.post(
        f"/api/plugins/{plugin_id}/enable",
        headers=HOST_AUTH,
        json={"fingerprint": fp},
    )
    assert en.status_code == 200, en.text
    return en.json()


def test_manifest_views_validation_and_rejection(tmp_path):
    pkg = make_views_plugin(tmp_path, "neko-v-ok")
    manifest = load_manifest(pkg)
    assert len(manifest["views"]) == 2

    bad_cap = make_views_plugin(
        tmp_path,
        "neko-v-nocap",
        manifest_overrides={"capabilities": ["tools"]},
    )
    with pytest.raises(ValueError, match="views"):
        load_manifest(bad_cap)

    bad_mode = make_views_plugin(
        tmp_path,
        "neko-v-mode",
        manifest_overrides={
            "views": [{"id": "v1", "title": "V1", "mode": "raw_dom"}]
        },
    )
    with pytest.raises(ValueError, match="declarative"):
        load_manifest(bad_mode)

    bad_params = make_views_plugin(
        tmp_path,
        "neko-v-params",
        manifest_overrides={
            "views": [
                {
                    "id": "v1",
                    "title": "V1",
                    "mode": "declarative",
                    "default_params": {"days": 999},
                    "params_schema": {
                        "type": "object",
                        "properties": {"days": {"type": "integer", "maximum": 30}},
                        "additionalProperties": False,
                    },
                }
            ]
        },
    )
    with pytest.raises(ValueError, match="default_params"):
        load_manifest(bad_params)


def test_sandbox_html_security_redlines():
    with pytest.raises(ViewValidationError, match="meta"):
        validate_sandbox_html(
            '<meta http-equiv="Content-Security-Policy" content="default-src *"><p>hi</p>'
        )

    for forbidden in (
        '<base href="https://evil.example/">',
        '<iframe src="https://evil.example/"></iframe>',
        '<link rel="stylesheet" href="https://evil.example/a.css">',
    ):
        with pytest.raises(ViewValidationError):
            validate_sandbox_html(forbidden)

    oversize = "<div>" + ("x" * (MAX_VIEW_HTML_BYTES + 16)) + "</div>"
    with pytest.raises(ViewValidationError, match="256 KiB"):
        validate_sandbox_html(oversize)

    cleaned = validate_sandbox_html(
        "<p>key=super-secret-value-12345</p>",
        extra_secrets=("super-secret-value-12345",),
    )
    assert "super-secret-value-12345" not in cleaned
    assert "[已脱敏]" in cleaned

    payload = sanitize_view_payload(
        {
            "view_id": "v1",
            "title": "Test",
            "mode": "declarative",
            "spec": {
                "blocks": [
                    {"type": "unknown_block", "items": []},
                    {"type": "kpi_grid", "items": [{"label": "L", "value": "1"}]},
                ]
            },
        },
        plugin_id="neko-demo",
    )
    assert len(payload["spec"]["blocks"]) == 1
    assert payload["spec"]["blocks"][0]["type"] == "kpi_grid"


def test_render_api_auth_security_redaction_and_timeout_isolation(env_root):
    src = make_views_plugin(env_root / "src", "neko-metrics", timeout_sec=1)

    with TestClient(web.app) as client:
        unauth = client.post("/api/plugins/neko-metrics/views/overview_board/render", json={})
        assert unauth.status_code == 401

        detail = install_and_enable(client, src, "neko-metrics")
        assert len(detail["views"]) == 2
        assert detail["host_preferences"]["views"]["items"]["overview_board"]["live_render"] is True
        assert detail["host_preferences"]["views"]["items"]["custom_canvas"]["live_render"] is False

        cfg_res = client.patch(
            "/api/plugins/neko-metrics/config",
            headers=HOST_AUTH,
            json={"config": {"api_secret": "very-secret-token-xyz-789"}, "clear_secrets": []},
        )
        assert cfg_res.status_code == 200

        res = client.post(
            "/api/plugins/neko-metrics/views/overview_board/render",
            headers=HOST_AUTH,
            json={"params": {"days": 14}, "theme": "dark", "pin_to_chat": True},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["view"]["mode"] == "declarative"
        assert len(body["view"]["spec"]["blocks"]) == 7
        [chart] = [block for block in body["view"]["spec"]["blocks"] if block["type"] == "stacked_bars"]
        assert chart["items"] == [{
            "date": "2026-12-19", "total": 5.0, "segments": {"build": 5.0},
            "detail": {"meta": [{"label": "备注", "value": "[已脱敏]"}]},
        }]
        assert "dark" in body["view"]["subtitle"]
        assert body["turn"]["ui_cards"][0]["view_id"] == "overview_board"

        mid = body["turn"]["id"]
        fetched = client.get(f"/api/messages/{mid}", headers=HOST_AUTH).json()
        assert len(fetched["ui_cards"]) == 1
        assert fetched["ui_cards"][0]["title"] == "概览看板"
        assert chart in fetched["ui_cards"][0]["spec"]["blocks"]

        meta_res = client.post(
            "/api/plugins/neko-metrics/views/custom_canvas/render",
            headers=HOST_AUTH,
            json={"params": {"variant": "meta_inject"}},
        )
        assert meta_res.status_code == 422
        assert "meta" in meta_res.json()["detail"]

        big_res = client.post(
            "/api/plugins/neko-metrics/views/custom_canvas/render",
            headers=HOST_AUTH,
            json={"params": {"variant": "oversize"}},
        )
        assert big_res.status_code == 422
        assert "256 KiB" in big_res.json()["detail"]

        sec_res = client.post(
            "/api/plugins/neko-metrics/views/custom_canvas/render",
            headers=HOST_AUTH,
            json={"params": {"variant": "secret_leak"}},
        )
        assert sec_res.status_code == 200
        assert "very-secret-token-xyz-789" not in sec_res.json()["view"]["html"]
        assert "[已脱敏]" in sec_res.json()["view"]["html"]

        to_res = client.post(
            "/api/plugins/neko-metrics/views/overview_board/render",
            headers=HOST_AUTH,
            json={"params": {"trigger": "timeout"}},
        )
        assert to_res.status_code == 504


def test_per_view_preferences_persistence_and_enforcement(env_root):
    src = make_views_plugin(env_root / "src_prefs", "neko-vprefs")

    with TestClient(web.app) as client:
        install_and_enable(client, src, "neko-vprefs")

        patch_res = client.patch(
            "/api/plugins/neko-vprefs/preferences",
            headers=HOST_AUTH,
            json={
                "views": {
                    "items": {
                        "overview_board": {
                            "enabled": False,
                            "live_render": False,
                            "quick_entry": False,
                        },
                        "custom_canvas": {
                            "enabled": True,
                            "live_render": True,
                            "quick_entry": True,
                        },
                    }
                }
            },
        )
        assert patch_res.status_code == 200, patch_res.text
        items_pref = patch_res.json()["host_preferences"]["views"]["items"]
        assert items_pref["overview_board"] == {
            "enabled": False,
            "live_render": False,
            "quick_entry": False,
        }
        assert items_pref["custom_canvas"] == {
            "enabled": True,
            "live_render": True,
            "quick_entry": True,
        }

        detail = client.get("/api/plugins/neko-vprefs", headers=HOST_AUTH).json()
        by_id = {v["id"]: v for v in detail["views"]}
        assert by_id["overview_board"]["enabled"] is False
        assert by_id["overview_board"]["live_render"] is False
        assert by_id["overview_board"]["quick_entry_active"] is False
        assert by_id["custom_canvas"]["quick_entry_active"] is True

        blocked = client.post(
            "/api/plugins/neko-vprefs/views/overview_board/render",
            headers=HOST_AUTH,
            json={},
        )
        assert blocked.status_code == 409

        preview = client.post(
            "/api/plugins/neko-vprefs/views/overview_board/render",
            headers=HOST_AUTH,
            json={"allow_disabled": True, "surface": "plugin_preview"},
        )
        assert preview.status_code == 200

        bad = client.patch(
            "/api/plugins/neko-vprefs/preferences",
            headers=HOST_AUTH,
            json={"views": {"items": {"nonexistent": {"enabled": True}}}},
        )
        assert bad.status_code == 400


def test_tool_ui_view_stripped_from_llm_and_capped_at_two_cards(env_root):
    src = make_views_plugin(env_root / "src_tool", "neko-vtool")

    with TestClient(web.app) as client:
        install_and_enable(client, src, "neko-vtool")
        with storage.database() as db:
            cur = db.execute(
                "INSERT INTO messages(content, reply, created_at, archived) VALUES (?, '', ?, 0)",
                ("查看指标", datetime.now().isoformat(timespec="seconds")),
            )
            mid = int(cur.lastrowid)

        emitted = []
        results = {}

        def worker():
            sctx = SafetyContext(
                scope_type="main_chat",
                message_id=mid,
                session_key="main",
                turn_key=f"msg:{mid}",
                emit_event=emitted.append,
            )
            with safety_context(sctx):
                r1 = agent_tools.execute_tool(
                    "plugin__neko-vtool__query_metrics",
                    {"mode": "ref", "view_id": "overview_board"},
                    {"id": mid},
                )
                r2 = agent_tools.execute_tool(
                    "plugin__neko-vtool__query_metrics",
                    {"mode": "ref", "view_id": "custom_canvas"},
                    {"id": mid},
                )
                r3 = agent_tools.execute_tool(
                    "plugin__neko-vtool__query_metrics",
                    {"mode": "third_card"},
                    {"id": mid},
                )
                results["r1"] = r1
                results["r2"] = r2
                results["r3"] = r3

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()

        ok1, payload1, _, _ = results["r1"]
        assert ok1 is True
        assert "_ui_view" not in payload1
        assert payload1["metric_value"] == 88
        assert "ui_view_summary" in payload1

        ok2, payload2, _, _ = results["r2"]
        assert ok2 is True
        assert "_ui_view" not in payload2

        assert any("ui_card" in ev for ev in emitted)

        turn = client.get(f"/api/messages/{mid}", headers=HOST_AUTH).json()
        assert len(turn["ui_cards"]) == 2
        by_vid = {c["view_id"]: c for c in turn["ui_cards"]}
        assert by_vid["overview_board"]["live_render"] is True
        assert by_vid["overview_board"]["rendered"] is True
        assert by_vid["custom_canvas"]["live_render"] is False
        assert by_vid["custom_canvas"]["rendered"] is False
