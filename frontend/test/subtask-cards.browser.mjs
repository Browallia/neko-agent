import assert from "node:assert/strict";
import test from "node:test";
import { join } from "node:path";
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
const workspace = {
  path: `/workspace/独立工作树/${"worktree".repeat(12)}/task 2`,
  repo: `/workspace/Projects/${"repository".repeat(10)}`,
  branch: `task/${"branch".repeat(16)}`, base_ref: "main", base_sha: "a".repeat(40),
};
const snapshot = { ...workspace, head_sha: "b".repeat(40), dirty: false,
  changed_files: [`src/${"component".repeat(12)}.tsx`, "test/card.ts"] };
const mixed = [
  task(9, 3, "发布向量检索性能对比报告", "done", { report_path: "report.md", report_chars: 12400,
    step_count: 43, runner_meta: '{"duration_ms":272000}' }),
  task(8, 3, "设计方案", "done", { report_path: "report.md", report_chars: 15100 }),
  task(7, 3, "实现功能", "done", { depends_on_json: "[8]", report_path: "report.md" }),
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
  const running = { ...parallel[1], workspace };
  const items = [singleton, parallel[0], running, ...mixed];
  await page.route("**/api/**", route => {
    const { pathname: path, searchParams } = new URL(route.request().url());
    if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
    const data = {
      "/api/messages": { ...stats, messages }, "/api/chat/stats": stats,
      "/api/subtasks": { items, cursor: 0, routes: {} },
      "/api/subtasks/9/report": { title: "向量检索性能对比", content: "报告正文", chars: 12400 },
      "/api/subtasks/events": searchParams.get("after") === "0" ? [{ ...mixed[1], event_id: 1, workspace: snapshot }] : [],
      "/api/subtasks/2/execution": { ...running, workspace: snapshot, steps: [], messages: [] },
      "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] },
    };
    return route.fulfill({ json: data[path] ?? items.find(task => path === `/api/subtasks/${task.id}`) ?? { items: [] } });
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
  [["编译源码", "执行测试"], ["清理文档"], ["设计方案", "实现功能"], [mixed[0].title]]);
  const headings = mixedCards.locator(".track-heading");
  assert.match(await headings.nth(0).textContent(), /依赖链1 \/ 2 已完成/);
  assert.match(await headings.nth(1).textContent(), /依赖链2 \/ 2 已完成/);
  assert.deepEqual(await mixedCards.locator(".task-track .subtask-capsule").evaluateAll(cards => cards.map(card =>
    ["::before", "::after"].map(pseudo => getComputedStyle(card, pseudo).borderLeftStyle === "solid"))),
  [[false, true], [true, false], [false, true], [true, false]]);

  const overflow = await page.locator("html, .thread, .chat-subtask-stack, .task-track, .track-heading, .subtask-capsule, .subtask-bar, .subtask-meta")
    .evaluateAll(elements => elements.filter(el => el.scrollWidth > el.clientWidth).map(el => el.className));
  assert.deepEqual(overflow, [], `${width}px ${palette} ${theme}: horizontal overflow`);
  assert.ok(await mixedCards.evaluate(stack => Array.from(stack.children).slice(1).every((group, i) =>
    group.getBoundingClientRect().top - stack.children[i].getBoundingClientRect().bottom >= 8)));

  const reportCard = mixedCards.locator(":scope > .subtask-capsule").filter({ has: page.locator(".subtask-report-footer") });
  const singleReport = reportCard.locator(".subtask-report-footer");
  const chainReports = mixedCards.locator(".task-track .subtask-report-footer");
  assert.equal(await singleReport.locator("small").textContent(), "· 约 1.2 万字 · 4 分钟阅读");
  assert.equal(await chainReports.first().locator("small").textContent(), "· 约 1.5 万字 · 5 分钟阅读");
  assert.equal(await chainReports.last().locator("small").count(), 0);
  const [chainReportsFirst, chainReportsLast] = await chainReports.all();
  for (const report of [singleReport, chainReportsFirst, chainReportsLast]) {
    await report.scrollIntoViewIfNeeded();
    const geometry = await report.evaluate(el => {
      const card = el.parentElement;
      const footer = el.getBoundingClientRect();
      const arrow = el.querySelector(".subtask-report-arrow").getBoundingClientRect();
      const chevron = card.querySelector(".subtask-chevron").getBoundingClientRect();
      const bounds = card.getBoundingClientRect();
      const cardStyle = getComputedStyle(card);
      return {
        left: footer.left - bounds.left - parseFloat(cardStyle.borderLeftWidth),
        right: bounds.right - footer.right - parseFloat(cardStyle.borderRightWidth),
        height: footer.height,
        arrowOffset: arrow.right - chevron.right,
        border: getComputedStyle(el).borderTopWidth,
        overflow: [el, ...el.querySelectorAll("small")].some(node =>
          node.scrollWidth > node.clientWidth || node.scrollHeight > node.clientHeight),
        onLeft: document.elementFromPoint(footer.left + 3, footer.top + footer.height / 2)?.closest("button") === el,
      };
    });
    assert.equal(geometry.border, "1px");
    assert.equal(geometry.right, 0);
    assert.equal(geometry.overflow, false);
    if (width === 390 || report === singleReport) {
      assert.equal(geometry.left, 0);
      assert.ok(geometry.onLeft);
    }
    if (width === 390) assert.equal(geometry.height, 44);
    if (width === 1280 && report !== singleReport) {
      assert.ok(geometry.left > 19.5);
      assert.equal(geometry.arrowOffset, 0);
    }
  }
  if (width === 390) {
    const compactMeta = reportCard.locator(".subtask-meta-compact");
    assert.equal(await compactMeta.textContent(), "Codex · 43 步 · 4 分 32 秒");
    assert.ok(await compactMeta.evaluate(el => el.scrollWidth === el.clientWidth));
    assert.equal(await reportCard.locator(".subtask-model-tag").isVisible(), false);
    assert.equal(await reportCard.locator(".subtask-stats-line").isVisible(), false);
  }
  if (process.env.REPORT_CARD_SCREENSHOTS && palette === "tide") {
    await page.evaluate(() => document.fonts.ready);
    await mixedCards.screenshot({ path: join(process.env.REPORT_CARD_SCREENSHOTS, `${width}-${theme}.png`) });
  }
  await singleReport.focus();
  assert.equal(await singleReport.evaluate(el => getComputedStyle(el).outlineStyle), "solid");
  await singleReport.press("Enter");
  const reportDialog = page.locator("dialog.subtask-report-viewer[open]");
  await reportDialog.getByText("报告正文").waitFor();
  assert.equal(await page.locator("dialog.execution[open]").count(), 0);
  await page.keyboard.press("Escape");
  await reportDialog.waitFor({ state: "hidden" });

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

  await checkWorkspace(page, parallelCards, mixedCards, width, theme, palette);
  assert.deepEqual(errors, []);
}

async function checkWorkspace(page, parallelCards, mixedCards, width, theme, palette) {
  const narrow = width === 390 && theme === "light" && palette === "tide";
  if (narrow) await page.setViewportSize({ width: 320, height: 844 });
  const doneWorkspace = mixedCards.locator(".done .subtask-workspace");
  assert.match(await doneWorkspace.innerText(), /变更 2 个文件/);
  assert.doesNotMatch(await doneWorkspace.innerText(), /已合入|验证通过/);
  const cardWorkspace = parallelCards.locator(".subtask-workspace");
  const summary = cardWorkspace.locator("summary");
  assert.equal(await parallelCards.locator(".done .subtask-workspace").count(), 0);
  assert.match(await summary.innerText(), /暂无快照/);
  for (const header of [summary, doneWorkspace.locator("summary")]) {
    assert.ok(await header.evaluate(node => node.scrollWidth <= node.clientWidth && node.clientHeight <= 44));
  }
  assert.equal(await cardWorkspace.locator("dl").isVisible(), false);
  await summary.press("Enter");
  await cardWorkspace.getByText(workspace.path, { exact: true }).waitFor();
  assert.ok(await cardWorkspace.getByText(workspace.repo, { exact: true }).isVisible());
  assert.doesNotMatch(await cardWorkspace.innerText(), /无文件变更|未提交修改|当前提交/);
  if (palette === "tide" && theme === "light") {
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    for (const [label, path] of [["独立工作树", workspace.path], ["原仓库", workspace.repo]]) {
      await cardWorkspace.getByRole("button", { name: `复制${label}路径` }).click();
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()), path);
    }
  }
  assert.equal(await page.locator("dialog.execution[open]").count(), 0);
  await parallelCards.locator(".running .subtask-bar").click();
  const drawer = page.locator("dialog.execution[open]");
  const detail = drawer.locator(".subtask-workspace");
  await detail.getByText(snapshot.head_sha, { exact: true }).waitFor();
  const text = await detail.innerText();
  for (const value of [snapshot.branch, snapshot.base_ref, snapshot.base_sha, ...snapshot.changed_files, "变更 2 个文件"]) {
    assert.ok(text.includes(value), value);
  }
  assert.doesNotMatch(text, /已合入|验证通过|暂无快照/);
  const expandedOverflow = await page.locator(".subtask-capsule, .execution-scroll, .subtask-workspace, .subtask-workspace :is(dl, dd, summary)")
    .evaluateAll(nodes => nodes.filter(node => node.scrollWidth > node.clientWidth + 1).map(node => node.outerHTML.slice(0, 90)));
  assert.deepEqual(expandedOverflow, []);
  await page.keyboard.press("Escape");
  await drawer.waitFor({ state: "hidden" });
  if (narrow) {
    await page.locator(".active-tasks-pill").click();
    const board = page.locator(".subtask-board-drawer");
    const row = board.locator(".board-row.running");
    await row.locator(".subtask-workspace summary").click();
    await row.getByText(workspace.path, { exact: true }).waitFor();
    assert.ok(await board.evaluate(el => [...el.querySelectorAll(".board-row, .subtask-workspace, .workspace-path")]
      .every(node => node.scrollWidth <= node.clientWidth + 1)));
  }
}

test("chat subtask cards and dependency tracks fit both layouts in every palette and mode", async t => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    configLoader: "runner", cacheDir: "test/.vite/subtask-cards",
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.httpServer.address().port}`;
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL });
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
