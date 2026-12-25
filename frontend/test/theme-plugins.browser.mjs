import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import test, { after, before } from "node:test";
import { mkdir, readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

const rootDir = fileURLToPath(new URL("..", import.meta.url));
const ID = "neko-theme-pine";
const KEY = `plugin:${ID}:pine`;
const FP = "a".repeat(64);
const ARTWORK = await readFile(new URL("../src/assets/avatar.png", import.meta.url));
const palette = {
  id: "pine", name: "松风手账", english_name: "Pine", description: "暖米纸 × 松针绿", extends: "tide",
  assets: { avatar: "assets/pine.png" }, fonts: [],
  motion: "default", thinking: { preset: "cat", lines: ["正在泡一壶煎茶，稍等一下…"] }, contrast_warnings: [],
  tokens: { light: { "--bg-canvas": "#fdfcf6", "--accent-primary": "#276b5b", "--radius-md": "16px" },
    dark: { "--bg-canvas": "#212622", "--accent-primary": "#add6b9" } },
  swatches: { light: ["#fdfcf6", "#e5f0ea", "#276b5b"], dark: ["#212622", "#243328", "#add6b9"] },
};
const marker = ':not([data-neko-protected], [data-neko-protected] *)';
const previewMarker = '[data-neko-theme-preview]';
const personalRule = '[data-neko-part="composer"]' + marker + ':not(:has([data-neko-protected]))';
const personalHand = '输入框 {\n  border-color: #599c8a33;\n}';
const compiledHand = `${personalRule} { border-color: #599c8a33; }`;
const sheet = body => `@layer neko.theme {\n${body}\n}`;
const cssAsset = "assets/paper-grain.png";
const CSS_HASH = "b".repeat(16);
const styledPalette = { ...palette, has_package_styles: true, custom_css: {
  css: `@layer neko.theme {
[data-neko-part="header"]${marker} { background-image: var(--neko-theme-css-asset-0, none); backdrop-filter: blur(8px); }
[data-neko-part="composer"]${marker}:not(:has([data-neko-protected])) { animation: neko-theme-test-soft 2s ease; transition: background-color 2s ease; }
:root[data-resolved-theme="dark"] [data-neko-part="header"]${marker} { background-color: #567890; }
@keyframes neko-theme-test-soft { 0% { color: red; } 100% { color: blue; } }
}`,
  assets: [cssAsset], rule_count: 6, bytes: 478, config_hash: CSS_HASH,
} };
const marketFunction = { id: "neko-notifier", name: "通知助手", description: "发送提醒",
  latest_version: "1.0.0", runtime_type: "python_inproc" };
const warningPalette = { ...palette, id: "neon", name: "霓虹午夜", english_name: "Neon", extends: "ink",
  description: "深炭霓虹紫", assets: { avatar: "assets/neon.png" },
  contrast_warnings: [{ mode: "light", foreground: "--text-body", background: "--bg-canvas", ratio: 3.8 }],
};
let server, browser, url;
before(async () => {
  server = await createServer({ root: rootDir, server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  url = `http://127.0.0.1:${server.httpServer.address().port}`;
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); await server?.close(); });

function item(id, theme, enabled = true, requiresTrust = false) {
  return { manifest: { id, name: theme.name, description: theme.description, version: "1.2.0", permissions: [], capabilities: ["theme"] },
    config: {}, enabled, status: enabled ? "active" : "disabled", requires_trust: requiresTrust,
    update_source: "local", fingerprint: FP, actions: {}, actions_without_config: [], missing: [],
    theme: { plugin_id: id, fingerprint: FP, images: Object.values(theme.assets), defaults: [theme],
      overrides: {}, palettes: [theme] } };
}

async function compileTexture(textures) {
  // Frontend-only runs can use the same recipe; with a backend venv, exercise
  // the actual server compiler while keeping app API fixtures deterministic.
  if (process.env.NEKO_THEME_PYTHON) {
    return JSON.parse(execFileSync(process.env.NEKO_THEME_PYTHON, ["-c", `
import json, sys
from backend.plugins.theme_customization import compile_customization
from backend.plugins.theme_validator import builtin_palettes
colors = builtin_palettes()["tide"]["light"].keys() - {"--brand-ollama", "--brand-local"}
print(json.dumps(compile_customization({"id": "pine", "fonts": []}, {"textures": json.load(sys.stdin)}, colors)["css"]))
`], { cwd: new URL("../..", import.meta.url), input: JSON.stringify(textures), encoding: "utf8" }));
  }
  const { texturePreview } = await server.ssrLoadModule("/src/lib/theme-textures.ts");
  const preview = texturePreview(textures, "test");
  if (!preview) return null;
  const css = preview.replaceAll('[data-neko-theme-preview]:where([data-theme-preview="test"]', ':where(:root')
    .replaceAll(marker, marker + ':not([data-neko-theme-preview], [data-neko-theme-preview] *)');
  return { css, rule_count: 14, bytes: Buffer.byteLength(css), assets: [],
    config_hash: createHash("sha256").update(css).digest("hex").slice(0, 16) };
}

async function applyOverrides(plugin, overrides, compileRealTextures) {
  plugin.theme.overrides = overrides;
  plugin.theme.palettes = await Promise.all(plugin.theme.defaults.map(async base => {
    const changes = overrides[base.id] ?? {};
    if (compileRealTextures) {
      const texture = await compileTexture(changes.textures ?? {});
      return { ...base, ...(texture ? { custom_css: texture } : {}) };
    }
    return { ...base, extends: changes.extends ?? base.extends,
      tokens: Object.fromEntries(["light", "dark"].map(mode => [mode,
        { ...base.tokens[mode], ...changes.tokens?.shared, ...changes.tokens?.[mode] }])),
      thinking: { ...base.thinking, ...changes.thinking },
      ...(changes.textures?.bubbles || changes.custom_css === personalHand ? { custom_css: {
        css: sheet([
          changes.textures?.bubbles && `[data-neko-part="bubble-user"]${marker}:not([data-neko-theme-preview] *) { backdrop-filter: blur(${changes.textures.bubbles.blur}px); }`,
          changes.custom_css === personalHand && compiledHand,
        ].filter(Boolean).join("\n")), assets: [], rule_count: 2, bytes: 300, config_hash: "a".repeat(16),
      } } : {}),
    };
  }));
}

async function open(t, options = {}) {
  const page = await (options.engine ?? browser).newPage({ viewport: options.mobile ? { width: 390, height: 844 } : { width: 1280, height: 900 },
    reducedMotion: options.motion ?? "reduce", colorScheme: "light", hasTouch: Boolean(options.mobile), deviceScaleFactor: options.compileTextures ? 2 : 1 });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.setDefaultTimeout(8500);
  const state = {
    plugins: [item(ID, options.compileTextures ? { ...palette, tokens: { light: {}, dark: {} } } : options.css ? styledPalette : palette), item("neko-theme-neon", warningPalette, false, true)],
    requested: [],
    delay: 0,
    assetGate: undefined,
    localToken: "theme-loopback-1",
    localTokenRequests: 0,
    assetTokens: [],
    reject: false,
    received: null,
  };
  await page.addInitScript(({ saved, key, fp, tokens, local, forgedCss, system }) => {
    if (window !== window.top) return;
    if (system) localStorage.theme ||= "system";
    if (!local) localStorage.agentToken ||= "neko_dev_browser-test";
    if (saved && !sessionStorage.hasThemeFixture) {
      sessionStorage.hasThemeFixture = "1";
      localStorage.palette = key;
      localStorage["neko.theme_cache.v1"] = JSON.stringify({ key, base: "tide", name: "松风手账", motion: "default", fingerprint: fp, tokens, custom_css: forgedCss });
    }
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    window.themeUrls = { made: [], revoked: [] };
    URL.createObjectURL = blob => { const url = create(blob); window.themeUrls.made.push(url); return url; };
    URL.revokeObjectURL = url => { window.themeUrls.revoked.push(url); revoke(url); };
  }, { key: KEY, fp: FP, saved: options.saved, tokens: palette.tokens, local: options.local, forgedCss: options.forgedCss, system: options.compileTextures });
  if (options.csp) await page.route(url + "/", async route => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(),
      "Content-Security-Policy": "img-src 'self' blob: data:; font-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self';" } });
  });
  if (options.noJs) await page.route("**/src/main.tsx", route => route.abort());
  const sandbox = { mode: "sandbox_html", status: "ok", rendered: true, live_render: true, plugin_id: "other-plugin",
    plugin_name: "示例", view_id: "sandbox", title: "色板预览沙箱", height_hint: 160, max_height: 250,
    html: '<button onclick="this.textContent=\'已保留\'">插件状态</button>' };
  await page.route("**/api/**", async route => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (pathname === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    const authorization = route.request().headers().authorization;
    if (pathname === "/api/plugins/themes/local-token" && options.local) {
      assert.equal(authorization, undefined);
      assert.equal(route.request().method(), "POST");
      state.localTokenRequests++;
      return route.fulfill({ json: { token: state.localToken } });
    }
    if (pathname.endsWith("/theme/validate-css")) {
      // Model only fixture responses here; the real endpoint and compiler are exercised in pytest.
      const draft = route.request().postDataJSON();
      assert.equal(draft.fingerprint, FP);
      assert.equal(draft.palette_id, "pine");
      if (options.local) assert.equal(authorization, undefined); // Asset credentials never authorize writes.
      if (draft.css.includes("不安全")) return route.fulfill({ json: {
        ok: false, diagnostic: { line: 2, message: "这处写法不适用于此部位，或可能影响正常使用。" },
      } });
      return route.fulfill({ json: { ok: true, assets: options.css && !draft.disable_package_styles ? [cssAsset] : [],
        package_preview: options.css && !draft.disable_package_styles ? sheet(`${previewMarker} ${personalRule} { background-color: rgb(153, 189, 181); }`) : "",
        hand_preview: draft.css === personalHand ? sheet(`${previewMarker} ${compiledHand}`) : "",
      } });
    }
    if (pathname.includes("/theme/assets/")) {
      state.requested.push(pathname);
      if (options.local) {
        state.assetTokens.push(authorization);
        if (authorization !== `Bearer ${state.localToken}`) {
          return route.fulfill({ status: 401, json: {}, headers: { "X-Neko-Auth": "invalid_token" } });
        }
      } else assert.equal(authorization, "Bearer neko_dev_browser-test");
      assert.equal(searchParams.get("fingerprint"), FP);
      await state.assetGate;
      if (state.delay) await new Promise(resolve => setTimeout(resolve, state.delay));
      if (state.reject) return route.fulfill({ status: 401, json: {}, headers: { "X-Neko-Auth": "invalid_token" } }).catch(() => {});
      return route.fulfill({ body: ARTWORK, contentType: "image/png" }).catch(() => {});
    }
    if (pathname.endsWith("/disable") || pathname.endsWith("/enable")) {
      const plugin = state.plugins.find(item => pathname.includes(item.manifest.id));
      plugin.enabled = pathname.endsWith("/enable");
      plugin.status = plugin.enabled ? "active" : "disabled";
      plugin.requires_trust = false;
      return route.fulfill({ json: plugin });
    }
    if (pathname.endsWith("/config")) {
      state.received = route.request().postDataJSON();
      const plugin = state.plugins.find(item => pathname.includes(item.manifest.id));
      await applyOverrides(plugin, state.received.config.palettes, options.compileTextures);
      return route.fulfill({ json: plugin });
    }
    const responses = {
      "/api/chat/stats": { models: {} }, "/api/messages": { models: {}, messages: [{
        id: 1, content: "看看主题", reply: options.compileTextures ? "整理了几项发现：\n\n- 侧栏只留一条线。\n- 助手消息里有更舒适的留白。" : "主题预览",
        ...(options.compileTextures ? { subtasks: [{ id: 8, depends_on: [], message_id: 1, status: "done", title: "核对日程", delivery_mode: "callback", target_provider: "codex", target_model: "gpt-5", step_count: 3, attempt: 1 }] } : {}),
        created_at: new Date().toISOString(), archived: 0, filed: 0, ui_cards: [sandbox],
      }] },
      "/api/spaces": [], "/api/tasks": [], "/api/quotas": {}, "/api/briefing": { cards: [] },
      "/api/plugins": { items: state.plugins, available: [], default_registry_url: "https://registry.example.invalid/themes.json" },
      "/api/plugins/registry": [
        marketFunction,
        { id: "neko-theme-sakura", name: "樱纸手记", description: "樱粉点缀与暖白和纸底色", latest_version: "1.0.2", runtime_type: "static_theme" },
        { id: "neko-theme-slate", name: "青岩研报", description: "面向研究与长阅读的高对比度蓝灰配色", latest_version: "1.1.0", runtime_type: "static_theme" },
      ],
      "/api/subtasks": { items: [], cursor: 0, routes: {} }, "/api/subtasks/events": [],
    };
    return pathname in responses ? route.fulfill({ json: responses[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  if (!options.deferGoto) await page.goto(url + (options.route ?? ""));
  return { page, state };
}

async function picker(page, mobile = false) {
  if (mobile) await page.getByRole("button", { name: "打开侧边栏" }).click();
  await page.locator(".sidebar-theme").click();
  const panel = page.getByRole("group", { name: "切换外观主题" });
  await panel.getByText(/已安装主题插件/).waitFor();
  return panel;
}

async function screenshot(page, name) {
  const folder = process.env.NEKO_THEME_SHOTS;
  if (!folder) return;
  await mkdir(folder, { recursive: true });
  await page.screenshot({ path: `${folder}/${name}.png`, animations: "disabled" });
}

test("first paint uses the cached scalar palette without the application bundle", async t => {
  const { page, state } = await open(t, { noJs: true, saved: true, forgedCss: styledPalette.custom_css });
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), KEY);
  assert.doesNotMatch(await page.locator("#neko-theme-bootstrap").textContent(), /neko-theme-test-soft/);
  assert.equal(await page.locator("html").evaluate(node => getComputedStyle(node).backgroundColor), "rgb(253, 252, 246)");
  assert.equal(await page.locator('meta[name="theme-color"]').getAttribute("content"), "#fdfcf6");
  assert.equal(state.requested.length, 0);
  await page.goto(url + "?baseline-ui=1");
  assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), null);
  assert.equal(await page.locator("html").evaluate(node => getComputedStyle(node).backgroundColor), "rgb(255, 254, 250)");
});

