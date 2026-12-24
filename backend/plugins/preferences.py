"""Persisted host-side presentation preferences."""

import json

from backend.core import storage
from backend.plugins.manifest import (
    briefing_period_config,
    normalize_view_spec,
    outbound_pattern,
)
from backend.plugins.models import PLUGIN_HOST_PREFS_PREFIX, Package, PluginError


def declared_views(package: Package) -> list[dict]:
    if "views" not in package.manifest.get("capabilities", []):
        return []
    raw_views = package.manifest.get("views", [])
    if not isinstance(raw_views, list):
        return []
    return [normalize_view_spec(v) for v in raw_views if isinstance(v, dict)]


def default_host_preferences(package: Package) -> dict:
    daily_cfg = briefing_period_config(package.manifest, "daily")
    weekly_cfg = briefing_period_config(package.manifest, "weekly")
    view_items = {
        spec["id"]: {
            "enabled": bool(spec["enabled_by_default"]),
            "live_render": bool(spec["default_live_render"]),
            "quick_entry": bool(spec["quick_entry"]),
        }
        for spec in declared_views(package)
    }
    defaults = {
        "briefing": {
            "daily_enabled": bool(daily_cfg["enabled_by_default"])
            if daily_cfg
            else False,
            "weekly_enabled": bool(weekly_cfg["enabled_by_default"])
            if weekly_cfg
            else False,
            "density": "detailed",
            "show_metrics": True,
            "show_highlights": True,
            "show_alerts": True,
            "show_sparkline": True,
        },
        "views": {
            "quick_entry_enabled": True,
            "default_renderer": "auto",
            "items": view_items,
        },
    }

    if outbound_network(package):
        defaults["network"] = {"allow_env_proxy": False}
    return defaults


def host_preferences(package: Package) -> dict:
    defaults = default_host_preferences(package)
    try:
        with storage.database() as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key=?",
                (PLUGIN_HOST_PREFS_PREFIX + package.id,),
            ).fetchone()
    except Exception:
        return defaults
    if not row:
        return defaults
    try:
        saved = json.loads(row["value"])
    except (ValueError, TypeError):
        return defaults
    if not isinstance(saved, dict):
        return defaults
    merged = {
        "briefing": dict(defaults["briefing"]),
        "views": {
            "quick_entry_enabled": defaults["views"]["quick_entry_enabled"],
            "default_renderer": defaults["views"]["default_renderer"],
            "items": {
                vid: dict(vpref) for vid, vpref in defaults["views"]["items"].items()
            },
        },
    }
    if "network" in defaults:
        network = saved.get("network")
        merged["network"] = {
            "allow_env_proxy": isinstance(network, dict)
            and network.get("allow_env_proxy") is True
        }
    saved_brief = saved.get("briefing")
    if isinstance(saved_brief, dict):
        for key in (
            "daily_enabled",
            "weekly_enabled",
            "show_metrics",
            "show_highlights",
            "show_alerts",
            "show_sparkline",
        ):
            if type(saved_brief.get(key)) is bool:
                merged["briefing"][key] = saved_brief[key]
        if saved_brief.get("density") in ("compact", "detailed"):
            merged["briefing"]["density"] = saved_brief["density"]
    saved_views = saved.get("views")
    if isinstance(saved_views, dict):
        if type(saved_views.get("quick_entry_enabled")) is bool:
            merged["views"]["quick_entry_enabled"] = saved_views["quick_entry_enabled"]
        if saved_views.get("default_renderer") in (
            "auto",
            "declarative",
            "sandbox_html",
        ):
            merged["views"]["default_renderer"] = saved_views["default_renderer"]
        saved_items = saved_views.get("items")
        if isinstance(saved_items, dict):
            for vid, vpref in merged["views"]["items"].items():
                override = saved_items.get(vid)
                if not isinstance(override, dict):
                    continue
                for key in ("enabled", "live_render", "quick_entry"):
                    if type(override.get(key)) is bool:
                        vpref[key] = override[key]
    return merged


