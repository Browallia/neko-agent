"""Persisted host-side presentation preferences."""

import json

from backend.core import storage
from backend.plugins.manifest import (
    digest_scope_config,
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


BRIEFING_DEFAULTS = {
    "daily_enabled": False,
    "weekly_enabled": False,
    "density": "detailed",
    "show_metrics": True,
    "show_highlights": True,
    "show_alerts": True,
    "show_sparkline": True,
}
DIGEST_DEFAULTS = {
    **BRIEFING_DEFAULTS,
    "dreaming_enabled": False,
    "allow_cloud_dreaming": False,
}


def _valid_digest_preference(key, value):
    if key == "density":
        return value in ("compact", "detailed")
    return type(value) is bool


def default_host_preferences(package: Package) -> dict:
    digest = dict(DIGEST_DEFAULTS)
    for scope in ("daily", "weekly", "dreaming"):
        if cfg := digest_scope_config(package.manifest, scope):
            digest[f"{scope}_enabled"] = cfg["enabled_by_default"]
    view_items = {
        spec["id"]: {
            "enabled": bool(spec["enabled_by_default"]),
            "live_render": bool(spec["default_live_render"]),
            "quick_entry": bool(spec["quick_entry"]),
        }
        for spec in declared_views(package)
    }
    defaults = {
        "briefing": {key: digest[key] for key in BRIEFING_DEFAULTS},
        "digest": digest,
        "views": {
            "quick_entry_enabled": True,
            "default_renderer": "auto",
            "items": view_items,
        },
    }

    if "runtime:owner" in package.manifest.get("permissions", ()):
        defaults["owner_tools"] = {"enabled": False}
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
    merged = defaults
    if "owner_tools" in defaults:
        tools = saved.get("owner_tools")
        defaults["owner_tools"]["enabled"] = isinstance(tools, dict) and tools.get("enabled") is True
    if "network" in defaults:
        network = saved.get("network")
        merged["network"] = {
            "allow_env_proxy": isinstance(network, dict)
            and network.get("allow_env_proxy") is True
        }
    # Older installations only have briefing. Canonical digest values win if
    # both spellings exist; subsequent writes keep their shared fields in sync.
    for field, keys in (("briefing", BRIEFING_DEFAULTS), ("digest", DIGEST_DEFAULTS)):
        if isinstance(overrides := saved.get(field), dict):
            merged["digest"].update(
                {
                    key: overrides[key]
                    for key in keys
                    if key in overrides
                    and _valid_digest_preference(key, overrides[key])
                }
            )
    merged["briefing"] = {key: merged["digest"][key] for key in BRIEFING_DEFAULTS}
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
    allowed = {"briefing", "digest", "views"}
    if "runtime:owner" in package.manifest.get("permissions", ()):
        allowed.add("owner_tools")
    if outbound_network(package):
        allowed.add("network")
    if not isinstance(patch, dict) or not (patch.keys() <= allowed):
        raise PluginError("无效的插件展示偏好设置")
    current = host_preferences(package)
    if "owner_tools" in patch:
        tools = patch["owner_tools"]
        if not isinstance(tools, dict) or set(tools) != {"enabled"} or type(tools["enabled"]) is not bool:
            raise PluginError("请明确选择是否允许独立会话使用本机工具")
        current["owner_tools"] = tools
    if "network" in patch:
        network = patch["network"]
        if (
            not isinstance(network, dict)
            or not network.keys() <= {"allow_env_proxy"}
            or any(type(value) is not bool for value in network.values())
        ):
            raise PluginError("无效的插件代理偏好设置")
        current["network"].update(network)
    for field, keys in (("briefing", BRIEFING_DEFAULTS), ("digest", DIGEST_DEFAULTS)):
        if field not in patch:
            continue
        updates = patch[field]
        if not isinstance(updates, dict) or not updates.keys() <= keys.keys():
            raise PluginError(f"{field} 偏好包含无效字段")
        for key, value in updates.items():
            if not _valid_digest_preference(key, value):
                raise PluginError(f"{key} 偏好值无效")
            current["digest"][key] = value
    current["briefing"] = {key: current["digest"][key] for key in BRIEFING_DEFAULTS}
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
