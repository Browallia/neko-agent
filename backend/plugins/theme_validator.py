"""Validate and normalize the declarative appearance of a static plugin."""

import hashlib
import json
import re
from functools import cache
from pathlib import Path, PurePosixPath

from . import theme_uploads
from .manifest import require, safe_doc_path
from .theme_css_sanitizer import (
    MAX_CSS_ASSETS,
    MAX_PACKAGE_CSS,
    sanitize_stylesheets,
)
from .theme_customization import compile_customization


@cache
def builtin_palettes():
    return json.loads(
        Path(__file__).with_name("theme_palettes.json").read_text(encoding="utf-8")
    )


MODES = ("light", "dark")
HEX = re.compile(r"#[0-9a-fA-F]{6}")
RADIUS = re.compile(r"(?:0|[1-9][0-9]?)px")
RADII = {
    "--radius-xs",
    "--radius-sm",
    "--radius-md",
    "--radius-lg",
    "--radius-xl",
    "--radius-bubble",
    "--radius-sandbox-kpi",
}
FONTS = {"--font-sans", "--font-serif", "--font-mono", "--font-sandbox"}
FAMILY = re.compile(r"[A-Za-z][A-Za-z0-9 -]{0,39}")
FONT_PRESETS = {"system", "serif", "mono"}
FILTER = re.compile(
    r"(?:hue-rotate\(-?\d{1,3}deg\)|(?:saturate|grayscale|contrast)\([012](?:\.\d{1,2})?\))"
)
PALETTE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
UNSAFE = re.compile(r"url\s*\(|[;{}\\<>!@\x00-\x1f\x7f-\x9f]", re.IGNORECASE)

IMAGE_SLOTS = (
    "avatar",
    "welcome_morning",
    "welcome_day",
    "welcome_night",
    "sidebar_rest_light",
    "sidebar_rest_dark",
    "empty_default",
    "empty_search",
    "dream_idle",
    "dream_active",
    "briefing_cat",
    "dream_cat",
    "scene_coast_light",
    "scene_coast_dark",
    "scene_dream_light",
    "scene_dream_dark",
    "scene_air_light",
    "scene_air_dark",
)
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_FILE_BYTES = 1024 * 1024
MAX_PACKAGE_BYTES = 8 * MAX_FILE_BYTES
CONTRAST_PAIRS = (
    ("--text-primary", "--bg-canvas"),
    ("--text-primary", "--bg-surface"),
    ("--text-body", "--bg-canvas"),
    ("--text-body", "--bg-surface"),
    ("--text-body", "--bg-user-bubble"),
    ("--text-secondary", "--bg-canvas"),
    ("--text-tertiary", "--bg-surface"),
    ("--accent-primary", "--bg-canvas"),
    ("--on-accent", "--accent-button"),
)


def _object(value, keys, label):
    require(isinstance(value, dict) and value.keys() <= set(keys), f"无效的主题{label}")


def _text(value, length):
    return (
        isinstance(value, str)
        and 0 < len(value.strip()) <= length
        and not re.search(r"[\x00-\x1f\x7f-\x9f]", value)
    )


def _path(path, suffixes):
    return (
        safe_doc_path(path)
        and path.startswith("assets/")
        and PurePosixPath(path).suffix.lower() in suffixes
    )


def _font_faces(faces):
    require(isinstance(faces, list) and len(faces) <= 8, "主题最多允许 8 个本地字体")
    result = []
    for face in faces:
        _object(face, ("family", "src", "weight", "style"), "字体")
        family = face.get("family")
        weight, style = face.get("weight", "400"), face.get("style", "normal")
        require(
            isinstance(family, str) and FAMILY.fullmatch(family), "主题字体名称无效"
        )
        require(_path(face.get("src"), {".woff2"}), "主题字体必须为包内 .woff2")
        require(
            isinstance(weight, str)
            and re.fullmatch(r"[1-9]00(?: [1-9]00)?", weight)
            and weight.split() == sorted(weight.split())
            and style in ("normal", "italic"),
            "无效的主题字体样式",
        )
        result.append(
            {"family": family, "src": face["src"], "weight": weight, "style": style}
        )
    return result


