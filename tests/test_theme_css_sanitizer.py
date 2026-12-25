"""Package CSS is accepted only through the typed, bounded AST grammar."""

import pytest

from backend.plugins.theme_css_sanitizer import sanitize_stylesheets
from backend.plugins.theme_css_values import CssError

A = '[data-neko-part="shell"]'
B = '[data-neko-part="md-root"]'
RULE = B + " { color: red; }"


def compile_css(css, **kwargs):
    data = css.encode() if isinstance(css, str) else css
    return sanitize_stylesheets({"styles/main.css": data}, **kwargs)


@pytest.mark.parametrize(
    "value",
    [
        r"\75 rl(https://example.invalid/test.png)",
        r"\75rl(example.png)",
        "u/**/rl(example.png)",
        'url("https://example.invalid/pixel")',
        "url(//example.invalid/pixel)",
        "url(data:image/svg+xml,x)",
        "url(blob:example)",
        'image-set("test.png" 1x)',
        'image("test.png")',
        'cross-fade("test.png", red)',
        "element(test)",
        'src("test.png")',
        "attr(data-secret url)",
        "env(safe-area-inset-top)",
        "expression(test)",
        "var(--arbitrary-image)",
    ],
)
def test_external_images_and_disguised_functions(value):
    with pytest.raises(CssError, match=r"CSS 2:\d+"):
        compile_css(f"{A} {{\n  background-image: {value};\n}}")


@pytest.mark.parametrize(
    "css",
    [
        '@import "test.css";',
        r'@\69 mport "test.css";',
        '@charset "utf-8";',
        '@namespace test "urn:test";',
        "@font-face { font-family: test; }",
        "@layer neko.guard {}",
        "@property --text-primary {}",
        "@scope {}",
        "@page {}",
        "@media (orientation: portrait) {}",
        "@supports selector(:has(p)) {}",
        "@supports (display: none) {}",
        "@supports (color: red !important) {}",
        "@supports (background-image: theme-asset('assets/a.png')) {}",
        f"{B} {{ @media (hover: hover) {{ color: red; }} }}",
        f"{B} {{ color: red !important; }}",
        f"{B} {{ color: red !/**/important; }}",
        B + r" { color: red !\69 mportant; }",
        B + r" { color: red \21 important; }",
    ],
)
def test_cascade_and_at_rule_policy(css):
    with pytest.raises(CssError):
        compile_css(css)


@pytest.mark.parametrize(
    ("css", "line", "column"),
    [
        ("\n/* open", 2, 1),
        ("\n\x00", 2, 1),
        ("\n\x81", 2, 1),
        (b"\n\xff", 2, 1),
        (f'{B} {{\n  "unterminated', 2, 3),
        (f"{B} {{\n  color: rgb(20", 2, 13),
        (f"{B} {{\n  color: red]", 2, 13),
        (f'{B}::before {{\n  content: "</style><script>test</script>"; }}', 2, 13),
        ("\n<!--", 2, 1),
        ("\n-->", 2, 1),
        ("\n\\", 2, 1),
    ],
)
def test_lexical_errors_report_source_coordinates(css, line, column):
    with pytest.raises(CssError) as error:
        compile_css(css)
    assert (error.value.line, error.value.column) == (line, column)


@pytest.mark.parametrize(
    "selector",
    [
        "[data-neko-protected]",
        "html",
        "body",
        "*",
        "input[value^='a']",
        "#root",
        ".shell",
        f"{B}:visited",
        f"{B}:has([data-neko-protected])",
        f"{B}+",
        f"{B} + p",
        f"{B} [href]",
        '[data-neko-part="bubble-assistant"] .ac-actions',
        f"{A} button",
        f"{A} > button",
        f"{A}::after",
        f"{B} textarea",
        f"{B} p a",
        f"{B}, body",
        f"{B}[lang='en']",
        f':root[data-resolved-theme="auto"] {B}',
        f':root[data-resolved-theme="dark"]{B}',
        '[data-neko-part="composer"]::placeholder',
        '[data-neko-part="welcome"] p::placeholder',
    ],
)
def test_selector_isolation(selector):
    with pytest.raises(CssError):
        compile_css(selector + " { background-color: red; }")


