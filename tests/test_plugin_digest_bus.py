import asyncio
import json
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from starlette.requests import Request

import neko_plugin_sdk as sdk
from backend.api.plugins import HostPreferencesPatch, receive_webhook
from backend.core import config, events, storage
from backend.knowledge import dreaming
from backend.plugins import briefing_bus, digest_bus, manager, preferences, views
from backend.plugins.manifest import (
    digest_scope_config,
    load_manifest,
    workspace_nav_spec,
)
from backend.plugins.models import FAILURE_LIMIT, Package

PID = "digest-demo"
DAY = date(2026, 12, 24)
NOW = datetime(2026, 12, 24, 12).astimezone()
REQUEST = sdk.DigestRequest("daily", DAY.isoformat(), "2026-12-23", "2026-12-23")


@pytest.fixture
def root(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(manager, "_host", None)
    init_test_db()
    return tmp_path


def _manifest(**changes):
    return {
        "id": PID,
        "schema_version": "2.0",
        "name": "Digest demo",
        "description": "A digest contract fixture",
        "author": {"name": "Test"},
        "license": "MIT",
        "version": "1.0.0",
        "min_pa_version": "1.4.0",
        "runtime": {"type": "python_inproc", "entry": "plugin:Demo"},
        "capabilities": ["digest"],
        "permissions": [],
        "digest": {
            "domain": "dev",
            "scopes": {
                "daily": {"icon": "activity", "target_offset_days": -2},
                "weekly": {"priority": 20},
                "dreaming": {"sensitivity": "sensitive", "enabled_by_default": False},
            },
        },
        **changes,
    }


def _write(root, manifest, source=None):
    path = root / manifest["id"]
    path.mkdir(parents=True, exist_ok=True)
    (path / "plugin.json").write_text(json.dumps(manifest))
    (path / "plugin.py").write_text(
        source
        or "from neko_plugin_sdk import PluginBase\nclass Demo(PluginBase): pass\n"
    )
    return path


def _nav(**changes):
    return {
        "slot": "workspace.nav",
        "id": "board",
        "label": "Board",
        "route_hash": "#board",
        "workbench": "board",
        **changes,
    }


def _package(instance, **changes):
    return Package(
        _manifest(**changes), Path("."), True, {}, "", True, {}, {}, instance=instance
    )


@pytest.mark.parametrize("schema_version", ["1.0", "2.0"])
def test_manifest_dual_schema_reads_normalized_without_changing_package_json(
    root, schema_version
):
    v1 = schema_version == "1.0"
    nav = _nav()
    manifest = _manifest(schema_version=schema_version, ui_slots=[nav])
    manifest["capabilities"].append("ui_slots")
    if v1:
        manifest.pop("digest")
        manifest["min_pa_version"] = "1.2.0"
        manifest["capabilities"] = ["briefing", "views", "ui_slots"]
        manifest["briefing"] = {
            "supports_daily": True,
            "title": "Old",
            "supports_weekly": False,
            "target_offset_days": -2,
        }
        manifest["views"] = [
            {
                "id": "board",
                "title": "Old",
                "renderer": "declarative",
                "parameters": {"type": "object"},
            }
        ]
        manifest["i18n"] = {"legacy": True}
    else:
        manifest["optional_capabilities"] = []
    path = _write(root, manifest)

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        pkg = host.read_package(path)  # exercises the snapshot equality check
        assert (
            load_manifest(path)
            == json.loads(pkg.files["plugin.json"])
            == pkg.manifest
            == manifest
        )
        assert digest_scope_config(pkg.manifest, "daily")["target_offset_days"] == -2
        expected = "trusted_esm" if v1 else "sandbox_iframe"
        assert workspace_nav_spec(pkg.manifest, nav)["isolation"] == expected
        assert [slot["isolation"] for slot in host.navigation(pkg)] == [expected]
        assert "isolation" not in pkg.manifest["ui_slots"][0]
        assert pkg.manifest == manifest

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change,match",
    [
        ({"min_pa_version": "1.3.0"}, "1.4.0"),
        ({"min_pa_version": "1.4.0-rc.1"}, "1.4.0"),
        ({"briefing": {"daily": {}}}, "不可混写"),
        ({"i18n": {}}, "清单字段"),
        ({"ui_slots": [_nav(isolation="unknown")]}, "isolation"),
        ({"digest": {"scopes": {"other": {}}}}, "digest.scopes"),
        ({"digest": {"scopes": {"weekly": {"sensitivity": []}}}}, "sensitivity"),
        (
            {"digest": {"scopes": {"daily": {"sensitivity": "sensitive"}}}},
            "enabled_by_default",
        ),
        (
            {
                "digest": {
                    "scopes": {
                        "dreaming": {
                            "sensitivity": "sensitive",
                            "enabled_by_default": True,
                        }
                    }
                }
            },
            "enabled_by_default",
        ),
        (
            {"digest": {"scopes": {"dreaming": {"enabled_by_default": False}}}},
            "sensitivity",
        ),
        (
            {"digest": {"scopes": {"weekly": {"target_offset_days": -1}}}},
            "digest.scopes.weekly",
        ),
        (
            {
                "digest": {
                    "scopes": {
                        "dreaming": {
                            "sensitivity": "normal",
                            "enabled_by_default": False,
                            "max_fact_chars": 321,
                        }
                    }
                }
            },
            "max_fact_chars",
        ),
    ],
)
def test_manifest_rejects_invalid_v2(tmp_path, change, match):
    path = _write(tmp_path, _manifest(capabilities=["digest", "ui_slots"], **change))
    with pytest.raises(ValueError, match=match):
        load_manifest(path)


@pytest.mark.parametrize(
    "legacy_spec",
    [
        {"briefing": {"supports_daily": True}},
        {"briefing": {"supports_weekly": True}},
        {"views": [{"id": "board", "title": "Board", "renderer": "declarative"}]},
        {
            "views": [
                {"id": "board", "title": "Board", "parameters": {"type": "object"}}
            ]
        },
        {"ui_slots": [{"slot": "settings.status_card", "renderer": "status_panel"}]},
    ],
)
def test_manifest_rejects_v2_aliases_but_v1_still_accepts_them(tmp_path, legacy_spec):
    manifest = _manifest(capabilities=list(legacy_spec), **legacy_spec)
    manifest.pop("digest")
    path = _write(tmp_path, manifest)
    with pytest.raises(ValueError):
        load_manifest(path)
    assert load_manifest(_write(tmp_path, {**manifest, "schema_version": "1.0"}))