test("picker, theme hub, configuration and disabling refresh the active palette in place", async t => {
  const { page, state } = await open(t);
  const panel = await picker(page);
  const sandbox = page.frameLocator("iframe.pvc-sandbox-frame");
  await sandbox.getByRole("button", { name: "插件状态" }).evaluate(button => button.click());
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  await page.waitForFunction(() => document.querySelector(".brand > img")?.getAttribute("src")?.startsWith("blob:"));
  assert.equal(state.requested.length, 1);
  await sandbox.locator('html[style*="#fdfcf6"]').waitFor();
  assert.equal(await sandbox.getByRole("button", { name: "已保留" }).count(), 1);
  await screenshot(page, "01-appearance-picker-desktop");
  await panel.getByRole("button", { name: "管理主题 →" }).click();
  await page.getByRole("button", { name: "外观主题 (2)" }).waitFor();
  assert.equal(await page.getByRole("button", { name: "外观主题 (2)" }).getAttribute("aria-pressed"), "true");
  await page.getByText("樱纸手记").waitFor();
  await screenshot(page, "03-plugins-theme-hub-desktop");
  const tile = page.locator(".theme-plugin-tile").filter({ hasText: "松风手账" });
  await tile.getByRole("button", { name: "配置", exact: true }).click();
  await page.getByText("即时预览", { exact: true }).waitFor();
  assert.doesNotMatch(await page.locator(".theme-config-workspace").innerText(), /--accent-primary|thinking\.lines|WCAG/);
  await page.getByText(/当前编辑：浅色模式颜色/).waitFor();
  assert.match(await page.getByRole("textbox", { name: "思考时的提示语" }).getAttribute("placeholder"), /每行写一句/);
  const accent = page.getByRole("textbox", { name: "主强调色", exact: true });
  await accent.fill("#FDFCF6");
  await page.getByText("文字太难看清，请加大文字与背景的颜色差别后再保存").waitFor();
  assert.ok(await page.getByRole("button", { name: "保存并应用主题" }).isDisabled());
  await accent.fill("#888888");
  await page.getByText("文字可能不够清晰，建议加大颜色差别", { exact: true }).waitFor();
  await accent.fill("#2c6254");
  await page.getByRole("button", { name: "紧凑" }).click();
  await screenshot(page, "04-theme-config-page-desktop");
  await page.getByRole("button", { name: "保存并应用主题" }).click();
  await page.waitForFunction(() => getComputedStyle(document.documentElement).getPropertyValue("--accent-primary").trim() === "#2c6254");
  assert.equal(state.received.config.palettes.pine.tokens.shared["--radius-md"], "8px");
  await page.getByRole("switch").click();
  await page.waitForFunction(() => localStorage.palette === "tide" && !document.documentElement.dataset.pluginPalette);
  assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
  await page.getByText("已从「松风手账」恢复默认潮汐青").waitFor();
});