def view_preferences(package: Package, view_id: str) -> dict[str, bool]:
    prefs = host_preferences(package)["views"]
    item = prefs.get("items", {}).get(view_id)
    if isinstance(item, dict):
        return {
            "enabled": bool(item.get("enabled", True)),
            "live_render": bool(item.get("live_render", True)),
            "quick_entry": bool(
                prefs.get("quick_entry_enabled", True)
                and item.get("enabled", True)
                and item.get("quick_entry", False)
            ),
        }
    return {"enabled": True, "live_render": True, "quick_entry": False}


def update_host_preferences(package: Package, patch: dict) -> None:
    allowed = (
        {"briefing", "views", "network"}
        if outbound_network(package)
        else {"briefing", "views"}
    )
    if not isinstance(patch, dict) or not (patch.keys() <= allowed):
        raise PluginError("无效的插件展示偏好设置")
    current = host_preferences(package)
    if "network" in patch:
        network = patch["network"]
        if (
            not isinstance(network, dict)
            or not network.keys() <= {"allow_env_proxy"}
            or any(type(value) is not bool for value in network.values())
        ):
            raise PluginError("无效的插件代理偏好设置")
        current["network"].update(network)
    if "briefing" in patch:
        bpatch = patch["briefing"]
        if not isinstance(bpatch, dict):
            raise PluginError("无效的简报偏好设置")
        allowed_b = {
            "daily_enabled",
            "weekly_enabled",
            "density",
            "show_metrics",
            "show_highlights",
            "show_alerts",
            "show_sparkline",
        }
        if not (bpatch.keys() <= allowed_b):
            raise PluginError("简报偏好包含未知字段")
        for key in (
            "daily_enabled",
            "weekly_enabled",
            "show_metrics",
            "show_highlights",
            "show_alerts",
            "show_sparkline",
        ):
            if key in bpatch:
                if type(bpatch[key]) is not bool:
                    raise PluginError(f"{key} 必须为布尔值")
                current["briefing"][key] = bpatch[key]
        if "density" in bpatch:
            if bpatch["density"] not in ("compact", "detailed"):
                raise PluginError("density 必须为 compact 或 detailed")
            current["briefing"]["density"] = bpatch["density"]
    if "views" in patch:
        vpatch = patch["views"]
        if not isinstance(vpatch, dict):
            raise PluginError("无效的看板偏好设置")
        allowed_v = {"quick_entry_enabled", "default_renderer", "items"}
        if not (vpatch.keys() <= allowed_v):
            raise PluginError("无效的看板偏好设置")
        if "quick_entry_enabled" in vpatch:
            if type(vpatch["quick_entry_enabled"]) is not bool:
                raise PluginError("quick_entry_enabled 必须为布尔值")
            current["views"]["quick_entry_enabled"] = vpatch["quick_entry_enabled"]
        if "default_renderer" in vpatch:
            if vpatch["default_renderer"] not in (
                "auto",
                "declarative",
                "sandbox_html",
            ):
                raise PluginError("default_renderer 无效")
            current["views"]["default_renderer"] = vpatch["default_renderer"]
        if "items" in vpatch:
            ipatch = vpatch["items"]
            if not isinstance(ipatch, dict):
                raise PluginError("views.items 必须为对象")
            declared_ids = set(current["views"]["items"].keys())
            for vid, vov in ipatch.items():
                if vid not in declared_ids:
                    raise PluginError(f"插件未声明视图：{vid}")
                if not isinstance(vov, dict) or not (
                    vov.keys() <= {"enabled", "live_render", "quick_entry"}
                ):
                    raise PluginError(f"视图 {vid} 偏好包含未知字段")
                for key in ("enabled", "live_render", "quick_entry"):
                    if key in vov:
                        if type(vov[key]) is not bool:
                            raise PluginError(f"{vid}.{key} 必须为布尔值")
                        current["views"]["items"][vid][key] = vov[key]

    with storage.database() as db:
        db.execute(
            """INSERT INTO settings(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (
                PLUGIN_HOST_PREFS_PREFIX + package.id,
                json.dumps(current, ensure_ascii=False),
            ),
        )


def outbound_network(package: Package) -> bool:
    return any(
        outbound_pattern(permission)
        for permission in package.manifest.get("permissions", ())
    )
