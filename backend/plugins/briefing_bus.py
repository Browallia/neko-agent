"""Discover briefing providers and collect bounded display payloads."""

import asyncio
import logging
import math
from dataclasses import asdict

from backend.plugins import secrets
from backend.plugins.manifest import (
    briefing_period_config,
)
from backend.plugins.models import (
    Package,
    PluginError,
    is_package_ready,
)
from backend.plugins.preferences import (
    host_preferences,
)
from backend.plugins.sdk import (
    BriefingRequest,
    BriefingSection,
)

logger = logging.getLogger(__name__)


def briefing_providers(period_type: str, *, packages) -> list[tuple[Package, dict]]:
    providers = []
    for package in packages.values():
        if not is_package_ready(package):
            continue
        period_cfg = briefing_period_config(package.manifest, period_type)
        if not period_cfg:
            continue
        prefs = host_preferences(package)["briefing"]
        if period_type == "daily" and not prefs.get("daily_enabled", True):
            continue
        if period_type == "weekly" and not prefs.get("weekly_enabled", True):
            continue
        providers.append((package, {**period_cfg, "display": prefs}))
    providers.sort(key=lambda pair: (pair[1]["priority"], pair[0].id))
    return providers


def _sanitize_briefing_section(
    package: Package, period_cfg: dict, raw: BriefingSection | dict
) -> dict | None:
    if isinstance(raw, BriefingSection):
        data = asdict(raw)
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        return None
    section_id = data.get("section_id")
    title = (
        data.get("title")
        or period_cfg.get("title")
        or package.manifest.get("name", package.id)
    )
    if not isinstance(section_id, str) or not section_id.strip():
        section_id = "default"
    if not isinstance(title, str) or not title.strip():
        return None
    status = data.get("status", "ok")
    if status not in ("ok", "empty", "stale", "error"):
        status = "ok"
    subtitle = str(data.get("subtitle") or "")[:160]
    summary = str(data.get("summary") or "")[:320]
    badge = data.get("badge")
    clean_badge = None
    if (
        isinstance(badge, dict)
        and isinstance(badge.get("label"), str)
        and badge["label"].strip()
    ):
        tone = badge.get("tone", "neutral")
        if tone not in ("ok", "warn", "danger", "neutral", "info"):
            tone = "neutral"
        clean_badge = {"label": badge["label"].strip()[:40], "tone": tone}
    metrics = []
    for m in (data.get("metrics") or [])[:4]:
        if (
            isinstance(m, dict)
            and isinstance(m.get("label"), str)
            and m.get("value") is not None
        ):
            tone = m.get("tone", "neutral")
            if tone not in ("ok", "warn", "danger", "neutral", "info"):
                tone = "neutral"
            item = {
                "label": m["label"].strip()[:32],
                "value": str(m["value"])[:40],
                "tone": tone,
            }
            if m.get("delta") is not None and str(m["delta"]).strip():
                item["delta"] = str(m["delta"]).strip()[:32]
            metrics.append(item)
    highlights = [
        str(h).strip()[:160]
        for h in (data.get("highlights") or [])[:3]
        if isinstance(h, str) and h.strip()
    ]
    alerts = []
    for a in (data.get("alerts") or [])[:3]:
        if isinstance(a, dict) and isinstance(a.get("text"), str) and a["text"].strip():
            tone = a.get("tone", "warn")
            if tone not in ("ok", "warn", "danger", "neutral", "info"):
                tone = "warn"
            alerts.append({"tone": tone, "text": a["text"].strip()[:180]})
    sparkline = None
    raw_spark = data.get("sparkline")
    if isinstance(raw_spark, dict) and isinstance(raw_spark.get("values"), list):
        vals = [
            float(v)
            for v in raw_spark["values"][:31]
            if isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(v)
        ]
        if vals:
            sparkline = {
                "label": str(raw_spark.get("label") or "")[:40],
                "values": vals,
                "unit": str(raw_spark.get("unit") or "")[:16],
            }
    detail_view = None
    raw_view = data.get("detail_view")
    if (
        isinstance(raw_view, dict)
        and isinstance(raw_view.get("view_id"), str)
        and raw_view["view_id"].strip()
    ):
        detail_view = {
            "view_id": raw_view["view_id"].strip()[:64],
            "params": raw_view.get("params")
            if isinstance(raw_view.get("params"), dict)
            else {},
            "label": str(raw_view.get("label") or "查看详细看板")[:40],
        }
    cleaned = {
        "plugin_id": package.id,
        "plugin_name": package.manifest.get("name", package.id),
        "icon": period_cfg.get("icon", ""),
        "section_id": section_id.strip()[:64],
        "title": title.strip()[:80],
        "subtitle": subtitle,
        "status": status,
        "badge": clean_badge,
        "summary": summary,
        "metrics": metrics,
        "highlights": highlights,
        "alerts": alerts,
        "sparkline": sparkline,
        "detail_view": detail_view,
        "ask_prompt": str(data.get("ask_prompt") or "")[:300],
        "data_as_of": str(data.get("data_as_of") or "")[:64],
        "priority": period_cfg.get("priority", 50),
        "display": {
            "density": period_cfg.get("display", {}).get("density", "detailed"),
            "show_metrics": period_cfg.get("display", {}).get("show_metrics", True),
            "show_highlights": period_cfg.get("display", {}).get(
                "show_highlights", True
            ),
            "show_alerts": period_cfg.get("display", {}).get("show_alerts", True),
            "show_sparkline": period_cfg.get("display", {}).get("show_sparkline", True),
        },
    }
    return secrets.redact_data(cleaned, package.secrets.values())


