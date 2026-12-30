"""Model catalog, reasoning efforts, context tiers, and usage stats for native GitHub Copilot CLI."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from backend.core import config, fs_security
from backend.safety.secret_detector import redact_secrets

DEFAULT_MODELS: tuple[str, ...] = (
    "auto",
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-5.3-codex",
    "gemini-4-neon",
    "gemini-4-carbon",
    "grok-4.7",
    "mai-code-2",
)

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


def update_from_session(payload: dict[str, Any], *, prompt_images: bool | None = None) -> None:
    """Persist live model catalog and config options discovered from ACP session/new."""
    if not isinstance(payload, dict):
        return
    models_out: list[str] = []
    meta_out: dict[str, dict[str, Any]] = {}
    models_block = payload.get("models")
    if isinstance(models_block, dict):
        for item in models_block.get("availableModels") or ():
            if not isinstance(item, dict):
                continue
            mid = str(item.get("modelId") or "").strip()
            if not mid:
                continue
            models_out.append(mid)
            entry_meta: dict[str, Any] = {}
            if isinstance(item.get("name"), str):
                entry_meta["name"] = redact_secrets(item["name"], "[已隐藏]")
            if isinstance(item.get("description"), str):
                entry_meta["description"] = redact_secrets(item["description"], "[已隐藏]")
            raw_meta = item.get("_meta")
            if isinstance(raw_meta, dict):
                if isinstance(raw_meta.get("copilotUsage"), str):
                    entry_meta["usage"] = redact_secrets(raw_meta["copilotUsage"], "[已隐藏]")
                if isinstance(raw_meta.get("copilotPriceCategory"), str):
                    entry_meta["price_category"] = redact_secrets(
                        raw_meta["copilotPriceCategory"], "[已隐藏]"
                    )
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
                    mid = choice["value"].strip()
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

    if not models_out and not efforts_list and not tiers_list:
        return
    if prompt_images is False:
        for mid in models_out:
            meta_out.setdefault(mid, {})["supports_vision"] = False

    with _LOCK:
        if models_out:
            _CACHED_MODELS[:] = list(dict.fromkeys(models_out))
            _CACHED_META.update(meta_out)
        if efforts_list:
            efforts_tuple = tuple(dict.fromkeys(efforts_list))
            _CACHED_EFFORTS["*"] = efforts_tuple
            current_model = ""
            if isinstance(models_block, dict) and isinstance(models_block.get("currentModelId"), str):
                current_model = models_block["currentModelId"].strip()
            if current_model:
                _CACHED_EFFORTS[current_model] = efforts_tuple
        if tiers_list:
            global _CACHED_CONTEXT_TIERS
            _CACHED_CONTEXT_TIERS = tuple(dict.fromkeys(tiers_list))
        snapshot = {
            "models": list(_CACHED_MODELS),
            "meta": dict(_CACHED_META),
            "efforts": {k: list(v) for k, v in _CACHED_EFFORTS.items()},
            "context_tiers": list(_CACHED_CONTEXT_TIERS),
        }

    try:
        cache_file = _cache_path()
        fs_security.ensure_private_dir(cache_file.parent)
        fs_security.atomic_write_text(
            cache_file, json.dumps(snapshot, ensure_ascii=False), private=True
        )
    except (OSError, ValueError):
        pass


def choices() -> list[str]:
    settings = options()
    default = str(settings.get("model") or config.COPILOT_DEFAULT_MODEL or "auto").strip()
    configured = settings.get("models")
    if isinstance(configured, list) and any(isinstance(m, str) and m.strip() for m in configured):
        base = [m.strip() for m in configured if isinstance(m, str) and m.strip()]
    else:
        with _LOCK:
            cached = list(_CACHED_MODELS)
        if not cached:
            disk = _load_disk_cache()
            disk_models = disk.get("models")
            if isinstance(disk_models, list):
                cached = [m.strip() for m in disk_models if isinstance(m, str) and m.strip()]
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
    if "carbon" in m:
        return ("low", "medium", "high")
    if "5.3-codex" in m or "neon" in m or "hydrogen" in m or "grok" in m:
        return ("low", "medium", "high", "xhigh")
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
    return dict(raw) if isinstance(raw, dict) else {}


def supports_vision(model: str = "") -> bool:
    mid = (model or "").strip()
    if mid in ("", "default"):
        mid = choices()[0]
    entry = model_meta().get(mid)
    if isinstance(entry, dict) and (flag := _vision_flag(entry)) is not None:
        return flag
    # Older ACP catalogs only list models. The live handshake still has the final veto.
    return mid in DEFAULT_MODELS or mid in choices()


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
        if isinstance(sample.get("model"), str) and sample["model"]:
            current["last_model"] = sample["model"]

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
