"""Render plugin views and resolve tool UI attachments."""

import asyncio
import json
import logging
from typing import Any

from jsonschema import Draft202012Validator

from backend.core import events
from backend.plugins import docs, secrets
from backend.plugins import views as plugin_views
from backend.plugins.manifest import workspace_nav_spec
from backend.plugins.models import (
    FAILURE_LIMIT,
    Package,
    PluginError,
    is_package_ready,
)
from backend.plugins.preferences import (
    declared_views,
    host_preferences,
    view_preferences,
)
from backend.plugins.sdk import (
    ViewRenderContext,
)

logger = logging.getLogger(__name__)


def package_views_view(package: Package) -> list[dict]:
    prefs = host_preferences(package)["views"]
    items_prefs = prefs.get("items", {})
    ready = is_package_ready(package)
    result = []
    for spec in declared_views(package):
        vid = spec["id"]
        vpref = items_prefs.get(
            vid,
            {
                "enabled": spec["enabled_by_default"],
                "live_render": spec["default_live_render"],
                "quick_entry": spec["quick_entry"],
            },
        )
        result.append(
            {
                **spec,
                "enabled": bool(vpref.get("enabled", True)),
                "live_render": bool(vpref.get("live_render", True)),
                "quick_entry_active": bool(
                    prefs.get("quick_entry_enabled", True)
                    and vpref.get("enabled", True)
                    and vpref.get("quick_entry", False)
                ),
                "quick_entry_pref": bool(vpref.get("quick_entry", False)),
                "ready": ready,
            }
        )
    return result


def _get_view_spec(package: Package, view_id: str) -> dict:
    for spec in declared_views(package):
        if spec["id"] == view_id:
            return spec
    raise PluginError("插件视图不存在", 404)


async def render_view(
    plugin_id: str,
    view_id: str,
    params: dict[str, Any] | None = None,
    *,
    theme: str = "light",
    viewport: str = "desktop",
    surface: str = "chat_card",
    locale: str = "zh-CN",
    allow_disabled: bool = False,
    get,
    track_call,
    note_result,
) -> dict[str, Any]:
    package = get(plugin_id)
    spec = _get_view_spec(package, view_id)
    vpref = view_preferences(package, view_id)
    if not allow_disabled and not vpref["enabled"]:
        raise PluginError("该视图已在插件展示设置中关闭", 409)
    if not package.enabled or not package.instance:
        raise PluginError("请先启用插件", 409)
    if package.missing():
        raise PluginError("请先填写插件必填配置", 409)
    if package.failures >= FAILURE_LIMIT:
        raise PluginError("插件已熔断降级，请检查诊断后重载", 503)

    merged_params = dict(spec.get("default_params") or {})
    if params is not None:
        if not isinstance(params, dict):
            raise PluginError("视图参数必须为对象", 400)
        merged_params.update(params)
    if not Draft202012Validator(spec["params_schema"]).is_valid(merged_params):
        raise PluginError("视图参数不符合 Schema 校验", 400)
    merged_params = secrets.redact_data(merged_params, package.secrets.values())

    ctx = ViewRenderContext(
        theme="dark" if theme == "dark" else "light",
        viewport="mobile" if viewport == "mobile" else "desktop",
        surface=surface
        if surface
        in ("chat_card", "briefing_card", "briefing_drawer", "plugin_preview")
        else "chat_card",
        locale=locale or "zh-CN",
    )
    instance = package.instance
    if not callable(getattr(instance, "render_view", None)):
        raise PluginError("插件未实现视图渲染接口", 501)

    task = asyncio.create_task(instance.render_view(view_id, merged_params, ctx))
    with track_call(package, task):
        try:
            async with asyncio.timeout(package.timeout):
                raw = await task
        except TimeoutError:
            note_result(package, False)
            raise PluginError("插件视图渲染超时", 504) from None
        except PluginError:
            raise
        except Exception:
            note_result(package, False)
            raise PluginError("插件视图渲染失败", 502) from None

    if raw is None:
        raise PluginError("插件未返回视图内容", 502)
    try:
        payload = plugin_views.sanitize_view_payload(
            raw,
            plugin_id=package.id,
            plugin_name=package.manifest.get("name", package.id),
            view_spec=spec,
            params=merged_params,
            extra_secrets=tuple(package.secrets.values()),
            live_render=vpref["live_render"],
        )
    except plugin_views.ViewValidationError as exc:
        raise PluginError(str(exc), 422) from None

    note_result(package, True)
    return payload