def test_v1_gradual_digest_and_isolation_require_host_1_4(tmp_path):
    manifest = _manifest(
        schema_version="1.0",
        capabilities=["digest", "ui_slots"],
        ui_slots=[_nav(isolation="sandbox_iframe")],
    )
    assert load_manifest(_write(tmp_path, manifest)) == manifest
    manifest["min_pa_version"] = "1.3.0"
    with pytest.raises(ValueError, match="digest"):
        load_manifest(_write(tmp_path, manifest))
    manifest.pop("digest")
    manifest["capabilities"].remove("digest")
    with pytest.raises(ValueError, match="isolation"):
        load_manifest(_write(tmp_path, manifest))


@pytest.mark.parametrize("surface", ["webhook", "action"])
def test_manifest_reserves_collect_digest_for_host_protocol(tmp_path, surface):
    if surface == "webhook":
        manifest = _manifest(
            capabilities=["digest", "webhooks"],
            permissions=["secrets:own", "http:webhook"],
            config_schema={
                "type": "object",
                "properties": {"token": {"type": "string", "x-secret": True}},
                "additionalProperties": False,
            },
            webhooks=[
                {
                    "endpoint": "updates",
                    "methods": ["POST"],
                    "auth": {"type": "bearer_secret", "secret_field": "token"},
                    "handler": "handle_update",
                }
            ],
        )
        claim, key, error = manifest["webhooks"][0], "handler", "处理器无效"
    else:
        claim = {"id": "refresh", "label": "Refresh"}
        manifest = _manifest(
            capabilities=["digest", "ui_slots"],
            ui_slots=[{"slot": "settings.panel", "actions": [claim]}],
        )
        key, error = "id", "无效的 UI 扩展位"
    assert load_manifest(_write(tmp_path, manifest)) == manifest
    claim[key] = "collect_digest"
    with pytest.raises(ValueError, match=error):
        load_manifest(_write(tmp_path, manifest))


def test_v1_adapter_passes_dates_timezone_and_force_with_no_facts(root):
    sparkline = {
        "label": "Trend",
        "values": [1, 2],
        "unit": "h",
        "dates": ["2026-12-20", "2026-12-21"],
    }

    class Old(sdk.PluginBase):
        def __init__(self):
            self.requests = []

        async def build_briefing_section(self, request):
            self.requests.append(request)
            # The legacy bus also accepted plain dicts.
            return {
                "section_id": "old",
                "title": "Old",
                "facts": ["must not cross over"],
                "sparkline": sparkline,
            }

    old = Old()
    pkg = _package(
        old,
        schema_version="1.0",
        capabilities=["briefing"],
        briefing={"daily": {"target_offset_days": -3}},
    )
    pkg.manifest.pop("digest")
    bus = digest_bus.DigestAggregator({pkg.id: pkg})

    async def scenario():
        adapter = digest_bus.V1BriefingAdapter(old)
        assert await adapter.collect_digest(replace(REQUEST, scope="dreaming")) is None
        item = await adapter.collect_digest(REQUEST)
        assert item == sdk.DigestItem("old", "Old", sparkline=sparkline)
        with pytest.raises(FrozenInstanceError):
            item.title = "changed"
        req = replace(
            REQUEST, include_facts=True, timezone="Asia/Shanghai", force_refresh=True
        )
        [card] = await bus.collect(req, base_date=REQUEST.period_key)
        assert card["facts"] == []
        assert card["sparkline"] == {**sparkline, "values": [1.0, 2.0]}
        assert old.requests[-1] == sdk.BriefingRequest(
            "daily",
            REQUEST.period_key,
            "2026-12-21",
            "2026-12-21",
            "Asia/Shanghai",
            True,
        )
        assert briefing_bus.briefing_providers(
            period_type="daily", packages={pkg.id: pkg}
        )
        collect = partial(
            briefing_bus.collect_briefing_sections,
            briefing_providers=partial(
                briefing_bus.briefing_providers, packages={pkg.id: pkg}
            ),
            track_call=manager.PluginManager.track_call,
            section_timeout=1,
        )
        kwargs = dict(
            period_type="daily",
            period_key=REQUEST.period_key,
            start_date=REQUEST.start_date,
            end_date=REQUEST.end_date,
            timezone_name="Asia/Shanghai",
            base_date=REQUEST.period_key,
            plugin_id=PID,
            force_refresh=True,
        )
        expected_request = old.requests[-1]
        [direct] = await collect(**kwargs)
        via_sync = await asyncio.to_thread(
            briefing_bus.collect_briefing_sections_sync,
            loop=asyncio.get_running_loop(),
            collect_briefing_sections=collect,
            timeout=1,
            **kwargs,
        )
        assert via_sync == [direct] and direct["section_id"] == "old"
        assert "facts" not in direct and "dedup_keys" not in direct
        assert old.requests[-2:] == [expected_request, expected_request]
        assert not await bus.collect(replace(req, scope="dreaming"))
        assert await sdk.PluginBase.collect_digest(old, REQUEST) is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "values, dates, expected_values, keep_dates",
    [
        ([1, 2], ["2026-12-22", "2026-12-24"], [1.0, 2.0], True),
        ([1, 2], None, [1.0, 2.0], False),
        ([1, 2], ["2026-12-22"], [1.0, 2.0], False),
        ([1, 2], ["2026-12-22", "2026-02-29"], [1.0, 2.0], False),
        ([1, 2], ["2026-12-22", "2026-W52-3"], [1.0, 2.0], False),
        ([1, 2], ["2026-12-22", 20261223], [1.0, 2.0], False),
        ([1, 2], "2026-12-22", [1.0, 2.0], False),
        (
            [1, float("nan"), 3],
            ["2026-12-22", "2026-12-23", "2026-12-24"],
            [1.0, 3.0],
            False,
        ),
        ([1, float("nan"), 3], ["2026-12-22", "2026-12-23"], [1.0, 3.0], False),
        ([1] * 31, ["2026-12-22"] * 31, [1.0] * 31, True),
        ([1] * 32, ["2026-12-22"] * 32, [1.0] * 31, False),
        ([1] * 32, ["2026-12-22"] * 31, [1.0] * 31, False),
    ],
)
def test_sparkline_dates_are_validated_and_cached(
    root, values, dates, expected_values, keep_dates
):
    class Native(sdk.PluginBase):
        async def collect_digest(self, request):
            sparkline = {"label": "Trend", "values": values, "unit": "h"}
            if dates is not None:
                sparkline["dates"] = dates
            return sdk.DigestItem("chart", "Trend", sparkline=sparkline)

    async def scenario():
        bus = digest_bus.DigestAggregator({PID: _package(Native(None))})
        [card] = await bus.briefing_sections(REQUEST, now=NOW)
        expected = {"label": "Trend", "values": expected_values, "unit": "h"}
        if keep_dates:
            expected["dates"] = dates
        assert card["sparkline"] == expected
        [cached] = bus.cached(REQUEST.scope, REQUEST.period_key, current=True)
        assert cached["sparkline"] == expected

    asyncio.run(scenario())