test("escape runs three protected actions at desktop and 390px", async t => {
  for (const mobile of [false, true]) {
    const { page, state } = await open(t, { saved: true, mobile, route: "?baseline-ui=1" });
    const banner = page.getByRole("region", { name: "外观恢复模式" });
    const disable = banner.getByRole("button", { name: "停用此主题并退出恢复模式" });
    await page.waitForFunction(() => document.querySelector(".baseline-actions .primary")?.disabled === false);
    assert.equal(state.requested.length, 0);
    assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
    assert.equal(await banner.getAttribute("data-neko-protected"), "baseline-banner");
    assert.doesNotMatch(await banner.innerText(), /baseline-ui/);
    await screenshot(page, mobile ? "07-baseline-banner-mobile" : "06-baseline-banner-desktop");
    if (mobile) assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 390));
    await banner.getByRole("button", { name: "切回默认外观「潮汐青」" }).click();
    assert.match(page.url(), /baseline-ui/);
    assert.equal(await page.evaluate(() => localStorage.palette), "tide");
    await banner.getByRole("button", { name: "退出恢复模式", exact: true }).click();
    await banner.waitFor({ state: "hidden" });
    await page.evaluate(key => { localStorage.palette = key; }, KEY);
    await page.goto(url + "?baseline-ui=1");
    await disable.click();
    await banner.waitFor({ state: "hidden" });
    assert.equal(state.plugins[0].enabled, false);
    assert.doesNotMatch(page.url(), /baseline-ui/);
  }
});

test("mobile theme picker and configuration fit 390px and retain touch targets", async t => {
  const safari = await webkit.launch();
  t.after(() => safari.close());
  const { page } = await open(t, { mobile: true, engine: safari, saved: true });
  const panel = await picker(page, true);
  let bounds = await panel.boundingBox();
  assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 390 && bounds.y + bounds.height <= 844);
  assert.ok(await panel.getByRole("button").evaluateAll(buttons => buttons.every(button => button.offsetHeight >= 44)));
  await screenshot(page, "02-appearance-picker-mobile");
  await panel.getByRole("button", { name: "管理主题 →" }).click();
  const tile = page.locator(".theme-plugin-tile").filter({ hasText: "松风手账" });
  await tile.waitFor();
  await screenshot(page, "05-plugins-theme-mobile-hub");
  await tile.getByRole("button", { name: "配置", exact: true }).click();
  await page.getByText("即时预览", { exact: true }).waitFor();
  for (const selector of [".theme-config", ".theme-config-workspace", ".theme-preview", ".theme-save-bar"]) {
    bounds = await page.locator(selector).boundingBox();
    assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 390, JSON.stringify({ selector, bounds }));
  }
  assert.ok(await page.evaluate(() => document.querySelector("main").scrollWidth <= 390));
  await screenshot(page, "05-plugins-theme-mobile-config");
});

