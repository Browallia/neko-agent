import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

async function swipe(cdp, x, y, dx, dy = 0) {
  const touch = (type, touchPoints) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints });
  await touch("touchStart", [{ x, y }]);
  for (let step = 1; step <= 8; step++) {
    await touch("touchMove", [{ x: x + dx * step / 8, y: y + dy * step / 8 }]);
  }
  await touch("touchEnd", []);
}

async function center(locator) {
  const box = await locator.boundingBox();
  assert.ok(box, `${locator} must be visible`);
  return [box.x + box.width / 2, box.y + box.height / 2];
}

test("native touch swipes on the built app at 390×844 respect the drawer and native scrolling", async t => {
  const app = await preview({ root: fileURLToPath(new URL("..", import.meta.url)),
    preview: { host: "127.0.0.1", port: 0 } });
  t.after(() => app.close());
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true,
    hasTouch: true, serviceWorkers: "block" });
  page.setDefaultTimeout(5000);
  const cdp = await page.context().newCDPSession(page);
  const url = `http://127.0.0.1:${app.httpServer.address().port}/`;
  const slot = { id: "demo", label: "测试工作台", plugin_id: "demo", route_hash: "#demo-swipe",
    entry: "ui/workbench.js", fingerprint: "swipe-test" };
  await page.addInitScript(() => { localStorage.agentToken = "mobile-swipe-test"; });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/api/**", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/events") return route.fulfill({
      contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n',
    });
    if (pathname === "/api/plugins/demo/ui/ui/workbench.js") return route.fulfill({
      contentType: "text/javascript",
      body: 'export default sdk => () => sdk.React.createElement("p", null, "独立插件正文");',
    });
    const fixtures = {
      "/api/messages": { models: {}, messages: [{ id: 1, content: "请展示代码",
        reply: "正文区域，用于验证移动端手势。\n\n```txt\n" + "a123456789".repeat(30) + "\n```",
        created_at: "2026-12-24T00:00:00Z", archived: 0, filed: 0 }] },
      "/api/chat/stats": { models: {} }, "/api/spaces": [], "/api/tasks": [], "/api/quotas": {},
      "/api/briefing": { cards: [] }, "/api/wiki/graph": { nodes: [], edges: [], spaces: [] },
      "/api/plugins": { items: [{ manifest: { id: "demo", name: "测试插件" },
        status: "active", enabled: true, workspace_nav: [slot] }], available: [] },
      "/api/subtasks": { items: [], routes: {} }, "/api/subtasks/events": [],
    };
    return pathname in fixtures ? route.fulfill({ json: fixtures[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(url);
  const openButton = page.getByRole("button", { name: "打开侧边栏" });
  const sidebar = page.locator(".shell > aside");
  const mask = page.getByRole("button", { name: "关闭导航" });
  const wikiNav = sidebar.locator('button.nav[aria-label="Wiki"]');
  const paragraph = page.getByText("正文区域，用于验证移动端手势。", { exact: true });
  await paragraph.waitFor();
  const [, y] = await center(paragraph);
  const isOpen = () => page.locator(".shell").evaluate(shell => shell.classList.contains("mobile"));
  const waitOpen = () => page.waitForFunction(() => document.querySelector(".shell.mobile"));
  const waitClosed = () => sidebar.waitFor({ state: "hidden" });
  const waitDrawerAnimation = () => sidebar.evaluate(async el => {
    await Promise.all(el.getAnimations().map(a => a.finished));
  });

  await swipe(cdp, 12, y, 120);
  assert.equal(await isOpen(), false, "left edge must be ignored");

  // A visible non-modal ARIA dialog without a backdrop must still block an otherwise valid swipe.
  await page.evaluate(() => {
    const overlay = document.createElement("div");
    overlay.id = "swipe-test-dialog";
    overlay.setAttribute("role", "dialog");
    overlay.textContent = "浮层";
    overlay.style.cssText = "position:fixed;top:0;right:0;z-index:100";
    document.body.append(overlay);
  });
  const ariaDialog = page.locator("#swipe-test-dialog");
  await ariaDialog.waitFor();
  await swipe(cdp, 70, y, 122, 3);
  assert.equal(await isOpen(), false, "a visible role=dialog must block a main-area swipe");
  await ariaDialog.evaluate(el => { el.hidden = true; });

  await swipe(cdp, 70, y, 122, 3);
  await waitOpen();
  await waitDrawerAnimation();
  const [sideX, sideY] = await center(wikiNav);
  await sidebar.locator(".sidebar-theme").tap();
  const themePicker = page.locator("#sidebar-theme-picker:popover-open");
  await themePicker.waitFor();
  assert.ok(await wikiNav.evaluate((el, [x, y]) => el.contains(document.elementFromPoint(x, y)), [sideX, sideY]),
    "the theme picker must not cover the navigation swipe start point");
  await swipe(cdp, sideX, sideY, -70);
  assert.equal(await isOpen(), true, "an open theme popover must block the close swipe");
  await themePicker.evaluate(el => el.hidePopover());
  const chatUrl = page.url();
  await swipe(cdp, sideX, sideY, -70);
  await waitClosed();
  assert.equal(page.url(), chatUrl, "a close swipe on the Wiki button must not navigate");

  await swipe(cdp, 70, y, 122);
  await waitOpen();
  await swipe(cdp, 369, y, -95);
  await waitClosed();

  await openButton.click();
  await waitOpen();
  await mask.click({ position: { x: 369, y: Math.round(y) } });
  await waitClosed();

  const code = page.locator(".md-code pre");
  const [, codeY] = await center(code);
  await code.evaluate(el => { el.scrollLeft = 260; });
  const before = await code.evaluate(el => el.scrollLeft);
  assert.ok(before > 0, "fixture code must overflow");
  await swipe(cdp, 85, codeY, 146);
  await page.waitForFunction(previous => document.querySelector(".md-code pre").scrollLeft < previous, before);
  assert.equal(await isOpen(), false, "right-swipe must scroll the code, not open the drawer");

  await openButton.click();
  await sidebar.locator(".sidebar-settings").click();
  const dialog = page.locator("dialog.app-drawer[open]");
  await dialog.waitFor();
  const [, dialogY] = await center(dialog.locator(":scope > header[data-sheet-header]"));
  await swipe(cdp, 80, dialogY, 130);
  assert.equal(await dialog.isVisible(), true);
  assert.equal(await isOpen(), false, "an open app drawer must block the sidebar gesture");

  await page.goto(url);
  await openButton.tap();
  await waitOpen();
  await wikiNav.tap();
  await page.locator(".wiki-main").waitFor();
  await waitClosed();

  await page.goto(url + "?fixture=wiki#wiki/graph");
  const graph = page.locator(".wiki-graph-canvas");
  await graph.waitFor();
  const [, graphY] = await center(graph);
  await swipe(cdp, 80, graphY, 130);
  assert.equal(await isOpen(), false, "Wiki graph panning must not open the drawer");

  await page.goto(url + "?fixture=plugin" + slot.route_hash);
  const workbench = page.locator(".workbench-main").getByText("独立插件正文");
  await workbench.waitFor();
  const [, workbenchY] = await center(workbench);
  await swipe(cdp, 80, workbenchY, 130);
  assert.equal(await isOpen(), false, "standalone plugin workbench must not open the drawer");
  assert.deepEqual(errors, []);
});