def _stacked_chart(**overrides):
    return {
        "label": "Time allocation",
        "series": [
            {"key": "planned", "label": "Planned", "tone_slot": "deep"},
            {"key": "other", "label": "Other", "tone_slot": "warm", "optional": True},
        ],
        "items": [
            {
                "date": "2024-02-29",
                "label": "Reporting day",
                "total": 5.2,
                "segments": {"planned": 5.2, "other": 0.5},
                "detail": {
                    "summary": "Daily allocation",
                    "meta": [
                        "Sent at 09:00",
                        {"label": "Reviewed by", "value": "Team A"},
                    ],
                    "breakdown": [
                        {"key": "other", "share_display": "9%", "note": "Of all time"}
                    ],
                },
            }
        ],
        "target": {"value": 7.5, "label": "Target"},
        "unit": "h",
        "show_average": True,
        "average": {"value": 7, "label": "Week mean"},
        "toggle_optional_series": {
            "key": "other",
            "label": "Include other",
            "default_visible": True,
        },
        **overrides,
    }


def test_stacked_digest_cached_and_uses_same_contract_as_view(root):
    expected = _stacked_chart()
    chart = _stacked_chart()
    chart["segments"] = chart.pop("series")  # input aliases normalize to a single shape
    chart["segments"][0]["color_token"] = chart["segments"][0].pop("tone_slot")
    chart["segments"][1]["tone"] = chart["segments"][1].pop("tone_slot")
    chart["items"][0]["segments"] = [5.2, 0.5]
    chart["reference_line"] = chart.pop("target")
    chart["label"] += " " + "private-credential-123456789"
    expected["label"] += " [已脱敏]"
    chart["items"][0]["detail"]["summary"] = "外" * 260
    expected["items"][0]["detail"]["summary"] = "外" * 240
    chart["style"] = {"background": "unrecognized"}
    # Unknown fields are not recursively walked by either surface.
    chart["ignored"] = chart

    class Native(sdk.PluginBase):
        async def collect_digest(self, request):
            return sdk.DigestItem(
                "chart", "Trend", sparkline={"kind": "stacked_bars", **chart}
            )

    async def scenario():
        pkg = _package(Native(None))
        pkg.secrets["token"] = "private-credential-123456789"
        bus = digest_bus.DigestAggregator({PID: pkg})
        [card] = await bus.briefing_sections(REQUEST, now=NOW)
        assert card["sparkline"] == {"kind": "stacked_bars", **expected}
        [cached] = bus.cached(REQUEST.scope, REQUEST.period_key, current=True)
        assert cached["sparkline"] == card["sparkline"]

        payload = views.sanitize_view_payload(
            sdk.ViewPayload(
                "board", "Board", spec={"blocks": [{"type": "stacked_bars", **chart}]}
            ),
            plugin_id=PID,
            extra_secrets=tuple(pkg.secrets.values()),
        )
        assert payload["spec"]["blocks"] == [{"type": "stacked_bars", **expected}]
        json.dumps(payload, allow_nan=False)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "overrides",
    [
        {"items": [{"label": "Item", "total": 1, "segments": [1, 0]}] * 32},
        {"series": [{"key": str(i), "label": str(i)} for i in range(7)]},
        {
            "series": [
                {"key": "duplicate", "label": "A"},
                {"key": "duplicate", "label": "B"},
            ]
        },
        {"series": [{"key": "planned", "label": "A", "tone_slot": "url(/fixture)"}]},
        {"items": [{"label": "Item", "total": 1, "segments": [1]}]},
        {"items": [{"label": "Item", "total": 1, "segments": {"unknown": 1}}]},
        {"items": [{"label": "Item", "total": 1, "segments": [1, -1]}]},
        {"items": [{"label": "Item", "total": 1, "segments": [float("inf"), 0]}]},
        {"items": [{"label": "Item", "total": True, "segments": [1, 0]}]},
        {"items": [{"label": "Item", "total": 10**400, "segments": [1, 0]}]},
        {"items": [{"label": "Item", "total": 1, "segments": [10**12 + 1, 0]}]},
        {"items": [{"date": "2026-02-29", "total": 1, "segments": [1, 0]}]},
        {
            "items": [
                {
                    "label": "Item",
                    "total": 1,
                    "segments": [1, 0],
                    "detail": {"meta": ["x"] * 9},
                }
            ]
        },
        {
            "items": [
                {
                    "label": "Item",
                    "total": 1,
                    "segments": [1, 0],
                    "detail": {"breakdown": [{"key": "unknown"}]},
                }
            ]
        },
        {"target": {"value": float("nan")}},
        {"average": {"value": -1}},
        {"summary_line": "x" * 4097},
        {"toggle_optional_series": {"key": "planned", "label": "Not optional"}},
        {"interactive": "false"},
    ],
)
def test_invalid_stacked_chart_is_dropped_atomically_on_both_surfaces(overrides):
    chart = _stacked_chart(**overrides)
    pkg = _package(None)
    stacked = sdk.BriefingSection(
        "test",
        "Test",
        sparkline={
            "kind": "stacked_bars",
            **chart,
            "values": [1, 2],
        },
    )
    assert digest_bus._sanitize_briefing_section(pkg, {}, stacked)["sparkline"] is None
    payload = views.sanitize_view_payload(
        {
            "view_id": "board",
            "spec": {
                "blocks": [
                    {"type": "stacked_bars", **chart},
                    {"type": "kpi_grid", "items": [{"label": "Kept", "value": 1}]},
                ]
            },
        },
        plugin_id=PID,
    )
    assert [block["type"] for block in payload["spec"]["blocks"]] == ["kpi_grid"]


