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
_HYDRATED_PATH: Path | None = None
_CACHED_MODELS: list[str] = []
_CACHED_EFFORTS: dict[str, tuple[str, ...]] = {}
_CACHED_META: dict[str, dict[str, Any]] = {}
_CACHED_CONTEXT_TIERS: tuple[str, ...] = CONTEXT_TIERS
_PROMPT_IMAGES: bool | None = None
_REVISION = 0


def revision() -> int:
    """Track catalog changes independently of provider notifications."""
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


def _load_disk_cache(path: Path) -> dict[str, Any]:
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


def _model_metadata(item: dict[str, Any], *, cached: bool = False) -> dict[str, Any]:
    fields = {"name": item.get("name"), "description": item.get("description")}
    if cached:
        fields.update(usage=item.get("usage"), price_category=item.get("price_category"))
    elif isinstance(extra := item.get("_meta"), dict):
        fields.update(usage=extra.get("copilotUsage"), price_category=extra.get("copilotPriceCategory"))
    meta: dict[str, Any] = {k: sanitize_peer_field(v) for k, v in fields.items() if isinstance(v, str)}
    vision = item.get("supports_vision") if cached else _vision_flag(item)
    if type(vision) is bool:
        meta["supports_vision"] = vision
    return meta


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _allowed_options(values: Any, allowed: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        v.strip() for v in _as_list(values) if isinstance(v, str) and v.strip() in allowed
    ))


def _hydrate_from_disk_locked() -> Path:
    global _HYDRATED_PATH, _CACHED_CONTEXT_TIERS, _PROMPT_IMAGES
    path = _cache_path()
    if path == _HYDRATED_PATH:
        return path
    disk = _load_disk_cache(path)
    _CACHED_MODELS[:] = list(dict.fromkeys(
        mid for value in _as_list(disk.get("models")) if (mid := _model_id(value))
    ))
    _CACHED_META.clear()
    if isinstance(meta := disk.get("meta"), dict):
        for mid in _CACHED_MODELS:
            if isinstance(item := meta.get(mid), dict):
                _CACHED_META[mid] = _model_metadata(item, cached=True)
    _CACHED_EFFORTS.clear()
    if isinstance(efforts := disk.get("efforts"), dict):
        for mid, values in efforts.items():
            if (mid == "*" or _model_id(mid)) and (valid := _allowed_options(values, ALL_REASONING_EFFORTS)):
                _CACHED_EFFORTS[mid] = valid
    _CACHED_CONTEXT_TIERS = _allowed_options(disk.get("context_tiers"), CONTEXT_TIERS) or CONTEXT_TIERS
    _PROMPT_IMAGES = None  # Only a live handshake can attest the connection's capabilities.
    _HYDRATED_PATH = path
    return path