test("a late image cannot return after switching and a rejected device session revokes blobs", async t => {
  const { page, state } = await open(t);
  const panel = await picker(page);
  state.delay = 450;
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  await panel.getByRole("button", { name: /琥珀暖纸/ }).click();
  await page.waitForFunction(() => document.documentElement.dataset.palette === "hearth");
  await new Promise(resolve => setTimeout(resolve, 500));
  assert.deepEqual(await page.evaluate(() => window.themeUrls.made), []);
  state.delay = 0;
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(() => window.themeUrls.made.length === 1);
  await panel.getByRole("button", { name: "管理主题 →" }).click();
  state.reject = true;
  await page.locator(".theme-plugin-tile").filter({ hasText: "松风手账" }).getByRole("button", { name: "配置", exact: true }).click();
  await page.getByRole("heading", { name: "访问主会话" }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.themeUrls.made), await page.evaluate(() => window.themeUrls.revoked));
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), null);
});

test("a collapsing protected control blows the theme fuse and falls back to Tide", async t => {
  const { page } = await open(t);
  const panel = await picker(page);
  await page.evaluate(() => {
    const guardTest = document.createElement("style");
    guardTest.textContent = 'html[data-plugin-palette] .sidebar-footer { opacity: 0 }';
    document.head.append(guardTest);
  });
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.getByText("已从「松风手账」恢复默认潮汐青").waitFor();
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), null);
  assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
  assert.match(await page.evaluate(() => localStorage["neko.theme_blocked.v1"]), /neko-theme-pine/);
});

test("appearance market filters can be cleared and sidebar re-entry returns to all plugins", async t => {
  const { page, state } = await open(t, { deferGoto: true });
  const installedFunction = item("neko-installed-tool", { ...palette, name: "已安装的功能插件" });
  delete installedFunction.theme;
  installedFunction.manifest.capabilities = ["service"];
  state.plugins.push(installedFunction);
  await page.goto(url);
  const panel = await picker(page);
  const marketTab = page.getByRole("tab", { name: "插件市场" });
  const installedTab = page.getByRole("tab", { name: "已安装 (3)" });
  const allPlugins = page.getByRole("button", { name: "全部插件", exact: true });
  const themesOnly = page.getByRole("button", { name: "仅外观主题" });
  const functionInstall = page.getByRole("button", { name: "安装 通知助手" });
  const sidebarPlugins = page.getByRole("button", { name: /^插件中心，/ });
  const themesLink = panel.getByRole("button", { name: "浏览插件市场更多主题 →" });

  await themesLink.click();
  assert.equal(await marketTab.getAttribute("aria-selected"), "true");
  assert.equal(await themesOnly.getAttribute("aria-pressed"), "true");
  await page.getByRole("button", { name: "浏览官方插件" }).click();
  await page.getByRole("button", { name: "安装 樱纸手记" }).waitFor();
  assert.equal(await functionInstall.count(), 0);
  await allPlugins.click();
  await functionInstall.waitFor();
  await themesOnly.click();
  assert.equal(await functionInstall.count(), 0);

  await sidebarPlugins.click();
  assert.equal(await installedTab.getAttribute("aria-selected"), "true");
  await page.getByRole("heading", { name: "已安装的功能插件" }).waitFor();
  await marketTab.click();
  assert.equal(await allPlugins.getAttribute("aria-pressed"), "true");

  await picker(page);
  await themesLink.click();
  assert.equal(await themesOnly.getAttribute("aria-pressed"), "true");
  await page.getByRole("button", { name: "主会话", exact: true }).click();
  await sidebarPlugins.click();
  await marketTab.click();
  await page.getByRole("button", { name: "浏览官方插件" }).click();
  await functionInstall.waitFor();
});

test("saving font and radius replaces legacy overrides in both modes and survives reload", async t => {
  const { page, state } = await open(t, { deferGoto: true });
  applyOverrides(state.plugins[0], { pine: { tokens: {
    light: { "--font-sans": "mono", "--radius-md": "16px", "--accent-primary": "#2c6254" },
    dark: { "--font-sans": "system", "--radius-md": "12px" },
  } } });
  await page.goto(url);
  const panel = await picker(page);
  await panel.getByRole("button", { name: "深色", exact: true }).click();
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await panel.getByRole("button", { name: "配置主题" }).click();
  const font = page.getByLabel("正文字体");
  const radius = page.getByRole("button", { name: "紧凑" });
  assert.equal(await font.inputValue(), "mono"); // The preview starts in light while the app is dark.
  await font.selectOption("serif");
  await radius.click();
  await page.getByRole("region", { name: "即时预览" }).getByRole("button", { name: "深色", exact: true }).click();
  assert.equal(await font.inputValue(), "serif");
  assert.equal(await radius.getAttribute("aria-pressed"), "true");
  await page.getByRole("button", { name: "保存并应用主题" }).click();
  async function expectApplied() {
    await page.waitForFunction(key => {
      const root = document.documentElement;
      const css = getComputedStyle(root);
      return root.dataset.pluginPalette === key && root.dataset.resolvedTheme === "dark" &&
        css.getPropertyValue("--radius-md").trim() === "8px" &&
        css.getPropertyValue("--font-sans").trim() === css.getPropertyValue("--neko-base-font-serif").trim();
    }, KEY);
  }
  await expectApplied();
  assert.deepEqual(state.received.config.palettes.pine.tokens, {
    light: { "--accent-primary": "#2c6254" }, shared: { "--font-sans": "serif", "--radius-md": "8px" },
  });
  await page.reload();
  await expectApplied();
  assert.equal(await font.inputValue(), "serif");
  assert.equal(await radius.getAttribute("aria-pressed"), "true");
});

test("late assets and system mode changes don't trip the fuse after closing the narrow sidebar", async t => {
  for (const mobile of [true, false]) {
    const asset = Promise.withResolvers();
    t.after(asset.resolve);
    const { page, state } = await open(t, { mobile });
    state.assetGate = asset.promise;
    const panel = await picker(page, mobile);
    await panel.getByRole("button", { name: "跟随系统" }).click();
    await panel.getByRole("button", { name: /松风手账/ }).click();
    await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
    if (mobile) await panel.getByRole("button", { name: "管理主题 →" }).click();
    else {
      await page.keyboard.press("Escape");
      await page.setViewportSize({ width: 390, height: 844 });
    }
    await page.waitForFunction(() => getComputedStyle(document.querySelector(".shell > aside")).visibility === "hidden");
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForFunction(() => document.documentElement.dataset.resolvedTheme === "dark");
    asset.resolve();
    await page.waitForFunction(() => document.querySelector(".brand > img")?.getAttribute("src")?.startsWith("blob:"));
    await page.emulateMedia({ colorScheme: "light" });
    await page.waitForFunction(() => document.documentElement.dataset.resolvedTheme === "light");
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), KEY);
    assert.deepEqual(await page.evaluate(() => [localStorage.palette, localStorage.getItem("neko.theme_blocked.v1")]), [KEY, null]);
  }
});