def test_stacked_limits_accept_31_columns_and_legacy_line_is_unchanged():
    pkg = _package(None)
    items = [
        {"label": f"Group {idx}", "total": 1, "segments": {"planned": 1}}
        for idx in range(31)
    ]
    chart = _stacked_chart(items=items)
    stacked = sdk.BriefingSection(
        "test", "Test", sparkline={"kind": "stacked_bars", **chart}
    )
    clean = digest_bus._sanitize_briefing_section(pkg, {}, stacked)["sparkline"]
    assert len(clean["items"]) == 31
    assert clean["items"][-1] == {
        "label": "Group 30",
        "total": 1,
        "segments": {"planned": 1, "other": 0},
    }
    for extra in ({}, {"kind": "line"}):
        raw = {"label": "Test", "unit": "h", "values": [2, 6], **extra}
        line = replace(stacked, sparkline=raw)
        assert digest_bus._sanitize_briefing_section(pkg, {}, line)["sparkline"] == {
            "label": "Test",
            "unit": "h",
            "values": [2, 6],
        }


def _seed_attention(db, plugin_id, *, count=10, enabled=True):
    db.execute("INSERT INTO plugins(id,enabled) VALUES(?,?)", (plugin_id, enabled))
    for i in range(count):
        updated_minute = i + 50 if i < 2 else i
        db.execute(
            """INSERT INTO attention_items
           (plugin_id,item_key,level,status,title,summary,deep_link,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                plugin_id,
                f"key-{i}",
                "badge" if i == 0 else "digest",
                "resolved" if i == 1 else "open",
                f"Item {i}",
                f"Summary {i}",
                f"#board/{i}",
                f"2026-12-20T12:{i:02d}",
                f"2026-12-20T12:{updated_minute:02d}",
            ),
        )


def test_attention_dedup_cache_projection_and_api_history_isolation(root):
    class Native(sdk.PluginBase):
        keys = ("key-9",)
        calls = 0

        async def collect_digest(self, request):
            self.calls += 1
            return sdk.DigestItem(
                "attention",
                "Pull",
                dedup_keys=self.keys,
                facts=[sdk.DigestFact("private", "dev", "facts never in display")],
            )

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        manager.set_host(host)
        instance = Native(None)
        pkg = host.packages[PID] = _package(instance)
        with storage.database() as db:
            _seed_attention(db, pkg.id)
            _seed_attention(db, "digest-disabled", enabled=False)
        current = await dreaming.briefing()
        pull, push = current["plugin_sections"]
        assert (
            push["plugin_name"] == pkg.manifest["name"] and push["icon"] == "activity"
        )
        assert push["section_id"] != pull["section_id"]
        assert push["deep_link"] == "#board/8"
        assert "display" not in push
        assert [item["deep_link"] for item in push["attention_items"]] == [
            f"#board/{i}" for i in range(8, 3, -1)
        ]
        assert "facts" not in pull and "dedup_keys" not in pull
        with storage.database() as db:
            [cached] = storage.list_plugin_briefing_sections(
                db, "daily", current["date"]
            )
        assert cached["dedup_keys"] == ["key-9"] and "facts" not in cached
        assert (await dreaming.briefing())["plugin_sections"][-1] == push
        assert instance.calls == 1

        now = datetime.now().astimezone()
        past_day = (now.date() - timedelta(days=1)).isoformat()
        past_week = digest_bus.previous_completed_week_key(
            now.date() - timedelta(weeks=2)
        )
        with storage.database() as db:
            # A legacy baked reminder can also have a collision-prefixed ID.
            storage.upsert_plugin_briefing_section(
                db,
                "daily",
                past_day,
                PID,
                ":attention",
                "Stale",
                50,
                "ok",
                {},
                past_day,
            )
        assert [
            card["title"]
            for card in (await dreaming.briefing(date=past_day))["plugin_sections"]
        ] == ["Pull"]
        assert [
            card["title"]
            for card in (await dreaming.briefing_weekly(week=past_week))[
                "plugin_sections"
            ]
        ] == ["Pull"]
        assert [
            card["title"]
            for card in (await dreaming.briefing_weekly())["plugin_sections"]
        ] == ["Pull", "待关注"]
        assert [
            card["title"]
            for card in (
                await dreaming.refresh_briefing(
                    dreaming.BriefingRefreshBody(
                        period_type="weekly",
                        period_key=past_week,
                    )
                )
            )["plugin_sections"]
        ] == ["Pull"]

        instance.keys = ("*",)
        result = await dreaming.refresh_briefing(
            dreaming.BriefingRefreshBody(plugin_id=PID)
        )
        assert [card["title"] for card in result["plugin_sections"]] == ["Pull"]
        assert len((await dreaming.briefing())["plugin_sections"]) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("scope", ["daily", "weekly"])
def test_historical_digest_uses_current_display_without_rewriting_cache(root, scope):
    class Native(sdk.PluginBase):
        calls = 0

        async def collect_digest(self, request):
            self.calls += 1
            return sdk.DigestItem(
                "chart", "History", sparkline={"label": "Trend", "values": [1, 2]}
            )

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        now = datetime.now().astimezone()
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        key = (
            yesterday
            if scope == "daily"
            else digest_bus.previous_completed_week_key(now.date() - timedelta(weeks=2))
        )
        request = sdk.DigestRequest(scope, key, yesterday, yesterday)
        instance = Native(None)
        host.packages[PID] = _package(instance)
        bus = host.digest_bus
        [original] = await bus.briefing_sections(request, now=now)
        saved = bus.cached(scope, key, current=False)
        assert original["display"]["density"] == "detailed"
        assert original["display"]["show_sparkline"] is True

        patch = {
            "density": "compact",
            "show_metrics": False,
            "show_highlights": False,
            "show_alerts": False,
            "show_sparkline": False,
        }
        await host.update_host_preferences(PID, {"digest": patch})
        assert await bus.briefing_sections(request, now=now) == [
            {**original, "display": patch}
        ]
        assert bus.cached(scope, key, current=False) == saved
        assert instance.calls == 1

    asyncio.run(scenario())


def test_merge_keeps_push_separate_from_pull_quota_and_caps_total(root):
    peer_ids = [f"digest-peer-{i}" for i in range(4)]
    # Main provider exceeds its pull quota and has a duplicate section ID.
    pull = [
        {"plugin_id": pid, "section_id": f"card-{i}", "priority": i}
        for pid in [PID, *peer_ids]
        for i in range(4 if pid == PID else 3)
    ]
    pull[0]["dedup_keys"] = ["key-3"]
    pull.append({**pull[0], "priority": 99})
    bus = digest_bus.DigestAggregator({PID: _package(sdk.PluginBase(None))})
    with storage.database() as db:
        _seed_attention(db, PID, count=4)
        _seed_attention(db, "digest-zzz", count=3)
        cards = bus.merge(db, "daily", pull, is_current_period=True)
    assert len(cards) == 16
    assert len({(card["plugin_id"], card["section_id"]) for card in cards}) == 16
    assert [card["section_id"] for card in cards if card["plugin_id"] == PID] == [
        "card-0", "card-1", "card-2", "attention"
    ]
    push = cards[-1]
    assert [item["title"] for item in push["attention_items"]] == ["Item 2"]
    assert "display" not in push


def test_card_budgets_redaction_and_in_memory_facts(root):
    credential = "custom-digest-credential"
    detected = "ghp_" + "Z4" * 18

    class Native(sdk.PluginBase):
        async def collect_digest(self, request):
            return [
                sdk.DigestItem(
                    str(i),
                    "plain title",
                    summary="z" * 312 + credential,
                    metrics=[{"label": "cap", "value": detected}],
                    detail_view={
                        "view_id": "board",
                        "params": {"token": "notARegularPrefix74!"},
                    },
                    facts=[
                        sdk.DigestFact(
                            "same", "dev", "<fact>hi</fact>\n```" + credential
                        )
                    ],
                    deep_link="javascript:invalid",
                )
                for i in range(10)
            ]

    async def scenario():
        packages = {
            f"plugin-{i}": _package(Native(None), id=f"plugin-{i}") for i in range(6)
        }
        for pkg in packages.values():
            pkg.secrets["credential"] = credential
        bus = digest_bus.DigestAggregator(packages)
        rendered = await bus.briefing_sections(REQUEST, now=NOW)
        assert len(rendered) == 16
        assert sum(card["plugin_id"] == "plugin-0" for card in rendered) == 3
        assert [card["section_id"] for card in rendered[:3]] == ["0", "1", "2"]
        first = rendered[0]
        assert first["summary"] == "z" * 312 + "[已脱敏]"
        assert first["metrics"][0]["value"] == "[已脱敏]"
        assert first["detail_view"]["params"] == {"token": "[已脱敏]"}
        assert first["deep_link"] == ""
        assert "facts" not in first
        raw = await bus.collect(
            replace(REQUEST, include_facts=True, max_items=99), plugin_ids={"plugin-0"}
        )
        assert len(raw) == 4
        assert raw[0]["facts"][0]["text"] == "hi [已脱敏]"
        assert raw[1]["facts"] == []

    asyncio.run(scenario())


def test_facts_strip_long_tags_controls_and_fences_before_character_budgets(root):
    class Native(sdk.PluginBase):
        async def collect_digest(self, request):
            long_tag = "<fact attr='" + "x" * 150 + "'>"
            return sdk.DigestItem(
                "card", "Facts", facts=[
                    sdk.DigestFact("long", "dev", long_tag + "a" * 130 + "</fact>"),
                    sdk.DigestFact("rest", "dev", long_tag + "```\nOK\x00  done</fact>"),
                    sdk.DigestFact("extra", "dev", "out of budget"),
                ],
            )

    async def scenario():
        bus = digest_bus.DigestAggregator({PID: _package(Native(None))})
        [card] = await bus.collect(
            replace(REQUEST, include_facts=True, max_fact_chars=125)
        )
        assert [(fact["fact_id"], fact["text"]) for fact in card["facts"]] == [
            ("long", "a" * 120), ("rest", "OK do"),
        ]

    asyncio.run(scenario())


def test_single_flight_shields_waiters_and_force_refresh_cannot_be_overwritten(root):
    class Native(sdk.PluginBase):
        def __init__(self):
            self.calls = []
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def collect_digest(self, request):
            self.calls.append(request.force_refresh)
            if request.force_refresh:
                return sdk.DigestItem("new", "Forced")
            self.started.set()
            await self.release.wait()
            return sdk.DigestItem("old", "Old")

    async def scenario():
        plugin = Native()
        bus = digest_bus.DigestAggregator({PID: _package(plugin)})
        first = asyncio.create_task(bus.briefing_sections(REQUEST, now=NOW))
        await plugin.started.wait()
        second = asyncio.create_task(bus.briefing_sections(REQUEST, now=NOW))
        await asyncio.sleep(0)
        assert plugin.calls == [False]
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        forced = await bus.briefing_sections(
            replace(REQUEST, force_refresh=True), now=NOW
        )
        assert plugin.calls == [False, True]
        assert forced[0]["title"] == "Forced"
        plugin.release.set()
        assert await second == forced == await bus.briefing_sections(REQUEST, now=NOW)
        assert plugin.calls == [False, True]
        assert not bus._inflight

    asyncio.run(scenario())


def _seed_cache(db, plugin_id, periods):
    for scope, key in periods:
        storage.upsert_plugin_briefing_section(
            db,
            scope,
            key,
            plugin_id,
            "card",
            "Cache",
            50,
            "ok",
            {"display": {}},
            key,
        )


@pytest.mark.parametrize(
    "entrypoint", ["webhook", "action", "background_task", "worker_thread"]
)
def test_plugin_data_write_invalidates_only_own_current_cards(
    root, monkeypatch, entrypoint
):
    now = NOW

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(digest_bus, "datetime", Clock)
    from backend.knowledge import dreaming_briefing
    monkeypatch.setattr(dreaming_briefing, "datetime", Clock)
    published = []
    monkeypatch.setattr(events, "publish", lambda kind, *args: published.append(kind))
    token = "digest-webhook-token-for-testing"
    manifest = _manifest(
        capabilities=["digest", "webhooks", "ui_slots"],
        permissions=["storage:own", "secrets:own", "http:webhook"],
        config_schema={
            "type": "object",
            "properties": {"token": {"type": "string", "x-secret": True}},
            "additionalProperties": False,
        },
        webhooks=[
            {
                "endpoint": "updates",
                "methods": ["POST"],
                "auth": {"type": "bearer_secret", "secret_field": "token"},
                "handler": "ingest",
            },
        ],
        ui_slots=[
            {
                "slot": "settings.panel",
                "actions": [{"id": "sync_now", "label": "Sync now"}],
            },
        ],
    )
    source = _write(
        root / "src",
        manifest,
        """
from neko_plugin_sdk import DigestItem, PluginBase, atomic_write_text
class Demo(PluginBase):
    def persist(self, value):
        self.ctx.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.ctx.data_dir / "digest.txt", value)
        self.ctx.invalidate_digest_cache()

    async def sync_now(self):
        self.persist("fresh")
        return {"ok": True}

    async def ingest(self, request):
        self.persist(request.body_bytes.decode())
        return {"ok": True}

    async def collect_digest(self, request):
        value = (self.ctx.data_dir / "digest.txt").read_text()
        return DigestItem("card", value, subtitle=request.start_date)
