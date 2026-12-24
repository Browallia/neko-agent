"""Validate and normalize the declarative appearance of a static plugin."""

import json
import re
from functools import cache
from pathlib import Path, PurePosixPath

from .manifest import require, safe_doc_path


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


def _assets(assets, allowed=None):
    _object(assets, IMAGE_SLOTS, "插画槽位")
    for path in assets.values():
        if allowed is not None and path is None:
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
        compile_palette(palette)
        palettes[key] = palette
    return palettes


def compile_palette(base, overrides=None, image_paths=()):
    """Compile the validated inputs into scalar declarations for the theme layer."""
    override = {} if overrides is None else overrides
    _object(override, ("extends", "tokens", "assets", "thinking"), "覆写")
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
    assets = base["assets"] | _assets(override.get("assets", {}), image_paths)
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
    palette["contrast_warnings"] = _contrast(palette)
    palette["swatches"] = {
        mode: base["swatches"].get(
            mode,
            [
                builtin_palettes()[inherited][mode][key]
                for key in ("--bg-canvas", "--bg-user-bubble", "--accent-primary")
            ],
        )
        if inherited == base["extends"] and not custom
        else [
            (builtin_palettes()[inherited][mode] | tokens[mode])[key]
            for key in ("--bg-canvas", "--bg-user-bubble", "--accent-primary")
        ]
        for mode in MODES
    }
    return palette


def asset_types(palettes):
    return {
        path: media_type
        for palette in palettes.values()
        for path, media_type in (
            [
                (path, IMAGE_TYPES[PurePosixPath(path).suffix.lower()])
                for path in palette["assets"].values()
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


def validate_files(palettes, files):
    types = asset_types(palettes)
    require(
        len(types) <= 32 and sum(map(len, files.values())) <= MAX_PACKAGE_BYTES,
        "主题包最多 32 个资源，且总大小不得超过 8 MiB",
    )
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


def compile_theme(palettes, overrides):
    _object(overrides, palettes, "色板配置")
    paths = {
        path
        for path, mime in asset_types(palettes).items()
        if mime.startswith("image/")
    }
    require(
        all(isinstance(value, dict) for value in overrides.values()),
        "无效的主题色板配置",
    )
    return [
        compile_palette(item, overrides.get(key, {}), paths)
        for key, item in palettes.items()
    ]