@pytest.mark.parametrize(
    "declaration",
    [
        "opacity: 0",
        "display: none",
        "visibility: hidden",
        "filter: blur(20px)",
        "transform: scale(0)",
        "width: 0",
        "height: 0",
        "position: fixed",
        "inset: 0",
        "z-index: 999999",
        "overflow: hidden",
        "clip-path: inset(100%)",
        "mask: none",
        "content-visibility: hidden",
        "pointer-events: none",
        "align-items: start",
        "flex-direction: row-reverse",
        "order: 1",
        "color: transparent",
        "font-size: 30px",
        "padding: 1px",
        "gap: 10px",
        "--text-primary: #fff",
        "--touch: 0px",
        "--bg-canvas: #fff",
        "--safe-area-top: 0px",
        "--neko-theme-css-asset-0: none",
        "--theme-a: 0 0 10000px",
        "--theme-a: var(--touch)",
    ],
)
def test_ancestor_policy_for_protected_descendants(declaration):
    with pytest.raises(CssError):
        compile_css(f'[data-neko-part="sidebar"] {{ {declaration}; }}')


@pytest.mark.parametrize(
    "declaration",
    [
        "content: '拒绝'",
        "position: fixed",
        "position: relative",
        "inset: 100%",
        "top: -100px",
        "z-index: 999999",
        "pointer-events: auto",
        "width: 100vw",
        "filter: blur(16px)",
    ],
)
def test_decorative_pseudo_cannot_overlay_controls(declaration):
    with pytest.raises(CssError):
        compile_css(f'{B}::after {{ content: ""; {declaration}; }}')


@pytest.mark.parametrize(
    "decl",
    [
        "backdrop-filter: blur(33px)",
        "backdrop-filter: blur(99px)",
        "backdrop-filter: " + "blur(2px) " * 5,
        "box-shadow: " + ",".join(["0 0 1px #fff"] * 5),
        "box-shadow: 0 0 65px red",
        "box-shadow: 0 0 64px 65px red",
        "border: 9px solid red",
        "outline-width: 9px",
        "border-radius: 65px",
        "font-size: 33px",
        "font-size: 10px",
        "font-size: 99999px",
        "line-height: 2.3",
        "line-height: 1.09",
        "padding: 49px",
        "padding: var(--theme-pad)",
        "color: var(--touch)",
        "font-family: SomeFont",
        "font-family: var(--theme-family)",
        "transition: all 1s",
        "transition-property: height",
        "animation-name: tide-page",
        "animation-iteration-count: infinite",
        "animation-duration: 11s",
        "padding: calc(1px + 1px)",
        "background: theme-asset('assets/../secret.png')",
        "background: theme-asset('assets/a.svg')",
        "background: theme-asset('styles/a.webp')",
        "background: theme-asset('assets/%2e%2e/secret.png')",
        "background: theme-asset(assets/a.png)",
    ],
)
def test_value_bounds(decl):
    with pytest.raises(CssError):
        compile_css(f"{B} {{ {decl}; }}")