def _tokens(tokens, faces):
    colors = builtin_palettes()["tide"]["light"].keys() - {
        "--brand-ollama",
        "--brand-local",
    }
    _object(tokens, ("shared", *MODES), "Token 分组")
    result = {}
    families = {face["family"] for face in faces}
    for group, values in tokens.items():
        _object(values, colors | RADII | FONTS | {"--scene-filter"}, "Token 名")
        for name, value in values.items():
            require(
                isinstance(value, str)
                and len(value) <= 100
                and not UNSAFE.search(value),
                f"无效的主题 Token 值：{name}",
            )
            if name in colors:
                valid = HEX.fullmatch(value)
            elif name in RADII:
                valid = RADIUS.fullmatch(value)
            elif name in FONTS:
                family = re.fullmatch(
                    r'"([^"]+)", var\(--neko-base-font-(?:sans|serif|mono|sandbox)\)',
                    value,
                )
                valid = value in FONT_PRESETS or (family and family[1] in families)
            else:
                filters = value.split(" ")
                valid = value == "none" or (
                    len(filters) <= 3 and all(map(FILTER.fullmatch, filters))
                )
            require(valid, f"无效的主题 Token 值：{name}")
        result[group] = values
    return result


def _assets(assets, allowed=None, uploads=None):
    _object(assets, IMAGE_SLOTS, "插画槽位")
    for path in assets.values():
        if allowed is not None and path is None:
            continue
        key = theme_uploads.user_id(path)
        if key and uploads is not None:
            require(key in uploads and uploads[key]["size_bytes"] <= MAX_FILE_BYTES,
                    "请选择已上传且不超过 1 MB 的图片")
            continue
        require(
            _path(path, IMAGE_TYPES) and (allowed is None or path in allowed),
            "主题插画须使用包内声明的 PNG / JPEG / WebP",
        )
    return assets


def _thinking(thinking):
    _object(thinking, ("preset", "lines"), "思考样式")
    preset, lines = thinking.get("preset", "cat"), thinking.get("lines", [])
    require(
        preset in ("cat", "minimal")
        and isinstance(lines, list)
        and len(lines) <= 24
        and all(_text(line, 40) and len(line) <= 40 for line in lines),
        "无效的主题思考样式或文案",
    )
    return {"preset": preset, "lines": lines}


def _luminance(color):
    channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    return sum(
        weight * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
        for weight, v in zip((0.2126, 0.7152, 0.0722), channels, strict=True)
    )


def _contrast(palette):
    warnings = []
    for mode in MODES:
        colors = builtin_palettes()[palette["extends"]][mode] | palette["tokens"][mode]
        for fg, bg in CONTRAST_PAIRS:
            a, b = sorted(
                (_luminance(colors[fg]) + 0.05, _luminance(colors[bg]) + 0.05)
            )
            ratio = b / a
            require(ratio >= 2, f"{mode} 下 {fg} / {bg} 对比度低于 2.0:1")
            if ratio < 4.5:
                warnings.append(
                    {
                        "mode": mode,
                        "foreground": fg,
                        "background": bg,
                        "ratio": round(ratio, 2),
                    }
                )
    return warnings


def normalize_theme(theme):
    _object(theme, ("palettes",), "清单")
    items = theme.get("palettes")
    require(isinstance(items, list) and 1 <= len(items) <= 4, "主题须包含 1–4 套色板")
    palettes = {}
    for item in items:
        _object(
            item,
            (
                "id",
                "name",
                "english_name",
                "description",
                "extends",
                "swatches",
                "motion",
                "tokens",
                "assets",
                "fonts",
                "thinking",
                "styles",
            ),
            "色板",
        )
        key = item.get("id")
        require(
            isinstance(key, str)
            and PALETTE_ID.fullmatch(key)
            and key not in palettes
            and key not in builtin_palettes(),
            "主题色板 ID 无效或重复",
        )
        require(
            _text(item.get("name"), 80)
            and all(
                _text(item[k], 160)
                for k in ("english_name", "description")
                if k in item
            ),
            "无效的主题色板名称或说明",
        )
        faces = _font_faces(item.get("fonts", []))
        swatches = item.get("swatches", {})
        _object(swatches, MODES, "预览色")
        require(
            all(
                isinstance(colors, list)
                and len(colors) == 3
                and all(isinstance(c, str) and HEX.fullmatch(c) for c in colors)
                for colors in swatches.values()
            ),
            "无效的主题预览色",
        )
        palette = {
            **item,
            "extends": item.get("extends", "tide"),
            "motion": item.get("motion", "default"),
            "fonts": faces,
            "swatches": swatches,
            "tokens": _tokens(item.get("tokens", {}), faces),
            "assets": _assets(item.get("assets", {})),
            "thinking": _thinking(item.get("thinking", {})),
        }
        if "styles" in item:
            paths = item["styles"]
            if isinstance(paths, str):
                paths = [paths]
            require(
                isinstance(paths, list) and 1 <= len(paths) <= 2
                and all(safe_doc_path(path) and path.startswith("styles/")
                        and path.endswith(".css") for path in paths)
                and len(set(paths)) == len(paths),
                "主题样式须为 1–2 个 styles/ 下的 .css 文件",
            )
            palette["styles"] = paths
        compile_palette(palette)
        palettes[key] = palette
    return palettes


