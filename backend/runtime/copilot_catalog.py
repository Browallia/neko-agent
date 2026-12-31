"""Model catalog, reasoning efforts, context tiers, and usage stats for native GitHub Copilot CLI."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from backend.core import config, events, fs_security
from backend.runtime.step_summary import sanitize_peer_field
from backend.safety.secret_detector import safe_identifier

DEFAULT_MODELS = ("auto",)
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

ALL_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

DEFAULT_REASONING_EFFORTS: tuple[str, ...] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

CONTEXT_TIERS: tuple[str, ...] = ("default", "long_context")

_LOCK = threading.Lock()
_CACHED_MODELS: list[str] = []
_CACHED_EFFORTS: dict[str, tuple[str, ...]] = {}
_CACHED_META: dict[str, dict[str, Any]] = {}
_CACHED_CONTEXT_TIERS: tuple[str, ...] = CONTEXT_TIERS
_PROMPT_IMAGES: bool | None = None
_REVISION = 0


def revision() -> int:
    """Let a late readiness result detect an existing notification without waiting on disk I/O."""
    return _REVISION


def _model_id(value: Any) -> str:
    mid = safe_identifier(value)
    return mid if _MODEL_ID.fullmatch(mid) else ""


def options() -> dict[str, Any]:
    runtimes = config.read_toml_config().get("runtimes")
    section = runtimes.get("copilot") if isinstance(runtimes, dict) else None
    return section if isinstance(section, dict) else {}


def auto_tier() -> str:
    env_tier = os.getenv("COPILOT_AUTO_TIER", "").strip()
    if env_tier:
        return env_tier
    val = options().get("auto_tier")
    return val.strip() if isinstance(val, str) else ""


def default_context_tier() -> str:
    env_tier = os.getenv("COPILOT_CONTEXT_TIER", "").strip()
    if env_tier in CONTEXT_TIERS:
        return env_tier
    val = options().get("context_tier")
    if isinstance(val, str) and val.strip() in CONTEXT_TIERS:
        return val.strip()
    return "default"


def _cache_path() -> Path:
    return config.resolve_copilot_home() / "catalog_cache.json"


def _usage_stats_path() -> Path:
    return config.resolve_copilot_home() / "usage_stats.json"


def _load_disk_cache() -> dict[str, Any]:
    path = _cache_path()
    try:
        if fs_security.is_symlink_or_reparse(path) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _vision_flag(item: dict[str, Any]) -> bool | None:
    meta = item.get("_meta")
    for source in (item, meta, meta.get("github.com/copilot") if isinstance(meta, dict) else None):
        if not isinstance(source, dict):
            continue
        caps = source.get("capabilities")
        for data in (source, caps, caps.get("supports") if isinstance(caps, dict) else None):
            if not isinstance(data, dict):
                continue
            for key in ("supports_vision", "supportsVision", "copilotSupportsVision", "vision"):
                if type(value := data.get(key)) is bool:
                    return value
            modalities = data.get("inputModalities", data.get("input_modalities"))
            if isinstance(modalities, list) and modalities and all(isinstance(m, str) for m in modalities):
                return "image" in modalities
    return None


def update_from_session(payload: dict[str, Any], *, prompt_images: bool | None = None) -> bool:
    """Publish catalog changes and report whether the available model list changed."""
    global _PROMPT_IMAGES, _CACHED_CONTEXT_TIERS, _REVISION
    if not isinstance(payload, dict):
        return False
    models_out: list[str] = []
    meta_out: dict[str, dict[str, Any]] = {}
    models_block = payload.get("models")
    if isinstance(models_block, dict):
        for item in models_block.get("availableModels") or ():
            if not isinstance(item, dict):
                continue
            mid = _model_id(item.get("modelId"))
            if not mid:
                continue
            models_out.append(mid)
            entry_meta: dict[str, Any] = {}
            if isinstance(item.get("name"), str):
                entry_meta["name"] = sanitize_peer_field(item["name"])
            if isinstance(item.get("description"), str):
                entry_meta["description"] = sanitize_peer_field(item["description"])
            raw_meta = item.get("_meta")
            if isinstance(raw_meta, dict):
                if isinstance(raw_meta.get("copilotUsage"), str):
                    entry_meta["usage"] = sanitize_peer_field(raw_meta["copilotUsage"])
                if isinstance(raw_meta.get("copilotPriceCategory"), str):
                    entry_meta["price_category"] = sanitize_peer_field(raw_meta["copilotPriceCategory"])
            if (vision := _vision_flag(item)) is not None:
                entry_meta["supports_vision"] = vision
            meta_out[mid] = entry_meta

    efforts_list: list[str] = []
    tiers_list: list[str] = []
    for opt in payload.get("configOptions") or ():
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or "").strip()
        if oid == "model":
            from_options = not models_out
            for choice in opt.get("options") or ():
                if isinstance(choice, dict) and isinstance(choice.get("value"), str):
                    mid = _model_id(choice["value"])
                    if from_options and mid:
                        models_out.append(mid)
                    if mid in models_out and (vision := _vision_flag(choice)) is not None:
                        meta_out.setdefault(mid, {}).setdefault("supports_vision", vision)
        elif oid in ("reasoning_effort", "reasoningEffort"):
            for choice in opt.get("options") or ():
                val = choice.get("value") if isinstance(choice, dict) else choice
                if isinstance(val, str) and val.strip() in ALL_REASONING_EFFORTS:
                    efforts_list.append(val.strip())
        elif oid in ("contextTier", "context_tier"):
            for choice in opt.get("options") or ():
                val = choice.get("value") if isinstance(choice, dict) else choice
                if isinstance(val, str) and val.strip() in CONTEXT_TIERS:
                    tiers_list.append(val.strip())

    # Missing models (e.g. session/load) are not an explicit empty catalog.
    has_models = bool(models_out) or (isinstance(models_block, dict) and models_block.get("availableModels") == [])
    with _LOCK:
        prev_models = list(_CACHED_MODELS)
        prev_efforts = dict(_CACHED_EFFORTS)
        prev_meta = dict(_CACHED_META)
        prev_tiers = _CACHED_CONTEXT_TIERS
        prev_images = _PROMPT_IMAGES
        if prompt_images is not None:
            _PROMPT_IMAGES = prompt_images
        if has_models:
            _CACHED_MODELS[:] = list(dict.fromkeys(models_out))
            _CACHED_META.clear()
            _CACHED_META.update(meta_out)
        if efforts_list:
            efforts_tuple = tuple(dict.fromkeys(efforts_list))
            _CACHED_EFFORTS["*"] = efforts_tuple
            current_model = ""
            if isinstance(models_block, dict):
                current_model = _model_id(models_block.get("currentModelId"))
            if current_model:
                _CACHED_EFFORTS[current_model] = efforts_tuple
        if tiers_list:
            _CACHED_CONTEXT_TIERS = tuple(dict.fromkeys(tiers_list))
        if has_models or efforts_list or tiers_list:
            _write_cache_locked()
        models_changed = prev_models != _CACHED_MODELS
        changed = (
            models_changed or prev_efforts != _CACHED_EFFORTS or prev_meta != _CACHED_META
            or prev_tiers != _CACHED_CONTEXT_TIERS or prev_images != _PROMPT_IMAGES
        )
        if changed:
            _REVISION += 1
    if changed:
        events.publish("providers")
    return models_changed


def _write_cache_locked() -> None:
    snapshot = {
        "models": list(_CACHED_MODELS),
        "meta": dict(_CACHED_META),
        "efforts": {k: list(v) for k, v in _CACHED_EFFORTS.items()},
        "context_tiers": list(_CACHED_CONTEXT_TIERS),
    }
    try:
        cache_file = _cache_path()
        fs_security.ensure_private_dir(cache_file.parent)
        fs_security.atomic_write_text(cache_file, json.dumps(snapshot, ensure_ascii=False), private=True)
    except (OSError, ValueError):
        pass


def choices() -> list[str]:
    settings = options()
    default = _model_id(settings.get("model") or config.COPILOT_DEFAULT_MODEL) or "auto"
    configured = settings.get("models")
    base = [mid for m in configured if (mid := _model_id(m))] if isinstance(configured, list) else []
    if not base:
        with _LOCK:
            cached = list(_CACHED_MODELS)
        if not cached:
            disk = _load_disk_cache()
            disk_models = disk.get("models")
            if isinstance(disk_models, list):
                cached = [mid for m in disk_models if (mid := _model_id(m))]
                with _LOCK:
                    if cached and not _CACHED_MODELS:
                        _CACHED_MODELS[:] = cached
        base = cached or list(DEFAULT_MODELS)
    return list(dict.fromkeys([default, *base]))


def efforts(model: str) -> tuple[str, ...]:
    m = (model or "").strip().lower()
    if m == "auto":
        return DEFAULT_REASONING_EFFORTS
    with _LOCK:
        if m in _CACHED_EFFORTS:
            return _CACHED_EFFORTS[m]
        if "*" in _CACHED_EFFORTS:
            return _CACHED_EFFORTS["*"]
    disk = _load_disk_cache()
    disk_efforts = disk.get("efforts")
    if isinstance(disk_efforts, dict):
        selected = disk_efforts.get(m) or disk_efforts.get("*")
        if isinstance(selected, list) and selected:
            return tuple(str(x) for x in selected if str(x) in ALL_REASONING_EFFORTS)
    return DEFAULT_REASONING_EFFORTS


def context_tiers() -> tuple[str, ...]:
    with _LOCK:
        return _CACHED_CONTEXT_TIERS


def model_meta() -> dict[str, dict[str, Any]]:
    with _LOCK:
        if _CACHED_META:
            return dict(_CACHED_META)
    disk = _load_disk_cache()
    raw = disk.get("meta")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if _model_id(k) and isinstance(v, dict)}


def supports_vision(model: str = "") -> bool:
    mid = (model or "").strip()
    if mid in ("", "default"):
        mid = choices()[0]
    with _LOCK:
        if _PROMPT_IMAGES is False:
            return False
        if mid == "auto":
            return _PROMPT_IMAGES is True and _vision_flag(_CACHED_META.get(mid, {})) is not False
    entry = model_meta().get(mid)
    return isinstance(entry, dict) and _vision_flag(entry) is True


def record_usage_sample(sample: dict[str, Any]) -> None:
    """Accumulate local Copilot token and AI Credit / Premium Request statistics."""
    if not isinstance(sample, dict) or not sample:
        return
    path = _usage_stats_path()
    with _LOCK:
        current: dict[str, Any] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
            "premium_requests": 0.0,
            "ai_credits": 0.0,
            "turns": 0,
        }
        try:
            if not fs_security.is_symlink_or_reparse(path) and path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current.update(loaded)
        except (OSError, ValueError):
            pass

        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens"):
            val = sample.get(key)
            if isinstance(val, int) and val > 0:
                current[key] = int(current.get(key, 0)) + val
        for key in ("premium_requests", "ai_credits"):
            val = sample.get(key)
            if isinstance(val, (int, float)) and val > 0:
                current[key] = round(float(current.get(key, 0.0)) + float(val), 4)
        current["turns"] = int(current.get("turns", 0)) + 1
        if model := _model_id(sample.get("model")):
            current["last_model"] = model

        try:
            fs_security.ensure_private_dir(path.parent)
            fs_security.atomic_write_text(
                path, json.dumps(current, ensure_ascii=False), private=True
            )
        except (OSError, ValueError):
            pass


def read_usage_stats() -> dict[str, Any]:
    path = _usage_stats_path()
    try:
        if not fs_security.is_symlink_or_reparse(path) and path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
    except (OSError, ValueError):
        pass
    return {}
