"""Typed value grammar for package CSS. Never serialize untrusted AST nodes."""

import math
import re

from tinycss2.color3 import parse_color


class CssError(ValueError):
    def __init__(self, token, message):
        self.line = token.source_line
        self.column = token.source_column
        super().__init__(f"CSS {self.line}:{self.column} · {message}")


def check(condition, token, message="不支持或超出范围的 CSS 值"):
    if not condition:
        raise CssError(token, message)


PRIVATE = re.compile(r"--theme-[a-z0-9-]{1,40}")
FONT = re.compile(r"--(?:neko-base-)?font-(?:sans|serif|mono|sandbox)")
CSS_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


def atoms(tokens):
    return [t for t in tokens if t.type not in {"whitespace", "comment"}]


def literal(token, value):
    return token.type == "literal" and token.value == value


def keyword(token, *allowed):
    return token.type == "ident" and token.lower_value in allowed


def groups(tokens, delimiter, anchor, maximum=4):
    result = [[]]
    for t in tokens:
        if literal(t, delimiter):
            result.append([])
        else:
            result[-1].append(t)
    check(len(result) <= maximum and all(result), anchor)
    return result


def number(t, limits):
    unit = {
        "number": "",
        "percentage": "%",
        "dimension": getattr(t, "lower_unit", None),
    }.get(t.type)
    check(unit in limits and math.isfinite(t.value), t)
    low, high = limits[unit]
    check(low <= t.value <= high, t)
    value = f"{t.value:.8f}".rstrip("0").rstrip(".")
    return ("0" if value == "-0" else value) + unit


def length(t, maximum, *, minimum=0, percent=False):
    limits = {"": (0, 0), "px": (minimum, maximum), "rem": (minimum / 16, maximum / 16)}
    if percent:
        limits["%"] = (max(-100, minimum), min(100, maximum))
    return number(t, limits)


def sized(t, limits):
    return (t.type == "number" and t.value == 0) or (
        t.type == "dimension" and t.lower_unit in limits
    )


def words(tokens, allowed, anchor, low=1, high=1):
    check(low <= len(tokens) <= high, anchor)
    for t in tokens:
        check(keyword(t, *allowed), t)
    return " ".join(t.lower_value for t in tokens)


BACKGROUND = set(
    "background background-color background-image background-size background-position background-repeat background-clip background-origin background-blend-mode".split()
)
BORDER = set(
    "border border-top border-right border-bottom border-left border-width border-style border-color border-radius border-top-left-radius border-top-right-radius border-bottom-left-radius border-bottom-right-radius outline outline-color outline-style outline-width outline-offset".split()
)
TYPO = set(
    "color font-family font-size font-weight font-style line-height letter-spacing text-decoration text-decoration-line text-decoration-style text-decoration-color text-decoration-thickness text-underline-offset caret-color accent-color text-shadow".split()
)
SPACING = set(
    "padding padding-top padding-right padding-bottom padding-left padding-block padding-block-start padding-block-end padding-inline padding-inline-start padding-inline-end gap row-gap column-gap".split()
)
DECOR = set("content position inset top right bottom left z-index opacity".split())
TRANSITION = set(
    "transition transition-property transition-duration transition-timing-function transition-delay".split()
)
ANIMATION = set(
    "animation animation-name animation-duration animation-timing-function animation-delay animation-iteration-count animation-direction animation-fill-mode".split()
)
VISUAL = BACKGROUND | BORDER | {"backdrop-filter", "box-shadow"}
PROPERTIES = VISUAL | TYPO | SPACING | DECOR | ANIMATION | TRANSITION
TWEEN = {
    "background-color",
    "background-position",
    "border-color",
    "box-shadow",
    "color",
}
STYLES = "none solid dashed dotted double groove ridge inset outset".split()
REPEAT = "repeat no-repeat space round repeat-x repeat-y".split()
BOX = "border-box padding-box content-box".split()
EASE = "ease ease-in ease-out ease-in-out linear step-start step-end".split()
DIRECTION = "normal reverse alternate alternate-reverse".split()
FILL = "none forwards backwards both".split()
ANGLE = {
    "deg": (-360, 360),
    "turn": (-1, 1),
    "rad": (-6.284, 6.284),
    "grad": (-400, 400),
}
TIME = {"s": (0, 10), "ms": (0, 10000)}