def update_from_session(
    payload: dict[str, Any], *, prompt_images: bool | None = None, publish: bool = True,
) -> bool:
    """Optionally publish catalog changes and report whether the available model list changed."""
    global _PROMPT_IMAGES, _CACHED_CONTEXT_TIERS, _REVISION
    if not isinstance(payload, dict):
        return False
    meta_out: dict[str, dict[str, Any]] = {}
    models_block = payload.get("models")
    authoritative = isinstance(models_block, dict)
    available = models_block.get("availableModels") if authoritative else None
    for item in _as_list(available):
        if isinstance(item, dict) and (mid := _model_id(item.get("modelId"))):
            meta_out[mid] = _model_metadata(item)

    efforts_list: list[Any] = []
    tiers_list: list[Any] = []
    for opt in _as_list(payload.get("configOptions")):
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or "").strip()
        choices = _as_list(opt.get("options"))
        if oid == "model":
            for choice in choices:
                if not isinstance(choice, dict):
                    choice = {"value": choice}
                if not (mid := _model_id(choice.get("value"))):
                    continue
                if not authoritative:
                    meta_out.setdefault(mid, {}).update(_model_metadata(choice))
                elif mid in meta_out and (vision := _vision_flag(choice)) is not None:
                    meta_out[mid].setdefault("supports_vision", vision)
        elif oid in ("reasoning_effort", "reasoningEffort", "contextTier", "context_tier"):
            target = tiers_list if oid in ("contextTier", "context_tier") else efforts_list
            target.extend(choice.get("value") if isinstance(choice, dict) else choice for choice in choices)

    # Missing models (e.g. session/load) are not an explicit empty catalog.
    model_ids = list(meta_out)
    has_models = bool(model_ids) or available == []
    efforts_tuple = _allowed_options(efforts_list, ALL_REASONING_EFFORTS)
    tiers = _allowed_options(tiers_list, CONTEXT_TIERS)
    with _LOCK:
        path = _hydrate_from_disk_locked()
        if not authoritative:
            # Model options list the surviving IDs but only fill gaps in their metadata.
            for mid, fields in meta_out.items():
                fields.update(_CACHED_META.get(mid, {}))
        models_changed = has_models and model_ids != _CACHED_MODELS
        meta_changed = any(fields != _CACHED_META.get(mid, {}) for mid, fields in meta_out.items())
        prev_efforts = dict(_CACHED_EFFORTS)
        prev_tiers = _CACHED_CONTEXT_TIERS
        prev_images = _PROMPT_IMAGES
        if prompt_images is not None:
            _PROMPT_IMAGES = prompt_images
        if has_models:
            _CACHED_MODELS[:] = model_ids
            _CACHED_META.clear()
            _CACHED_META.update(meta_out)
        if efforts_tuple:
            _CACHED_EFFORTS["*"] = efforts_tuple
            if authoritative and (current_model := _model_id(models_block.get("currentModelId"))):
                _CACHED_EFFORTS[current_model] = efforts_tuple
        if tiers:
            _CACHED_CONTEXT_TIERS = tiers
        if has_models or efforts_tuple or tiers:
            _write_cache_locked(path)
        # The first handshake confirming an identical snapshot is not a catalog change.
        images_changed = prev_images != _PROMPT_IMAGES and (prev_images is not None or not has_models)
        changed = (
            models_changed or meta_changed or prev_efforts != _CACHED_EFFORTS
            or prev_tiers != _CACHED_CONTEXT_TIERS or images_changed
        )
        if changed:
            _REVISION += 1
    if changed and publish:
        events.publish("providers")
    return models_changed


def _write_cache_locked(cache_file: Path) -> None:
    snapshot = {
        "models": list(_CACHED_MODELS),
        "meta": dict(_CACHED_META),
        "efforts": {k: list(v) for k, v in _CACHED_EFFORTS.items()},
        "context_tiers": list(_CACHED_CONTEXT_TIERS),
    }
    try:
        fs_security.ensure_private_dir(cache_file.parent)
        fs_security.atomic_write_text(cache_file, json.dumps(snapshot, ensure_ascii=False), private=True)
    except (OSError, ValueError):
        pass


def choices() -> list[str]:
    settings = options()
    default = _model_id(settings.get("model") or config.COPILOT_DEFAULT_MODEL) or "auto"
    base = [mid for m in _as_list(settings.get("models")) if (mid := _model_id(m))]
    with _LOCK:
        _hydrate_from_disk_locked()
        if not base:
            base = list(_CACHED_MODELS or DEFAULT_MODELS)
    return list(dict.fromkeys([default, *base]))


def efforts(model: str) -> tuple[str, ...]:
    m = (model or "").strip().lower()
    with _LOCK:
        _hydrate_from_disk_locked()
        if m == "auto":
            return DEFAULT_REASONING_EFFORTS
        return _CACHED_EFFORTS.get(m) or _CACHED_EFFORTS.get("*") or DEFAULT_REASONING_EFFORTS


def context_tiers() -> tuple[str, ...]:
    with _LOCK:
        _hydrate_from_disk_locked()
        return _CACHED_CONTEXT_TIERS


def model_meta() -> dict[str, dict[str, Any]]:
    with _LOCK:
        _hydrate_from_disk_locked()
        return {mid: dict(meta) for mid, meta in _CACHED_META.items()}


def supports_vision(model: str = "") -> bool:
    mid = (model or "").strip()
    if mid in ("", "default"):
        mid = choices()[0]
    with _LOCK:
        _hydrate_from_disk_locked()
        if _PROMPT_IMAGES is False:
            return False
        vision = _CACHED_META.get(mid, {}).get("supports_vision")
        if mid == "auto":
            return _PROMPT_IMAGES is True and vision is not False
        return vision is True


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
