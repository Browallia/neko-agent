import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import { resolveThemeAsset } from "../src/lib/theme-assets.ts";
import { createThemeRuntime, fetchThemeAsset, persistThemeCache, safeCompiledCss, scalarToken,
  themeBlockKey, themeDeclarations, THEME_CACHE, MAX_CACHE_BYTES,
  type ThemeChoice } from "../src/lib/theme-runtime.ts";

// Use deterministic in-memory bytes. Blob streaming can span several event
// loop iterations and leak a late success into the next test's URL mocks.
const image = new Uint8Array([137, 80, 78, 71]);
function imageResponse() {
  return new Response(image, { headers: { "Content-Type": "image/png" } });
}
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
  second.respond(imageResponse());
  first.respond(imageResponse());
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
  choice.custom_css = {
    css: '@layer neko.theme {\n[data-neko-part="md-root"] { font-family: var(--neko-theme-font-0, var(--neko-base-font-sans)); }\n}',
    assets: [], rule_count: 1, bytes: 101, config_hash: "b".repeat(16),
  };
  runtime.apply(appearance, false, choice);
  await flush();
  assert.equal(fonts.size, 1);
  const face = [...fonts][0] as InstanceType<typeof Font>;
  assert.equal(face.source, 'url("blob:theme/font")');
  assert.ok(win.document.getElementById("neko-plugin-theme")?.textContent?.includes(`--neko-theme-font-0: "${face.family}"`));
  runtime.stop();
  assert.equal(fonts.size, 0);
  assert.deepEqual(revoke.mock.calls[0].arguments, ["blob:theme/font"]);
});


const packageCss = {
  css: '@layer neko.theme {\n[data-neko-part="shell"] { background-image: var(--neko-theme-css-asset-0, none); }\n}',
  assets: ["assets/grain.png"], rule_count: 1, bytes: 140, config_hash: "b".repeat(16),
};

test("compiled CSS binds one request per authenticated path and stop removes style and blobs", async t => {
  const win = new Window();
  t.after(() => win.close());
  const create = t.mock.method(URL, "createObjectURL", () => "blob:theme/grain");
  const revoke = t.mock.method(URL, "revokeObjectURL", () => {});
  const answer = Promise.withResolvers<Response>();
  const api = t.mock.fn((_path: string, _init?: RequestInit) => answer.promise);
  const runtime = createThemeRuntime(win.document, api, () => assert.fail("unexpected fallback"));
  const choice = { ...theme("neko-with-css", "assets/grain.png"), custom_css: packageCss };
  runtime.apply(appearance, false, choice);
  const style = win.document.getElementById("neko-plugin-theme")!;
  assert.ok(style.textContent?.endsWith(packageCss.css));
  assert.doesNotMatch(style.textContent!, /blob:/);
  assert.equal(api.mock.callCount(), 1);
  assert.match(api.mock.calls[0].arguments[0], /theme\/assets\/assets\/grain.png\?fingerprint=/);
  assert.equal(api.mock.calls[0].arguments[1]?.redirect, "error");
  answer.resolve(imageResponse());
  await flush();
  assert.match(style.textContent!, /--neko-theme-css-asset-0: url\("blob:theme\/grain"\)/);
  assert.ok(style.textContent?.endsWith(packageCss.css));
  runtime.stop();
  assert.equal(win.document.getElementById("neko-plugin-theme"), null);
  assert.equal(win.document.documentElement.dataset.nekoPackageStyles, undefined);
  assert.equal(api.mock.calls[0].arguments[1]?.signal?.aborted, true);
  assert.equal(create.mock.callCount(), 1);
  assert.deepEqual(revoke.mock.calls[0].arguments, ["blob:theme/grain"]);
});

test("only the compiler's single layer is consumed, and block keys separate effective CSS", async t => {
  assert.ok(safeCompiledCss(packageCss.css));
  for (const text of ["url(x)", "!</style>", "!important", "\\75rl(x)", "@import 'x'", "@layer neko.guard {}", "} body { color: red;"]) {
    assert.equal(safeCompiledCss(`@layer neko.theme {\n${text}\n}`), false);
  }
  const win = new Window();
  t.after(() => win.close());
  const fail = t.mock.fn((_choice: ThemeChoice, _collapsed: boolean) => {});
  const api = t.mock.fn(async () => imageResponse());
  const runtime = createThemeRuntime(win.document, api, fail);
  const choice = { ...theme("neko-invalid", "assets/a.png"), custom_css: { ...packageCss, css: "</style>" } };
  runtime.apply(appearance, false, choice);
  assert.deepEqual(fail.mock.calls[0].arguments, [choice, true]);
  assert.equal(api.mock.callCount(), 0);
  assert.equal(win.document.getElementById("neko-plugin-theme"), null);
  runtime.stop();
  assert.notEqual(themeBlockKey(choice.pluginId, choice.fingerprint, packageCss), themeBlockKey(choice.pluginId, choice.fingerprint));
  assert.notEqual(themeBlockKey(choice.pluginId, choice.fingerprint, packageCss),
    themeBlockKey(choice.pluginId, choice.fingerprint, { ...packageCss, config_hash: "c".repeat(16) }));
});