class Values:
    def __init__(self, colors, families, asset):
        self.colors = colors
        self.families = families
        self.asset = asset
        self.names = {}
        self.references = []

    def variable(self, t, fonts=False):
        args = groups(atoms(t.arguments), ",", t, 2)
        check(len(args[0]) == 1 and args[0][0].type == "ident", t)
        name = args[0][0].value
        check(
            FONT.fullmatch(name)
            if fonts
            else name in self.colors or PRIVATE.fullmatch(name),
            t,
            "只能引用同类型的主题变量或宿主视觉 Token",
        )
        result = name
        if len(args) == 2:
            check(len(args[1]) == 1, t)
            result += ", " + (
                self.family(args[1][0]) if fonts else self.color(args[1][0])
            )
        return f"var({result})"

    def family(self, t):
        if t.type == "function" and t.lower_name == "var":
            return self.variable(t, fonts=True)
        if keyword(
            t,
            "sans-serif",
            "serif",
            "monospace",
            "system-ui",
            "ui-sans-serif",
            "ui-serif",
            "ui-monospace",
            "cursive",
            "fantasy",
            "math",
            "fangsong",
        ):
            return t.lower_value
        check(
            t.type in {"ident", "string"} and t.value in self.families,
            t,
            "未声明的本地字体",
        )
        return f"var(--neko-theme-font-{self.families[t.value]}, var(--neko-base-font-sans))"

    def color(self, t, variables=True):
        if t.type == "hash":
            check(
                re.fullmatch(r"[0-9a-fA-F]{3,8}", t.value)
                and len(t.value) in (3, 4, 6, 8),
                t,
            )
            return "#" + t.value.lower()
        if t.type == "ident":
            check(parse_color(t) is not None and CSS_NAME.fullmatch(t.lower_value), t)
            return t.lower_value
        check(t.type == "function", t, "仅允许白名单颜色语法")
        name, args = t.lower_name, atoms(t.arguments)
        if name == "var" and variables:
            return self.variable(t)
        if name == "color-mix":
            space, a, b = color_groups = (
                groups(args, ",", t, 3)
                if sum(literal(x, ",") for x in args) == 2
                else ([], [], [])
            )
            check(
                all(color_groups)
                and len(space) == 2
                and keyword(space[0], "in")
                and keyword(
                    space[1], "srgb", "srgb-linear", "oklab", "oklch", "hsl", "hwb"
                ),
                t,
            )
            stops = []
            for stop in (a, b):
                check(1 <= len(stop) <= 2, t)
                stops.append(
                    " ".join(
                        [
                            self.color(stop[0], variables),
                            *[number(x, {"%": (0, 100)}) for x in stop[1:]],
                        ]
                    )
                )
            return f"color-mix(in {space[1].lower_value}, {', '.join(stops)})"
        scale = {
            "rgb": [{"": (0, 255), "%": (0, 100)}] * 3,
            "hsl": [ANGLE | {"": (-360, 360)}, {"%": (0, 100)}, {"%": (0, 100)}],
            "hwb": [ANGLE | {"": (-360, 360)}, {"%": (0, 100)}, {"%": (0, 100)}],
            "oklab": [
                {"": (0, 1), "%": (0, 100)},
                {"": (-0.4, 0.4), "%": (-100, 100)},
                {"": (-0.4, 0.4), "%": (-100, 100)},
            ],
            "oklch": [
                {"": (0, 1), "%": (0, 100)},
                {"": (0, 0.4), "%": (0, 100)},
                ANGLE | {"": (-360, 360)},
            ],
        }
        model = {"rgba": "rgb", "hsla": "hsl"}.get(name, name)
        check(model in scale, t, "禁止该 CSS 函数")
        if any(literal(x, ",") for x in args):
            channels = groups(args, ",", t)
            check(model in {"rgb", "hsl"} and all(len(c) == 1 for c in channels), t)
            components = [c[0] for c in channels]
        elif len(args) == 5 and literal(args[3], "/"):
            components = args[:3] + args[4:]
        else:
            check(len(args) == 3, t)
            components = args
        check(len(components) in (3, 4), t)
        channel_text = " ".join(
            number(x, bounds)
            for x, bounds in zip(components[:3], scale[model], strict=True)
        )
        if len(components) == 4:
            channel_text += " / " + number(components[3], {"": (0, 1), "%": (0, 100)})
        return f"{model}({channel_text})"

    def image(self, t, *, supports):
        if keyword(t, "none"):
            return "none"
        check(t.type == "function", t, "仅允许渐变与 theme-asset()")
        name = t.lower_name
        if name == "theme-asset":
            args = atoms(t.arguments)
            check(
                not supports and len(args) == 1 and args[0].type == "string",
                t,
                "theme-asset 需要一个包内图片路径",
            )
            return self.asset(args[0])
        check(
            name in {"linear-gradient", "radial-gradient", "conic-gradient"},
            t,
            "禁止该图像函数",
        )
        parts = groups(atoms(t.arguments), ",", t, 16)
        heading = []
        first = parts[0]
        if name == "linear-gradient" and first[0].type == "dimension":
            check(len(first) == 1, t)
            heading = [number(first[0], ANGLE)]
        elif name == "linear-gradient" and keyword(first[0], "to"):
            heading = [
                "to " + words(first[1:], {"left", "right", "top", "bottom"}, t, 1, 2)
            ]
        elif name == "radial-gradient" and keyword(first[0], "circle", "ellipse", "at"):
            heading = [self.gradient_position(first, t, "radial")]
        elif name == "conic-gradient" and keyword(first[0], "from", "at"):
            heading = [self.gradient_position(first, t, "conic")]
        stops = parts[1:] if heading else parts
        check(len(stops) >= 2, t)
        result = []
        for stop in stops:
            check(1 <= len(stop) <= 3, t)
            positions = [
                number(x, ANGLE | {"%": (0, 100)})
                if name == "conic-gradient"
                else length(x, 512, percent=True)
                for x in stop[1:]
            ]
            result.append(" ".join([self.color(stop[0]), *positions]))
        return f"{name}({', '.join(heading + result)})"

    def gradient_position(self, first, anchor, kind):
        lead = []
        if kind == "radial" and keyword(first[0], "ellipse", "circle"):
            lead, first = [first[0].lower_value], first[1:]
        if kind == "conic" and keyword(first[0], "from"):
            check(len(first) >= 2, anchor)
            lead, first = ["from", number(first[1], ANGLE)], first[2:]
        if first:
            check(keyword(first[0], "at"), first[0])
            lead += ["at", self.position(first[1:], anchor)]
        return " ".join(lead)

    @staticmethod
    def position(tokens, anchor):
        check(1 <= len(tokens) <= 2, anchor)
        return " ".join(
            x.lower_value
            if keyword(x, "left", "right", "top", "bottom", "center")
            else length(x, 512, minimum=-512, percent=True)
            for x in tokens
        )

    def shadow(self, tokens, anchor, box):
        if len(tokens) == 1 and keyword(tokens[0], "none"):
            return "none"
        result = []
        for layer in groups(tokens, ",", anchor):
            offsets, color, inset = [], [], []
            for t in layer:
                if sized(t, {"px", "rem"}):
                    offsets.append(
                        length(t, 64, minimum=0 if len(offsets) == 2 else -64)
                    )
                elif box and keyword(t, "inset"):
                    inset.append("inset")
                else:
                    color.append(self.color(t))
            check(
                2 <= len(offsets) <= (4 if box else 3)
                and len(color) <= 1
                and len(inset) <= 1,
                anchor,
            )
            result.append(" ".join(inset + offsets + color))
        return ", ".join(result)

    def backdrop(self, tokens, anchor):
        if len(tokens) == 1 and keyword(tokens[0], "none"):
            return "none"
        check(len(tokens) <= 4, anchor)
        result = []
        for t in tokens:
            check(t.type == "function", t)
            args = atoms(t.arguments)
            check(len(args) == 1, t)
            name = t.lower_name
            if name == "blur":
                value = number(args[0], {"px": (0, 32), "": (0, 0)})
            elif name == "hue-rotate":
                value = number(args[0], ANGLE)
            else:
                check(
                    name
                    in {
                        "brightness",
                        "contrast",
                        "grayscale",
                        "invert",
                        "saturate",
                        "sepia",
                    },
                    t,
                )
                value = number(args[0], {"": (0, 2), "%": (0, 200)})
            result.append(f"{name}({value})")
        return " ".join(result)

    def animation_name(self, t, *, decorative, supports):
        if keyword(t, "none"):
            return "none"
        check(
            not supports and t.type == "ident" and t.value in self.names,
            t,
            "动画只能引用本色板声明的 @keyframes",
        )
        self.references.append((t, decorative))
        return self.names[t.value]

    def motion(self, name, tokens, anchor, decorative, supports):
        def timing(t):
            if keyword(t, *EASE):
                return t.lower_value
            check(t.type == "function" and t.lower_name == "cubic-bezier", t)
            args = groups(atoms(t.arguments), ",", t)
            check(len(args) == 4 and all(len(g) == 1 for g in args), t)
            return (
                "cubic-bezier("
                + ", ".join(number(g[0], {"": (0, 1)}) for g in args)
                + ")"
            )

        def subject(t):
            if name.startswith("animation"):
                return self.animation_name(t, decorative=decorative, supports=supports)
            return words([t], TWEEN | {"none"}, t)

        funcs = {
            "name": subject,
            "property": subject,
            "duration": lambda t: number(t, TIME),
            "delay": lambda t: number(t, TIME),
            "timing-function": timing,
            "iteration-count": lambda t: number(t, {"": (0, 10)}),
            "direction": lambda t: words([t], DIRECTION, t),
            "fill-mode": lambda t: words([t], FILL, t),
        }
        output = []
        for layer in groups(tokens, ",", anchor):
            suffix = name.partition("-")[2]
            if suffix:
                check(len(layer) == 1, anchor)
                output.append(funcs[suffix](layer[0]))
                continue
            values = {}
            for t in layer:
                if t.type == "dimension":
                    key = "delay" if "duration" in values else "duration"
                elif t.type == "function" or keyword(t, *EASE):
                    key = "timing-function"
                elif name == "animation" and t.type == "number":
                    key = "iteration-count"
                elif name == "animation" and keyword(t, *DIRECTION):
                    key = "direction"
                elif (
                    name == "animation" and keyword(t, *FILL) and not keyword(t, "none")
                ):
                    key = "fill-mode"
                else:
                    key = "name" if name == "animation" else "property"
                check(key not in values, t)
                values[key] = funcs[key](t)
            check(
                ("name" if name == "animation" else "property") in values,
                anchor,
                "动效简写须明确指定本地动画名或视觉属性",
            )
            output.append(" ".join(values[k] for k in funcs if k in values))
        return ", ".join(output)

    def render(
        self, name, tokens, anchor, *, decorative=False, supports=False, radius_limit=64
    ):
        t = tokens[0]
        if PRIVATE.fullmatch(name):
            # Private variables are color-typed. Substitution must not turn a
            # checked color into a shorthand with unchecked sizes or layers.
            check(len(tokens) == 1, anchor)
            return self.color(t, variables=False)
        if name.endswith("-color") or name == "color":
            check(
                len(tokens) == 1 or name == "border-color" and len(tokens) <= 4, anchor
            )
            if name in {"caret-color", "accent-color"} and keyword(t, "auto"):
                return "auto"
            return " ".join(map(self.color, tokens))
        if name in {"background-image", "background"}:
            layers = groups(tokens, ",", anchor)
            result = []
            for index, layer in enumerate(layers):
                if name == "background-image":
                    check(len(layer) == 1, anchor)
                    result.append(self.image(layer[0], supports=supports))
                    continue
                # A deliberately small shorthand: one image, repeat mode and
                # final color. Use the longhands for size/position/box modes.
                seen = {}
                for x in layer:
                    if keyword(x, *REPEAT):
                        key, value = "repeat", x.lower_value
                    elif (
                        keyword(x, "none")
                        or x.type == "function"
                        and x.lower_name
                        in {
                            "theme-asset",
                            "linear-gradient",
                            "radial-gradient",
                            "conic-gradient",
                        }
                    ):
                        key, value = "image", self.image(x, supports=supports)
                    else:
                        check(index == len(layers) - 1, x)
                        key, value = "color", self.color(x)
                    check(key not in seen, x)
                    seen[key] = value
                result.append(" ".join(seen.values()))
            return ", ".join(result)
        if name == "background-position":
            return ", ".join(
                self.position(layer, anchor) for layer in groups(tokens, ",", anchor)
            )
        if name == "background-size":

            def size(layer):
                if len(layer) == 1 and keyword(layer[0], "cover", "contain"):
                    return layer[0].lower_value
                check(len(layer) <= 2, anchor)
                return " ".join(
                    "auto" if keyword(x, "auto") else length(x, 2048, percent=True)
                    for x in layer
                )

            return ", ".join(size(layer) for layer in groups(tokens, ",", anchor))
        if name in {
            "background-origin",
            "background-clip",
            "background-repeat",
            "background-blend-mode",
        }:
            allowed = {
                "background-repeat": REPEAT,
                "background-blend-mode": "normal multiply screen overlay darken lighten difference exclusion soft-light hard-light".split(),
            }.get(name, BOX)
            return ", ".join(
                words(
                    layer, allowed, anchor, 1, 2 if name == "background-repeat" else 1
                )
                for layer in groups(tokens, ",", anchor)
            )
        if name in {"box-shadow", "text-shadow"}:
            return self.shadow(tokens, anchor, name == "box-shadow")
        if name == "backdrop-filter":
            return self.backdrop(tokens, anchor)
        if name in TRANSITION | ANIMATION:
            return self.motion(name, tokens, anchor, decorative, supports)
        if name.endswith("-radius"):
            sections = groups(tokens, "/", anchor, 2)
            check(
                all(len(g) <= (4 if name == "border-radius" else 2) for g in sections)
                and (len(sections) == 1 or name == "border-radius"),
                anchor,
            )
            return " / ".join(
                " ".join(
                    number(x, {"px": (9999, 9999), "%": (50, 50)})
                    if radius_limit == 64
                    and (
                        x.type == "dimension"
                        and x.lower_unit == "px"
                        and x.value == 9999
                        or x.type == "percentage"
                    )
                    else length(x, radius_limit)
                    for x in g
                )
                for g in sections
            )
        if name in {
            "border-style",
            "outline-style",
            "font-style",
            "text-decoration-line",
            "text-decoration-style",
        }:
            allowed = {
                "font-style": ["normal", "italic", "oblique"],
                "text-decoration-line": [
                    "none",
                    "underline",
                    "overline",
                    "line-through",
                ],
                "text-decoration-style": [
                    "solid",
                    "double",
                    "dotted",
                    "dashed",
                    "wavy",
                ],
            }.get(name, STYLES)
            return words(
                tokens,
                allowed,
                anchor,
                1,
                {"border-style": 4, "text-decoration-line": 3}.get(name, 1),
            )
        if name in {
            "border",
            "border-top",
            "border-right",
            "border-bottom",
            "border-left",
            "outline",
            "text-decoration",
        }:
            seen = {}
            for x in tokens:
                if sized(x, {"px", "rem"}):
                    key, value = "width", length(x, 8)
                elif name == "text-decoration" and keyword(
                    x, "underline", "overline", "line-through"
                ):
                    key, value = x.lower_value, x.lower_value
                elif keyword(
                    x, *STYLES, *(["wavy"] if name == "text-decoration" else [])
                ):
                    key, value = "style", x.lower_value
                else:
                    key, value = "color", self.color(x)
                check(key not in seen, x)
                seen[key] = value
            return " ".join(seen.values())
        if name in SPACING | {
            "border-width",
            "outline-width",
            "outline-offset",
            "letter-spacing",
            "text-decoration-thickness",
            "text-underline-offset",
        }:
            count = (
                4
                if name in {"padding", "border-width"}
                else 2
                if name in {"gap", "padding-block", "padding-inline"}
                else 1
            )
            check(len(tokens) <= count, anchor)
            return " ".join(
                length(
                    x,
                    48 if name in SPACING else 8,
                    minimum=-8 if name in {"outline-offset", "letter-spacing"} else 0,
                )
                for x in tokens
            )
        if name == "font-family":
            families = groups(tokens, ",", anchor, 8)
            check(all(len(g) == 1 for g in families), anchor)
            return ", ".join(self.family(g[0]) for g in families)
        if name in DECOR:
            if name in {"inset", "top", "right", "bottom", "left"}:
                check(len(tokens) <= (4 if name == "inset" else 1), anchor)
                return " ".join(length(x, 48) for x in tokens)
            check(len(tokens) == 1, anchor)
            if name == "content":
                check(t.type == "string" and t.value == "", t)
                return '""'
            if name == "position":
                return words(tokens, {"absolute"}, anchor)
            return number(t, {"": (-1, -1) if name == "z-index" else (0, 1)})
        check(len(tokens) == 1, anchor)
        if name == "font-weight" and keyword(t, "normal", "bold"):
            return t.lower_value
        bounds = {
            "font-size": {"px": (11, 32), "rem": (0.75, 2)},
            "font-weight": {"": (100, 900)},
            "line-height": {"": (1.1, 2.2)},
        }
        check(name in bounds, anchor, "禁止该 CSS 属性")
        return number(t, bounds[name])
