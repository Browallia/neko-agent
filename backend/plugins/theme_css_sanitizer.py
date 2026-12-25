"""Fail-closed compiler for the static-theme package stylesheet contract."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import SimpleNamespace

import tinycss2

from .manifest import safe_doc_path
from .theme_css_values import (
    ANIMATION,
    DECOR,
    PRIVATE,
    PROPERTIES,
    SPACING,
    TRANSITION,
    TWEEN,
    TYPO,
    VISUAL,
    CssError,
    Values,
    atoms,
    check,
    groups,
    keyword,
    literal,
    number,
)

MAX_PALETTE_CSS = 32 * 1024
MAX_PACKAGE_CSS = 64 * 1024
MAX_CSS_ASSETS = 16
MAX_RULES = 200
MAX_DECLARATIONS = 1000
MAX_KEYFRAMES = 8
IMAGE_EXTENSIONS = {".png", ".jpeg", ".jpg", ".webp"}
ANCESTORS = {"shell", "sidebar", "chat-thread", "bubble-assistant", "header"}
LEAVES = {
    "welcome": {"h1", "h2", "p", "strong", "em"},
    "bubble-user": {"p", "strong", "em", "code"},
    "composer": {"textarea"},
    "thinking": set(),
    "md-root": set(
        "h1 h2 h3 h4 h5 h6 p blockquote a hr code pre ul ol li strong em".split()
    ),
    "md-code": {"pre", "code"},
    "md-table": {"thead", "tbody", "tr", "th", "td"},
    "viz-card": set(),
}
PROTECTED = "[data-neko-protected]"
PREVIEW = "[data-neko-theme-preview]"
EXCLUDE = f":not({PROTECTED}, {PROTECTED} *)"
EXCLUDE_PREVIEW = f":not({PREVIEW}, {PREVIEW} *)"
NO_PROTECTED_CHILDREN = f":not(:has({PROTECTED}))"
ESCAPE = re.compile(r"\\(?:[a-fA-F0-9]{1,6}[\t\n ]?|[^a-fA-F0-9])")
KEYFRAME_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
UNSAFE_OUTPUT = re.compile(r"[<\\!]|-->|\burl\s*\(|@import", re.IGNORECASE)


def location(text, offset):
    return SimpleNamespace(
        source_line=text.count("\n", 0, offset) + 1,
        source_column=offset - text.rfind("\n", 0, offset),
    )


def preflight(text):
    # CSS Syntax repairs some EOFs (blocks, comments, strings). Require an
    # explicitly closed source before tinycss2 builds the actual AST.
    if bad := re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f<]|-->", text):
        raise CssError(location(text, bad.start()), "禁止控制字符或 HTML 标记")
    stack = []
    i = 0
    while i < len(text):
        char = text[i]
        if char in "'\"":
            start = i
            i += 1
            while i < len(text) and text[i] not in (char, "\n"):
                if text[i] == "\\" and (escape := ESCAPE.match(text, i)):
                    i = escape.end()
                else:
                    i += 1
            if i == len(text) or text[i] != char:
                raise CssError(location(text, start), "未闭合的 CSS 字符串")
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                raise CssError(location(text, i), "未闭合的 CSS 注释")
            i = end + 1
        elif char == "\\":
            escape = ESCAPE.match(text, i)
            if not escape or escape.group() == "\\\n":
                raise CssError(location(text, i), "无效的 CSS 转义")
            i = escape.end() - 1
        elif char in "{[(":
            stack.append((char, i))
            if len(stack) > 16:
                raise CssError(location(text, i), "CSS 词法嵌套过深")
        elif char in "}])":
            if not stack or stack.pop()[0] != {"}": "{", "]": "[", ")": "("}[char]:
                raise CssError(location(text, i), "不匹配的 CSS 括号")
        i += 1
    if stack:
        raise CssError(location(text, stack[-1][1]), "未闭合的 CSS 括号")


@dataclass(frozen=True)
class Selector:
    part: str
    mode: str = ""
    state: str = ""
    sub: str = ""
    pseudo: str = ""

    @property
    def decorative(self):
        return self.pseudo in {"before", "after"}

    def emit(self, preview, neutral_mode=False):
        mode = f'[data-resolved-theme="{self.mode}"]' if self.mode else ""
        if neutral_mode and mode:
            prefix = f"{PREVIEW}:where({mode})" if preview else f":where(:root{mode})"
        else:
            prefix = (PREVIEW if preview else ":root" if mode else "") + mode
        if prefix:
            prefix += " "
        # Protect both the selected endpoint and (for leaves) its entire subtree;
        # keep the filter valid if the host DOM later adds a protected surface.
        exclude = EXCLUDE + ("" if preview else EXCLUDE_PREVIEW)
        root = f'[data-neko-part="{self.part}"]{exclude}'
        if self.part in LEAVES:
            root += NO_PROTECTED_CHILDREN
        return (
            prefix
            + root
            + self.state
            + (self.sub + exclude if self.sub else "")
            + (f"::{self.pseudo}" if self.pseudo else "")
        )

    def permits(self, name):
        if PRIVATE.fullmatch(name):
            return not self.pseudo
        if self.pseudo in {"selection", "placeholder"}:
            return name in {
                "color",
                "background-color",
                "text-shadow",
                "text-decoration-color",
            }
        if self.decorative:
            return name in VISUAL | DECOR | ANIMATION | TRANSITION
        if name in VISUAL:
            # Filtering the entire shell/thread creates a new containing block
            # for fixed mobile entrances and potentially very large layers.
            return name != "backdrop-filter" or self.part not in {
                "shell",
                "chat-thread",
            }
        if self.part in ANCESTORS:
            # No inherited typography on approval/login ancestors. Only the two
            # small, local surfaces may add bounded padding (never overall gaps).
            return (
                self.part in {"bubble-assistant", "header"}
                and name in SPACING
                and name.startswith("padding")
            )
        return name in TYPO | SPACING | ANIMATION | TRANSITION


def attribute(t, name, allowed):
    check(t.type == "[] block", t, f'需要 [{name}="…"] 选择器')
    args = atoms(t.content)
    check(
        len(args) == 3
        and args[0].type == "ident"
        and args[0].value == name
        and literal(args[1], "=")
        and args[2].type == "string"
        and args[2].value in allowed,
        t,
        f"无效的 {name} 选择器",
    )
    return args[2].value


def parse_selector(tokens, anchor):
    tokens = [t for t in tokens if t.type != "comment"]
    while tokens and tokens[0].type == "whitespace":
        tokens.pop(0)
    while tokens and tokens[-1].type == "whitespace":
        tokens.pop()
    check(tokens, anchor, "选择器为空")

    def pop():
        check(tokens, anchor, "选择器不完整")
        return tokens.pop(0)

    def whitespace():
        had = False
        while tokens and tokens[0].type == "whitespace":
            pop()
            had = True
        return had

    mode = state = sub = pseudo = ""
    if literal(tokens[0], ":"):
        pop()
        t = pop()
        check(keyword(t, "root"), t, "只允许明暗色模式前缀")
        mode = attribute(pop(), "data-resolved-theme", {"light", "dark"})
        check(whitespace(), t, "模式前缀后须有空格")
    part = attribute(pop(), "data-neko-part", ANCESTORS | LEAVES.keys())
    if (
        tokens
        and literal(tokens[0], ":")
        and (len(tokens) < 2 or not literal(tokens[1], ":"))
    ):
        pop()
        t = pop()
        check(
            keyword(t, "hover", "focus-within", "focus-visible", "active"),
            t,
            "禁止该状态伪类",
        )
        state = ":" + t.lower_value
    descendant = whitespace()
    if tokens and (descendant or literal(tokens[0], ">")):
        direct = literal(tokens[0], ">")
        if direct:
            pop()
            whitespace()
        t = pop()
        check(keyword(t, *LEAVES.get(part, ())), t, "禁止选择该部位内的后代")
        sub = (" > " if direct else " ") + t.lower_value
    if tokens:
        t = pop()
        check(literal(t, ":"), t, "禁止该选择器后缀")
        t = pop()
        check(literal(t, ":"), t)
        t = pop()
        check(
            part in LEAVES
            and keyword(t, "before", "after", "selection", "placeholder"),
            t,
            "仅视觉叶子部位允许伪元素",
        )
        pseudo = t.lower_value
        check(
            pseudo != "placeholder" or sub.strip(" >") == "textarea",
            t,
            "::placeholder 仅用于 composer 的 textarea",
        )
    check(not tokens, tokens[0] if tokens else anchor, "选择器包含不支持的语法")
    return Selector(part, mode, state, sub, pseudo)


@dataclass(frozen=True)
class Stylesheet:
    css: str
    preview_css: str
    assets: tuple[str, ...]
    rule_count: int
    bytes: int
    declaration_count: int
    keyframe_count: int


class Compiler:
    def __init__(self, colors, families, aliases, allow_assets, neutral_mode):
        self.neutral_mode = neutral_mode
        self.aliases = aliases
        self.allow_assets = allow_assets
        self.assets = {}
        self.rules = self.count = 0
        self.values = Values(colors, families, self.asset)
        self.opacity_frames = set()

    def asset(self, t):
        check(self.allow_assets, t, "用户样式不支持资源引用")
        path = t.value
        check(
            safe_doc_path(path)
            and path.startswith("assets/")
            and PurePosixPath(path).suffix.lower() in IMAGE_EXTENSIONS,
            t,
            "theme-asset 仅允许包内 assets/ 下的 PNG / JPEG / WebP",
        )
        check(
            path in self.assets or len(self.assets) < MAX_CSS_ASSETS,
            t,
            "CSS 最多引用 16 个不同图片",
        )
        index = self.assets.setdefault(path, len(self.assets))
        return f"var(--neko-theme-css-asset-{index}, none)"

    @staticmethod
    def rule_list(content):
        return tinycss2.parse_rule_list(
            content, skip_comments=True, skip_whitespace=True
        )

    def add_rule(self, rule):
        self.rules += 1
        check(self.rules <= MAX_RULES, rule, "色板最多 200 条 CSS 规则")

    def declarations(self, content, selectors=(), animation=None):
        result = []
        for d in tinycss2.parse_declaration_list(
            content, skip_comments=True, skip_whitespace=True
        ):
            check(d.type == "declaration", d, "无效的 CSS 声明或嵌套规则")
            self.count += 1
            check(self.count <= MAX_DECLARATIONS, d, "色板最多 1000 条 CSS 声明")
            check(not d.important, d, "禁止 !important")
            name = d.name if d.name.startswith("--") else d.lower_name
            if animation is None:
                check(
                    all(s.permits(name) for s in selectors),
                    d,
                    f"该部位禁止属性 {name!r}",
                )
            else:
                check(
                    name in (TWEEN - {"background-color"}) | {"opacity"},
                    d,
                    "动画帧仅允许受限视觉属性",
                )
                if name == "opacity":
                    self.opacity_frames.add(animation)
            tokens = self.value_tokens(d.value, d)
            value = self.values.render(
                name,
                tokens,
                d,
                decorative=bool(selectors and all(s.decorative for s in selectors)),
                radius_limit=8
                if any(s.part in {"shell", "sidebar"} for s in selectors)
                else 64,
            )
            result.append(f"{name}: {value};")
        return " ".join(result)

    @staticmethod
    def value_tokens(raw, anchor):
        tokens = atoms(raw)
        todo = list(tokens)
        count = 0
        while todo:
            t = todo.pop()
            count += 1
            check(count <= 128, t, "单个 CSS 值最多 128 个 token")
            check(
                t.type
                not in {
                    "error",
                    "url",
                    "() block",
                    "[] block",
                    "{} block",
                    "at-keyword",
                }
                and not literal(t, "!"),
                t,
                "禁止 URL、! 或无效 CSS token",
            )
            if t.type == "function":
                todo.extend(atoms(t.arguments))
        check(tokens, anchor, "CSS 值不能为空")
        return tokens

    def conditions(self, rule):
        at = rule.lower_at_keyword
        tokens = atoms(rule.prelude)
        values = []
        connectors = []
        for i, t in enumerate(tokens):
            if i % 2:
                check(
                    keyword(t, "and", "or") or at == "media" and literal(t, ","),
                    t,
                    "不支持的条件连接符",
                )
                connectors.append(t.lower_value if t.type == "ident" else t.value)
                continue
            check(t.type == "() block", t, "只允许简单的括号条件，不允许 selector()")
            args = atoms(t.content)
            check(
                len(args) >= 3 and args[0].type == "ident" and literal(args[1], ":"),
                t,
                "条件须为 (名称: 值)",
            )
            name = args[0].lower_value
            if at == "supports":
                check(name in PROPERTIES - DECOR, t, "@supports 只允许白名单属性")
                values.append(
                    f"({name}: {self.values.render(name, self.value_tokens(args[2:], t), t, supports=True)})"
                )
                continue
            allowed = {
                "prefers-color-scheme": ("light", "dark"),
                "prefers-reduced-motion": ("no-preference", "reduce"),
                "prefers-contrast": ("no-preference", "more", "less", "custom"),
                "pointer": ("none", "coarse", "fine"),
                "any-pointer": ("none", "coarse", "fine"),
                "hover": ("none", "hover"),
                "any-hover": ("none", "hover"),
            }
            check(
                len(args) == 3
                and (name in allowed or name in {"width", "min-width", "max-width"}),
                t,
                "禁止该 @media 条件",
            )
            if name in allowed:
                check(keyword(args[2], *allowed[name]), args[2])
                value = args[2].lower_value
            else:
                value = number(
                    args[2], {"px": (0, 4000), "em": (0, 250), "rem": (0, 250)}
                )
            values.append(f"({name}: {value})")
        check(
            1 <= len(values) <= 8 and len(connectors) < len(values),
            rule,
            "无效的 CSS 条件",
        )
        check(
            set(connectors) <= ({"and", ","} if at == "media" else {"and"})
            or set(connectors) == {"or"}
            and at == "supports",
            rule,
            "不支持混合条件运算符",
        )
        return values[0] + "".join(
            (", " if c == "," else f" {c} ") + v
            for c, v in zip(connectors, values[1:], strict=True)
        )

    def register(self, rules, prefix):
        for rule in rules:
            if rule.type != "at-rule" or rule.lower_at_keyword != "keyframes":
                continue
            args = atoms(rule.prelude)
            check(
                len(args) == 1
                and args[0].type == "ident"
                and KEYFRAME_NAME.fullmatch(args[0].value)
                and rule.content is not None,
                rule,
                "无效的本地动画名称或内容",
            )
            name = args[0].value
            check(
                name not in self.values.names and len(self.values.names) < MAX_KEYFRAMES,
                rule,
                "@keyframes 名称不能重复，且色板最多 8 个动画",
            )
            self.values.names[name] = f"neko-theme-{prefix}-{name}"

    def selectors(self, tokens, rule):
        clean = atoms(tokens)
        if len(clean) == 1 and clean[0].type == "ident" and clean[0].value in self.aliases:
            return [Selector(part) for part in self.aliases[clean[0].value]]
        return [parse_selector(tokens, rule)]

    def emit(self, rules, depth=0):
        css, preview = [], []
        for rule in rules:
            self.add_rule(rule)
            if rule.type == "qualified-rule":
                selectors = [
                    selector
                    for part in groups(rule.prelude, ",", rule, 8)
                    for selector in self.selectors(part, rule)
                ]
                check(len(selectors) <= 8, rule, "单条规则最多包含 8 个部位")
                declarations = self.declarations(rule.content, selectors)
                # Segment mixed selector lists so generated pseudo-element
                # geometry never lands on a real element or ::selection.
                for decorative in (False, True):
                    targets = [s for s in selectors if s.decorative == decorative]
                    if not targets or not declarations:
                        continue
                    value = declarations
                    if decorative:
                        value += " position: absolute; z-index: -1; pointer-events: none; max-inline-size: 48px; max-block-size: 48px; overflow: clip;"
                    css.append(
                        ", ".join(s.emit(False, self.neutral_mode) for s in targets)
                        + f" {{ {value} }}"
                    )
                    preview.append(
                        ", ".join(s.emit(True, self.neutral_mode) for s in targets)
                        + f" {{ {value} }}"
                    )
                continue
            check(
                rule.type == "at-rule" and rule.content is not None,
                rule,
                "无效的规则或禁用的 @ 规则",
            )
            at = rule.lower_at_keyword
            if at in {"media", "supports"}:
                check(depth < 2, rule, "@media / @supports 最多嵌套两层")
                condition = self.conditions(rule)
                inner, scoped = self.emit(self.rule_list(rule.content), depth + 1)
                css.append(f"@{at} {condition} {{ {inner} }}")
                preview.append(f"@{at} {condition} {{ {scoped} }}")
                continue
            check(at == "keyframes" and depth == 0, rule, "禁止该 @ 规则或嵌套方式")
            name = atoms(rule.prelude)[0].value
            frames = self.rule_list(rule.content)
            check(1 <= len(frames) <= 10, rule, "单个动画须有 1–10 帧")
            values = []
            frame_count = 0
            for frame in frames:
                self.add_rule(frame)
                check(frame.type == "qualified-rule", frame, "无效的动画帧")
                stops = []
                for stop in groups(atoms(frame.prelude), ",", frame, 10):
                    frame_count += 1
                    check(frame_count <= 10, frame, "单个动画须有 1–10 帧")
                    check(len(stop) == 1, frame)
                    t = stop[0]
                    stops.append(
                        "0%"
                        if keyword(t, "from")
                        else "100%"
                        if keyword(t, "to")
                        else number(t, {"%": (0, 100)})
                    )
                values.append(
                    f"{', '.join(stops)} {{ {self.declarations(frame.content, animation=name)} }}"
                )
            value = f"@keyframes {self.values.names[name]} {{ {' '.join(values)} }}"
            css.append(value)
            preview.append(value)
        return "\n".join(css), "\n".join(preview)


def sanitize_stylesheets(
    sources,
    *,
    colors=(),
    families=None,
    namespace="",
    aliases=None,
    allow_assets=True,
    neutral_mode=False,
):
    """Compile independently closed UTF-8 files into one palette stylesheet.

    Generated effects keep mode scoping without a specificity bonus, so the
    user's final hand-written rules can still override them in source order.
    """
    size = sum(map(len, sources.values()))
    check(size <= MAX_PALETTE_CSS, location("", 0), "单色板 CSS 不得超过 32 KiB")
    rules = []
    compiler = Compiler(colors, families or {}, aliases or {}, allow_assets, neutral_mode)
    for path, data in sources.items():
        try:
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError as error:
            prefix = (
                data[: error.start]
                .decode("utf-8")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            raise CssError(
                location(prefix, len(prefix)), f"{path} 必须为合法 UTF-8"
            ) from None
        preflight(text)
        rules.extend(
            tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True)
        )
    prefix = hashlib.sha256(
        namespace.encode() + b"\0" + b"\0".join(sources.values())
    ).hexdigest()[:16]
    compiler.register(rules, prefix)
    css, preview = compiler.emit(rules)
    for token, decorative in compiler.values.references:
        check(
            decorative or token.value not in compiler.opacity_frames,
            token,
            "包含 opacity 的动画仅能用于装饰伪元素",
        )
    css = f"@layer neko.theme {{\n{css}\n}}"
    preview = f"@layer neko.theme {{\n{preview}\n}}"
    check(
        not UNSAFE_OUTPUT.search(css) and not UNSAFE_OUTPUT.search(preview),
        location("", 0),
        "禁止输出不安全的 CSS",
    )
    return Stylesheet(
        css, preview, tuple(compiler.assets), compiler.rules, size, compiler.count, len(compiler.values.names)
    )