def _wallpaper(value, paths, uploads):
    _object(value, ("mode", "scope", "surface_opacity", *MODES), "壁纸")
    require(value.get("mode") in ("shared", "split") and value.get("scope") in ("chat", "window"),
            "请选择壁纸的浅深设置与生效范围")

    def bounded(item, key, low, high):
        require(type(item.get(key)) is int and low <= item[key] <= high, "壁纸设置超出可调范围")

    bounded(value, "surface_opacity", 70, 98)
    for mode in MODES:
        view = value.get(mode)
        _object(view, ("image", "veil", "blur", "fit", "position"), "壁纸画面")
        image = view.get("image")
        require(image is None or (isinstance(image, str) and
                (theme_uploads.user_id(image) in uploads or image in paths)), "找不到这张壁纸")
        bounded(view, "veil", 35, 92)
        bounded(view, "blur", 0, 20)
        require(view.get("fit") in ("cover", "contain", "tile") and
                view.get("position") in ("center", "top", "bottom", "left", "right"), "请选择壁纸的适配方式")
    return value


def compile_palette(base, overrides=None, image_paths=(), uploads=None):
    """Compile the validated inputs into scalar declarations for the theme layer."""
    override = {} if overrides is None else overrides
    _object(override, ("extends", "tokens", "assets", "thinking", "disable_package_styles", "textures", "custom_css", "wallpaper"), "覆写")
    require(isinstance(override.get("disable_package_styles", False), bool),
            "disable_package_styles 须为布尔值")
    inherited = override.get("extends", base["extends"])
    require(
        isinstance(inherited, str) and inherited in builtin_palettes(),
        "无效的主题基准色板",
    )
    require(base["motion"] in ("default", "gentle", "still"), "无效的主题动效预设")
    custom = _tokens(override.get("tokens", {}), base["fonts"])
    tokens = {
        mode: base["tokens"].get("shared", {})
        | base["tokens"].get(mode, {})
        | custom.get("shared", {})
        | custom.get(mode, {})
        for mode in MODES
    }
    assets = base["assets"] | _assets(override.get("assets", {}), image_paths, uploads)
    thinking = (
        _thinking(base["thinking"] | override["thinking"])
        if isinstance(override.get("thinking"), dict)
        else base["thinking"]
    )
    require(
        "thinking" not in override or isinstance(override["thinking"], dict),
        "无效的主题思考配置",
    )
    palette = {
        **base,
        "extends": inherited,
        "tokens": tokens,
        "thinking": thinking,
        "assets": {slot: path for slot, path in assets.items() if path is not None},
    }
    if override.get("wallpaper") is not None:
        palette["wallpaper"] = _wallpaper(override["wallpaper"], image_paths, uploads or {})
    palette.pop("_stylesheet", None)
    palette.pop("styles", None)
    palette.pop("preview_css", None)
    if override.get("disable_package_styles"):
        palette.pop("custom_css", None)
    palette["contrast_warnings"] = _contrast(palette)
    inherited_tokens = builtin_palettes()[inherited]
    palette["swatches"] = {}
    for mode in MODES:
        colors = inherited_tokens[mode] | tokens[mode]
        palette["swatches"][mode] = [
            colors[key]
            for key in ("--bg-canvas", "--bg-user-bubble", "--accent-primary")
        ]
    if inherited == base["extends"] and not custom:
        palette["swatches"].update(base["swatches"])
    return palette


