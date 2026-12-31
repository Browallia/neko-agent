import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const text = "这一句需要引用";
const authorText = "请帮我梳理今天的笔记。";
const link = "说明链接";
const turns = [
  { id: 1, content: "前一条消息", reply: "前一段回复。\n\n" + "用于检查滚动位置。\n\n".repeat(12) },
  { id: 2, content: authorText, reply: `${text}，其余正文不引用。\n\n\`\`\`js\nconst value = 1;\n\`\`\`\n\n| 列一 | 列二 |\n| --- | --- |\n| 甲 | 乙 |\n\n[${link}](https://example.com)

${"用于检查底部空间。\n\n".repeat(20)}` },
].map(turn => ({ ...turn, created_at: "2026-01-01T09:30:00", archived: 0, filed: 0, steer_status: "done" }));
const stats = { model: "测试模型", models: { local: "测试模型" }, settings: { main_provider: "local" }, usage: {} };
const shots = process.env.NEKO_UI_SHOTS;
let app, base, browser;
before(async () => {
  app = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)), server: {
    host: "127.0.0.1", port: 0, hmr: false, watch: null,
  } });
  await app.listen();
  base = `http://127.0.0.1:${app.httpServer.address().port}`;
  browser = await chromium.launch();
  if (shots) await mkdir(shots, { recursive: true });
});
after(async () => {
  await browser?.close();
  await app?.close();
});

async function openChat(t, { mobile, theme }) {
  const page = await browser.newPage({ viewport: { width: mobile ? 390 : 1280, height: mobile ? 844 : 740 },
    isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", deviceScaleFactor: 2, serviceWorkers: "block" });
  t.after(() => page.close());
  page.setDefaultTimeout(6000);
  await page.addInitScript(({ theme, mobile }) => {
    localStorage.agentToken = "fixture-only";
    localStorage.theme = theme;
    if (mobile) localStorage.setItem("neko.ui_locale", "en");
  }, { mobile, theme });
  await page.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    if (path === "/api/chat/send") {
      const body = route.request().postDataJSON();
      return route.fulfill({ json: { turn: { ...turns[1], ...body, content: body.text, id: 3, reply: "" } } });
    }
    const responses = {
      "/api/messages": { ...stats, messages: turns }, "/api/chat/stats": stats,
      "/api/subtasks": { items: [], routes: {} }, "/api/briefing": { cards: [] },
      "/api/tasks": [], "/api/spaces": [], "/api/schedules": [], "/api/dreams": [],
    };
    return route.fulfill({ json: responses[path] ?? { items: [] } });
  });
  await page.goto(base);
  await page.locator(`html[data-resolved-theme="${theme}"]`).waitFor({ state: "attached" });
  await page.locator("#turn2 .reply .md-p").first().waitFor();
  return page;
}

async function select(locator, length) {
  return locator.evaluate((node, length) => {
    const target = node.firstChild;
    const range = document.createRange();
    range.setStart(target, 0);
    range.setEnd(target, length ?? target.textContent.length);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    return range.getBoundingClientRect().toJSON();
  }, length);
}

async function capture(page, name) {
  if (shots) await page.screenshot({ path: join(shots, `${name}.png`), animations: "disabled" });
}

