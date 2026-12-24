import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const task = (id, message_id, title, status = "done", fields = {}) => ({
  id, message_id, title, status,
  target_provider: "codex", target_model: "route/Gemini-4",
  step_count: 121, tokens: 123456, attempt: 1, runner_meta: '{"duration_ms":1234567}',
  ...fields,
});
const singleton = task(1, 1, "单独执行", "done", { result: "这是原位展示的任务结果。" });
const parallel = [
  task(3, 2, "刷新文档"),
  task(2, 2, "一个很长的任务标题用于检查窄屏不被内容撑宽", "running", { depends_on: [1], progress: "正在核对进度" }),
];
const mixed = [
  task(9, 3, "发布报告", "done", { report_path: "report.md", report_chars: 123456 }),
  task(8, 3, "设计方案"),
  task(7, 3, "实现功能", "queued", { depends_on_json: "[8]" }),
  task(6, 3, "清理文档", "failed"),
  task(5, 3, "编译源码"),
  task(4, 3, "执行测试", "waiting_approval", { depends_on: [5] }),
];
const messages = [[singleton], parallel, mixed].map((subtasks, i) => ({
  id: i + 1, content: "请安排这些后台工作", reply: "已派发以下任务。", subtasks,
  created_at: "2026-12-24T09:30:00", archived: 0, filed: 0,
}));
const stats = { model: "gpt-5", models: { codex: "gpt-5" }, settings: { main_provider: "codex" }, usage: {} };

async function checkCards(page, url, width, theme, palette) {
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(([theme, palette]) => {
    localStorage.theme = theme;
    localStorage.palette = palette;
  }, [theme, palette]);
  await page.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    const data = {
      "/api/messages": { ...stats, messages }, "/api/chat/stats": stats,
      "/api/subtasks": { items: [singleton, ...parallel, ...mixed], cursor: 0, routes: {} },
      "/api/subtasks/events": [], "/api/subtasks/2/execution": { ...parallel[1], steps: [], messages: [] },
      "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] },
    };
    return route.fulfill({ json: data[path] ?? { items: [] } });
  });

  await page.goto(url);
  const stacks = page.locator(".chat-subtask-stack");
  await stacks.nth(2).waitFor();
  assert.equal(await page.locator("html").getAttribute("data-palette"), palette);
  assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
  assert.equal(await stacks.nth(0).locator(":scope > .subtask-capsule").count(), 1);
  assert.ok(await page.getByText(singleton.result, { exact: true }).isVisible());
  const parallelCards = stacks.nth(1);
  assert.deepEqual(await parallelCards.locator(":scope > .subtask-capsule .subtask-title").allTextContents(),
    [parallel[1].title, parallel[0].title]);
  assert.equal(await parallelCards.locator(".task-track, .track-heading").count(), 0);
  assert.ok(await parallelCards.locator(".subtask-capsule").evaluateAll(cards => cards.every(card => {
    const style = getComputedStyle(card);
    return style.borderLeftWidth === "1px" && parseFloat(style.borderRadius) > 0 &&
      style.backgroundColor !== "rgba(0, 0, 0, 0)" &&
      ["::before", "::after"].every(pseudo => getComputedStyle(card, pseudo).content === "none");
  })));

  const mixedCards = stacks.nth(2);
  assert.deepEqual(await mixedCards.locator(":scope > *").evaluateAll(elements =>
    elements.map(el => Array.from(el.querySelectorAll(".subtask-title"), title => title.textContent))),
  [["编译源码", "执行测试"], ["清理文档"], ["设计方案", "实现功能"], ["发布报告"]]);
  const headings = mixedCards.locator(".track-heading");
  assert.match(await headings.nth(0).textContent(), /依赖链1 \/ 2 已完成/);
  assert.match(await headings.nth(1).textContent(), /依赖链1 \/ 2 已完成/);
  assert.deepEqual(await mixedCards.locator(".task-track .subtask-capsule").evaluateAll(cards => cards.map(card =>
    ["::before", "::after"].map(pseudo => getComputedStyle(card, pseudo).borderLeftStyle === "solid"))),
  [[false, true], [true, false], [false, true], [true, false]]);

  const overflow = await page.locator("html, .thread, .chat-subtask-stack, .task-track, .track-heading, .subtask-capsule, .subtask-bar, .subtask-meta")
    .evaluateAll(elements => elements.filter(el => el.scrollWidth > el.clientWidth).map(el => el.className));
  assert.deepEqual(overflow, [], `${width}px ${palette} ${theme}: horizontal overflow`);
  assert.ok(await mixedCards.evaluate(stack => Array.from(stack.children).slice(1).every((group, i) =>
    group.getBoundingClientRect().top - stack.children[i].getBoundingClientRect().bottom >= 8)));

  const heading = headings.nth(0);
  const foldId = await heading.getAttribute("aria-controls");
  const fold = page.locator(`[id="${foldId}"]`);
  await heading.focus();
  await heading.press("Enter");
  assert.equal(await heading.getAttribute("aria-expanded"), "false");
  assert.ok(await fold.evaluate(el => el.inert));
  await page.waitForFunction(id => document.getElementById(id)?.clientHeight === 0, foldId);
  assert.equal(await headings.nth(1).getAttribute("aria-expanded"), "true");
  await heading.click();
  assert.equal(await heading.getAttribute("aria-expanded"), "true");
  assert.ok(await fold.evaluate(el => !el.inert));
  await page.waitForFunction(id => document.getElementById(id)?.clientHeight > 0, foldId);

  await parallelCards.locator(".running .subtask-bar").click();
  const drawer = page.locator("dialog.execution[open]");
  await drawer.waitFor();
  await page.keyboard.press("Escape");
  await drawer.waitFor({ state: "hidden" });
  assert.deepEqual(errors, []);
}

test("chat subtask cards and dependency tracks fit both layouts in every palette and mode", async t => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.httpServer.address().port}`;
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const width of [1280, 390]) {
    for (const theme of ["light", "dark"]) {
      for (const palette of ["tide", "hearth", "ink"]) {
        await t.test(`${width}px ${palette} ${theme}`, async () => {
          const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: "reduce" });
          page.setDefaultTimeout(8000);
          try {
            await checkCards(page, url, width, theme, palette);
          } finally { await page.close(); }
        });
      }
    }
  }
});