""",
    )
    today = NOW.date()
    daily_key = today.isoformat()
    iso_week = today.isocalendar()
    current_week = f"{iso_week.year:04d}-W{iso_week.week:02d}"
    default_week = digest_bus.previous_completed_week_key(today)
    history_day = (today - timedelta(days=1)).isoformat()
    history_week = digest_bus.previous_completed_week_key(today - timedelta(weeks=2))
    current = {("daily", daily_key), ("weekly", current_week), ("weekly", default_week)}
    history = {("daily", history_day), ("weekly", history_week)}
    peer = "digest-peer"

    async def scenario():
        nonlocal now
        host = manager.PluginManager(root, root / "builtins")
        manager.set_host(host)
        await host.start()
        installed = await host.external("local", str(source), PID)
        await host.configure(PID, {"token": token}, [])
        await host.enable(PID, True, installed["fingerprint"], confirm=True)
        package = host.get(PID)
        instance = package.instance
        instance.persist("old")
        for scope, key in current | history:
            request = replace(REQUEST, scope=scope, period_key=key)
            [card] = await host.digest_bus.briefing_sections(request, now=NOW)
            assert card["title"] == "old"

        with storage.database() as db:
            _seed_cache(db, peer, current | history)
            before = {
                (scope, key): storage.list_plugin_briefing_sections(db, scope, key)
                for scope, key in current | history
            }
        published.clear()
        if entrypoint == "action":
            assert await host.action(PID, "sync_now") == {"ok": True}
        elif entrypoint == "webhook":
            async def receive():
                return {"type": "http.request", "body": b"fresh"}

            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "query_string": b"",
                    "headers": [(b"authorization", f"Bearer {token}".encode())],
                },
                receive,
            )
            response = await receive_webhook(host, PID, "updates", request)
            assert response.status_code == 200
        elif entrypoint == "worker_thread":
            await asyncio.to_thread(instance.persist, "fresh")
        else:
            await asyncio.create_task(instance.sync_now())
        assert published == ["briefing"]

        with storage.database() as db:
            for (scope, key), old_cards in before.items():
                expected = (
                    [card for card in old_cards if card["plugin_id"] == peer]
                    if (scope, key) in current
                    else old_cards
                )
                assert storage.list_plugin_briefing_sections(db, scope, key) == expected
        historical = await dreaming.briefing(date=history_day)
        [card] = [
            card for card in historical["plugin_sections"] if card["plugin_id"] == PID
        ]
        assert card["title"] == "old"
        assert (await dreaming.briefing())["plugin_sections"][0]["title"] == "fresh"
        for key in (current_week, default_week):
            [card] = (await dreaming.briefing_weekly(week=key))["plugin_sections"]
            assert card["title"] == "fresh"

        retired_context = instance.ctx
        await host.reload(PID)
        assert (await dreaming.briefing())["plugin_sections"][0]["title"] == "fresh"
        published.clear()
        retired_context.invalidate_digest_cache()
        assert not published
        [cached] = host.digest_bus.cached("daily", daily_key, current=True)
        assert cached["title"] == "fresh"

        # The first read after midnight backfills the edition invalidated on its own day.
        host.get(PID).instance.persist("updated before midnight")
        now += timedelta(days=1)
        historical = await dreaming.briefing(date=daily_key)
        assert historical["is_today"] is False
        [rebuilt] = [
            card for card in historical["plugin_sections"] if card["plugin_id"] == PID
        ]
        assert rebuilt["title"] == "updated before midnight"
        assert rebuilt["subtitle"] == (today - timedelta(days=2)).isoformat()
        assert (await dreaming.briefing(date=daily_key)) == historical
        await host.close()

    asyncio.run(scenario())


def test_manager_lifecycle_invalidates_current_only_until_uninstall(root, monkeypatch):
    today = datetime.now().astimezone().date()
    current_iso = today.isocalendar()
    current = {
        ("daily", today.isoformat()),
        ("weekly", digest_bus.previous_completed_week_key(today)),
        ("weekly", f"{current_iso.year:04d}-W{current_iso.week:02d}"),
    }
    history = {
        ("daily", (today - timedelta(days=1)).isoformat()),
        ("weekly", digest_bus.previous_completed_week_key(today - timedelta(weeks=2))),
    }
    source = _write(
        root / "src",
        _manifest(),
        """