def render_view_sync(
    plugin_id: str,
    view_id: str,
    params: dict[str, Any] | None = None,
    *,
    theme: str = "light",
    viewport: str = "desktop",
    surface: str = "chat_card",
    locale: str = "zh-CN",
    get,
    loop,
    render_view,
) -> dict[str, Any]:
    if not loop:
        raise PluginError("插件宿主尚未启动", 503)
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        raise PluginError("同步渲染不可在事件循环线程调用", 500)
    future = asyncio.run_coroutine_threadsafe(
        render_view(
            plugin_id,
            view_id,
            params,
            theme=theme,
            viewport=viewport,
            surface=surface,
            locale=locale,
        ),
        loop,
    )
    return future.result(timeout=max(5.0, float(get(plugin_id).timeout) + 2.0))


def resolve_tool_ui_view_sync(
    package: Package, raw_ui_view: Any, *, render_view_sync
) -> dict[str, Any] | None:
    """Resolve a tool's `_ui_view` attachment into a safe, persisted ui_card."""
    if not isinstance(raw_ui_view, dict):
        return None
    view_id = raw_ui_view.get("view_id")
    spec = None
    if isinstance(view_id, str) and view_id:
        try:
            spec = _get_view_spec(package, view_id)
        except PluginError:
            spec = None
    if spec is not None:
        vpref = view_preferences(package, view_id)
        if not vpref["enabled"]:
            return None
        raw_params = raw_ui_view.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        merged_params = {**(spec.get("default_params") or {}), **params}
        if not vpref["live_render"]:
            link = secrets.redact_data(raw_ui_view.get("deep_link"), extra=tuple(package.secrets.values()))
            return plugin_views.view_link(link) | plugin_views.make_deferred_view_card(
                plugin_id=package.id,
                plugin_name=package.manifest.get("name", package.id),
                view_spec=spec,
                params=merged_params,
                fallback_markdown=str(raw_ui_view.get("fallback_markdown") or ""),
                ask_prompt=str(raw_ui_view.get("ask_prompt") or ""),
            )
        if "spec" in raw_ui_view or "html" in raw_ui_view:
            try:
                return plugin_views.sanitize_view_payload(
                    raw_ui_view,
                    plugin_id=package.id,
                    plugin_name=package.manifest.get("name", package.id),
                    view_spec=spec,
                    params=merged_params,
                    extra_secrets=tuple(package.secrets.values()),
                    live_render=True,
                )
            except plugin_views.ViewValidationError:
                logger.warning(
                    "插件 %s 视图 %s 校验未通过，已忽略", package.id, view_id
                )
                return None
        try:
            return render_view_sync(
                package.id,
                view_id,
                merged_params,
                surface="chat_card",
            )
        except Exception:
            logger.warning("插件 %s 视图 %s 渲染失败，已忽略", package.id, view_id)
            return None

    if "views" not in package.manifest.get("capabilities", []):
        return None
    if "spec" not in raw_ui_view and "html" not in raw_ui_view:
        return None
    try:
        return plugin_views.sanitize_view_payload(
            raw_ui_view,
            plugin_id=package.id,
            plugin_name=package.manifest.get("name", package.id),
            extra_secrets=tuple(package.secrets.values()),
            live_render=True,
        )
    except plugin_views.ViewValidationError:
        logger.warning("插件 %s 内联 _ui_view 校验未通过，已忽略", package.id)
        return None


def navigation(package):
    slots = (
        workspace_nav_spec(package.manifest, slot)
        for slot in package.manifest.get("ui_slots", [])
        if slot["slot"] == "workspace.nav"
    )
    return [
        dict(
            plugin_id=package.id,
            id=slot["id"],
            label=slot["label"],
            route_hash=slot["route_hash"],
            workbench=slot.get("workbench", ""),
            entry=slot.get("entry", ""),
            style=slot.get("style", ""),
            fingerprint=package.fingerprint,
            isolation=slot["isolation"],
            order=slot.get("order", 0),
            icon=slot.get("icon", ""),
            **package.badge,
        )
        for slot in slots
    ]