test("selecting a built-in palette exits query-string baseline mode", async t => {
  const { page } = await open(t, { saved: true, route: "?baseline-ui=1&keep=1" });
  const banner = page.getByRole("region", { name: "外观恢复模式" });
  await banner.waitFor();
  const panel = await picker(page);
  await panel.getByRole("button", { name: /琥珀暖纸/ }).click();
  await banner.waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).search, "?keep=1");
  assert.equal(await page.locator("html").getAttribute("data-palette"), "hearth");
  assert.equal(await page.locator("html").getAttribute("data-baseline-ui"), null);
  assert.equal(await page.evaluate(() => localStorage.palette), "hearth");
});

test("loopback asset requests refresh a rotated token and retry without locking the UI", async t => {
  const { page, state } = await open(t, { deferGoto: true, local: true });
  const next = item("neko-theme-neon", { ...warningPalette,
    assets: { avatar: "assets/neon.png", sidebar_rest_light: "assets/sidebar.png" },
  });
  state.plugins[1] = next;
  await page.goto(url);
  const panel = await picker(page);
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(() => window.themeUrls.made.length === 1);
  assert.equal(state.localTokenRequests, 1);
  state.localToken = "theme-loopback-2";
  await panel.getByRole("button", { name: /霓虹午夜/ }).click();
  await page.waitForFunction(() => window.themeUrls.made.length === 3);
  assert.equal(state.localTokenRequests, 2);
  assert.deepEqual(state.assetTokens.sort(), ["Bearer theme-loopback-1", "Bearer theme-loopback-1",
    "Bearer theme-loopback-1", "Bearer theme-loopback-2", "Bearer theme-loopback-2"]);
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), "plugin:neko-theme-neon:neon");
});


test("package CSS mounts progressively, honors reduced motion and never enters the scalar snapshot", async t => {
  const { page, state } = await open(t, { deferGoto: true, css: true, local: true, csp: true });
  const asset = Promise.withResolvers();
  t.after(asset.resolve);
  state.assetGate = asset.promise;
  await page.goto(url);
  const panel = await picker(page);
  await panel.getByRole("button", { name: /松风手账/ }).click();
  const style = page.locator("#neko-plugin-theme");
  await style.waitFor({ state: "attached" });
  assert.match(await style.textContent(), /neko-theme-test-soft/);
  const header = page.locator('[data-neko-part="header"]');
  assert.equal(await header.evaluate(node => getComputedStyle(node).backgroundImage), "none");
  assert.equal(await header.evaluate(node => getComputedStyle(node).backdropFilter), "none");
  assert.deepEqual(await page.locator('[data-neko-part="composer"]').evaluate(node => {
    const style = getComputedStyle(node);
    return [style.animationName, style.transitionProperty];
  }), ["none", "none"]);
  const snapshot = await page.evaluate(() => localStorage["neko.theme_cache.v1"]);
  assert.ok(Buffer.byteLength(snapshot) <= 8192);
  assert.doesNotMatch(snapshot, /custom_css|config_hash|paper-grain/);
  asset.resolve();
  await page.waitForFunction(() => getComputedStyle(document.querySelector('[data-neko-part="header"]')).backgroundImage.includes("blob:"));
  assert.equal(state.localTokenRequests, 1);
  assert.deepEqual(state.assetTokens, ["Bearer theme-loopback-1", "Bearer theme-loopback-1"]);
  assert.ok(state.requested.some(path => path.endsWith(cssAsset)));
  const sandbox = page.frameLocator("iframe.pvc-sandbox-frame");
  await sandbox.getByRole("button", { name: "插件状态" }).evaluate(button => button.click());
  assert.equal(await sandbox.getByRole("button", { name: "已保留" }).count(), 1);
  const outbound = [];
  await page.route("https://example.invalid/**", route => { outbound.push(route.request().url()); return route.abort(); });
  const blocked = await page.evaluate(async () => {
    const result = new Promise(resolve => window.addEventListener("securitypolicyviolation",
      event => resolve(event.effectiveDirective), { once: true }));
    const example = document.createElement("img");
    example.src = "https://example.invalid/blocked.png";
    document.body.append(example);
    return result;
  });
  assert.equal(blocked, "img-src");
  assert.deepEqual(outbound, []);
  await panel.getByRole("button", { name: "深色", exact: true }).click();
  assert.equal(await header.evaluate(node => getComputedStyle(node).backgroundColor), "rgb(86, 120, 144)");
  await page.evaluate(() => { location.hash = "#baseline-ui"; });
  await page.getByRole("region", { name: "外观恢复模式" }).waitFor();
  assert.equal(await style.count(), 0);
  assert.deepEqual(await page.evaluate(() => window.themeUrls.revoked), await page.evaluate(() => window.themeUrls.made));
  const before = state.requested.length;
  await page.goto(url + "?baseline-ui=1");
  await page.getByRole("region", { name: "外观恢复模式" }).waitFor();
  assert.equal(await style.count(), 0);
  assert.equal(state.requested.length, before);
});

test("CSS-only pending and mounted textures are retired on switch and device lock", async t => {
  const { page, state } = await open(t, { css: true });
  const panel = await picker(page);
  const asset = Promise.withResolvers();
  t.after(asset.resolve);
  state.assetGate = asset.promise;
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  await panel.getByRole("button", { name: /琥珀暖纸/ }).click();
  await page.waitForFunction(() => document.documentElement.dataset.palette === "hearth");
  asset.resolve();
  assert.equal(await page.locator("#neko-plugin-theme").count(), 0);
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(() => window.themeUrls.made.length >= 2);
  await panel.getByRole("button", { name: "管理主题 →" }).click();
  state.reject = true;
  await page.locator(".theme-plugin-tile").filter({ hasText: "松风手账" }).getByRole("button", { name: "配置", exact: true }).click();
  await page.getByRole("heading", { name: "访问主会话" }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.themeUrls.revoked), await page.evaluate(() => window.themeUrls.made));
  assert.equal(await page.locator("#neko-plugin-theme").count(), 0);
});