def asset_types(palettes):
    return {
        path: media_type
        for palette in palettes.values()
        for path, media_type in (
            [
                (path, IMAGE_TYPES[PurePosixPath(path).suffix.lower()])
                for path in (*palette["assets"].values(), *palette.get("custom_css", {}).get("assets", ()))
            ]
            + [(face["src"], "font/woff2") for face in palette["fonts"]]
        )
    }


def _magic(data, media_type):
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if media_type == "image/webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return data.startswith(b"wOF2")


def compile_package_styles(palettes, files, namespace):
    require(sum(map(len, files.values())) <= MAX_PACKAGE_BYTES, "主题包总大小不得超过 8 MiB")
    if not any("styles" in palette for palette in palettes.values()):
        return
    require(sum(len(data) for path, data in files.items() if path.lower().endswith(".css"))
            <= MAX_PACKAGE_CSS, "主题包 CSS 总大小不得超过 64 KiB")
    all_css_assets = set()
    colors = builtin_palettes()["tide"]["light"].keys() - {"--brand-ollama", "--brand-local"}
    for key, palette in palettes.items():
        paths = palette.get("styles")
        if not paths:
            continue
        sources = {}
        for path in paths:
            require(path in files, f"主题样式文件缺失：{path}")
            sources[path] = files[path]
        families = {}
        for index, face in enumerate(palette["fonts"]):
            families.setdefault(face["family"], index)
        try:
            compiled = sanitize_stylesheets(sources, colors=colors, families=families,
                                            namespace=f"{namespace}:{key}")
        except ValueError as exc:
            raise ValueError(f"色板 {key}（{'、'.join(paths)}）：{exc}") from None
        all_css_assets.update(compiled.assets)
        palette["_stylesheet"] = compiled
        palette["has_package_styles"] = True
        palette["preview_css"] = compiled.preview_css
        palette["custom_css"] = {
            "css": compiled.css,
            "assets": list(compiled.assets),
            "rule_count": compiled.rule_count,
            "bytes": compiled.bytes,
            "config_hash": hashlib.sha256(compiled.css.encode()).hexdigest()[:16],
        }
    require(len(all_css_assets) <= MAX_CSS_ASSETS, "主题包 CSS 最多引用 16 个不同图片")


def validate_files(palettes, files, namespace=""):
    compile_package_styles(palettes, files, namespace)
    types = asset_types(palettes)
    require(len(types) <= 32, "主题包最多 32 个资源")
    require(
        not any(
            PurePosixPath(name).suffix.lower() in {".py", ".pyw", ".pyc", ".pyo"}
            for name in files
        ),
        "静态主题禁止包含 Python 文件",
    )
    for path, media_type in types.items():
        data = files.get(path, b"")
        require(
            0 < len(data) <= MAX_FILE_BYTES and _magic(data, media_type),
            f"主题资源缺失、格式错误或超过 1 MiB：{path}",
        )
    return types


def compile_effects(palettes, overrides):
    _object(overrides, palettes, "色板配置")
    colors = builtin_palettes()["tide"]["light"].keys() - {"--brand-ollama", "--brand-local"}
    effects = {}
    for key, override in overrides.items():
        require(isinstance(override, dict), "无效的主题色板配置")
        if "custom_css" in override or "textures" in override:
            effects[key] = compile_customization(palettes[key], override, colors)
    return effects


def compile_theme(palettes, overrides, effects=None, uploads=None):
    _object(overrides, palettes, "色板配置")
    paths = {path for path, mime in asset_types(palettes).items() if mime.startswith("image/")}
    require(all(isinstance(value, dict) for value in overrides.values()), "无效的主题色板配置")
    if effects is None:
        effects = compile_effects(palettes, overrides)
    result = []
    for key, item in palettes.items():
        palette = compile_palette(item, overrides.get(key, {}), paths, uploads)
        if key in effects:
            palette.pop("custom_css", None)
            if effects[key]["css"]:
                palette["custom_css"] = effects[key]["css"]
        result.append(palette)
    return result
