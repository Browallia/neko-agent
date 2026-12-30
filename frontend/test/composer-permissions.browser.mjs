import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const host = "127.0.0.1";
let server, browser, base;
before(async () => {
  server = await preview({ root, preview: { host, port: 0 } });
  base = `http://${host}:${server.httpServer.address().port}/`;
  browser = await chromium.launch({ executablePath: process.env.NEKO_CHROMIUM_PATH });
});
after(async () => { await browser?.close(); await server?.close(); });

async function setup(t, { width, theme, palette, paired = false }) {
  const mobile = width === 390;
  const page = await browser.newPage({ viewport: { width, height: mobile ? 844 : 800 },
    hasTouch: mobile, isMobile: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
  t.after(() => page.close());
  page.setDefaultTimeout(6500);
  await page.addInitScript(({ theme, palette, paired }) => {
    localStorage.theme = theme;
    localStorage.palette = palette;
    if (paired) localStorage.agentToken = "neko_dev_" + "A".repeat(43);
    window.SpeechRecognition = class {};
    const fetchApi = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(input, location.href).pathname !== "/api/events") return fetchApi(input, init);
      const stream = new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode('data: {"type":"sync","online_count":1}\n\n'));
        init.signal.addEventListener("abort", () => controller.close(), { once: true });
      } });
      return Promise.resolve(new Response(stream, { headers: { "Content-Type": "text/event-stream" } }));
    };
  }, { theme, palette, paired });
  const settings = { main_provider: "codex", execution_permission_mode: paired ? "full_access" : "standard",
    intranet_access: paired && theme === "dark" ? "" : "off", web_search_mode: "auto", web_search_provider: "duckduckgo" };
  const stats = { model: "default", models: { codex: "default" }, settings, usage: {} };
  const writes = [];
  const reads = [];
  await page.route("**/api/**", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/settings" && request.method() === "PUT") {
      const patch = request.postDataJSON();
      writes.push(patch);
      if (paired) return route.fulfill({ status: 403, json: {} });
      Object.assign(settings, patch);
      return route.fulfill({ json: settings });
    }
    reads.push(path);
    const fixtures = {
      "/api/messages": { ...stats, messages: [] }, "/api/chat/stats": stats,
      "/api/settings": settings, "/api/plugins": { items: [], available: [] },
      "/api/spaces": [], "/api/tasks": [], "/api/schedules": [], "/api/wiki": [],
      "/api/briefing": { cards: [] }, "/api/subtasks": { items: [], routes: {}, cursor: 0 },
      "/api/subtasks/events": [],
    };
    return Object.hasOwn(fixtures, path) ? route.fulfill({ json: fixtures[path] }) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(base, { waitUntil: "domcontentloaded" });
  const trigger = page.locator(".composer .tools > button.composer-perm-trigger");
  await trigger.waitFor();
  const colors = await trigger.evaluate(el => {
    const root = document.documentElement;
    const mic = el.previousElementSibling;
    return { theme: root.dataset.resolvedTheme, palette: root.dataset.palette, mic: mic.matches(".batch-mic"),
      size: [el.offsetWidth, el.offsetHeight], micSize: [mic.offsetWidth, mic.offsetHeight] };
  });
  assert.equal(colors.theme, theme);
  assert.equal(colors.palette, palette);
  assert.equal(colors.mic, true);
  assert.deepEqual(colors.size, colors.micSize);
  if (mobile) assert.deepEqual(colors.size, [44, 44]);
  return { page, trigger, writes, reads };
}

async function checkPanel(page, { width, theme, palette }) {
  const panel = page.getByRole("dialog", { name: "主会话与子任务权限" });
  await panel.waitFor();
  const box = await panel.boundingBox();
  assert.ok(box && box.x >= 0 && box.y >= 0 && box.x + box.width <= width, JSON.stringify(box));
  assert.ok(await panel.evaluate(element => element.scrollWidth <= element.clientWidth));
  for (const option of await panel.locator("button").all()) assert.ok((await option.boundingBox()).height >= 64);
  const screenshotDir = process.env.NEKO_PERMISSION_SCREENSHOTS;
  if (screenshotDir) {
    await mkdir(screenshotDir, { recursive: true });
    await page.screenshot({ path: join(screenshotDir, `${width}-${theme}-${palette}.png`) });
  }
  return panel;
}

test("desktop: switches only the permission field and reflects changes from Settings in both directions", async t => {
  for (const [theme, palette] of [["light", "tide"], ["dark", "hearth"]]) {
    const options = { width: 1280, theme, palette };
    const { page, trigger, writes, reads } = await setup(t, options);
    const normal = await trigger.evaluate(el => getComputedStyle(el).color);
    await trigger.click();
    assert.deepEqual(writes, []);
    const panel = await checkPanel(page, options);
    await page.keyboard.press("Escape");
    assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
    await trigger.click();
    const fetches = reads.filter(path => path === "/api/messages").length;
    await panel.getByRole("button", { name: /^全部权限/ }).click();
    await page.getByRole("button", { name: "执行权限：全部权限", exact: true }).waitFor();
    assert.notEqual(await trigger.evaluate(el => getComputedStyle(el).color), normal);
    assert.deepEqual(writes, [{ execution_permission_mode: "full_access" }]);
    assert.equal(reads.filter(path => path === "/api/messages").length, fetches);
    await page.locator(".sidebar-settings").click();
    const settings = page.getByRole("dialog", { name: "模型与额度" });
    const section = settings.locator("details").filter({ has: page.getByText("访问权限与联网", { exact: true }) });
    await section.locator(":scope > summary").click();
    const mode = section.getByLabel("执行权限模式");
    assert.equal(await mode.inputValue(), "full_access");
    await mode.selectOption("standard");
    await section.getByRole("button", { name: "保存联网设置", exact: true }).click();
    await section.locator(":scope > summary").getByText(/^标准权限/).waitFor();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "执行权限：标准权限", exact: true }).waitFor();
    await page.close();
  }
});

test("390px touch: paired devices can inspect the selected permission but cannot submit", async t => {
  for (const [theme, palette] of [["light", "ink"], ["dark", "tide"]]) {
    const options = { width: 390, theme, palette, paired: true };
    const { page, trigger, writes } = await setup(t, options);
    assert.equal(await trigger.getAttribute("aria-label"), "执行权限：全部权限");
    await trigger.tap();
    const panel = await checkPanel(page, options);
    assert.match(await panel.getByRole("status").textContent(), /只能查看权限/);
    assert.equal(await panel.getByText(/未单独设置内网访问/).count(), theme === "dark" ? 1 : 0);
    for (const option of await panel.getByRole("button").all()) assert.equal(await option.isDisabled(), true);
    await trigger.tap();
    await panel.waitFor({ state: "hidden" });
    assert.deepEqual(writes, []);
    await page.close();
  }
});