def test_canonical_regeneration_font_asset_scopes_and_motion():
    css = r"""
/* source comment */
:root[data-resolved-theme="dark"] [data-neko-part="md-root"]:hover > p, [data-neko-part="bubble-user"] {
  --theme-ink: oklch(0.6 0.2 180deg);
  color: var(--theme-ink, #fff); font-family: "MatchaSans", var(--neko-base-font-sans);
  background-image: linear-gradient(180deg, rgb(255 254 250 / 88%), transparent), theme-asset("assets/grain.webp");
  padding: 48px; border: 8px solid #fff; outline-color: color-mix(in srgb, red 40%, blue);
  border-radius: 64px 9999px 50%; font-size: 32px; line-height: 2.2; animation: tide-page 2s ease;
  box-shadow: 0 0 64px 64px red, inset 1px 2px 3px red, 0 0 1px red, 0 0 1px red;
}
@media (prefers-reduced-motion: no-preference) and (min-width: 40em) {
  @supports (backdrop-filter: blur(2px)) {
    [data-neko-part="header"] { backdrop-filter: blur(32px); padding: 1px; }
    [data-neko-part="md-root"]::before { content: ""; inset: 10px; opacity: 0.5; }
  }
}
@keyframes tide-page { from { color: var(--text-primary); } to { color: #fff; } }
[data-neko-part="thinking"] { background-image: theme-asset("assets/grain.webp"); }
[data-neko-part="composer"] textarea::placeholder { color: rgb(100, 100, 100); }
[data-neko-part="md-root"] { c\6Flor: red; }
"""
    result = compile_css(css, colors={"--text-primary"}, families={"MatchaSans": 0})
    assert result == compile_css(
        css, colors={"--text-primary"}, families={"MatchaSans": 0}
    )
    assert result.assets == ("assets/grain.webp",)
    assert result.rule_count == 11
    assert result.bytes == len(css.encode())
    assert result.css.startswith("@layer neko.theme {\n")
    assert ':root[data-resolved-theme="dark"] ' in result.css
    assert (
        '[data-neko-theme-preview][data-resolved-theme="dark"] ' in result.preview_css
    )
    assert ":not(:has([data-neko-protected]))" in result.css
    assert " > p:not([data-neko-protected], [data-neko-protected] *)" in result.css
    assert "var(--neko-theme-font-0, var(--neko-base-font-sans))" in result.css
    assert result.css.count("var(--neko-theme-css-asset-0, none)") == 2
    assert "position: absolute; z-index: -1; pointer-events: none" in result.css
    assert "/*" not in result.css and "\\" not in result.css
    name = result.css.split("@keyframes ")[1].split()[0]
    assert name.startswith("neko-theme-") and name.endswith("-tide-page")
    assert f"animation: {name} 2s ease;" in result.css


def test_opacity_animation_is_pseudo_only_even_when_referenced_from_other_file():
    anim = "@keyframes glimmer { from { opacity: 0; } to { opacity: 1; } }"
    assert (
        "opacity: 0"
        in compile_css(
            f'{B}::before {{ content: ""; animation: glimmer 2s; }}' + anim
        ).css
    )
    with pytest.raises(CssError, match="opacity"):
        sanitize_stylesheets(
            {
                "one.css": f"{B} {{ animation-name: glimmer; }}".encode(),
                "two.css": anim.encode(),
            }
        )
    with pytest.raises(CssError, match="视觉属性"):
        compile_css("@keyframes glimmer { from { transform: scale(0); } }")


def test_input_bytes_and_file_boundaries():
    def padding(size):
        return b"/*" + b" " * (size - 4) + b"*/"

    assert compile_css(padding(32 * 1024)).bytes == 32 * 1024
    assert (
        sanitize_stylesheets(
            {"one": padding(16 * 1024), "two": padding(16 * 1024)}
        ).bytes
        == 32 * 1024
    )
    with pytest.raises(CssError, match="32 KiB"):
        sanitize_stylesheets({"one": padding(16 * 1024), "two": padding(16 * 1024 + 1)})
    with pytest.raises(CssError, match="未闭合"):
        sanitize_stylesheets({"one": f"{B} {{".encode(), "two": b" color: red; }"})


def test_rule_selector_declaration_token_and_nesting_limits():
    assert compile_css(RULE * 200).rule_count == 200
    with pytest.raises(CssError, match="200"):
        compile_css(RULE * 201)
    assert compile_css(",".join([B] * 8) + "{ color: red; }")
    with pytest.raises(CssError):
        compile_css(",".join([B] * 9) + "{ color: red; }")
    assert compile_css((B + "{" + "color:red;" * 10 + "}") * 100)
    with pytest.raises(CssError, match="1.?000"):
        compile_css((B + "{" + "color:red;" * 10 + "}") * 100 + RULE)

    # 4 gradients × (function + 16 color atoms + 15 commas), plus separators;
    # the 4th gradient with 14 stops gives exactly 127 significant nodes.
    def gradient(count):
        return "linear-gradient(" + ",".join(["red"] * count) + ")"

    value = ",".join([gradient(16)] * 3 + [gradient(14)])
    assert compile_css(A + "{ background-image:" + value + "; }")
    value = value.replace("red,red", "red 5%,red", 1)
    assert compile_css(A + "{ background-image:" + value + "; }")
    with pytest.raises(CssError, match="128"):
        compile_css(
            A
            + "{ background-image:"
            + value.replace("red,red", "red 5%,red", 1)
            + "; }"
        )
    wrapper = "@media (prefers-contrast: more) {"
    assert compile_css(wrapper * 2 + RULE + "}" * 2)
    with pytest.raises(CssError, match="嵌套两层"):
        compile_css(wrapper * 3 + RULE + "}" * 3)