test("stylesheet bytes do not count toward the scalar snapshot and an oversized scalar snapshot is cleared", () => {
  const choice = { ...theme("neko-cache", "assets/a.png"), custom_css: { ...packageCss, css: "x".repeat(32768) } };
  const saved = new Map<string, string>();
  const storage = { setItem: (key: string, value: string) => { saved.set(key, value); }, removeItem: (key: string) => { saved.delete(key); } };
  persistThemeCache(storage, choice);
  const raw = saved.get(THEME_CACHE)!;
  assert.ok(Buffer.byteLength(raw) <= MAX_CACHE_BYTES);
  assert.doesNotMatch(raw, /custom_css|asset|config_hash/);
  persistThemeCache(storage, { ...choice, name: "主题".repeat(2000) });
  assert.ok(!saved.has(THEME_CACHE));
});

test("asset path defense and HTTP/MIME/size checks never accept an off-contract response", async t => {
  const identity = theme("neko-cache", "assets/a.png");
  const signal = new AbortController().signal;
  const request = t.mock.fn(async () => imageResponse());
  for (const path of ["assets/../a.png", "assets/a.svg", "assets/%2e%2e/a.png", "https://example.invalid/a.png"]) {
    await assert.rejects(fetchThemeAsset(request, identity, path, signal));
  }
  assert.equal(request.mock.callCount(), 0);
  await assert.rejects(fetchThemeAsset(async () => new Response(image, { status: 401 }), identity, "assets/a.png", signal), { status: 401 });
  const tooLarge = new Blob([new Uint8Array(1024 * 1024 + 1)], { type: "image/png" });
  await assert.rejects(fetchThemeAsset(async () => new Response(tooLarge), identity, "assets/a.png", signal));
});

test("split wallpaper follows mode, an absent upload degrades locally, and stopping releases the shared slot URL", async t => {
  const win = new Window();
  t.after(() => win.close());
  const ref = "user/usr_aaaaaaaaaaaaaaaaaaaaaaaa.png";
  const missing = "user/usr_bbbbbbbbbbbbbbbbbbbbbbbb.png";
  const { defaultWallpaper } = await import("../src/lib/theme-wallpaper.ts");
  const choice = theme("neko-wallpaper", ref);
  const defaults = defaultWallpaper();
  choice.wallpaper = { ...defaults, mode: "split", light: { ...defaults.light, image: ref }, dark: { ...defaults.dark, image: missing } };
  const make = t.mock.method(URL, "createObjectURL", () => "blob:theme/wallpaper");
  const revoke = t.mock.method(URL, "revokeObjectURL", (_url: string) => {});
  const api = t.mock.fn(async (path: string) => path.includes("bbbb") ? new Response(null, { status: 404 }) : imageResponse());
  const runtime = createThemeRuntime(win.document, api, () => assert.fail("missing personal asset must not retire the whole theme"));
  runtime.apply(appearance, false, choice);
  await flush();
  assert.equal(api.mock.callCount(), 2);
  assert.equal(make.mock.callCount(), 1);
  const root = win.document.documentElement;
  assert.equal(root.dataset.nekoWallpaper, "1");
  assert.equal(resolveThemeAsset("avatar"), "blob:theme/wallpaper");
  runtime.apply({ ...appearance, theme: "dark" }, false, choice);
  assert.equal(root.dataset.nekoWallpaper, undefined);
  assert.equal(root.dataset.pluginPalette, choice.key);
  assert.doesNotMatch(win.document.getElementById("neko-plugin-theme")!.textContent!, /--neko-wp-image/);
  const saved = new Map<string, string>();
  persistThemeCache({ setItem: (key, value) => { saved.set(key, value); }, removeItem: key => { saved.delete(key); } }, choice);
  const raw = saved.get(THEME_CACHE)!;
  assert.ok(Buffer.byteLength(raw) <= MAX_CACHE_BYTES);
  assert.doesNotMatch(raw, /"wallpaper"|user\/usr_|blob:|--neko-wp-/);
  runtime.stop();
  assert.deepEqual(revoke.mock.calls.map(call => call.arguments), [["blob:theme/wallpaper"]]);
});

test("a wallpaper fetch permits a large verified bitmap without raising the illustration limit", async () => {
  const blob = new Blob([new Uint8Array(1024 ** 2 + 1)], { type: "image/webp" });
  const ref = "user/usr_aaaaaaaaaaaaaaaaaaaaaaaa.webp";
  const choice = theme("neko-wallpaper", ref);
  const api = async (path: string) => {
    assert.equal(path, "plugins/neko-wallpaper/theme/uploads/usr_aaaaaaaaaaaaaaaaaaaaaaaa.webp");
    return new Response(blob);
  };
  const signal = new AbortController().signal;
  await assert.rejects(fetchThemeAsset(api, choice, ref, signal));
  assert.equal((await fetchThemeAsset(api, choice, ref, signal, true)).size, blob.size);
});