test("normal host entry motion does not trip the probe; delayed protected dialogs are checked", async t => {
  const { page } = await open(t, { css: true, motion: "no-preference" });
  const panel = await picker(page);
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  const topology = await page.evaluate(() => [...document.querySelectorAll("[data-neko-part]")]
    .filter(node => node.querySelector("[data-neko-protected]") &&
      !["shell", "sidebar", "header", "chat-thread", "bubble-assistant"].includes(node.dataset.nekoPart))
    .map(node => node.dataset.nekoPart));
  assert.deepEqual(topology, []);
  await page.keyboard.press("Escape");
  await page.evaluate(async () => {
    const native = document.createElement("dialog");
    native.id = "native-approval-probe";
    native.className = "modal-sheet";
    native.dataset.nekoProtected = "approval-card";
    native.textContent = "确认操作";
    document.querySelector(".workspace").append(native);
    native.showModal();
    await Promise.all(native.getAnimations().map(animation => animation.finished));
  });
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), KEY);
  await page.evaluate(() => {
    const native = document.querySelector("#native-approval-probe");
    native.close();
    native.style.pointerEvents = "none";
    native.showModal();
  });
  await page.getByText("已从「松风手账」恢复默认潮汐青").waitFor();
  assert.equal(await page.locator("#neko-plugin-theme").count(), 0);
});

test("the protected entrance is checked after the mobile sidebar finishes sliding in", async t => {
  const { page } = await open(t, { mobile: true, css: true, saved: true, motion: "no-preference" });
  await page.waitForFunction(() => document.querySelector("#neko-plugin-theme")?.textContent.includes("neko-theme-test-soft"));
  await page.getByRole("button", { name: "打开侧边栏" }).evaluate(async opener => {
    opener.click();
    await new Promise(resolve => requestAnimationFrame(resolve));
    const sidebar = document.querySelector(".shell.mobile > aside");
    const slide = sidebar.getAnimations().find(animation => animation.transitionProperty === "transform");
    if (!slide) throw Error("Host sidebar transition did not start");
    const blocker = document.createElement("div");
    Object.assign(blocker.style, { position: "fixed", inset: "0", zIndex: "10000" });
    document.body.append(blocker);
    await new Promise(resolve => requestAnimationFrame(resolve));
    if (!document.querySelector("#neko-plugin-theme")) throw Error("Fuse tripped before the host sidebar finished moving");
    await slide.finished;
  });
  await page.waitForFunction(() => !document.querySelector("#neko-plugin-theme"));
  assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage["neko.theme_blocked.v1"])), [`${ID}:${FP}:${CSS_HASH}`]);
});

test("late entrance obstruction blows only the effective CSS fuse and corrected config can reapply", async t => {
  const { page, state } = await open(t, { css: true });
  const panel = await picker(page);
  await panel.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  await page.keyboard.press("Escape");
  await page.evaluate(() => {
    const bounds = document.querySelector(".sidebar-theme").getBoundingClientRect();
    const sample = document.createElement("div");
    Object.assign(sample.style, { position: "fixed", top: `${bounds.y}px`, left: `${bounds.x}px`,
      width: `${bounds.width}px`, height: `${bounds.height}px`, backgroundColor: "white", zIndex: "10000" });
    document.body.append(sample);
  });
  await page.getByText("已从「松风手账」恢复默认潮汐青").waitFor();
  assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage["neko.theme_blocked.v1"])), [`${ID}:${FP}:${CSS_HASH}`]);
  const { custom_css: _, ...scalarOnly } = styledPalette;
  state.plugins[0].theme.palettes = [scalarOnly];
  await page.reload();
  const recovered = await picker(page);
  await recovered.getByRole("button", { name: /松风手账/ }).click();
  await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);
  assert.doesNotMatch(await page.locator("#neko-plugin-theme").textContent(), /neko-theme-test-soft/);
});

async function openThemeConfig(page, mobile) {
  const panel = await picker(page, mobile);
  await panel.getByRole("button", { name: "管理主题 →" }).click();
  await page.locator(".theme-plugin-tile").filter({ hasText: "松风手账" }).getByRole("button", { name: "配置", exact: true }).click();
  return page.locator(".theme-config");
}

async function auditTexturePage(page, mobile) {
  const audit = await page.locator(".theme-config").evaluate(node => {
    const visibility = el => el.getClientRects().length > 0;
    return {
      wide: [document.documentElement, document.querySelector("main"), node,
        ...node.querySelectorAll(".theme-config-workspace, .theme-mini-shell, .theme-preview, .texture-panel")]
        .filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.className || el.tagName),
      small: [...node.querySelectorAll("button, input, select, summary, textarea")].filter(visibility).flatMap(el => {
        const target = el.matches('[type="checkbox"]') ? el.closest("label") : el;
        const rect = target.getBoundingClientRect();
        return rect.height < 44 || rect.width < 44 ? [target.textContent.trim() || target.getAttribute("aria-label") || target.outerHTML] : [];
      }),
      text: node.innerText,
    };
  });
  assert.deepEqual(audit.wide, []);
  if (mobile) assert.deepEqual(audit.small, []);
  assert.doesNotMatch(audit.text, /data-neko-part|\bCSS\b|!important|\btoken\b|static_theme|配额|WCAG|\?baseline-ui/i);
}

