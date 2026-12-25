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


def texture_source(textures):
    spec = texture_spec()
    areas, edges = spec["areas"], spec["edges"]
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
            isinstance(item, dict)
            and item.keys() == {"blur", "light", "shadow", "edge", "paper"},
            "质感设置不完整，请重新选择风格",
        )
        blur, light, shadow, edge, paper = (
            item[k] for k in ("blur", "light", "shadow", "edge", "paper")
        )
        require(
            all(
                type(n) is int and 0 <= n <= maximum
                for n, maximum in (
                    (blur, 16 if area["blur"] else 0),
                    (light, 38),
                    (shadow, 20),
                )
            )
            and isinstance(edge, str)
            and edge in edges
            and isinstance(paper, bool),
            "质感设置超出了可调整范围",
        )
        if not any((blur, light, shadow, edges[edge], paper)):
            continue
        shadows = [spec["shadow"].format(shadow=shadow) if shadow else "", edges[edge]]
        declarations = [
            (spec["glass"].format(blur=blur) if blur else "backdrop-filter: none;")
            if area["blur"]
            else "",
            spec["paper"] if paper else "background-image: none;",
            "box-shadow: " + (", ".join(filter(None, shadows)) or "none") + ";",
        ]
        for part, color in area["parts"].items():
            bg = spec["background"].format(color=color, solid=100 - light)
            rules.append(
                f'[data-neko-part="{part}"] {{ {bg} {" ".join(declarations)} }}'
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
    textures = texture_source(override.get("textures", {}))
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
        sanitize_stylesheets({"texture": textures}, colors=colors) if textures else None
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
    sheets = [sheet for sheet in (package, texture, authored) if sheet]
    size = sum(sheet.bytes for sheet in sheets)
    count = sum(sheet.rule_count for sheet in sheets)
    if (
        size > MAX_PALETTE_CSS
        or count > MAX_RULES
        or sum(sheet.declaration_count for sheet in sheets) > MAX_DECLARATIONS
        or sum(sheet.keyframe_count for sheet in sheets) > MAX_KEYFRAMES
    ):
        raise HandStyleError(
            "效果叠加得太多了。请减少手写内容，或关闭主题自带效果后再试。"
        )
    css = None
    if any(sheet.rule_count for sheet in sheets):
        output = (
            LAYER + "\n".join(sheet.css[len(LAYER) : -2] for sheet in sheets) + "\n}"
        )
        css = {
            "css": output,
            "assets": list(package.assets) if package else [],
            "rule_count": count,
            "bytes": size,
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
