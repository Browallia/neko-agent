import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import { resolveThemeAsset } from "../src/lib/theme-assets.ts";
import { createThemeRuntime, persistThemeCache, scalarToken, themeDeclarations, THEME_CACHE,
  type ThemeChoice } from "../src/lib/theme-runtime.ts";

const image = new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" });
const appearance = { theme: "light", palette: "tide" } as const;

function theme(id: string, path: string): ThemeChoice {
  return {
    id: "paper", key: `plugin:${id}:paper`, pluginId: id, name: id, fingerprint: "a".repeat(64), enabled: true,
    extends: "hearth", tokens: { light: { "--bg-canvas": "#faf7ed" }, dark: { "--bg-canvas": "#222222" } },
    swatches: { light: ["#faf7ed", "#f7e7de", "#a55b39"], dark: ["#222222", "#333333", "#a55b39"] },
    assets: { avatar: path }, fonts: [], thinking: { preset: "cat", lines: [] }, motion: "default", contrast_warnings: [],
  };
}

async function flush() {
  await new Promise(resolve => setTimeout(resolve, 0));
}

test("late asset responses cannot replace a newer theme and lock clears created URLs", async t => {
  const win = new Window();
  t.after(() => win.close());
  const made: string[] = [], revoked: string[] = [];
  t.mock.method(URL, "createObjectURL", () => { const url = "blob:theme/" + (made.length + 1); made.push(url); return url; });
  t.mock.method(URL, "revokeObjectURL", (url: string) => { revoked.push(url); });
  const requests = new Map<string, { respond: (response: Response) => void; signal: AbortSignal }>();
  const runtime = createThemeRuntime(win.document, (path, init) => new Promise(resolve => {
    requests.set(path, { respond: resolve, signal: init!.signal! });
  }), () => assert.fail("unexpected fallback"));
  const old = theme("neko-old", "assets/old.png");
  const next = theme("neko-next", "assets/next.png");
  runtime.apply(appearance, false, old);
  runtime.apply(appearance, false, next);
  const [first, second] = [...requests.values()];
  assert.equal(first.signal.aborted, true);
  second.respond(new Response(image));
  first.respond(new Response(image));
  await flush();
  assert.deepEqual(made, ["blob:theme/1"]);
  assert.equal(resolveThemeAsset("avatar"), made[0]);
  const root = win.document.documentElement;
  assert.equal(root.dataset.pluginPalette, next.key);
  assert.equal(root.dataset.palette, "hearth");
  assert.match(win.document.getElementById("neko-plugin-theme")!.textContent!, /@layer neko.theme/);
  runtime.stop();
  runtime.apply(appearance, false);
  assert.equal(second.signal.aborted, true);
  assert.deepEqual(revoked, made);
  assert.ok(!resolveThemeAsset("avatar").startsWith("blob:"));
  assert.equal(root.dataset.pluginPalette, undefined);
  assert.equal(root.dataset.palette, "tide");
});

test("404/409 retire the theme and an invalid MIME type never becomes an object URL", async t => {
  const win = new Window();
  t.after(() => win.close());
  const api = t.mock.fn(async () => new Response(new Blob(["wrong"], { type: "image/svg+xml" })));
  const create = t.mock.method(URL, "createObjectURL", () => "blob:unreachable");
  const fallback = t.mock.fn((_choice: ThemeChoice) => {});
  const runtime = createThemeRuntime(win.document, api, fallback);
  runtime.apply(appearance, false, theme("neko-invalid", "assets/wrong.png"));
  await flush();
  assert.equal(create.mock.callCount(), 0);
  assert.equal(fallback.mock.callCount(), 0);
  const stale = createThemeRuntime(win.document, async () => { throw Object.assign(new Error(), { status: 409 }); }, fallback);
  const choice = theme("neko-stale", "assets/stale.png");
  stale.apply(appearance, false, choice);
  await flush();
  assert.deepEqual(fallback.mock.calls[0].arguments, [choice, false]);
  runtime.stop();
  stale.stop();
});

test("only approved scalars enter the style and cache", () => {
  assert.ok(scalarToken("--radius-md", "12px"));
  assert.ok(scalarToken("--scene-filter", "hue-rotate(-8deg) saturate(0.92)"));
  for (const value of ["12px !important", "12px\n", "url(blob:evil)", "\\75rl(foo)", "x;abc:0", "none}</style>"]) {
    assert.equal(scalarToken("--radius-md", value), false);
  }
  const palette = theme("neko-theme", "assets/logo.png");
  Object.assign(palette.tokens.light, { "--touch": "0px", "--font-sans": "serif", "--radius-md": "12px" });
  const values = new Map<string, string>();
  persistThemeCache({ setItem: (key, value) => { values.set(key, value); }, removeItem: key => { values.delete(key); } }, palette);
  const saved = JSON.parse(values.get(THEME_CACHE)!);
  assert.deepEqual(saved.tokens.light, { "--bg-canvas": "#faf7ed", "--radius-md": "12px" });
  assert.equal(Object.hasOwn(saved, "assets"), false);
  assert.deepEqual(themeDeclarations(palette.tokens.light), {
    "--bg-canvas": "#faf7ed", "--radius-md": "12px", "--font-sans": "var(--neko-base-font-serif)",
  });
});

test("local font faces use a Blob URL and both resources are retired together", async t => {
  const win = new Window();
  t.after(() => win.close());
  const fonts = new Set();
  Object.defineProperty(win.document, "fonts", { value: fonts });
  const Font = class {
    family: string;
    source: string;
    constructor(family: string, source: string) { this.family = family; this.source = source; }
    async load() { return this; }
  };
  t.mock.method(URL, "createObjectURL", () => "blob:theme/font");
  const revoke = t.mock.method(URL, "revokeObjectURL", () => {});
  const before = Object.getOwnPropertyDescriptor(globalThis, "FontFace");
  Object.defineProperty(globalThis, "FontFace", { value: Font, configurable: true });
  t.after(() => {
    if (before) Object.defineProperty(globalThis, "FontFace", before);
    else Reflect.deleteProperty(globalThis, "FontFace");
  });
  const runtime = createThemeRuntime(win.document,
    async () => new Response(new Blob(["wOF2"], { type: "font/woff2" })), () => assert.fail("unexpected fallback"));
  const choice = theme("neko-font", "assets/unused.png");
  choice.assets = {};
  choice.fonts = [{ family: "Theme Serif", src: "assets/serif.woff2", style: "normal", weight: "400" }];
  choice.tokens.light["--font-sans"] = '"Theme Serif", var(--neko-base-font-sans)';
  runtime.apply(appearance, false, choice);
  await flush();
  assert.equal(fonts.size, 1);
  const face = [...fonts][0] as InstanceType<typeof Font>;
  assert.equal(face.source, 'url("blob:theme/font")');
  assert.ok(win.document.getElementById("neko-plugin-theme")?.textContent?.includes(face.family));
  runtime.stop();
  assert.equal(fonts.size, 0);
  assert.deepEqual(revoke.mock.calls[0].arguments, ["blob:theme/font"]);
});
