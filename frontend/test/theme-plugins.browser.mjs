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
const marker = ':not([data-neko-protected], [data-neko-protected] *)';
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

function applyOverrides(plugin, overrides) {
  plugin.theme.overrides = overrides;
  plugin.theme.palettes = plugin.theme.defaults.map(base => {
    const changes = overrides[base.id] ?? {};
    return { ...base, extends: changes.extends ?? base.extends,
      tokens: Object.fromEntries(["light", "dark"].map(mode => [mode,
        { ...base.tokens[mode], ...changes.tokens?.shared, ...changes.tokens?.[mode] }])),
      thinking: { ...base.thinking, ...changes.thinking } };
  });
}

async function open(t, options = {}) {
  const page = await (options.engine ?? browser).newPage({ viewport: options.mobile ? { width: 390, height: 844 } : { width: 1280, height: 900 },
    reducedMotion: options.motion ?? "reduce", colorScheme: "light", hasTouch: Boolean(options.mobile) });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.setDefaultTimeout(8500);
  const state = {
    plugins: [item(ID, options.css ? styledPalette : palette), item("neko-theme-neon", warningPalette, false, true)],
    requested: [],
    delay: 0,
    assetGate: undefined,
    localToken: "theme-loopback-1",
    localTokenRequests: 0,
    assetTokens: [],
    reject: false,
    received: null,
  };
  await page.addInitScript(({ saved, key, fp, tokens, local, forgedCss }) => {
    if (window !== window.top) return;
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
  }, { key: KEY, fp: FP, saved: options.saved, tokens: palette.tokens, local: options.local, forgedCss: options.forgedCss });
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
      applyOverrides(plugin, state.received.config.palettes);
      return route.fulfill({ json: plugin });
    }
    const responses = {
      "/api/chat/stats": { models: {} }, "/api/messages": { models: {}, messages: [{
        id: 1, content: "看看主题", reply: "主题预览", created_at: new Date().toISOString(), archived: 0, filed: 0, ui_cards: [sandbox],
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
  await page.screenshot({ path: `${folder}/${name}.png` });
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
  assert.equal(state.received.config.palettes.pine.tokens.shared["--radius-md"], "8px");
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
  const font = page.getByLabel("正文字体栈");
  const radius = page.getByRole("button", { name: "紧凑 8px" });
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
  const banner = page.getByRole("region", { name: "安全基线模式" });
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
  await page.getByRole("region", { name: "安全基线模式" }).waitFor();
  assert.equal(await style.count(), 0);
  assert.deepEqual(await page.evaluate(() => window.themeUrls.revoked), await page.evaluate(() => window.themeUrls.made));
  const before = state.requested.length;
  await page.goto(url + "?baseline-ui=1");
  await page.getByRole("region", { name: "安全基线模式" }).waitFor();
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
