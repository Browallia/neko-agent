import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

let server, browser, url;
before(async () => {
  server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  url = `http://127.0.0.1:${server.httpServer.address().port}`;
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); await server?.close(); });

async function open(t, width, height, { rail = false, engine = browser, hasTouch = false } = {}) {
  const page = await engine.newPage({ viewport: { width, height }, colorScheme: "light", reducedMotion: "reduce", hasTouch });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.setDefaultTimeout(8500);
  await page.addInitScript(rail => {
    if (window !== window.top) return;
    localStorage.agentToken = "browser-test";
    if (rail) localStorage.rail = "true";
  }, rail);
  const sandbox = {
    mode: "sandbox_html", status: "ok", rendered: true, live_render: true,
    plugin_id: "example", plugin_name: "示例", view_id: "sandbox", title: "色板预览沙箱",
    height_hint: 160, max_height: 300,
    html: '<button onclick="this.textContent=\'已保留\'">插件状态</button><p class="chart neko-kpi" style="color:var(--neko-chart-2)">图表文字</p>',
  };
  await page.route("**/api/**", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    const responses = {
      "/api/messages": { messages: [{ id: 1, content: "看看主题", reply: "示例代码：\n\n```txt\n主题预览\n```",
        created_at: new Date().toISOString(), archived: 0, filed: 0, ui_cards: [sandbox] }], models: {} },
      "/api/chat/stats": { models: {} }, "/api/spaces": [], "/api/tasks": [], "/api/quotas": {},
      "/api/briefing": { cards: [] }, "/api/plugins": { items: [], available: [] },
      "/api/subtasks": { items: [], cursor: 0, routes: {} }, "/api/subtasks/events": [],
    };
    return pathname in responses ? route.fulfill({ json: responses[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(url);
  return page;
}

test("keyboard, theme persistence, live system changes and sandbox palette updates", async t => {
  const page = await open(t, 1280, 850);
  const trigger = page.locator(".sidebar-theme");
  const panel = page.getByRole("group", { name: "切换外观主题" });
  const iframe = page.frameLocator("iframe.pvc-sandbox-frame");
  const chart = iframe.locator(".chart");
  const iframeState = iframe.getByRole("button", { name: "插件状态" });
  await iframeState.click();
  const srcDoc = await page.locator("iframe.pvc-sandbox-frame").getAttribute("srcdoc");
  assert.equal(await trigger.getAttribute("data-neko-protected"), "appearance-picker");
  assert.equal(await page.locator(".pvc-card").getAttribute("data-neko-part"), "viz-card");
  assert.equal(await chart.evaluate(el => getComputedStyle(el).borderRadius), "10px");
  assert.equal(await iframe.locator("html").evaluate(el => getComputedStyle(el).backgroundColor), "rgb(255, 254, 250)");
  assert.equal(await page.locator(".md-code").evaluate(el => getComputedStyle(el).backgroundColor), "rgb(244, 243, 237)");
  await trigger.focus();
  await page.keyboard.press("Enter");
  const active = page.locator(":focus");
  await page.waitForFunction(() => document.activeElement?.textContent === "浅色");
  await page.keyboard.press("Tab");
  assert.equal(await active.textContent(), "深色");
  await page.keyboard.press("Tab");
  assert.equal(await active.textContent(), "跟随系统");
  await page.keyboard.press("Space");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  assert.match(await active.textContent(), /琥珀暖纸 Hearth/);
  await page.keyboard.press("Enter");
  assert.equal(await panel.getByRole("button", { pressed: true }).count(), 2);
  assert.equal(await panel.locator(".theme-swatches i").count(), 9);
  const swatch = page.locator('.theme-swatches[data-palette="hearth"] i').first();
  assert.equal(await swatch.evaluate(el => getComputedStyle(el).backgroundColor), "rgb(250, 246, 240)");
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(() => document.documentElement.dataset.resolvedTheme === "dark");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "system");
  assert.equal(await swatch.evaluate(el => getComputedStyle(el).backgroundColor), "rgb(28, 24, 22)");
  assert.ok(await panel.locator(".theme-summary-dark").isVisible());
  assert.equal(await page.locator('meta[name="theme-color"]').getAttribute("content"), "#1c1816");
  await iframe.locator('html[data-theme="dark"]').waitFor();
  assert.equal(await iframe.locator("html").evaluate(el => getComputedStyle(el).backgroundColor), "rgb(28, 24, 22)");
  const oldChartInk = await chart.evaluate(el => getComputedStyle(el).color);
  assert.equal(await page.locator(".md-code").evaluate(el => getComputedStyle(el).backgroundColor), "rgb(22, 19, 17)");
  if (process.env.NEKO_THEME_SHOTS) await page.screenshot({ path: `${process.env.NEKO_THEME_SHOTS}/theme-desktop.png` });
  await panel.getByRole("button", { name: /墨白极简 Ink/ }).click();
  await iframe.locator('html[style*="#121212"]').waitFor();
  assert.notEqual(await chart.evaluate(el => getComputedStyle(el).color), oldChartInk);
  await page.addStyleTag({ content: ':root[data-palette][data-resolved-theme] { --font-sandbox: Georgia, serif; --radius-sandbox-kpi: 18px; --domain-work: #123456; }' });
  await page.evaluate(() => { document.documentElement.dataset.themeRevision = "100"; });
  const iframeContext = await (await page.locator("iframe.pvc-sandbox-frame").elementHandle()).contentFrame();
  await iframeContext.waitForFunction(() => {
    const style = getComputedStyle(document.querySelector(".chart"));
    return style.fontFamily === "Georgia, serif" && style.borderRadius === "18px" && style.color === "rgb(18, 52, 86)";
  });
  const iframeRoot = iframe.locator("html");
  assert.ok(await iframeRoot.evaluate(el => el.style.getPropertyValue("--neko-shadow-card")));
  const tokenOverride = await page.addStyleTag({ content: ':root { --shadow-card: initial; }' });
  await page.evaluate(() => { document.documentElement.dataset.themeRevision = "101"; });
  await iframeContext.waitForFunction(() => !getComputedStyle(document.documentElement).getPropertyValue("--neko-shadow-card").trim());
  await tokenOverride.evaluate(el => el.remove());
  assert.equal(await iframe.getByRole("button", { name: "已保留" }).count(), 1, "palette swaps must not reload iframe");
  assert.equal(await page.locator("iframe.pvc-sandbox-frame").getAttribute("srcdoc"), srcDoc);
  await page.keyboard.press("Escape");
  await panel.waitFor({ state: "hidden" });
  assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
  await trigger.click();
  await panel.getByRole("button", { name: "浅色" }).click();
  assert.equal(await page.locator("html").getAttribute("data-palette"), "ink");
  await page.mouse.click(1150, 100);
  await panel.waitFor({ state: "hidden" });
  await page.reload();
  await trigger.waitFor();
  assert.deepEqual(await page.evaluate(() => [localStorage.theme, localStorage.palette]), ["light", "ink"]);
  assert.equal(await page.locator('meta[name="theme-color"]').getAttribute("content"), "#f8f8f8");
});

test("appearance picker stays within the viewport in the narrow drawer and desktop rail", async t => {
  const safari = await webkit.launch();
  t.after(() => safari.close());
  for (const [width, height, rail, engine] of [[320, 410, false, browser], [1080, 600, true, browser], [390, 480, false, safari]]) {
    const page = await open(t, width, height, { rail, engine, hasTouch: !rail });
    const trigger = page.locator(".sidebar-theme");
    const panel = page.getByRole("group", { name: "切换外观主题" });
    if (!rail) await page.getByRole("button", { name: "打开侧边栏" }).click();
    await trigger.click();
    const { x, y, width: w, height: h } = await panel.boundingBox();
    assert.ok(x >= 0 && y >= 0 && x + w <= width && y + h <= height, JSON.stringify({ x, y, w, h }));
    if (rail) assert.ok(y + h < (await trigger.boundingBox()).y);
    else assert.ok(await panel.getByRole("button").evaluateAll(buttons => buttons.every(button => button.offsetHeight >= 44)));
    await panel.getByRole("button", { name: /琥珀暖纸/ }).click();
    if (width === 320 && process.env.NEKO_THEME_SHOTS) await page.screenshot({ path: `${process.env.NEKO_THEME_SHOTS}/theme-mobile.png` });
    await page.keyboard.press("Escape");
    await panel.waitFor({ state: "hidden" });
    assert.ok(await trigger.isVisible(), "first Escape must not dismiss the drawer");
    if (!rail) {
      await page.keyboard.press("Escape");
      await trigger.waitFor({ state: "hidden" });
    }
  }
});

test("theme-layer rules can restyle the chat but preserve protected controls and native disclosure", async t => {
  const page = await open(t, 1280, 850);
  const trigger = page.locator(".sidebar-theme");
  const picker = page.locator(".theme-picker");
  await trigger.waitFor();
  const layers = await page.evaluate(() => {
    const sheets = [...document.styleSheets].filter(sheet => sheet.ownerNode?.tagName === "STYLE");
    return sheets.map(sheet => Array.from(sheet.cssRules, rule => ({
      type: rule.constructor.name,
      name: rule.name,
      order: rule.nameList && [...rule.nameList],
    })));
  });
  assert.ok(layers.length > 1, "first-paint CSS and Vite module CSS must both be present");
  for (const [order, ...rules] of layers) {
    assert.deepEqual(order.order, ["neko.tokens", "neko.base", "neko.theme", "neko.guard"]);
    assert.ok(rules.every(rule => rule.type === "CSSLayerBlockRule" &&
      ["neko.tokens", "neko.base", "neko.guard"].includes(rule.name)));
  }

  await page.evaluate(() => {
    document.querySelector(".thread").insertAdjacentHTML("beforeend", `
      <section class="ac-card" data-neko-protected="approval-card">
        <div class="ac-preview-wrap"><pre class="ac-preview">操作预览</pre></div>
        <div class="ac-actions"><button type="button">拒绝测试</button></div>
      </section>
      <dialog class="plugin-trust" data-neko-protected="plugin-trust-dialog">
        <div class="plugin-trust-body">来源与权限</div><footer><button type="button">取消测试</button></footer>
      </dialog>
      <section data-neko-protected="baseline-banner"><button type="button">恢复默认测试</button></section>
    `);
  });
  await page.addStyleTag({ content: `@layer neko.theme {
    .md-code { background-color: rgb(1, 2, 3); animation: theme-motion 1s infinite; transition: opacity 1s; }
    @keyframes theme-motion { to { opacity: .5; } }
    [data-neko-protected], [data-neko-protected] button, .plugin-trust-body, .ac-preview {
      display: none;
      visibility: hidden;
      opacity: 0;
      pointer-events: none;
      width: 0;
      height: 0;
      min-width: 0;
      min-height: 0;
      max-width: 0;
      max-height: 0;
      transform: scale(0);
    }
  }` });
  assert.deepEqual(await page.locator(".md-code").evaluate(el => {
    const style = getComputedStyle(el);
    return [style.backgroundColor, style.animationName, style.transitionProperty];
  }), ["rgb(1, 2, 3)", "none", "none"]);
  const dialog = page.locator("dialog.plugin-trust");
  assert.equal(await dialog.isVisible(), false);
  assert.equal(await picker.isVisible(), false);
  for (const locator of [trigger, page.locator(".ac-preview"), page.getByRole("button", { name: "拒绝测试" }),
    page.getByRole("button", { name: "恢复默认测试" })]) {
    const state = await locator.evaluate(el => {
      const style = getComputedStyle(el);
      const rect = el.getBoundingClientRect();
      return { visibility: style.visibility, opacity: style.opacity, pointerEvents: style.pointerEvents,
        hasArea: rect.width > 0 && rect.height > 0 };
    });
    assert.deepEqual(state, { visibility: "visible", opacity: "1", pointerEvents: "auto", hasArea: true });
  }
  await dialog.evaluate(el => el.showModal());
  assert.ok(await dialog.isVisible());
  assert.ok(await page.getByText("来源与权限").isVisible());
  await page.getByRole("button", { name: "取消测试" }).click({ trial: true });
  await dialog.evaluate(el => el.close());
  // Native popover activation must still work after a theme tries to hide it.
  await trigger.click();
  assert.ok(await picker.isVisible());
  await picker.getByRole("button", { name: "浅色" }).click({ trial: true });
  await page.keyboard.press("Escape");
  await picker.waitFor({ state: "hidden" });
});