async def collect_briefing_sections(
    *,
    period_type: str,
    period_key: str,
    start_date: str,
    end_date: str,
    timezone_name: str = "UTC",
    force_refresh: bool = False,
    plugin_id: str | None = None,
    plugin_ids: set[str] | None = None,
    history_only: bool = False,
    base_date: str | None = None,
    briefing_providers,
    track_call,
    section_timeout,
) -> list[dict]:
    from datetime import date as Date
    from datetime import timedelta

    providers = briefing_providers(period_type)
    if plugin_id:
        providers = [(pkg, cfg) for pkg, cfg in providers if pkg.id == plugin_id]
    if plugin_ids is not None:
        providers = [(pkg, cfg) for pkg, cfg in providers if pkg.id in plugin_ids]
    if history_only:
        providers = [
            (pkg, cfg) for pkg, cfg in providers if cfg.get("supports_history", True)
        ]
    if not providers:
        return []

    async def run_one(package: Package, period_cfg: dict) -> dict | None:
        instance = package.instance
        if not instance:
            return None
        req_start, req_end = start_date, end_date
        if period_type == "daily" and base_date:
            offset = period_cfg.get("target_offset_days", -1)
            target = (
                Date.fromisoformat(base_date) + timedelta(days=offset)
            ).isoformat()
            req_start, req_end = target, target
        request = BriefingRequest(
            period_type=period_type,
            period_key=period_key,
            start_date=req_start,
            end_date=req_end,
            timezone=timezone_name,
            force_refresh=force_refresh,
        )
        task = asyncio.create_task(instance.build_briefing_section(request))
        with track_call(package, task):
            try:
                async with asyncio.timeout(section_timeout):
                    raw = await task
            except TimeoutError:
                logger.warning(
                    "插件 %s 简报构建超时（>%.1fs）", package.id, section_timeout
                )
                return None
            except Exception:
                logger.warning("插件 %s 简报构建异常", package.id, exc_info=True)
                return None
        if raw is None:
            return None
        sanitized = _sanitize_briefing_section(package, period_cfg, raw)
        if sanitized is None:
            return None
        return sanitized

    results = await asyncio.gather(
        *(run_one(pkg, cfg) for pkg, cfg in providers),
        return_exceptions=True,
    )
    sections = []
    for item in results:
        if isinstance(item, dict):
            sections.append(item)
    sections.sort(
        key=lambda s: (s.get("priority", 50), s["plugin_id"], s["section_id"])
    )
    return sections


def collect_briefing_sections_sync(
    *, loop, collect_briefing_sections, timeout, **kwargs
) -> list[dict]:
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        raise PluginError("简报同步收集必须在工作线程调用", 500)
    future = asyncio.run_coroutine_threadsafe(collect_briefing_sections(**kwargs), loop)
    return future.result(timeout=timeout + 5.0)
