import assert from "node:assert/strict";
import test from "node:test";
import { chromium } from "playwright";
import { preview } from "vite";

// Run after the worktree production build. All requests stay on the fixture server.
test("Chinese boot, lazy English, cross-tab updates and independent replies", async t => {
  const server = await preview({ preview: { host: "127.0.0.1", port: 0 } });
  const browser = await chromium.launch();
  t.after(async () => { await browser.close(); await server.close(); });
  const context = await browser.newContext({ serviceWorkers: "block", locale: "en-US", viewport: { width: 1440, height: 940 } });
  context.setDefaultTimeout(8000);
  const settings = { ui_locale: "zh-CN", reply_language: "zh-CN", main_provider: "auto" };
  const stats = { messages: [], usage: {}, settings, models: {}, model: "test" };
  const errors = [], patches = [], chunks = [];
  context.on("page", page => page.on("pageerror", error => errors.push(error.message)));
  context.on("request", req => { if (/\/assets\/en-[\w-]+\.js$/.test(req.url())) chunks.push(req.url()); });
  await context.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: ": ok\n\n" });
    if (path === "/api/settings" && route.request().method() === "PUT") {
      const patch = route.request().postDataJSON();
      patches.push(patch);
      Object.assign(settings, patch);
    }
    const fixtures = { "/api/messages": stats, "/api/settings": settings, "/api/chat/stats": stats,
      "/api/subtasks": { items: [], routes: {} }, "/api/briefing": { cards: [] }, "/api/quotas": {},
      "/api/wiki/graph": { nodes: [], edges: [], spaces: [] }, "/api/wiki/lint": { issues: [] },
      "/api/plugins": { items: [], available: [] }, "/api/pending-decisions": { items: [] } };
    return route.fulfill({ json: fixtures[path] ?? [] });
  });
  const url = `http://127.0.0.1:${server.httpServer.address().port}`;
  const a = await context.newPage(), b = await context.newPage();
  await Promise.all([a.goto(url), b.goto(url)]);
  const composer = b.getByRole("textbox", { name: "消息", exact: true });
  await composer.fill("保存 drafts {0}");
  await a.locator(".sidebar-settings").click();
  await a.locator("#settings-languages > summary").click();
  const picker = a.locator(".language-picker");
  await picker.getByText("界面语言").waitFor();
  assert.deepEqual(chunks, []);
  await picker.locator("fieldset").first().getByText("English").click();
  await a.getByRole("dialog", { name: "Models & limits" }).waitFor();
  await b.locator('html[lang="en"] .chat-heading').getByText("Chat").waitFor();
  assert.equal(await b.getByRole("textbox", { name: "Message", exact: true }).inputValue(), "保存 drafts {0}");
  assert.equal(chunks.length, 2);
  const visible = await a.getByRole("dialog", { name: "Models & limits" }).innerText();
  assert.doesNotMatch(visible.replaceAll("简体中文", "").replaceAll("自动 / Auto", ""), /\p{Script=Han}/u);
  assert.equal(new Set(chunks).size, 1);
  await picker.locator("fieldset").last().getByText("Auto", { exact: true }).click();
  await picker.locator('fieldset:last-child button[aria-pressed="true"]').getByText("Auto", { exact: true }).waitFor();
  assert.deepEqual(patches, [{ ui_locale: "en" }, { reply_language: "auto" }]);
  // Confirm the inline bootstrap even when the application script never runs.
  const boot = await context.newPage();
  await boot.route("**/assets/*.js", route => route.abort());
  await boot.goto(url);
  assert.equal(await boot.locator("html").getAttribute("lang"), "en");
  await boot.addInitScript(() => {
    localStorage.setItem("neko.ui_locale", "auto");
    Object.defineProperty(navigator, "languages", { value: [] });
  });
  await boot.reload();
  assert.equal(await boot.locator("html").getAttribute("lang"), "en");
  await boot.close();

  for (const [label, empty] of [["Tasks", "No background tasks yet"], ["Schedules", "No watches yet."]]) {
    await b.getByRole("button", { name: label, exact: true }).click();
    await b.getByRole("dialog").getByText(empty).waitFor();
    await b.keyboard.press("Escape");
  }
  await b.locator(".plugin-nav").click();
  await b.getByText("No plugins installed").waitFor();
  await b.getByRole("button", { name: "Wiki", exact: true }).click();
  await b.getByText("Choose a page or create one.").waitFor();
  await picker.locator("fieldset").first().getByText("简体中文").click();
  await b.getByText("从目录选择或新建专页。").waitFor();
  assert.equal(await b.locator("html").getAttribute("lang"), "zh-CN");
  assert.deepEqual(errors, []);
});