test("desktop: selection capsule is placed above or below the range, dismisses, and sends only the excerpt", async t => {
  for (const theme of ["light", "dark"]) {
    const page = await openChat(t, { mobile: false, theme });
    const paragraph = page.locator("#turn2 .reply .md-p").first();
    const capsule = page.locator(".selection-quote-float");
    const input = page.getByRole("textbox", { name: "消息", exact: true });
    const feed = page.locator("#chat-feed");
    await input.fill("原来的草稿");
    await paragraph.scrollIntoViewIfNeeded();
    const [start, end] = await paragraph.evaluate((node, length) => {
      const range = document.createRange();
      range.setStart(node.firstChild, 0);
      range.setEnd(node.firstChild, length);
      const { left, right, top, height } = range.getBoundingClientRect();
      return [{ x: left + 1, y: top + height / 2 }, { x: right, y: top + height / 2 }];
    }, text.length);
    await page.mouse.move(start.x, start.y);
    await page.mouse.down();
    await page.mouse.move(end.x, end.y, { steps: 8 });
    assert.equal(await capsule.count(), 0);
    await page.mouse.up();
    await capsule.waitFor();
    assert.equal(await capsule.textContent(), "引用");
    let box = await capsule.boundingBox();
    assert.ok(box.y + box.height < start.y && box.x >= 0 && box.x + box.width <= 1280);
    assert.equal(await capsule.evaluate(button => button.parentElement === document.body), true);
    await capture(page, `desktop-${theme}`);
    await page.keyboard.press("Escape");
    await capsule.waitFor({ state: "detached" });
    assert.equal(await page.evaluate(() => getSelection().toString()), text);
    await select(paragraph, text.length - 1);
    await capsule.waitFor();
    await feed.evaluate(node => { node.scrollTop -= 30; });
    await capsule.waitFor({ state: "detached" });
    await feed.evaluate(node => {
      const paragraph = node.querySelector("#turn2 .md-p");
      node.scrollTop += paragraph.getBoundingClientRect().top - node.getBoundingClientRect().top - 14;
    });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const rect = await select(paragraph, text.length);
    await capsule.waitFor();
    box = await capsule.boundingBox();
    assert.ok(box.y >= rect.bottom, `capsule top ${box.y}, selection bottom ${rect.bottom}`);
    await capsule.click();
    assert.equal(await input.inputValue(), "原来的草稿");
    assert.equal(await input.evaluate(node => node === document.activeElement), true);
    await page.locator(".composer .quote-preview").getByText(text).waitFor();
    const [request] = await Promise.all([page.waitForRequest("**/api/chat/send"),
      page.getByRole("button", { name: "发送", exact: true }).click()]);
    const payload = request.postDataJSON();
    assert.deepEqual([payload.text, payload.reply_to, payload.quoted_role, payload.quoted_text], ["原来的草稿", 2, "assistant", text]);
  }
});

test("390px touch: selection dock ignores cross-message ranges, preserves the draft and replaces the old quote", async t => {
  for (const theme of ["light", "dark"]) {
    const page = await openChat(t, { mobile: true, theme });
    const input = page.getByRole("textbox", { name: "Message", exact: true });
    const user = page.locator('#turn2 [data-quote-role="user"]');
    const assistant = page.locator('#turn2 [data-quote-role="assistant"]');
    const dock = page.locator(".selection-quote-dock");
    const preview = page.locator(".composer .quote-preview");
    await input.fill("Keep this draft");
    await page.locator("#turn2 .mine-row .actions button").tap();
    await preview.getByText(authorText).waitFor();
    await input.evaluate(node => node.blur());

    // A Range stands in for the OS selection handles; the dock itself is tapped.
    await select(assistant.locator("pre code"), 5);
    await dock.getByText("const").waitFor();
    await page.evaluate(() => {
      const first = document.querySelector('#turn1 [data-quote-role="assistant"] .md-p').firstChild;
      const last = document.querySelector('#turn2 [data-quote-role="assistant"] .md-p').firstChild;
      getSelection().setBaseAndExtent(first, 0, last, 3);
    });
    await dock.waitFor({ state: "detached" });
    await select(assistant.getByRole("link", { name: link }));
    await dock.getByText(link).waitFor();
    await select(assistant.getByRole("cell", { name: "乙" }));
    await dock.getByText("乙", { exact: true }).waitFor();
    await dock.getByRole("button", { name: "Clear selection" }).tap();
    await dock.waitFor({ state: "detached" });
    const rect = await select(user, 7);
    const quote = dock.getByRole("button", { name: "Quote", exact: true });
    await quote.waitFor();
    await dock.getByText("Selected text").waitFor();
    const bounds = await dock.boundingBox();
    const button = await quote.boundingBox();
    assert.ok(button.height >= 44 && bounds.x >= 0 && bounds.x + bounds.width <= 390);
    assert.ok(bounds.y > rect.bottom && bounds.y + bounds.height < (await input.boundingBox()).y);
    await capture(page, `mobile-390-${theme}`);
    await quote.tap();
    await dock.waitFor({ state: "detached" });
    await preview.getByText(authorText.slice(0, 7), { exact: true }).waitFor();
    assert.equal(await input.inputValue(), "Keep this draft");
    assert.equal(await input.evaluate(node => node === document.activeElement), true);
    assert.equal(await page.evaluate(() => getSelection().toString()), "");
  }
});