for (const mobile of [false, true]) test(`texture controls and hand-written drawer at ${mobile ? "390px" : "desktop"}`, async t => {
  const { page, state } = await open(t, { mobile, motion: "no-preference" });
  const config = await openThemeConfig(page, mobile);
  const toggle = config.getByRole("button", { name: /进阶质感与微调/ });
  const dev = config.getByRole("button", { name: "自己写样式" });
  const hand = config.getByRole("textbox", { name: /当前编写部位/ });
  const apply = config.getByRole("button", { name: "保存并应用主题" });
  const target = config.locator("[data-preview-active]");
  const miniBubble = config.locator(".theme-mini-user");
  const miniComposer = config.locator(".theme-mini-composer");
  const chips = config.getByRole("group", { name: "选择部位" });
  const presets = config.getByRole("group", { name: "质感预设" });
  const blur = config.getByRole("slider", { name: "毛玻璃模糊度" });
  await toggle.waitFor();
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  assert.equal(await dev.count(), 0);
  await auditTexturePage(page, mobile);
  await screenshot(page, `pr4b-${mobile ? "mobile" : "desktop"}-collapsed`);
  await toggle.click();
  assert.equal(await dev.getAttribute("aria-expanded"), "false");
  assert.equal(await hand.count(), 0);
  for (const label of ["侧边栏", "输入框", "背景画布", "卡片浮层", "对话气泡"]) {
    await chips.getByRole("button", { name: new RegExp(label) }).click();
    assert.equal(await target.count(), 1);
    assert.equal(await target.locator(".theme-mini-tag").textContent(), `正在调整：${label}`);
    assert.equal(await target.evaluate(node => getComputedStyle(node).outlineStyle), "dashed");
    if (label === "侧边栏") {
      const metrics = await target.evaluate(node => {
        const label = node.querySelector(".theme-mini-tag").getBoundingClientRect();
        const title = node.parentElement.querySelector(".theme-mini-header").getBoundingClientRect();
        const nav = node.querySelector(".theme-mini-sidebar");
        return { labelBottom: label.bottom, titleTop: title.top, width: node.offsetWidth, overflow: nav.scrollWidth - nav.clientWidth };
      });
      assert.ok(metrics.labelBottom <= metrics.titleTop && metrics.width >= 66 && metrics.overflow <= 1, JSON.stringify(metrics));
    }
    if (label === "背景画布") assert.equal(await blur.count(), 0);
  }
  await presets.getByRole("button", { name: /毛玻璃磨砂/ }).click();
  assert.equal(await miniBubble.evaluate(el => getComputedStyle(el).backdropFilter), "blur(14px)");
  await blur.focus();
  await page.keyboard.press("ArrowRight");
  assert.equal(await miniBubble.evaluate(el => getComputedStyle(el).backdropFilter), "blur(15px)");
  const bg = await miniBubble.evaluate(el => getComputedStyle(el).backgroundColor);
  await config.getByRole("slider", { name: "背景透亮度" }).press("End");
  assert.notEqual(await miniBubble.evaluate(el => getComputedStyle(el).backgroundColor), bg);
  const previousShadow = await miniBubble.evaluate(el => getComputedStyle(el).boxShadow);
  await config.getByRole("slider", { name: "阴影深浅" }).press("End");
  assert.notEqual(await miniBubble.evaluate(el => getComputedStyle(el).boxShadow), previousShadow);
  const edge = config.getByRole("switch", { name: "气泡描边" });
  await edge.click();
  assert.equal(await edge.getAttribute("aria-checked"), "false");
  assert.doesNotMatch(await miniBubble.evaluate(el => getComputedStyle(el).boxShadow), /inset/);
  await config.getByRole("button", { name: "清透微光" }).click();
  assert.match(await miniBubble.evaluate(el => getComputedStyle(el).boxShadow), /inset/);
  await auditTexturePage(page, mobile);
  if (mobile) await config.getByRole("button", { name: "查看预览" }).click();
  await screenshot(page, `pr4b-${mobile ? "mobile" : "desktop"}-textures`);

  await chips.getByRole("button", { name: /卡片浮层/ }).click();
  for (const label of ["柔和纸感", "轻盈浮雕", "清爽默认", "柔和纸感"]) {
    const button = presets.getByRole("button", { name: new RegExp(label) });
    await button.click();
    assert.equal(await button.getAttribute("aria-pressed"), "true");
  }
  await config.getByRole("button", { name: "还原此部位" }).click();
  assert.equal(await miniBubble.evaluate(el => getComputedStyle(el).backdropFilter), "blur(15px)");
  await chips.getByRole("button", { name: /输入框/ }).click();
  await presets.getByRole("button", { name: /毛玻璃磨砂/ }).click();
  await dev.click();
  await config.getByRole("group", { name: "填入部位开头" }).getByRole("button", { name: "输入框" }).click();
  assert.match(await hand.inputValue(), /^输入框 \{/);
  await config.getByRole("button", { name: /细细描边/ }).click();
  assert.equal(await hand.inputValue(), personalHand);
  await config.getByText("检查通过，已同步到预览。").waitFor();
  const handBorder = await miniComposer.evaluate(el => getComputedStyle(el).borderTopColor);
  assert.equal(handBorder, "rgba(89, 156, 138, 0.2)");
  await hand.fill("输入框 {\n  不安全: 1;\n}");
  await config.getByText(/^第 2 行：/).waitFor();
  assert.ok(await apply.isDisabled());
  assert.equal(await miniComposer.evaluate(el => getComputedStyle(el).borderTopColor), handBorder);
  await config.getByRole("button", { name: "撤回未通过的改动" }).click();
  assert.equal(await hand.inputValue(), personalHand);
  await config.getByText("检查通过，已同步到预览。").waitFor();
  await config.getByRole("region", { name: "即时预览" }).getByRole("button", { name: "深色", exact: true }).click();
  assert.equal(await config.locator(".theme-preview-stage").getAttribute("data-resolved-theme"), "dark");
  const darkBg = await miniBubble.evaluate(el => getComputedStyle(el).backgroundColor);
  await config.getByRole("region", { name: "即时预览" }).getByRole("button", { name: "浅色", exact: true }).click();
  assert.notEqual(await miniBubble.evaluate(el => getComputedStyle(el).backgroundColor), darkBg);
  await auditTexturePage(page, mobile);
  await config.locator(".texture-drawer").evaluate(node => node.scrollIntoView({ block: "center" }));
  await screenshot(page, `pr4b-${mobile ? "mobile" : "desktop"}-developer`);
  await apply.click();
  await config.getByText("配置已保存").waitFor();
  assert.equal(state.received.config.palettes.pine.textures.bubbles.blur, 15);
  assert.equal(state.received.config.palettes.pine.custom_css, personalHand);
  await page.waitForFunction(() => document.querySelector("#neko-plugin-theme")?.textContent.includes("blur(15px)"));
  await page.reload();
  await toggle.waitFor();
  await toggle.click();
  assert.equal(await blur.inputValue(), "15");
  assert.equal(await dev.getAttribute("aria-expanded"), "false");
  await dev.click();
  assert.equal(await hand.inputValue(), personalHand);
  await config.getByRole("button", { name: "还原全部质感" }).click();
  assert.equal(await blur.inputValue(), "0");
  assert.equal(await hand.inputValue(), "");
  await apply.click();
  await config.getByText("配置已保存").waitFor();
  assert.deepEqual(state.received.config.palettes, {});
  await page.waitForFunction(() => !document.querySelector("#neko-plugin-theme")?.textContent.includes("blur(15px)"));
});

test("customization previews use normal local auth, safely load package assets, and can turn off package styles", async t => {
  const { page } = await open(t, { local: true, css: true });
  const config = await openThemeConfig(page, false);
  const composer = config.locator(".theme-mini-composer");
  await composer.waitFor();
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".theme-mini-composer")).backgroundColor === "rgb(153, 189, 181)");
  await config.getByRole("button", { name: /进阶质感与微调/ }).click();
  await config.getByRole("checkbox", { name: "保留主题自带效果" }).uncheck();
  assert.notEqual(await composer.evaluate(node => getComputedStyle(node).backgroundColor), "rgb(153, 189, 181)");
});