from neko_plugin_sdk import DigestItem, PluginBase
class Demo(PluginBase):
    async def collect_digest(self, request):
        return DigestItem('card', 'Fresh')
""",
    )

    def present(plugin_id):
        with storage.database() as db:
            return {
                (row[0], row[1])
                for row in db.execute(
                    "SELECT period_type,period_key FROM plugin_briefing_sections WHERE plugin_id=?",
                    (plugin_id,),
                )
            }

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        await host.start()
        state = await host.external("local", str(source), PID)
        await host.enable(PID, True, state["fingerprint"], confirm=True)
        with storage.database() as db:
            _seed_cache(db, PID, history)
            _seed_cache(db, "other-plugin", current | history)

        async def broken(_old, _new):
            raise RuntimeError("configuration callback failed")

        for action in (
            lambda: host.configure(PID, {}, []),
            lambda: host.update_host_preferences(
                PID, {"digest": {"density": "compact"}}
            ),
            lambda: host.reload(PID),
            lambda: host.enable(PID, False),
        ):
            with storage.database() as db:
                _seed_cache(db, PID, current)
            await action()
            assert present(PID) == history
            assert present("other-plugin") == current | history

        await host.enable(PID, True)
        pkg = host.get(PID)
        monkeypatch.setattr(pkg.instance, "on_config_changed", broken)
        with storage.database() as db:
            _seed_cache(db, PID, current)
        with pytest.raises(manager.PluginError, match="配置已保存"):
            await host.configure(PID, {}, [])
        assert present(PID) == history
        with storage.database() as db:
            _seed_cache(db, PID, current)
        await host.uninstall(PID)
        assert not present(PID)
        assert present("other-plugin") == current | history

    asyncio.run(scenario())


def test_update_invalidates_old_digest_before_reenable_and_preserves_history(
    root, monkeypatch
):
    monkeypatch.setattr(digest_bus, "monotonic", lambda: 100.0)
    published = []
    monkeypatch.setattr(events, "publish", lambda kind, *_, **__: published.append(kind))
    plugin_source = """
