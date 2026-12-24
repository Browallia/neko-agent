import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { Window } from "happy-dom";
import { resolveThemeAsset, type ThemeAssetSlot } from "../src/lib/theme-assets.ts";
import {
  APPEARANCE_ATTRIBUTES, applyAppearance, PALETTES, persistAppearance, readAppearance, resolveTheme, THEME_MODES,
  type Appearance,
} from "../src/lib/theme.ts";

const css = readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8");
const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const bootstrap = html.match(/<script>([\s\S]*?)<\/script>/)![1];
const blocks = Array.from(css.matchAll(/([^{}]+)\{([^{}]*)\}/g));

test("built-in image slots keep the original artwork", () => {
  const assets: Record<ThemeAssetSlot, string> = {
    avatar: "avatar.png",
    welcome_morning: "03-listen.png",
    welcome_day: "02-curled.png",
    welcome_night: "04-lamp.png",
    sidebar_rest_light: "02-curled.png",
    sidebar_rest_dark: "04-lamp.png",
    empty_default: "empty.png",
    empty_search: "search-empty.png",
    dream_idle: "02-curled.png",
    dream_active: "01-dream.png",
  };
  for (const [slot, file] of Object.entries(assets)) {
    const url = resolveThemeAsset(slot as ThemeAssetSlot);
    assert.equal(url, new URL("../src/assets/" + file, import.meta.url).href);
    assert.equal(readFileSync(new URL(url)).subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
  }
});

function tokens(palette: string, mode: string) {
  const block = blocks.find(([, selector]) => selector.includes(`.theme-swatches[data-palette="${palette}"]`) &&
    selector.includes('[data-resolved-theme="dark"]') === (mode === "dark"));
  assert.ok(block);
  return new Map(Array.from(block[2].matchAll(/--([\w-]+):\s*([^;]+);/g), ([, key, value]) => [key, value]));
}

function rgb(hex: string) {
  assert.match(hex, /^#[0-9a-f]{6}$/i);
  return hex.slice(1).match(/../g)!.map(part => parseInt(part, 16) / 255);
}

function luminance(rgb: number[]) {
  const linear = rgb.map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
  return linear[0] * .2126 + linear[1] * .7152 + linear[2] * .0722;
}

for (const palette of PALETTES) for (const mode of ["light", "dark"]) {
  test(`${palette}/${mode}: full palette and workbench contrast`, t => {
    const values = tokens(palette, mode);
    // The 50 design tokens plus the derived foreground for dark code surfaces.
    assert.deepEqual([...values.keys()], [...tokens("tide", "light").keys()]);
    assert.equal(values.size, 51);
    assert.equal(values.get("on-code-dark"), tokens(palette, "dark").get("text-body"));
    let min = Infinity;
    let pairs = 0;
    function check(fg: string, bg: string, threshold = 4.5, tint = 0) {
      const ink = rgb(values.get(fg)!);
      const surface = rgb(values.get(bg)!).map((channel, i) => channel * (1 - tint) + ink[i] * tint);
      const a = luminance(ink) + .05, b = luminance(surface) + .05;
      const ratio = Math.max(a / b, b / a);
      assert.ok(ratio >= threshold, `${fg} on ${bg}: ${ratio}`);
      min = Math.min(min, ratio);
      pairs++;
    }
    for (const bg of ["bg-canvas", "bg-surface", "bg-sidebar", "bg-user-bubble", "bg-hover", "bg-active", "accent-soft"]) {
      for (const fg of ["text-primary", "text-secondary", "text-body", "accent-primary", "status-ok", "status-warn", "status-danger"]) check(fg, bg);
    }
    for (const bg of ["bg-canvas", "bg-surface", "bg-sidebar", "bg-hover"]) check("text-tertiary", bg);
    for (const bg of ["bg-canvas", "bg-surface", "bg-user-bubble"]) check("text-body", bg, 7);
    check("text-primary", "bg-canvas", 7);
    for (const bg of ["accent-button", "accent-hover"]) check("on-accent", bg);
    for (const domain of ["life", "work", "daily", "stock"]) check(`domain-${domain}`, `domain-${domain}-bg`);
    check("text-placeholder", "bg-surface");
    check("on-code-dark", "bg-code-dark", 7);
    check("status-warn", "domain-life-bg");
    for (const status of ["ok", "warn", "danger"]) {
      const recipe = css.match(new RegExp(`--status-${status}-surface: color-mix\\(in srgb, var\\(--status-${status}\\) (\\d+)%, var\\(--bg-surface\\)\\);`));
      assert.ok(recipe);
      check(`status-${status}`, "bg-surface", 4.5, Number(recipe[1]) / 100);
    }
    check("status-danger", "bg-surface", 4.5, .16); // Approval / briefing danger hover.
    t.diagnostic(`${pairs} pairs; min ${min.toFixed(2)}:1`);
  });
}

test("bootstrap matches app preferences and palette CSS before the bundle loads", () => {
  function verify(storage: Pick<Storage, "getItem">, systemDark: boolean, expected: Appearance) {
    const dataset: Record<string, string> = {};
    const style = new Map();
    const meta = { content: "" };
    runInNewContext(bootstrap, {
      localStorage: storage,
      matchMedia: () => ({ matches: systemDark }),
      document: { documentElement: { dataset, style: { setProperty: style.set.bind(style) } }, querySelector: () => meta },
    });
    const resolved = resolveTheme(expected.theme, systemDark);
    assert.deepEqual(readAppearance(storage), expected);
    assert.deepEqual(dataset, { ...expected, resolvedTheme: resolved });
    assert.equal(meta.content, tokens(expected.palette, resolved).get("bg-canvas"));
    assert.equal(style.get("--initial-canvas"), meta.content);
  }
  for (const theme of THEME_MODES) for (const palette of PALETTES) for (const systemDark of [false, true]) {
    const saved = new Map([["theme", theme], ["palette", palette]]);
    verify({ getItem: key => saved.get(key) ?? null }, systemDark, { theme, palette });
  }
  for (const invalid of [null, "unknown", "constructor", "__proto__"]) {
    verify({ getItem: () => invalid }, true, { theme: "light", palette: "tide" });
  }
  verify({ getItem() { throw new Error("blocked"); } }, true, { theme: "light", palette: "tide" });
  verify({ getItem: key => key === "theme" ? "dark" : "retired" }, false, { theme: "dark", palette: "tide" });
  verify({ getItem: key => key === "palette" ? "ink" : "retired" }, true, { theme: "light", palette: "ink" });
});

test("persist mode and palette independently; denied storage does not prevent applying them", t => {
  const window = new Window({ url: "http://localhost/" });
  t.after(() => window.close());
  Object.defineProperty(globalThis, "window", { value: window, configurable: true });
  t.after(() => { Reflect.deleteProperty(globalThis, "window"); });
  window.document.head.innerHTML = '<meta name="theme-color">';
  window.document.documentElement.style.setProperty("--bg-canvas", "#121212");
  persistAppearance("palette", "ink");
  persistAppearance("theme", "system");
  assert.deepEqual(readAppearance(window.localStorage), { theme: "system", palette: "ink" });
  persistAppearance("theme", "light");
  assert.deepEqual(readAppearance(window.localStorage), { theme: "light", palette: "ink" });
  t.mock.method(window.localStorage, "setItem", () => { throw new Error("blocked"); });
  assert.doesNotThrow(() => persistAppearance("theme", "system"));
  applyAppearance(window.document, { theme: "system", palette: "ink" }, true);
  assert.equal(window.document.documentElement.dataset.resolvedTheme, "dark");
  assert.equal(window.document.documentElement.dataset.theme, "system");
  assert.equal(window.document.querySelector('meta[name="theme-color"]')?.getAttribute("content"), "#121212");
  const root = window.document.documentElement;
  const revision = root.dataset.themeRevision;
  assert.ok(revision);
  assert.ok(APPEARANCE_ATTRIBUTES.includes("data-theme-revision"));
  applyAppearance(window.document, { theme: "system", palette: "ink" }, true);
  assert.notEqual(root.dataset.themeRevision, revision);
});

test("bootstrap applies cached plugin scalars before loading modules and ignores corrupt caches", () => {
  const win = new Window({ url: "http://localhost/" });
  const doc = win.document;
  doc.head.innerHTML = '<meta name="theme-color"><style id="neko-theme-bootstrap">@layer neko.tokens, neko.base, neko.theme, neko.guard;</style>';
  const key = "plugin:neko-theme-pine:pine";
  const shadow = {
    key, base: "hearth", name: "松风手账", fingerprint: "a".repeat(64), motion: "gentle",
    tokens: { light: { "--bg-canvas": "#f7f3ef" }, dark: { "--bg-canvas": "#202019" } },
  };
  const run = (cache: string, location: { search: string; hash: string }, theme = "light") => {
    win.localStorage.setItem("palette", key);
    win.localStorage.setItem("theme", theme);
    win.localStorage.setItem("neko.theme_cache.v1", cache);
    doc.documentElement.removeAttribute("data-plugin-palette");
    doc.documentElement.removeAttribute("data-baseline-ui");
    doc.getElementById("neko-theme-bootstrap")!.textContent = "";
    runInNewContext(bootstrap, { document: doc, localStorage: win.localStorage, matchMedia: () => ({ matches: true }),
      location, TextEncoder, URLSearchParams });
    return doc.documentElement;
  };
  const url = { search: "", hash: "" };
  const root = run(JSON.stringify(shadow), url, "system");
  assert.equal(root.dataset.palette, "hearth");
  assert.equal(root.dataset.pluginPalette, key);
  assert.equal(root.style.getPropertyValue("--initial-canvas"), "#202019");
  assert.match(doc.getElementById("neko-theme-bootstrap")!.textContent!, /@layer neko.theme.*--bg-canvas:#202019/);
  assert.equal(doc.querySelector("meta")!.getAttribute("content"), "#202019");

  for (const tokens of [{ light: { "--touch": "0px" }, dark: {} },
    { light: {}, dark: { "--bg-canvas": "#ffffff!important" } }, { light: { "--radius-md": "0px\n" }, dark: {} }]) {
    assert.equal(run(JSON.stringify({ ...shadow, tokens }), url).dataset.palette, "tide");
    assert.equal(win.localStorage.getItem("neko.theme_cache.v1"), null);
  }
  for (const bad of ["{", JSON.stringify({ ...shadow, name: "猫".repeat(3000) }), JSON.stringify({ ...shadow, key: "another" })]) {
    assert.equal(run(bad, url).dataset.palette, "tide");
    assert.equal(root.dataset.pluginPalette, undefined);
  }
  for (const safeUrl of [{ search: "?baseline-ui=1", hash: "" }, { search: "", hash: "#baseline-ui" }]) {
    assert.equal(run(JSON.stringify(shadow), safeUrl).dataset.baselineUi, "1");
    assert.equal(root.dataset.palette, "tide");
    assert.equal(root.style.getPropertyValue("--initial-canvas"), "#fffefa");
    assert.equal(doc.getElementById("neko-theme-bootstrap")!.textContent, "");
  }
  return win.close();
});