def test_keyframe_and_asset_limits():
    frames = "from { color: red; }" * 10
    assert compile_css("".join(f"@keyframes anim-{i} {{ {frames} }}" for i in range(8)))
    with pytest.raises(CssError, match="最多 8"):
        compile_css("".join(f"@keyframes anim-{i} {{ {frames} }}" for i in range(9)))
    with pytest.raises(CssError, match="10 帧"):
        compile_css(f"@keyframes anim {{ {frames} to {{ color: blue; }} }}")
    with pytest.raises(CssError, match="10 帧"):
        compile_css(
            "@keyframes anim { 0%,10%,20%,30%,40%,50% {color:red;} 60%,70%,80%,90%,100% {color:blue;} }"
        )
    rules = [
        A + f"{{ background-image: theme-asset('assets/{i}.png'); }}" for i in range(17)
    ]
    assert len(compile_css("".join(rules[:16] + rules[:1])).assets) == 16
    with pytest.raises(CssError, match="16 个"):
        compile_css("".join(rules))


@pytest.mark.parametrize(
    "decl",
    [
        "border-radius: 50%",
        "border-radius: 9999px",
        "border-radius: 9px",
        "backdrop-filter: blur(8px)",
    ],
)
def test_shell_cannot_clip_or_reposition_native_entrances(decl):
    assert compile_css(f"{A} {{ border-radius: 8px; }}")
    with pytest.raises(CssError):
        compile_css(f"{A} {{ {decl}; }}")


@pytest.mark.parametrize("name", ["clean", "glass", "paper", "relief"])
def test_generated_textures_pass_the_unchanged_policy(name):
    from backend.plugins.theme_customization import texture_source, texture_spec
    from backend.plugins.theme_validator import builtin_palettes

    spec = texture_spec()
    delta = {
        area: spec["presets"][name] | ({} if data["blur"] else {"blur": 0})
        for area, data in spec["areas"].items()
    }
    colors = builtin_palettes()["tide"]["light"].keys() - {
        "--brand-ollama",
        "--brand-local",
    }
    result = compile_css(texture_source(delta), colors=colors, neutral_mode=True)
    if name == "clean":
        assert result.rule_count == 0
        return
    assert result.rule_count == 14  # 12 appearance rules and the mobile override.
    assert "var(--text-primary)" not in result.css
    assert "@media (max-width: 767px)" in result.css
    assert (
        '[data-neko-theme-preview]:where([data-resolved-theme="dark"])'
        in result.preview_css
    )
    for rule in result.css.splitlines()[1:-1]:
        selector, _, declarations = rule.partition(" { ")
        if 'data-neko-part="shell"' in selector:
            assert "border" not in declarations and "box-shadow" not in declarations
            assert "backdrop-filter" not in declarations
        elif 'data-neko-part="sidebar"' in selector:
            assert "border-right: 1px solid" in declarations
            assert "box-shadow" not in declarations and "border:" not in declarations
        elif "box-shadow:" in declarations:
            shadow = declarations.split("box-shadow: ")[1].split(";")[0]
            outside, inside = shadow.rsplit(", ", 1)
            assert inside.startswith("inset 0 1px 0")
            if 'data-resolved-theme="dark"' in selector:
                assert all(
                    layer.split("rgb(")[1].startswith("0 0 0 /")
                    for layer in outside.split(", ")
                )
            else:
                assert "rgb(0 0 0" not in outside
            if any(
                f'data-neko-part="{part}"' in selector
                for part in ("composer", "viz-card")
            ):
                assert "border-color:" in declarations and "border:" not in declarations
            if 'data-neko-part="bubble-assistant"' in selector:
                assert "padding: 14px 18px 13px;" in declarations
                assert "border-radius: 16px;" in declarations