from neko_plugin_sdk import DigestItem, PluginBase
class Demo(PluginBase):
    fail = False
    async def collect_digest(self, request):
        if self.fail:
            raise RuntimeError('bad provider')
        return DigestItem('card', 'VERSION_TITLE')
"""
    source = _write(
        root / "src", _manifest(), plugin_source.replace("VERSION_TITLE", "Old")
    )

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        await host.start()
        state = await host.external("local", str(source), PID)
        await host.enable(PID, True, state["fingerprint"], confirm=True)
        now = datetime.now().astimezone()
        key = now.date().isoformat()
        history_key = (now.date() - timedelta(days=1)).isoformat()
        request = replace(REQUEST, period_key=key)
        history_request = replace(request, period_key=history_key)
        bus = host.digest_bus
        [old] = await bus.briefing_sections(request, now=now)
        [historical] = await bus.briefing_sections(history_request, now=now)
        assert old["title"] == historical["title"] == "Old"
        host.get(PID).instance.fail = True
        for _ in range(3):
            assert not await bus.collect(request)
        assert bus._failures[PID].retry_at > 100

        published.clear()
        unchanged = await host.external(None, None, PID, update=True)
        assert unchanged["enabled"] and unchanged["fingerprint"] == state["fingerprint"]
        assert bus.cached("daily", key, current=False)[0]["title"] == "Old"
        assert bus._failures[PID].retry_at > 100 and "briefing" not in published

        _write(
            source.parent,
            _manifest(version="2.0.0"),
            plugin_source.replace("VERSION_TITLE", "New"),
        )
        updated = await host.external(None, None, PID, update=True)
        assert not updated["enabled"] and updated["fingerprint"] != state["fingerprint"]
        assert "briefing" in published
        assert not bus.cached("daily", key, current=False)
        assert PID not in bus._failures  # Check before enable can also reset it.
        await host.enable(PID, True, updated["fingerprint"], confirm=True)
        [fresh] = await bus.briefing_sections(request, now=now)
        assert fresh["title"] == "New"
        assert await bus.briefing_sections(history_request, now=now) == [historical]
        await host.close()

    asyncio.run(scenario())


def test_invalidation_rejects_stale_current_inflight_cache_write(root):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        class Native(sdk.PluginBase):
            async def collect_digest(self, request):
                nonlocal calls
                calls += 1
                if calls == 1:
                    started.set()
                    await release.wait()
                    return sdk.DigestItem("card", "Old")
                return sdk.DigestItem("card", "New")

        bus = digest_bus.DigestAggregator({PID: _package(Native(None))})
        pending = asyncio.create_task(bus.briefing_sections(REQUEST, now=NOW))
        await started.wait()
        bus.invalidate_current_digest_cache(PID, now=NOW)
        [new] = await bus.briefing_sections(REQUEST, now=NOW)
        assert new["title"] == "New"
        release.set()
        assert await pending == [new]
        assert calls == 2

    asyncio.run(scenario())


def test_unload_cancels_digest_without_counting_failure_or_interrupting_peer(root):
    source = """