def set_badge(package, count, label, tone, *, packages, navigation):
    from backend.safety.secret_detector import redact_secrets

    if not package.enabled or packages.get(package.id) is not package:
        return
    package.badge = dict(
        badge_count=count,
        badge_label=secrets.redact(redact_secrets(label)),
        badge_tone=tone,
    )
    for nav in navigation(package):
        events.publish(
            "plugin_nav",
            package.id,
            dict(plugin_id=package.id, nav_id=nav["id"], **package.badge),
        )


def theme_metadata(package, *, editing=False, detail=False):
    from . import theme_uploads
    from .theme_validator import compile_theme

    palettes = package.theme_palettes
    overrides = package.config.get("palettes", {})
    result = {
        "plugin_id": package.id,
        "fingerprint": package.fingerprint,
        "has_custom_css": any(item.get("has_package_styles") for item in palettes.values()),
        "palettes": compile_theme(palettes, overrides, package.theme_effects, package.theme_uploads),
    }
    if editing:
        uploads = theme_uploads.listing(package.theme_uploads)
        defaults = compile_theme(palettes, {})
        for default in defaults:
            default.pop("custom_css", None)
        result.update(
            defaults=defaults, uploads=uploads["items"], upload_usage=uploads["usage"],
            images=sorted(path for path, mime in package.theme_asset_types.items()
                          if mime.startswith("image/")),
            overrides=overrides,
        )
    if detail:
        # Raw files are authenticated detail-only data. They must never be used
        # as a style source, and each physical file is serialized just once.
        paths = dict.fromkeys(path for item in palettes.values() for path in item.get("styles", ()))
        if paths:
            result["package_styles"] = {path: package.files[path].decode("utf-8") for path in paths}
            for item in result["palettes"]:
                base = palettes[item["id"]]
                if base.get("has_package_styles"):
                    item["package_style_paths"] = base["styles"]
                    item["preview_css"] = base["preview_css"]
    return result


def active_themes(packages):
    from .models import is_package_active

    return [
        theme_metadata(package)
        for package in packages
        if package.is_static_theme
        and (package.official or package.approved)
        and is_package_active(package)
    ]


def public(
    package, *, navigation, host_preferences, package_skills_view, package_views_view, detail=False
):
    fields = package.schema.get("properties", {})
    cfg = dict(package.config)
    for key, spec in fields.items():
        if spec.get("x-secret"):
            cfg[key] = ""
            cfg[f"{key}_configured"] = bool(package.secrets.get(key))
    status = "disabled"
    if package.enabled:
        status = (
            "degraded"
            if package.broken or package.failures >= FAILURE_LIMIT
            else "needs_config"
            if package.missing()
            else "active"
        )
    panel = None
    if package.instance and any(
        slot["slot"] == "settings.status_card"
        for slot in package.manifest.get("ui_slots", [])
    ):
        try:
            result = package.instance.get_status_panel()
            if isinstance(result, dict):
                panel = json.loads(json.dumps(result, allow_nan=False))
        except Exception:
            logger.warning("插件 %s 状态面板读取失败", package.id)
    docs_meta = docs.metadata(package.manifest, package.files)
    return {
        **({"theme": theme_metadata(package, editing=True, detail=detail)} if package.is_static_theme else {}),
        "workspace_nav": secrets.redact_data(navigation(package))
        if status == "active" and package.instance
        else [],
        "has_docs": docs_meta is not None,
        "docs_meta": secrets.redact_data(docs_meta, package.secrets.values()),
        "manifest": secrets.redact_data(package.manifest, package.secrets.values()),
        "config": secrets.redact_data(cfg, package.secrets.values()),
        "host_preferences": host_preferences(package),
        "bundled_skills": package_skills_view(package),
        "views": package_views_view(package),
        "enabled": package.enabled,
        "status": status,
        "trust_level": "official" if package.official else "local",
        "permission_diff": package.added_grants,
        "requires_trust": package.escalation or not (package.official or package.approved),
        "fingerprint": package.fingerprint,
        "update_source": package.origin.get("kind"),
        "status_panel": secrets.redact_data(panel, package.secrets.values()),
        "actions": {
            name: action["label"] for name, action in package.actions().items()
        },
        "actions_without_config": [
            name
            for name, action in package.actions().items()
            if not action.get("requires_configured", True)
        ],
        "missing": package.missing(),
        **(
            {
                "compatibility_warnings": secrets.redact_data(
                    list(package.audit_warnings), package.secrets.values()
                )
            }
            if package.audit_warnings
            else {}
        ),
    }
