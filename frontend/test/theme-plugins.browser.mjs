import assert from "node:assert/strict";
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

async function open(t, options = {}) {
  const page = await (options.engine ?? browser).newPage({ viewport: options.mobile ? { width: 390, height: 844 } : { width: 1280, height: 900 },
    reducedMotion: "reduce", colorScheme: "light", hasTouch: Boolean(options.mobile) });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.setDefaultTimeout(8500);
  const state = {
    plugins: [item(ID, palette), item("neko-theme-neon", warningPalette, false, true)],
    requested: [],
    delay: 0,
    reject: false,
    received: null,
  };
  await page.addInitScript(({ saved, key, fp, tokens }) => {
    if (window !== window.top) return;
    localStorage.agentToken ||= "neko_dev_browser-test";
    if (saved && !sessionStorage.hasThemeFixture) {
      sessionStorage.hasThemeFixture = "1";
      localStorage.palette = key;
      localStorage["neko.theme_cache.v1"] = JSON.stringify({ key, base: "tide", name: "松风手账", motion: "default", fingerprint: fp, tokens });
    }
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    window.themeUrls = { made: [], revoked: [] };
    URL.createObjectURL = blob => { const url = create(blob); window.themeUrls.made.push(url); return url; };
    URL.revokeObjectURL = url => { window.themeUrls.revoked.push(url); revoke(url); };
  }, { key: KEY, fp: FP, saved: options.saved, tokens: palette.tokens });
  if (options.noJs) await page.route("**/src/main.tsx", route => route.abort());
  const sandbox = { mode: "sandbox_html", status: "ok", rendered: true, live_render: true, plugin_id: "other-plugin",
    plugin_name: "示例", view_id: "sandbox", title: "色板预览沙箱", height_hint: 160, max_height: 250,
    html: '<button onclick="this.textContent=\'已保留\'">插件状态</button>' };
  await page.route("**/api/**", async route => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (pathname === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    if (pathname.includes("/theme/assets/")) {
      state.requested.push(pathname);
      assert.equal(route.request().headers().authorization, "Bearer neko_dev_browser-test");
      assert.equal(searchParams.get("fingerprint"), FP);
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
      const changes = state.received.config.palettes.pine ?? {};
      plugin.theme.overrides = state.received.config.palettes;
      plugin.theme.palettes = [{ ...palette, extends: changes.extends ?? palette.extends,
        tokens: { light: { ...palette.tokens.light, ...changes.tokens?.light }, dark: { ...palette.tokens.dark, ...changes.tokens?.dark } },
        thinking: { ...palette.thinking, ...changes.thinking } }];
      return route.fulfill({ json: plugin });
    }
    const responses = {
      "/api/chat/stats": { models: {} }, "/api/messages": { models: {}, messages: [{
        id: 1, content: "看看主题", reply: "主题预览", created_at: new Date().toISOString(), archived: 0, filed: 0, ui_cards: [sandbox],
      }] },
      "/api/spaces": [], "/api/tasks": [], "/api/quotas": {}, "/api/briefing": { cards: [] },
      "/api/plugins": { items: state.plugins, available: [], default_registry_url: "https://registry.example.invalid/themes.json" },
      "/api/plugins/registry": [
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
  await page.screenshot({ path: `${folder}/${name}.png` });
}

test("first paint uses the cached scalar palette without the application bundle", async t => {
  const { page, state } = await open(t, { noJs: true, saved: true });
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), KEY);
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
  const accent = page.getByRole("textbox", { name: "主强调色", exact: true });
  await accent.fill("#FDFCF6");
  await page.getByText("对比度低于 2.0:1，无法保存").waitFor();
  assert.ok(await page.getByRole("button", { name: "保存并应用主题" }).isDisabled());
  await accent.fill("#888888");
  await page.getByText("低对比度提示", { exact: true }).waitFor();
  await accent.fill("#2c6254");
  await page.getByRole("button", { name: "紧凑 8px" }).click();
  await screenshot(page, "04-theme-config-page-desktop");
  await page.getByRole("button", { name: "保存并应用主题" }).click();
  await page.waitForFunction(() => getComputedStyle(document.documentElement).getPropertyValue("--accent-primary").trim() === "#2c6254");
  assert.equal(state.received.config.palettes.pine.tokens.light["--radius-md"], "8px");
  await page.getByRole("switch").click();
  await page.waitForFunction(() => localStorage.palette === "tide" && !document.documentElement.dataset.pluginPalette);
  assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
  await page.getByText("已从「松风手账」恢复默认潮汐青").waitFor();
});

test("escape runs three protected actions at desktop and 390px", async t => {
  for (const mobile of [false, true]) {
    const { page, state } = await open(t, { saved: true, mobile, route: "?baseline-ui=1" });
    const banner = page.getByRole("region", { name: "安全基线模式" });
    const disable = banner.getByRole("button", { name: "禁用异常主题并返回正常模式" });
    await page.waitForFunction(() => document.querySelector(".baseline-actions .primary")?.disabled === false);
    assert.equal(state.requested.length, 0);
    assert.equal(await page.locator("html").getAttribute("data-palette"), "tide");
    assert.equal(await banner.getAttribute("data-neko-protected"), "baseline-banner");
    await screenshot(page, mobile ? "07-baseline-banner-mobile" : "06-baseline-banner-desktop");
    if (mobile) assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 390));
    await banner.getByRole("button", { name: "仅恢复默认潮汐青" }).click();
    assert.match(page.url(), /baseline-ui/);
    assert.equal(await page.evaluate(() => localStorage.palette), "tide");
    await banner.getByRole("button", { name: "退出安全模式" }).click();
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
