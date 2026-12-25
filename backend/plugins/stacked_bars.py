"""Shared, bounded projection for briefing and declarative stacked columns."""

import re
from collections.abc import Callable
from datetime import date
from typing import Any

from backend.plugins.sdk import STACKED_BARS_TONE_SLOTS

_MAX_COLUMNS = 31
_MAX_VALUE = 10**12
_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+")
_BADGE_TONES = ("ok", "warn", "danger", "neutral", "info")


class _InvalidChart(ValueError):
    pass


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _InvalidChart
    return value


def _list(value: Any, limit: int, *, minimum: int = 0) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= limit:
        raise _InvalidChart
    return value


def _number(value: Any) -> float:
    # Bound before converting to float (plugins can return arbitrarily large ints).
    if type(value) not in (int, float) or not 0 <= value <= _MAX_VALUE:
        raise _InvalidChart
    return float(value)


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise _InvalidChart
    return value


def _date(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def sanitize_stacked_bars(
    raw: dict[str, Any], *, redact: Callable[[str], str]
) -> dict[str, Any] | None:
    """Reject malformed charts atomically; never shift columns or detach segments."""

    def text(value: Any, limit: int, *, required: bool = True) -> str:
        if not isinstance(value, str) or len(value) > 4096:
            raise _InvalidChart
        clean = _CONTROLS.sub(" ", redact(value)).strip()[:limit]
        if required and not clean:
            raise _InvalidChart
        return clean

    def texts(source, limits):
        fields = {}
        for key, limit in limits.items():
            if key in source and (value := text(source[key], limit, required=False)):
                fields[key] = value
        return fields

    def reference(value):
        ref = _object(value)
        return {"value": _number(ref.get("value")), **texts(ref, {"label": 40})}

    def detail(value, keys):
        source = _object(value)
        clean = texts(source, {"summary": 240})
        if "meta" in source:
            meta = []
            for entry in _list(source["meta"], 8):
                if isinstance(entry, str):
                    meta.append(text(entry, 120))
                else:
                    pair = _object(entry)
                    meta.append(
                        {
                            "label": text(pair.get("label"), 32),
                            "value": text(pair.get("value"), 80),
                        }
                    )
            clean["meta"] = meta
        if "breakdown" in source:
            breakdown = []
            seen = set()
            for entry in _list(source["breakdown"], len(keys)):
                row = _object(entry)
                key = row.get("key")
                if not isinstance(key, str) or key not in keys or key in seen:
                    raise _InvalidChart
                breakdown.append(
                    {
                        "key": key,
                        **texts(
                            row,
                            {
                                "value_display": 32,
                                "share_display": 32,
                                "note": 80,
                            },
                        ),
                    }
                )
                seen.add(key)
            clean["breakdown"] = breakdown
        return clean

    try:
        series = []
        keys = []
        for value in _list(raw.get("series", raw.get("segments")), 6, minimum=1):
            row = _object(value)
            key = row.get("key")
            if (
                not isinstance(key, str)
                or not _KEY.fullmatch(key)
                or key in keys
                or redact(key) != key
            ):
                raise _InvalidChart
            entry = {"key": key, "label": text(row.get("label"), 48)}
            slot = row.get("tone_slot", row.get("tone", row.get("color_token")))
            if any(field in row for field in ("tone_slot", "tone", "color_token")):
                if not isinstance(slot, str) or slot not in STACKED_BARS_TONE_SLOTS:
                    raise _InvalidChart
                entry["tone_slot"] = slot
            if "optional" in row:
                entry["optional"] = _boolean(row["optional"])
            series.append(entry)
            keys.append(key)

        items = []
        for value in _list(raw.get("items"), _MAX_COLUMNS, minimum=1):
            row = _object(value)
            values = row.get("segments")
            if isinstance(values, list) and len(values) == len(keys):
                segments = {k: _number(v) for k, v in zip(keys, values, strict=True)}
            elif isinstance(values, dict) and 0 < len(values) <= len(keys):
                if any(k not in keys for k in values):
                    raise _InvalidChart
                segments = {k: _number(values.get(k, 0)) for k in keys}
            else:
                raise _InvalidChart
            item = {
                "total": _number(row.get("total")),
                "segments": segments,
                **texts(row, {"label": 48, "sublabel": 48, "total_display": 32}),
            }
            if "date" in row:
                day = row["date"]
                if not _date(day) or redact(day) != day:
                    raise _InvalidChart
                item["date"] = day
            if "date" not in item and "label" not in item:
                raise _InvalidChart
            if "detail" in row:
                item["detail"] = detail(row["detail"], keys)
            if "badge" in row:
                badge = _object(row["badge"])
                tone = badge.get("tone", "neutral")
                if not isinstance(tone, str) or tone not in _BADGE_TONES:
                    raise _InvalidChart
                item["badge"] = {"label": text(badge.get("label"), 40), "tone": tone}
            items.append(item)

        clean = {
            "series": series,
            "items": items,
            **texts(
                raw,
                {
                    "label": 80,
                    "unit": 16,
                    "summary_line": 160,
                },
            ),
        }
        if "target" in raw or "reference_line" in raw:
            clean["target"] = reference(raw.get("target", raw.get("reference_line")))
        if "average" in raw:
            clean["average"] = reference(raw["average"])
        for key in ("show_average", "interactive"):
            if key in raw:
                clean[key] = _boolean(raw[key])
        if "toggle_optional_series" in raw:
            toggle = _object(raw["toggle_optional_series"])
            key = toggle.get("key")
            if not isinstance(key, str) or not any(
                s["key"] == key and s.get("optional") for s in series
            ):
                raise _InvalidChart
            clean["toggle_optional_series"] = {
                "key": key,
                "label": text(toggle.get("label"), 48),
                "default_visible": _boolean(toggle.get("default_visible", True)),
            }
        if (
            raw.get("type") == "stacked_bars"
        ):  # Declarative block heading, separate from the chart label.
            clean.update(texts(raw, {"title": 80, "subtitle": 160}))
        return clean
    except _InvalidChart:
        return None
