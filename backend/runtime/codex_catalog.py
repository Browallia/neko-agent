"""Model catalog metadata and reasoning effort capabilities."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from threading import Lock
from time import monotonic

from backend.core import config
from backend.runtime import codex_deepseek
from backend.runtime.provider_registry import registry as runtime_registry

# Conservative cold start for installations with no local model metadata.
_FALLBACK: dict[str, tuple[str, ...]] = {}
_SLUG_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}")
_EFFORT_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")

_lock = Lock()
_cache = {}


def _read_codex_toml(codex_home: Path) -> dict:
    cfg = codex_home / "config.toml"
    try:
        stat = cfg.stat()
    except OSError:
        return {}
    return _parse_codex_toml(cfg, _file_stamp(stat))


@lru_cache(maxsize=8)
def _parse_codex_toml(cfg: Path, stamp: tuple[int, ...]) -> dict:
    try:
        data = tomllib.loads(cfg.read_text(encoding="utf8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _file_stamp(stat) -> tuple[int, ...]:
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


@lru_cache(maxsize=8)
def _web_capabilities(path: Path, stamp: tuple[int, ...]) -> dict[str, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        return {
            entry["slug"]: entry["supports_web_search"]
            for entry in data.get("models", [])
            if isinstance(entry, dict)
            and isinstance(entry.get("slug"), str)
            and type(entry.get("supports_web_search")) is bool
        }
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return {}


def valid_input_modalities(value: object) -> list[str] | None:
    if isinstance(value, list) and value and all(
        isinstance(item, str) and item in {"text", "image", "audio"} for item in value
    ):
        return list(dict.fromkeys(value))
    return None


@lru_cache(maxsize=8)
def _vision_capabilities(path: Path, stamp: tuple[int, ...]) -> dict[str, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        return {
            entry["slug"]: "image" in modalities
            for entry in data.get("models", [])
            if isinstance(entry, dict)
            and isinstance(entry.get("slug"), str)
            and (modalities := valid_input_modalities(entry.get("input_modalities"))) is not None
        }
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return {}


def _model_capability(codex_home: Path, settings: dict, model: str, load) -> bool | None:
    override = settings.get("model_catalog_json")
    override = override.strip() if isinstance(override, str) else ""
    if override:
        try:
            path = Path(override).expanduser()
            stat = path.stat()
        except (OSError, ValueError, RuntimeError):
            pass
        else:
            if S_ISREG(stat.st_mode):
                return load(path, _file_stamp(stat)).get(model)

    path = codex_home / "models_cache.json"
    try:
        stat = path.stat()
        if S_ISREG(stat.st_mode):
            return load(path, _file_stamp(stat)).get(model)
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def supports_web_search(codex_home: Path, settings: dict, model: str) -> bool | None:
    return _model_capability(codex_home, settings, model, _web_capabilities)


def supports_vision(codex_home: Path, settings: dict, model: str) -> bool | None:
    return _model_capability(codex_home, settings, model, _vision_capabilities)


def _parse(data: dict, channels: dict | None = None, name: str = "") -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    suffix = name.removeprefix("codex-")
    provider_label = suffix[:1].upper() + suffix[1:] if suffix and suffix != name else name
    for entry in data.get("models", []):
        if not isinstance(entry, dict):
            continue
        if entry.get("visibility") != "list":
            continue
        slug = entry.get("slug")
        if (
            not isinstance(slug, str)
            or not _SLUG_RE.fullmatch(slug)
            or slug.startswith("deepseek")
            or slug == "default"
        ):
            continue
        if channels is not None:
            source = entry.get("api_source")
            label = source.get("label") if isinstance(source, dict) else None
            if isinstance(label, str) and label.strip():
                channels[slug] = {
                    "channel": label.strip()[:40],
                    "kind": "api",
                    "base_model": str(source.get("model") or "").strip(),
                }
            else:
                channels[slug] = {
                    "channel": provider_label,
                    "kind": "provider",
                }
        levels = (
            item.get("effort", "")
            for item in entry.get("supported_reasoning_levels", [])
            if isinstance(item, dict)
        )
        result[slug] = tuple(
            dict.fromkeys(
                level
                for level in levels
                if isinstance(level, str) and _EFFORT_RE.fullmatch(level)
            )
        )
    return result


def _catalog_sources(codex_home: Path) -> tuple[Path | None, str, str]:
    toml_data = _read_codex_toml(codex_home)
    configured_model = (
        toml_data.get("model", "").strip()
        if isinstance(toml_data.get("model"), str)
        else ""
    )
    configured_effort = (
        toml_data.get("model_reasoning_effort", "").strip()
        if isinstance(toml_data.get("model_reasoning_effort"), str)
        else ""
    )
    candidates: list[Path] = []
    cache_path = codex_home / "models_cache.json"
    if cache_path.is_file():
        candidates.append(cache_path)
    catalog_raw = toml_data.get("model_catalog_json")
    if isinstance(catalog_raw, str) and catalog_raw.strip():
        cat_path = Path(catalog_raw.strip()).expanduser()
        if cat_path.is_file():
            candidates.append(cat_path)
    return (candidates[0] if candidates else None), configured_model, configured_effort


@lru_cache(maxsize=8)
def _custom_models(path: Path, stamp: tuple[int, ...], name: str):
    channels = {}
    models = _parse(json.loads(path.read_text(encoding="utf8")), channels, name)
    return models, channels


def _provider_catalog(provider: dict):
    try:
        path = Path(provider["model_catalog_json"])
        info = path.stat()
        if S_ISREG(info.st_mode):
            return _custom_models(path, _file_stamp(info), provider["name"])
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
        pass
    return {}, {}


def provider_models(provider: dict) -> dict[str, tuple[str, ...]]:
    return _provider_catalog(provider)[0]


def _selection_catalog(provider):
    """Keep the plugin/CLI catalog raw. Only Neko selections carry the channel."""
    if not provider:
        return {}, {}
    models, channels = _provider_catalog(provider)
    if not provider.get("separate_models"):
        return models, channels
    prefix = f"provider/{provider['name']}/"
    return (
        {prefix + key: levels for key, levels in models.items()},
        {prefix + key: {**info, "base_model": info.get("base_model") or key}
         for key, info in channels.items()},
    )


def upstream_model(model: str, provider: dict | None) -> str:
    if not model.startswith("provider/"):
        return model
    if provider and provider.get("separate_models"):
        prefix = f"provider/{provider['name']}/"
        if model.startswith(prefix) and model[len(prefix):] in provider_models(provider):
            return model[len(prefix):]
    raise ValueError("所选模型来源已不可用，请重新选择模型")


def channel_meta() -> dict[str, dict[str, str]]:
    channels = {key: {"channel": "原生", "kind": "native"} for key in _native_visible()}
    provider = config.codex_provider()
    if provider:
        channels.update(_selection_catalog(provider)[1])
    for key in codex_deepseek.MODELS:
        channels[key] = {"channel": "DeepSeek", "kind": "deepseek"}
    return channels


def resolve_default(model: str) -> str:
    effective = (model or "").strip()
    if effective == "default":
        _, configured_model, _ = _catalog_sources(config.resolve_codex_home())
        effective = configured_model or config.CODEX_DEFAULT_MODEL or "default"
    return effective


def provider_for(model: str) -> dict | None:
    provider = config.codex_provider()
    if not provider:
        return None
    effective = resolve_default(model)
    return provider if effective and effective in _selection_catalog(provider)[0] else None


def visible(codex_home: Path | None = None) -> dict[str, tuple[str, ...]]:
    if codex_home is not None:
        return _native_visible(codex_home)
    models = _native_visible()
    provider = config.codex_provider()
    return {**models, **_selection_catalog(provider)[0]} if provider else models


def _native_visible(codex_home: Path | None = None) -> dict[str, tuple[str, ...]]:
    codex_home = codex_home or config.resolve_codex_home()
    path, configured_model, configured_effort = _catalog_sources(codex_home)
    cache_key = (codex_home, path, configured_model, configured_effort)
    with _lock:
        _stamp, _last_good = _cache.get(cache_key, (None, _FALLBACK))
        try:
            models: dict[str, tuple[str, ...]] = {}
            if path is not None:
                stat = path.stat()
                stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                if stamp == _stamp and _last_good:
                    return _last_good
                models = _parse(json.loads(path.read_text(encoding="utf8")))
                _stamp = stamp
            if (
                configured_model
                and _SLUG_RE.fullmatch(configured_model)
                and configured_model != "default"
                and configured_model not in models
            ):
                base_levels: tuple[str, ...] = ("low", "medium", "high")
                if configured_effort and _EFFORT_RE.fullmatch(configured_effort):
                    base_levels = tuple(dict.fromkeys((*base_levels, configured_effort)))
                models = {configured_model: base_levels, **models}
            elif configured_model and configured_model in models:
                models = {configured_model: models[configured_model], **models}
            if models:
                _last_good = models
                _cache[cache_key] = _stamp, models
                if len(_cache) > 64:
                    _cache.pop(next(iter(_cache)))
        except (
            OSError,
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
            RecursionError,
        ):
            pass
        return _last_good


def choices() -> dict[str, tuple[str, ...]]:
    if not config.CODEX_BIN:
        return {}
    native = _native_visible()
    provider = config.codex_provider()
    custom, channels = _selection_catalog(provider)
    # Display order must not change the CLI default's effort capabilities.
    default_levels = next(iter({**native, **custom}.values()), ())
    models = {"default": default_levels}
    external: dict[str, dict] = {}
    for key, levels in custom.items():
        info = channels[key]
        if info["kind"] == "api":
            external.setdefault(info["channel"], {})[key] = levels
        else:
            models[key] = levels
    models.update((k, v) for k, v in native.items() if k not in custom)
    if config.DEEPSEEK_API_KEY:
        models.update(dict.fromkeys(codex_deepseek.MODELS, ()))
    for group in external.values():
        models.update(group)
    preferred = config.CODEX_DEFAULT_MODEL
    if preferred in models:
        return {preferred: models[preferred], **models}
    return models


EFFORT_LADDER: tuple[str, ...] = ("ultra", "max", "xhigh", "high", "medium", "low")
_CLAUDE_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_AGY_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_EFFORT_PROBE_RETRY_SECONDS = 30
_effort_cache_lock = Lock()
_MODEL_EMBEDDED_EFFORT_RE = re.compile(
    r"(?:[-:](?:none|minimal|low|medium|high|xhigh|max|ultra))$", re.IGNORECASE
)
_SEMANTIC_DEFAULT_EFFORT: dict[str, tuple[str, ...]] = {
    "simple": ("low", "medium"),
    "execute": ("medium", "low"),
    "code": ("medium", "low"),
    "review": ("high", "xhigh", "medium"),
    "research": ("medium", "high"),
    "design": ("xhigh", "high", "medium"),
    "complex": ("xhigh", "high", "medium"),
}


def align_effort(requested: str, supported_levels: tuple[str, ...] | list[str]) -> str:
    """Gracefully align a requested effort level to the highest compatible supported level.

    Follows ladder: ultra -> max -> xhigh -> high -> medium -> low.
    Returns "" silently when no compatible level is supported (never raises).
    """
    req = (requested or "").strip().lower()
    if not req or not supported_levels:
        return ""
    norm_map: dict[str, str] = {}
    for lvl in supported_levels:
        if isinstance(lvl, str) and lvl.strip():
            key = lvl.strip().lower()
            norm_map.setdefault(key, lvl.strip())
    if not norm_map:
        return ""
    if req in norm_map:
        return norm_map[req]
    if req in EFFORT_LADDER:
        start = EFFORT_LADDER.index(req)
        # Step downward along the ladder first (graceful degradation).
        for cand in EFFORT_LADDER[start + 1 :]:
            if cand in norm_map:
                return norm_map[cand]
        # If target only exposes higher levels than requested (rare), step upward minimally.
        for cand in reversed(EFFORT_LADDER[:start]):
            if cand in norm_map:
                return norm_map[cand]
    return ""


@dataclass
class _EffortProbe:
    lock: Lock = field(default_factory=Lock)
    signature: tuple[int, ...] | None = None
    levels: tuple[str, ...] = ()
    retry_at: float = 0


@lru_cache(maxsize=8)
def _effort_probe(binary: str, defaults: tuple[str, ...]) -> _EffortProbe:
    return _EffortProbe()


def _read_effort_levels(binary: str, defaults: tuple[str, ...]) -> tuple[str, ...]:
    result = subprocess.run(
        [binary, "--help"], capture_output=True, text=True, errors="replace",
        timeout=2, check=True,
    )
    help_text = (result.stdout or "") + "\n" + (result.stderr or "")
    option = re.search(
        r"(?m)^\s*(?:-[A-Za-z],\s*)?--effort(?=[\s=]|$)([^\n]*(?:\n[ \t]+(?![ \t]*-)[^\n]+)*)",
        help_text,
    )
    if not option:
        return ()
    for contents in re.findall(r"\(([^()]*)\)|\[([^\[\]]*)\]", option[1]):
        values = set(re.split(r"[\s,|]+", ("".join(contents)).strip().lower()))
        if values.intersection(defaults):
            return tuple(level for level in defaults if level in values)
    return defaults


def _probe_effort_levels(binary: str, defaults: tuple[str, ...]) -> tuple[str, ...]:
    if not binary:
        return ()
    binary = shutil.which(binary) or binary
    # Serialize entry creation, then coalesce probes for this binary without locking other CLIs.
    with _effort_cache_lock:
        probe = _effort_probe(binary, defaults)
    with probe.lock:
        try:
            stat = Path(binary).stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        except OSError:
            signature = None
        if signature == probe.signature and monotonic() < probe.retry_at:
            return probe.levels
        try:
            probe.levels = _read_effort_levels(binary, defaults)
            probe.retry_at = float("inf")
        except (OSError, subprocess.SubprocessError):
            probe.levels = ()
            probe.retry_at = monotonic() + _EFFORT_PROBE_RETRY_SECONDS
        probe.signature = signature
        return probe.levels


def cli_effort_levels(provider: str) -> tuple[str, ...]:
    if provider == "claude":
        return _probe_effort_levels(config.CLAUDE_BIN, _CLAUDE_EFFORT_LEVELS)
    if provider == "agy":
        return _probe_effort_levels(config.AGY_BIN, _AGY_EFFORT_LEVELS)
    return ()


def supported_efforts(provider: str, model: str = "default") -> tuple[str, ...]:
    prov = (provider or "").strip().lower()
    m = (model or "").strip() or "default"
    if descriptor := runtime_registry.model(prov, m):
        return descriptor.reasoning_efforts
    if prov == "codex":
        return choices().get(m, ())
    if prov == "dsh":
        from backend.runtime import dsh_catalog

        return dsh_catalog.efforts(m)
    if prov == "copilot":
        from backend.runtime import copilot_catalog

        return copilot_catalog.efforts(m)
    if not _MODEL_EMBEDDED_EFFORT_RE.search(m):
        return cli_effort_levels(prov)
    return ()


def all_supported_efforts(routes: dict[str, list[str]]) -> dict[str, dict[str, list[str]]]:
    capabilities = {pid: {m.id: list(m.reasoning_efforts) for m in r.models}
                    for pid, r in runtime_registry.snapshot().items()}
    for provider in ("agy", "claude"):
        if provider not in routes:
            continue
        levels = cli_effort_levels(provider)
        capabilities[provider] = {
            model: [] if _MODEL_EMBEDDED_EFFORT_RE.search(model) else list(levels)
            for model in routes[provider]
        }
    if "dsh" in routes:
        capabilities["dsh"] = {model: list(supported_efforts("dsh", model)) for model in routes["dsh"]}
    if "copilot" in routes:
        capabilities["copilot"] = {
            model: list(supported_efforts("copilot", model)) for model in routes["copilot"]
        }
    if "codex" in routes:
        codex_models = choices()
        capabilities["codex"] = {
            model: list(codex_models.get(model, ())) for model in routes["codex"]
        }
    return capabilities


def resolve_effort(
    provider: str,
    model: str,
    requested: str = "",
    *,
    task_kind: str | None = None,
    task_mode: str | None = None,
) -> str:
    """Resolve effective subtask effort with config.toml overrides and graceful ladder alignment.

    - If `requested` is explicitly given, aligns it against supported levels (returns "" if unsupported).
    - Otherwise picks semantic default by `task_mode` / `task_kind`, overridable via
      config.toml `[subtasks.default_effort]`.
    """
    levels = supported_efforts(provider, model)
    if not levels:
        return ""
    req = (requested or "").strip().lower()
    if req:
        return align_effort(req, levels)

    mode = (task_mode or "").strip().lower()
    kind = (task_kind or "").strip().lower()
    overrides = config.subtask_default_efforts()

    # Priority: explicit config.toml override for task_mode -> task_kind -> "default"
    for key in (mode, kind, "default"):
        if key and key in overrides:
            aligned = align_effort(overrides[key], levels)
            if aligned:
                return aligned

    # Built-in semantic defaults: mode takes precedence for design/review/research;
    # otherwise kind (simple/code/complex) drives execution intensity.
    lookup_keys: list[str] = []
    if mode in ("design", "review", "research"):
        lookup_keys.append(mode)
    if kind in _SEMANTIC_DEFAULT_EFFORT:
        lookup_keys.append(kind)
    if mode in _SEMANTIC_DEFAULT_EFFORT and mode not in lookup_keys:
        lookup_keys.append(mode)
    lookup_keys.append("execute")

    supported = {level.strip().lower(): level.strip() for level in levels}
    for key in lookup_keys:
        if preferred := _SEMANTIC_DEFAULT_EFFORT.get(key):
            # Honor semantic fallbacks before walking the generic ladder.
            for pref in preferred:
                if pref in supported:
                    return supported[pref]
            if aligned := align_effort(preferred[0], levels):
                return aligned
    return ""


def supports(provider: str, model: str, effort: str) -> bool:
    if not effort:
        return True
    return effort.strip().lower() in {lvl.lower() for lvl in supported_efforts(provider, model)}


def main_effort(settings: dict, model: str) -> str:
    effort = (settings.get("codex_effort") or "").strip().lower()
    if not effort:
        return ""
    bound = (
        settings.get("codex_effort_model")
        or settings.get("codex_model")
        or next(iter(choices()), "default")
    )
    return effort if model == bound and supports("codex", model, effort) else ""


def resolve_main_effort(settings: dict, provider: str, model: str) -> str:
    requested = settings.get("main_effort", "")
    if "main_effort" not in settings and provider == "codex":
        requested = main_effort(settings, model)
    return align_effort(requested, supported_efforts(provider, model)) if requested else ""


def context_window(model: str) -> int | None:
    provider = provider_for(model)
    if provider:
        path = Path(provider["model_catalog_json"])
    else:
        path, _, _ = _catalog_sources(config.resolve_codex_home())
    if not path:
        return None
    try:
        # The channel prefix belongs to the selection, not the upstream catalog.
        slug = upstream_model(resolve_default(model), provider)
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data.get("models", []):
            if isinstance(item, dict) and item.get("slug") == slug:
                limit = item.get("context_window")
                return limit if type(limit) is int and limit >= 4096 else None
    except (OSError, ValueError, AttributeError):
        return None
    return None