import asyncio
from neko_plugin_sdk import DigestItem, PluginBase
class Demo(PluginBase):
    async def on_load(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
    async def collect_digest(self, request):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return DigestItem('card', 'Completed')
"""

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        await host.start()
        peer_id = "digest-peer"
        try:
            for pid in (PID, peer_id):
                path = _write(root / "src", _manifest(id=pid), source)
                state = await host.external("local", str(path), pid)
                await host.enable(pid, True, state["fingerprint"], confirm=True)
            package = host.get(PID)
            retiring, peer = package.instance, host.get(peer_id).instance
            bus = host.digest_bus
            pending = asyncio.create_task(bus.collect(REQUEST, persist=True))
            await asyncio.wait_for(
                asyncio.gather(retiring.started.wait(), peer.started.wait()), 2
            )
            await host.unload(package)
            assert retiring.cancelled.is_set() and not package.calls
            assert not peer.cancelled.is_set() and not pending.done()
            peer.release.set()
            [card] = await asyncio.wait_for(pending, 2)
            assert card["plugin_id"] == peer_id and card["title"] == "Completed"
            assert bus._failures[PID].failures == bus._failures[PID].retry_at == 0
            rows = bus.cached("daily", REQUEST.period_key, current=False)
            assert [row["plugin_id"] for row in rows] == [peer_id]
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("scope", ["daily", "weekly", "dreaming"])
def test_digest_cooldown_isolated_from_global_failure_limit(
    root, monkeypatch, caplog, scope
):
    now = [100.0]
    monkeypatch.setattr(digest_bus, "monotonic", lambda: now[0])
    monkeypatch.setattr(digest_bus, "DREAMING_TIMEOUT", 0.015)
    monkeypatch.setattr(manager, "BRIEFING_TIMEOUT", 0.015)

    class Bad(sdk.PluginBase):
        calls = 0
        healthy = False

        async def collect_digest(self, request):
            self.calls += 1
            if self.healthy:
                return sdk.DigestItem("good", "Recovered")
            if self.calls == 1:
                await asyncio.sleep(1)  # first failure is a timeout
            raise ValueError("exception payload is never logged")

    class Good(sdk.PluginBase):
        async def collect_digest(self, request):
            return sdk.DigestItem("good", "Unaffected")

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        bad = Bad(None)
        pkg = host.packages[PID] = _package(bad)
        peer = host.packages["digest-other"] = _package(Good(None), id="digest-other")
        pkg.failures = FAILURE_LIMIT - 1
        for candidate in (pkg, peer):
            preferences.update_host_preferences(
                candidate, {"digest": {"dreaming_enabled": True}}
            )
        req = replace(REQUEST, scope=scope)
        for _ in range(4):
            assert [card["title"] for card in await host.digest_bus.collect(req)] == [
                "Unaffected"
            ]
        assert bad.calls == 3 and pkg.failures == FAILURE_LIMIT - 1 and not pkg.broken
        assert not pkg.calls
        assert "超时" in caplog.text and "exception payload" not in caplog.text
        bad.healthy = True
        now[0] += 899
        assert not await host.digest_bus.collect(req, plugin_ids={PID})
        now[0] += 1
        assert (await host.digest_bus.collect(req, plugin_ids={PID}))[0][
            "title"
        ] == "Recovered"

        bad.healthy = False
        for _ in range(3):
            assert not await host.digest_bus.collect(req, plugin_ids={PID})
        assert bad.calls == 7
        bad.healthy = True
        assert not await host.digest_bus.collect(req, plugin_ids={PID})
        assert await host.digest_bus.collect(
            replace(req, force_refresh=True), plugin_ids={PID}
        )
        assert bad.calls == 8 and pkg.failures == FAILURE_LIMIT - 1

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["reload", "reenable"])
def test_reload_and_reenable_reset_digest_cooldown(root, monkeypatch, action):
    monkeypatch.setattr(digest_bus, "monotonic", lambda: 100.0)
    published = []
    monkeypatch.setattr(events, "publish", lambda kind, *_, **__: published.append(kind))
    source = _write(
        root / "src",
        _manifest(permissions=["storage:own"]),
        """
from neko_plugin_sdk import DigestItem, PluginBase
class Demo(PluginBase):
    calls = 0
    async def collect_digest(self, request):
        self.calls += 1
        if not (self.ctx.data_dir / 'ready').exists():
            raise RuntimeError('fail test')
        return DigestItem('ready', 'Ready')
""",
    )

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        await host.start()
        state = await host.external("local", str(source), PID)
        await host.enable(PID, True, state["fingerprint"], confirm=True)
        instance = host.get(PID).instance
        for _ in range(3):
            assert not await host.digest_bus.collect(REQUEST)
        instance.ctx.data_dir.mkdir(parents=True, exist_ok=True)
        (instance.ctx.data_dir / "ready").touch()
        assert not await host.digest_bus.collect(REQUEST)
        if action == "reload":
            await host.reload(PID)
        else:
            await host.enable(PID, False)
            now = datetime.now().astimezone()
            key = now.date().isoformat()
            with storage.database() as db:
                _seed_cache(db, PID, {("daily", key)})
            published.clear()
            await host.enable(PID, True)
            assert "briefing" in published
            assert not host.digest_bus.cached("daily", key, current=False)
            [fresh] = await host.digest_bus.briefing_sections(
                replace(REQUEST, period_key=key), now=now
            )
            assert fresh["title"] == "Ready"
        [fresh] = await host.digest_bus.collect(REQUEST)
        assert fresh["title"] == "Ready"
        await host.close()

    asyncio.run(scenario())


def test_fixing_configuration_releases_digest_cooldown_immediately(root, monkeypatch):
    monkeypatch.setattr(digest_bus, "monotonic", lambda: 100.0)
    source = _write(
        root / "src",
        _manifest(
            config_schema={
                "type": "object",
                "properties": {"ready": {"type": "boolean", "default": False}},
                "additionalProperties": False,
            }
        ),
        """
from neko_plugin_sdk import DigestItem, PluginBase
class Demo(PluginBase):
    calls = 0
    async def collect_digest(self, request):
        self.calls += 1
        if not self.ctx.config['ready']:
            raise RuntimeError('invalid plugin configuration')
        return DigestItem('card', 'Recovered')
""",
    )

    async def scenario():
        host = manager.PluginManager(root, root / "builtins")
        await host.start()
        state = await host.external("local", str(source), PID)
        await host.enable(PID, True, state["fingerprint"], confirm=True)
        instance = host.get(PID).instance
        for _ in range(4):
            assert not await host.digest_bus.collect(REQUEST)
        assert instance.calls == 3
        await host.configure(PID, {"ready": True}, [])
        assert host.get(PID).instance is instance
        [card] = await host.digest_bus.collect(REQUEST)
        assert card["title"] == "Recovered" and instance.calls == 4
        await host.close()

    asyncio.run(scenario())


def test_preferences_read_legacy_and_write_through_both_spellings(root):
    pkg = _package(sdk.PluginBase(None), permissions=["network:outbound"])
    with storage.database() as db:
        db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?)",
            (
                preferences.PLUGIN_HOST_PREFS_PREFIX + PID,
                json.dumps(
                    {"briefing": {"daily_enabled": False, "density": "compact"}}
                ),
            ),
        )
    old = preferences.host_preferences(pkg)
    assert old["digest"]["daily_enabled"] is False
    assert old["digest"]["density"] == "compact"
    assert (
        old["digest"]["dreaming_enabled"]
        is old["digest"]["allow_cloud_dreaming"]
        is False
    )
    patch = HostPreferencesPatch.model_validate(
        {
            "network": {"allow_env_proxy": True},
            "digest": {
                "daily_enabled": True,
                "dreaming_enabled": True,
                "allow_cloud_dreaming": True,
            },
        }
    ).model_dump(exclude_none=True)
    preferences.update_host_preferences(pkg, patch)
    preferences.update_host_preferences(pkg, {"briefing": {"show_metrics": False}})
    result = preferences.host_preferences(pkg)
    assert result["network"] == {"allow_env_proxy": True}
    assert all(
        result["digest"][key] is True
        for key in ("daily_enabled", "dreaming_enabled", "allow_cloud_dreaming")
    )
    assert (
        result["briefing"]["show_metrics"] is result["digest"]["show_metrics"] is False
    )
    with storage.database() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key=?",
            (preferences.PLUGIN_HOST_PREFS_PREFIX + PID,),
        ).fetchone()
        assert json.loads(row["value"]) == result
    with pytest.raises(manager.PluginError, match="dreaming_enabled"):
        preferences.update_host_preferences(
            pkg, {"digest": {"dreaming_enabled": "yes"}}
        )


def test_normal_cache_miss_does_not_supersede_running_force_refresh(root):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        class Native(sdk.PluginBase):
            async def collect_digest(self, request):
                if request.force_refresh:
                    started.set()
                    await release.wait()
                    return sdk.DigestItem("card", "Forced")
                return sdk.DigestItem("card", "Normal")

        bus = digest_bus.DigestAggregator({PID: _package(Native(None))})
        forced = asyncio.create_task(
            bus.briefing_sections(replace(REQUEST, force_refresh=True), now=NOW)
        )
        await started.wait()
        assert await bus.briefing_sections(REQUEST, now=NOW) == []
        release.set()
        [card] = await forced
        assert card["title"] == "Forced"
        assert await bus.briefing_sections(REQUEST, now=NOW) == [card]

    asyncio.run(scenario())
