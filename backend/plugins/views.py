"""Validation, sanitization, and serialization for Neko plugin views."""

from __future__ import annotations

import json
import re
from dataclasses import fields
from typing import Any

from backend.plugins import secrets
from backend.plugins.manifest import MAX_VIEW_HTML_BYTES, VIEW_MODES
from backend.plugins.sdk import VIEW_DECLARATIVE_BLOCKS, ViewPayload
from backend.plugins.stacked_bars import sanitize_stacked_bars

# Forbidden HTML tags that could override host CSP, base URL, or embed frames/objects.
_FORBIDDEN_TAG_RE = re.compile(
    r"<\s*(?:meta|base|iframe|frame|frameset|object|embed|applet|link)\b",
    re.IGNORECASE,
)
_MAX_BLOCKS = 12
_MAX_ITEMS = 60
_MAX_SERIES = 6
_MAX_POINTS = 180
_MAX_TABLE_ROWS = 80
_MAX_TABLE_COLS = 12
_VALID_TONES = frozenset({"ok", "warn", "danger", "neutral", "info"})


class ViewValidationError(ValueError):
    """Raised when a plugin returns an unsafe or malformed view payload."""


def _clip_str(value: Any, max_len: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


def _tone(value: Any) -> str:
    return value if isinstance(value, str) and value in _VALID_TONES else "neutral"


def _num(value: Any) -> float | None:
    if type(value) in (int, float):
        return float(value)
    return None


def _sanitize_block(raw: Any, extra_secrets: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("type") == "stacked_bars":
        chart = sanitize_stacked_bars(
            raw, redact=lambda value: secrets.redact(value, extra_secrets)
        )
        return {"type": "stacked_bars", **chart} if chart is not None else None
    raw = secrets.redact_data(raw, extra=extra_secrets)
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in VIEW_DECLARATIVE_BLOCKS:
        return None
    title = _clip_str(raw.get("title"), 80)
    subtitle = _clip_str(raw.get("subtitle"), 160)
    base: dict[str, Any] = {"type": kind}
    if title:
        base["title"] = title
    if subtitle:
        base["subtitle"] = subtitle

    if kind == "kpi_grid":
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            return None
        items = []
        for entry in raw_items[:_MAX_ITEMS]:
            if not isinstance(entry, dict):
                continue
            label = _clip_str(entry.get("label"), 60)
            val = entry.get("value")
            if not label or val is None:
                continue
            item: dict[str, Any] = {
                "label": label,
                "value": _clip_str(str(val), 48),
                "tone": _tone(entry.get("tone")),
            }
            unit = _clip_str(entry.get("unit"), 24)
            if unit:
                item["unit"] = unit
            delta = _clip_str(entry.get("delta"), 48)
            if delta:
                item["delta"] = delta
            spark = entry.get("sparkline")
            if isinstance(spark, list):
                nums = [_num(v) for v in spark[:48]]
                clean_nums = [v for v in nums if v is not None]
                if len(clean_nums) >= 2:
                    item["sparkline"] = clean_nums
            items.append(item)
        if not items:
            return None
        base["items"] = items
        cols = raw.get("columns")
        if type(cols) is int and 1 <= cols <= 4:
            base["columns"] = cols
        return base

    if kind == "bar_line_chart":
        labels = raw.get("labels")
        if not isinstance(labels, list) or not labels:
            return None
        clean_labels = [_clip_str(str(x), 32) for x in labels[:_MAX_POINTS]]
        raw_series = raw.get("series")
        if not isinstance(raw_series, list) or not raw_series:
            return None
        series = []
        for s in raw_series[:_MAX_SERIES]:
            if not isinstance(s, dict):
                continue
            s_name = _clip_str(s.get("name"), 48) or f"系列 {len(series) + 1}"
            s_kind = s.get("kind") if s.get("kind") in ("line", "bar", "area") else "line"
            raw_vals = s.get("values")
            if not isinstance(raw_vals, list):
                continue
            vals: list[float | None] = []
            for v in raw_vals[: len(clean_labels)]:
                vals.append(_num(v))
            if not any(v is not None for v in vals):
                continue
            entry = {"name": s_name, "kind": s_kind, "values": vals}
            unit = _clip_str(s.get("unit"), 24)
            if unit:
                entry["unit"] = unit
            color = _clip_str(s.get("tone"), 20)
            if color in _VALID_TONES:
                entry["tone"] = color
            series.append(entry)
        if not series:
            return None
        base["labels"] = clean_labels
        base["series"] = series
        unit = _clip_str(raw.get("unit"), 24)
        if unit:
            base["unit"] = unit
        band = raw.get("reference_band")
        if isinstance(band, dict):
            low = _num(band.get("min"))
            high = _num(band.get("max"))
            if low is not None and high is not None and high >= low:
                ref: dict[str, Any] = {"min": low, "max": high}
                b_label = _clip_str(band.get("label"), 40)
                if b_label:
                    ref["label"] = b_label
                base["reference_band"] = ref
        return base

    if kind == "stacked_bar":
        raw_segments = raw.get("segments")
        raw_rows = raw.get("rows")
        if isinstance(raw_rows, list) and raw_rows:
            rows = []
            for r in raw_rows[:24]:
                if not isinstance(r, dict):
                    continue
                r_label = _clip_str(r.get("label"), 48)
                segs = _sanitize_segments(r.get("segments"))
                if r_label and segs:
                    row_obj: dict[str, Any] = {"label": r_label, "segments": segs}
                    total_label = _clip_str(r.get("total_label"), 32)
                    if total_label:
                        row_obj["total_label"] = total_label
                    rows.append(row_obj)
            if not rows:
                return None
            base["rows"] = rows
            return base
        segs = _sanitize_segments(raw_segments)
        if not segs:
            return None
        base["segments"] = segs
        unit = _clip_str(raw.get("unit"), 24)
        if unit:
            base["unit"] = unit
        return base

    if kind == "heatmap_calendar":
        raw_cells = raw.get("cells")
        if not isinstance(raw_cells, list) or not raw_cells:
            return None
        cells = []
        for c in raw_cells[:_MAX_POINTS]:
            if not isinstance(c, dict):
                continue
            day = _clip_str(c.get("date") or c.get("label"), 24)
            val = _num(c.get("value"))
            if not day or val is None:
                continue
            cell: dict[str, Any] = {"date": day, "value": val}
            level = c.get("level")
            if type(level) is int and 0 <= level <= 4:
                cell["level"] = level
            note = _clip_str(c.get("note") or c.get("tooltip"), 80)
            if note:
                cell["note"] = note
            cells.append(cell)
        if not cells:
            return None
        base["cells"] = cells
        unit = _clip_str(raw.get("unit"), 24)
        if unit:
            base["unit"] = unit
        return base

    if kind == "alert_list":
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            return None
        items = []
        for a in raw_items[:20]:
            if not isinstance(a, dict):
                continue
            text = _clip_str(a.get("text") or a.get("message"), 240)
            if not text:
                continue
            entry = {
                "tone": _tone(a.get("tone") or a.get("severity") or "warn"),
                "text": text,
            }
            a_title = _clip_str(a.get("title"), 80)
            if a_title:
                entry["title"] = a_title
            suggestion = _clip_str(a.get("suggestion"), 200)
            if suggestion:
                entry["suggestion"] = suggestion
            items.append(entry)
        if not items:
            return None
        base["items"] = items
        return base

    if kind == "data_table":
        raw_cols = raw.get("columns")
        raw_rows = raw.get("rows")
        if not isinstance(raw_cols, list) or not raw_cols or not isinstance(raw_rows, list):
            return None
        cols = []
        for col in raw_cols[:_MAX_TABLE_COLS]:
            if isinstance(col, str) and col.strip():
                cols.append({"key": col.strip()[:40], "label": col.strip()[:48], "align": "left"})
            elif isinstance(col, dict):
                key = _clip_str(col.get("key"), 40)
                label = _clip_str(col.get("label") or key, 48)
                align = col.get("align") if col.get("align") in ("left", "right", "center") else "left"
                if key:
                    cols.append({"key": key, "label": label, "align": align})
        if not cols:
            return None
        rows = []
        for row in raw_rows[:_MAX_TABLE_ROWS]:
            if isinstance(row, dict):
                clean_row = {
                    c["key"]: _clip_str("" if row.get(c["key"]) is None else str(row.get(c["key"])), 120)
                    for c in cols
                }
                rows.append(clean_row)
            elif isinstance(row, list):
                clean_row = {
                    c["key"]: _clip_str("" if idx >= len(row) or row[idx] is None else str(row[idx]), 120)
                    for idx, c in enumerate(cols)
                }
                rows.append(clean_row)
        base["columns"] = cols
        base["rows"] = rows
        empty_text = _clip_str(raw.get("empty_text"), 120)
        if empty_text:
            base["empty_text"] = empty_text
        return base

    return None


def _sanitize_segments(raw_segments: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_segments, list):
        return []
    segments = []
    for seg in raw_segments[:12]:
        if not isinstance(seg, dict):
            continue
        label = _clip_str(seg.get("label"), 48)
        value = _num(seg.get("value"))
        if not label or value is None or value < 0:
            continue
        item: dict[str, Any] = {
            "label": label,
            "value": value,
            "tone": _tone(seg.get("tone")),
        }
        display = _clip_str(seg.get("display"), 32)
        if display:
            item["display"] = display
        segments.append(item)
    return segments


def validate_sandbox_html(html: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Enforce size limit, forbid CSP-bypass tags, and redact secrets."""
    if not isinstance(html, str):
        raise ViewValidationError("sandbox_html 视图必须返回字符串 html")
    redacted = secrets.redact(html, extra=extra_secrets)
    encoded = redacted.encode("utf-8")
    if len(encoded) > MAX_VIEW_HTML_BYTES:
        raise ViewValidationError(
            f"sandbox_html 内容超过 {MAX_VIEW_HTML_BYTES // 1024} KiB 上限"
        )
    if _FORBIDDEN_TAG_RE.search(redacted):
        raise ViewValidationError(
            "sandbox_html 禁止包含 <meta>、<base>、<iframe>、<object>、<embed> 或 <link> 标签"
        )
    return redacted


def view_link(link: Any) -> dict[str, str]:
    # Navigation is additionally scoped to the installed plugin's own route by the host UI.
    if isinstance(link, str) and re.fullmatch(r"#[a-z][a-z0-9-]{1,31}(?:/[a-zA-Z0-9_-]{1,96})?", link):
        return {"deep_link": link}
    return {}


def sanitize_view_payload(
    raw: ViewPayload | dict[str, Any],
    *,
    plugin_id: str,
    plugin_name: str = "",
    view_spec: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    extra_secrets: tuple[str, ...] = (),
    live_render: bool = True,
) -> dict[str, Any]:
    """Validate and normalize a ViewPayload (or dict) into a safe JSON dict."""
    if isinstance(raw, ViewPayload):
        data = {field.name: getattr(raw, field.name) for field in fields(raw)}
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        raise ViewValidationError("插件视图返回值必须为 ViewPayload 或字典")

    # Project blocks before recursively redacting their contents: new chart
    # fields are bounded and redacted individually, unknown fields never read.
    raw_blocks = None
    if isinstance(raw_spec := data.get("spec"), dict):
        spec_fields = dict(raw_spec)
        raw_blocks = spec_fields.pop("blocks", None)
        data["spec"] = spec_fields
    data = secrets.redact_data(data, extra=extra_secrets)

    view_id = _clip_str(data.get("view_id") or (view_spec or {}).get("id"), 48)
    if not view_id:
        raise ViewValidationError("视图缺少 view_id")
    title = _clip_str(data.get("title") or (view_spec or {}).get("title") or view_id, 80)
    subtitle = _clip_str(data.get("subtitle") or (view_spec or {}).get("description") or "", 180)
    mode = data.get("mode") or data.get("renderer") or (view_spec or {}).get("mode") or "declarative"
    if mode not in VIEW_MODES:
        raise ViewValidationError("不支持的视图渲染模式")

    status = data.get("status") if data.get("status") in ("ok", "empty", "error") else "ok"
    height_hint = data.get("height_hint", 320)
    if type(height_hint) is not int:
        height_hint = 320
    height_hint = max(120, min(900, height_hint))
    max_height = data.get("max_height", 720)
    if type(max_height) is not int:
        max_height = 720
    max_height = max(height_hint, min(960, max_height))

    spec_clean: dict[str, Any] | None = None
    html_clean = ""

    if mode == "declarative":
        raw_spec = data.get("spec")
        if isinstance(raw_spec, dict):
            if isinstance(raw_blocks, (list, tuple)):
                blocks = [
                    block for item in raw_blocks[:_MAX_BLOCKS]
                    if (block := _sanitize_block(item, extra_secrets)) is not None
                ]
            else:
                blocks = []
            spec_clean = {"blocks": blocks}
            empty_msg = _clip_str(raw_spec.get("empty_message"), 180)
            if empty_msg:
                spec_clean["empty_message"] = empty_msg
            disclaimer = _clip_str(raw_spec.get("disclaimer"), 240)
            if disclaimer:
                spec_clean["disclaimer"] = disclaimer
            if not blocks and status == "ok":
                status = "empty"
        else:
            spec_clean = {"blocks": []}
            if status == "ok":
                status = "empty"
    else:
        raw_html = data.get("html") or ""
        if raw_html.strip():
            html_clean = validate_sandbox_html(raw_html, extra_secrets=extra_secrets)
        elif status == "ok":
            status = "empty"

    interactive = data.get("interactive_params")
    if not isinstance(interactive, dict):
        interactive = {}
    else:
        try:
            interactive = json.loads(json.dumps(interactive, allow_nan=False))
        except (TypeError, ValueError):
            interactive = {}

    clean_params = {}
    if isinstance(params, dict):
        try:
            clean_params = json.loads(json.dumps(params, allow_nan=False))
        except (TypeError, ValueError):
            clean_params = {}

    return {
        "plugin_id": plugin_id,
        "plugin_name": _clip_str(plugin_name or plugin_id, 80),
        "view_id": view_id,
        "title": title,
        "subtitle": subtitle,
        "mode": mode,
        "status": status,
        "spec": spec_clean,
        "html": html_clean,
        "height_hint": height_hint,
        "max_height": max_height,
        "params": clean_params,
        "interactive_params": interactive,
        "as_of": _clip_str(data.get("as_of"), 48),
        "fallback_markdown": _clip_str(data.get("fallback_markdown"), 2000),
        "ask_prompt": _clip_str(data.get("ask_prompt"), 300),
        **view_link(data.get("deep_link")),
        "live_render": bool(live_render),
        "rendered": True,
    }


def make_deferred_view_card(
    *,
    plugin_id: str,
    plugin_name: str,
    view_spec: dict[str, Any],
    params: dict[str, Any] | None = None,
    fallback_markdown: str = "",
    ask_prompt: str = "",
) -> dict[str, Any]:
    """Create a lightweight placeholder card for live_render=False views."""
    clean_params = {}
    if isinstance(params, dict):
        try:
            clean_params = json.loads(json.dumps(params, allow_nan=False))
        except (TypeError, ValueError):
            clean_params = {}
    return {
        "plugin_id": plugin_id,
        "plugin_name": _clip_str(plugin_name or plugin_id, 80),
        "view_id": view_spec["id"],
        "title": _clip_str(view_spec.get("title") or view_spec["id"], 80),
        "subtitle": _clip_str(view_spec.get("description") or "", 180),
        "mode": view_spec.get("mode", "declarative"),
        "status": "ok",
        "spec": None,
        "html": "",
        "height_hint": 240,
        "max_height": 720,
        "params": clean_params,
        "interactive_params": {},
        "as_of": "",
        "fallback_markdown": _clip_str(fallback_markdown, 2000),
        "ask_prompt": _clip_str(ask_prompt, 300),
        "live_render": False,
        "rendered": False,
    }