const finishes = ["清爽默认", "毛玻璃磨砂", "柔和纸感", "轻盈浮雕"];
const partNames = ["对话气泡", "侧边栏", "输入框", "背景画布", "卡片浮层"];

async function chatTextureMetrics(page) {
  return page.evaluate(() => {
    const node = part => document.querySelector(`[data-neko-part="${part}"]`);
    const rect = element => element.getBoundingClientRect().toJSON();
    const css = part => {
      const style = getComputedStyle(node(part));
      return { border: [style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth],
        shadow: style.boxShadow, radius: style.borderTopLeftRadius, padding: style.padding, image: style.backgroundImage,
        background: style.backgroundColor, blur: style.backdropFilter };
    };
    const reply = node("bubble-assistant");
    return { parts: Object.fromEntries(["shell", "sidebar", "bubble-user", "bubble-assistant", "composer", "viz-card"].map(part => [part, css(part)])),
      width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth,
      threadExtra: document.querySelector(".thread").scrollWidth - document.querySelector(".thread").clientWidth,
      reply: rect(reply), avatar: rect(reply.querySelector(".reply-avatar")), byline: rect(reply.querySelector(".reply-byline strong")),
      inside: [...reply.querySelectorAll(".md ul, .subtask-capsule, .pvc-card, .turn-toolbar")].map(el => [el.className || el.tagName, rect(el)]),
    };
  });
}

for (const mobile of [false, true]) test(`all four finishes on the chat at ${mobile ? "390px" : "desktop"}, light and dark`, async t => {
  const { page } = await open(t, { mobile, motion: "no-preference", compileTextures: true });
  for (const index of [1, 2, 0, 3]) {
    const finish = finishes[index];
    const config = await openThemeConfig(page, mobile);
    await config.getByRole("button", { name: /进阶质感与微调/ }).click();
    const choices = config.getByRole("group", { name: "选择部位" });
    const preset = config.getByRole("group", { name: "质感预设" }).getByRole("button", { name: new RegExp(finish) });
    for (const area of partNames) {
      await choices.getByRole("button", { name: new RegExp(area) }).click();
      await preset.click();
      assert.equal(await preset.getAttribute("aria-pressed"), "true");
    }
    await auditTexturePage(page, mobile);
    const preview = config.locator(".theme-mini-assistant");
    const previewShadows = {};
    for (const mode of ["light", "dark"]) {
      await config.getByRole("region", { name: "即时预览" }).getByRole("button", { name: mode === "light" ? "浅色" : "深色", exact: true }).click();
      previewShadows[mode] = await preview.evaluate(el => getComputedStyle(el).boxShadow);
    }
    await config.getByRole("button", { name: "保存并应用主题" }).click();
    await config.getByText("配置已保存").waitFor();
    await page.goto(url);
    await page.locator(".reply-body .turn-toolbar").waitFor();
    await page.waitForFunction(key => document.documentElement.dataset.pluginPalette === key, KEY);

    for (const mode of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: mode });
      await page.waitForFunction(mode => document.documentElement.dataset.resolvedTheme === mode, mode);
      const { parts, width, scroll, threadExtra, reply, avatar, byline, inside } = await chatTextureMetrics(page);
      const surface = parts["bubble-assistant"];
      assert.equal(width, mobile ? 390 : 1280);
      assert.equal(scroll, width);
      assert.ok(threadExtra <= 0);
      assert.deepEqual(parts.shell.border, ["0px", "0px", "0px", "0px"]);
      assert.equal(parts.shell.shadow, "none");
      assert.deepEqual(parts.sidebar.border, ["0px", "1px", "0px", "0px"]);
      assert.equal(parts.sidebar.shadow, "none");
      assert.equal(surface.shadow, previewShadows[mode]);
      assert.equal(surface.radius, index === 0 ? "0px" : "16px");
      assert.equal(surface.padding, index === 0 ? "3px 0px 0px" : mobile ? "14px 12px 12px" : "14px 18px 13px");
      assert.equal(surface.blur, index === 1 ? "blur(14px)" : "none");
      assert.equal(parts["bubble-user"].blur, surface.blur);
      assert.equal(parts.composer.blur, surface.blur);
      assert.equal(parts["viz-card"].blur, index === 1 ? "blur(12px)" : "none");
      if (index > 0) {
        assert.match(surface.shadow, mode === "dark" ? /^rgba\(0, 0, 0,/ : /^rgba\((22, 44, 40|68, 50, 32|24, 34, 32),/);
        assert.match(surface.shadow, /0px 1px 0px 0px inset/);
        assert.deepEqual(parts.composer.border, Array(4).fill("1px"));
        assert.deepEqual(parts["viz-card"].border, Array(4).fill("1px"));
      }
      if (index === 1) assert.match(parts.shell.image, /radial-gradient/);
      if (index === 2) assert.match(surface.image, /linear-gradient/);
      if (mobile) {
        assert.ok(Math.abs(avatar.x - reply.x - (index === 0 ? 0 : 13)) < .1);
        assert.ok(Math.abs(avatar.y - reply.y - (index === 0 ? 3 : 15)) < .1);
        assert.ok(byline.x >= avatar.right + 7.9);
      } else assert.ok(avatar.right <= reply.left - 9);
      for (const [name, child] of inside) {
        const gutter = index === 0 ? 0 : mobile ? 12 : 18;
        assert.ok(child.x >= reply.x + gutter && child.right <= reply.right - gutter, `${finish}: ${name}`);
      }
      assert.equal(inside.length, 4, JSON.stringify(inside));
      await screenshot(page, `redesign-${mobile ? "mobile" : "desktop"}-${mode}-${index}`);
    }
    if (index === 1) {
      await page.emulateMedia({ reducedMotion: "reduce" });
      const { parts } = await chatTextureMetrics(page);
      assert.equal(parts["bubble-assistant"].blur, "none");
      assert.equal(parts["bubble-assistant"].radius, "16px");
      await page.emulateMedia({ reducedMotion: "no-preference" });
    }
  }
  await page.goto(url + "?baseline-ui=1");
  await page.getByRole("region", { name: "外观恢复模式" }).waitFor();
  await page.locator(".reply-body .turn-toolbar").waitFor();
  assert.equal(await page.locator("#neko-plugin-theme").count(), 0);
  assert.equal((await chatTextureMetrics(page)).parts["bubble-assistant"].radius, "0px");
  assert.equal(await page.evaluate(() => localStorage.palette), KEY);
  await page.getByRole("button", { name: "退出恢复模式", exact: true }).click();
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".reply-body")).borderRadius === "16px");
});
