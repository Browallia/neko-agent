"""Compile saved appearance adjustments through the package stylesheet policy."""

import hashlib
import json
from functools import cache
from pathlib import Path

from .manifest import require
from .theme_css_sanitizer import (
    MAX_DECLARATIONS,
    MAX_KEYFRAMES,
    MAX_PALETTE_CSS,
    MAX_RULES,
    CssError,
    sanitize_stylesheets,
)

MAX_HAND_BYTES = 16 * 1024
LAYER = "@layer neko.theme {\n"


@cache
def texture_spec():
    return json.loads(
        Path(__file__).with_name("theme_textures.json").read_text(encoding="utf-8")
    )


def shadow_alpha(alpha, shadow, anchor):
    if shadow <= anchor:
        return (alpha * shadow + anchor // 2) // anchor
    span = 20 - anchor
    return (
        alpha + ((min(55, 2 * alpha) - alpha) * (shadow - anchor) + span // 2) // span
    )


def texture_declarations(spec, area, part, color, value, mode):
    blur, light, shadow, edge, paper = (
        value[k] for k in ("blur", "light", "shadow", "edge", "paper")
    )
    # Saved adjustments still use the original five fields, not a preset ID.
    finish = (
        "paper"
        if paper
        else (
            "glass" if blur or edge == "tide" or (light and edge == "off") else "relief"
        )
    )
    recipe = spec["modes"][mode][part]
    background = recipe.get("background", {}).get(finish, f"var({color})")
    if light and area["role"] != "canvas":
        offset = recipe.get("solidOffset", 0) if finish == "glass" else 0
        solid = min(100, max(62, 100 - light + offset))
        background = f"color-mix(in srgb, var({color}) {solid}%, transparent)"
    image = recipe.get("image", {}).get(finish, "none")
    declarations = [f"background-color: {background};", f"background-image: {image};"]
    if area["role"] == "canvas":
        return declarations
    filter_value = (
        f"blur({max(1, blur + recipe.get('blurOffset', 0))}px)" if blur else "none"
    )
    declarations.append(f"backdrop-filter: {filter_value};")
    stroke = recipe["edges"].get(edge, "transparent")
    if area["role"] == "panel":
        return [*declarations, f"border-right: 1px solid {stroke};"]

    if part in {"composer", "viz-card"}:
        declarations.append(f"border-color: {stroke};")
    else:
        declarations.append(
            "border: none;" if edge == "off" else f"border: 1px solid {stroke};"
        )
    if part == "bubble-assistant":
        layout = spec["assistant"]
        declarations.extend(
            [f"padding: {layout['padding']};", f"border-radius: {layout['radius']};"]
        )

    # Only the outer shadow scales with the slider. The edge owns the 1px highlight.
    anchor = spec["presets"][finish]["shadow"]
    layers = (
        [
            f"{offsets} rgb({ink} / {shadow_alpha(alpha, shadow, anchor)}%)"
            for offsets, ink, alpha in recipe["shadows"][finish]
        ]
        if shadow
        else []
    )
    if edge != "off":
        layers.append(recipe["highlights"][finish])
    declarations.append(f"box-shadow: {', '.join(layers) or 'none'};")
    return declarations


def texture_source(textures):
    spec = texture_spec()
    areas = spec["areas"]
    require(
        isinstance(textures, dict) and textures.keys() <= areas.keys(),
        "请选择可调整的界面部位",
    )
    rules = []
    for key, area in areas.items():
        if key not in textures:
            continue
        item = textures[key]
        require(
            isinstance(item, dict) and item.keys() == spec["presets"]["clean"].keys(),
            "质感设置不完整，请重新选择风格",
        )
        require(
            all(
                type(item[name]) is int and 0 <= item[name] <= maximum
                for name, maximum in (
                    ("blur", 16 if area["blur"] else 0),
                    ("light", 38),
                    ("shadow", 20),
                )
            )
            and isinstance(item["edge"], str)
            and item["edge"] in {"off", "fine", "warm", "tide"}
            and isinstance(item["paper"], bool),
            "质感设置超出了可调整范围",
        )
        if item == spec["presets"]["clean"]:
            continue
        for part, color in area["parts"].items():
            selectors = [
                f':root[data-resolved-theme="{mode}"] [data-neko-part="{part}"]'
                for mode in spec["modes"]
            ]
            for mode, selector in zip(spec["modes"], selectors, strict=True):
                declarations = " ".join(
                    texture_declarations(spec, area, part, color, item, mode)
                )
                rules.append(f"{selector} {{ {declarations} }}")
            if part == "bubble-assistant":
                layout = spec["assistant"]
                rules.append(
                    f"@media {layout['mobileQuery']} {{ {', '.join(selectors)} "
                    f"{{ padding: {layout['mobilePadding']}; }} }}"
                )
    return "\n".join(rules).encode()


class HandStyleError(ValueError):
    def __init__(self, message, line=None):
        self.line = line
        super().__init__(message)


def compile_customization(base, override, colors):
    """Package → sliders → hand-written style, each with its own namespace.

    Personal styles cannot load resources; the package's validated asset list
    and variable indices therefore remain unchanged.
    """
    delta = override.get("textures", {})
    textures = texture_source(delta)
    hand = override.get("custom_css", "")
    if not isinstance(hand, str) or len(hand) > MAX_HAND_BYTES:
        raise HandStyleError("手写样式太长了，请删减后再试。")
    try:
        hand_bytes = hand.encode()
    except UnicodeEncodeError:
        raise HandStyleError("有无法识别的文字，请删去后再试。") from None
    if len(hand_bytes) > MAX_HAND_BYTES:
        raise HandStyleError("手写样式太长了，请删减后再试。")
    package = (
        None if override.get("disable_package_styles") else base.get("_stylesheet")
    )
    families = {}
    for index, face in enumerate(base["fonts"]):
        families.setdefault(face["family"], index)
    texture = (
        sanitize_stylesheets({"texture": textures}, colors=colors, neutral_mode=True)
        if textures
        else None
    )
    aliases = {
        area["label"]: tuple(area["parts"]) for area in texture_spec()["areas"].values()
    }
    try:
        authored = (
            sanitize_stylesheets(
                {"hand": hand_bytes},
                colors=colors,
                families=families,
                aliases=aliases,
                allow_assets=False,
                namespace=f"personal:{base['id']}",
            )
            if hand.strip()
            else None
        )
    except CssError as exc:
        raise HandStyleError(
            "这处写法不适用于此部位，或可能影响正常使用。请试试下方提供的常用效果。",
            exc.line,
        ) from None
    external = [sheet for sheet in (package, authored) if sheet]
    # Charge saved sliders for their original flat footprint. The expanded
    # light/dark recipes are bounded, app-owned and validated separately; they
    # must not invalidate a saved palette that was close to the old limits.
    spec = texture_spec()
    parts = [
        (len(spec["areas"][area]["parts"]), 4 if spec["areas"][area]["blur"] else 3)
        for area, value in delta.items()
        if value != spec["presets"]["clean"]
    ]
    if (
        sum(sheet.bytes for sheet in external) > MAX_PALETTE_CSS
        or sum(sheet.rule_count for sheet in external) + sum(n for n, _ in parts)
        > MAX_RULES
        or sum(sheet.declaration_count for sheet in external)
        + sum(n * per_part for n, per_part in parts)
        > MAX_DECLARATIONS
        or sum(sheet.keyframe_count for sheet in external) > MAX_KEYFRAMES
    ):
        raise HandStyleError(
            "效果叠加得太多了。请减少手写内容，或关闭主题自带效果后再试。"
        )
    sheets = [sheet for sheet in (package, texture, authored) if sheet]
    css = None
    if any(sheet.rule_count for sheet in sheets):
        output = (
            LAYER + "\n".join(sheet.css[len(LAYER) : -2] for sheet in sheets) + "\n}"
        )
        css = {
            "css": output,
            "assets": list(package.assets) if package else [],
            "rule_count": sum(sheet.rule_count for sheet in sheets),
            "bytes": sum(sheet.bytes for sheet in sheets),
            "config_hash": hashlib.sha256(output.encode()).hexdigest()[:16],
        }
        if sheets == [package]:
            css = base["custom_css"]  # Keep the existing package identity and fuse key.
    return {
        "css": css,
        "package_preview": package.preview_css if package else "",
        "hand_preview": authored.preview_css if authored else "",
        "assets": list(package.assets) if package else [],
    }
