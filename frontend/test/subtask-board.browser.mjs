import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer, preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const host = "127.0.0.1";
const filename = "subtask-374-attempt-1-report.md";
const at = (daysAgo) => new Date(Date.now() - daysAgo * 86400000).toISOString();
const day = at(1);
function task(id, message_id, status, title, extra = {}) {
  return { id, message_id, status, title, target_provider: "codex", target_model: "gpt-5", created_at: day,
    started_at: status === "queued" ? null : status === "running" ? new Date(Date.now() - 190000).toISOString() : day,
    finished_at: ["queued", "running", "waiting_approval", "paused_budget"].includes(status) ? null : new Date(Date.parse(day) + 190_000).toISOString(),
    attempt: 1, tokens: 0, error: null, result: null, ...extra };
}
const tasks = [
  task(384, 803, "running", "核对交付范围"),
  task(380, 800, "done", "整理看板发布清单", { target_provider: "agent-plan", created_at: at(0) }),
  task(381, 801, "running", "核对移动端和桌面端的日夜布局", { depends_on_json: "[380]", dependency_mode: "pipeline" }),
  task(382, 801, "queued", "校验四种视图的文字与布局", { depends_on_json: "[381]" }),
  task(383, 802, "paused_budget", "预算用尽后等待确认", { depends_on_json: "[380]" }),
  task(378, 790, "done", "核对方案 B 的回归范围"),
  task(377, 801, "done", "构建并验证发布产物", { created_at: at(0) }),
  task(375, 790, "done", "确认方案 B", { target_provider: "agent-plan" }),
  task(376, 791, "cancelled", "只读复审", { depends_on_json: "[375,378]" }),
  task(374, 789, "done", "修复全站控件尺寸与触控热区".repeat(3), { report_path: filename, report_chars: 1200, resumed_from_subtask_id: 371 }),
  task(373, 788, "running", "深度排查会话主题归类", { latest_milestone: "正在核对跨会话检索结果" }),
  task(369, 786, "waiting_approval", "确认周报草稿的发送范围"),
  task(371, 787, "done", "方案 A / B 视觉对照", { target_provider: "agent-plan" }),
  task(372, 787, "failed", "渲染日夜预览", { error: "截图校验失败" }),
  task(370, 786, "failed", "校验桌面宽屏截图", { error: "浏览器启动超时" }),
];
const stats = { model: "gpt-5", models: { codex: "gpt-5" }, settings: { main_provider: "codex" }, usage: {} };

for (const [layout, width, height, mobile] of [["mobile", 390, 844, true], ["desktop", 1360, 900, false]]) {
  for (const theme of ["light", "dark"]) {
    test(`board ${layout} ${theme}: grouping, contexts and isolated row controls`, async t => {
      const app = process.env.NEKO_UI_PRODUCTION
        ? await preview({ root, preview: { host, port: 0 } })
        : await createServer({ root, server: { host, port: 0, hmr: false, watch: null } });
      if ("listen" in app) await app.listen();
      t.after(() => app.close());
      const browser = await chromium.launch();
      t.after(() => browser.close());
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2,
        hasTouch: mobile, isMobile: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
      page.setDefaultTimeout(10000);
      const errors = [];
      let liveTasks = tasks;
      const actions = [];
      const opened = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.addInitScript(theme => {
        localStorage.theme = theme;
        localStorage.agentToken = "fixture-only";
      }, theme);
      await page.route("**/api/**", route => {
        const { pathname, searchParams } = new URL(route.request().url());
        if (pathname === "/api/events") return route.fulfill({ contentType: "text/event-stream",
          body: 'data: {"type":"sync","online_count":1}\n\n' });
        const action = pathname.match(/^\/api\/subtasks\/(\d+)\/(cancel|retry|execution|report)$/);
        if (action) {
          const [, id, kind] = action;
          if (kind === "execution") {
            opened.push(Number(id));
            return route.fulfill({ json: { ...liveTasks.find(task => task.id === Number(id)), steps: [], messages: [],
              resumed_from_summary: Number(id) === 374 ? { id: 371, title: "原任务标题".repeat(30), status: "done", summary: "原任务的结论" } : undefined } });
          }
          if (kind === "report") {
            assert.equal(searchParams.get("file"), filename);
            return route.fulfill({ json: { id: Number(id), title: "控件尺寸验证报告", filename, chars: 8, content: "详细验证结果" } });
          }
          actions.push([Number(id), kind, route.request().method()]);
          const current = liveTasks.find(task => task.id === Number(id));
          const updated = { ...current, status: kind === "cancel" ? "cancelled" : "queued",
            attempt: kind === "retry" ? current.attempt + 1 : current.attempt };
          liveTasks = liveTasks.map(task => task.id === updated.id ? updated : task);
          return route.fulfill({ json: updated });
        }
        const detail = liveTasks.find(task => pathname === `/api/subtasks/${task.id}`);
        const responses = {
          "/api/messages": { ...stats, messages: [{ id: 1, content: "看一下子任务的编排。", reply: "可以在子任务看板查看上下游。", created_at: day, archived: 0, filed: 0 }] },
          "/api/chat/stats": stats, "/api/subtasks": { items: liveTasks, routes: { codex: ["gpt-5"] }, cursor: 0 },
          "/api/subtasks/events": [], "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] },
        };
        return route.fulfill({ json: detail ?? responses[pathname] ?? { items: [] } });
      });
      await page.goto(`http://${host}:${app.httpServer.address().port}/`, { waitUntil: "domcontentloaded" });
      const opener = page.locator(".active-tasks-pill");
      const board = page.locator(".subtask-board-drawer");
      await opener.click();
      await board.waitFor();
      assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
      const tracks = await board.locator(".board-track").all();
      assert.equal(tracks.length, 2);
      const [pipeline, historical] = tracks;
      const heading = track => track.locator(".board-track-heading");
      const row = (loc, id) => loc.locator(`.board-row[data-task-id="${id}"]`);
      const visibleIds = loc => loc.locator(".board-row:visible").evaluateAll(rows => rows.map(row => Number(row.dataset.taskId)));
      const noOverflow = async () => {
        assert.ok(await board.evaluate(el => [...el.querySelectorAll(".app-drawer-body, .board-list, .board-track, .board-row, .subtask-meta, .board-track-heading, .board-context")]
          .filter(node => node.getClientRects().length).every(node => node.scrollWidth <= node.clientWidth + 1)));
      };
      const shot = async name => {
        if (!process.env.NEKO_UI_SHOTS) return;
        await mkdir(process.env.NEKO_UI_SHOTS, { recursive: true });
        await page.screenshot({ path: join(process.env.NEKO_UI_SHOTS, `board-${layout}-${theme}-${name}.png`), animations: "disabled" });
      };
      assert.deepEqual(await board.locator(".board-list h3").allTextContents(), ["当前任务", "今天", "昨天"]);
      assert.doesNotMatch(await board.innerText(), /agent-plan|#\d+|代码工作区/);
      const currentRows = board.locator(".board-current-row");
      assert.deepEqual(await currentRows.evaluateAll(rows => rows.map(row => [...row.children].map(child => child.dataset.taskId ?? "workflow"))),
        [["384"], ["workflow"], ["373", "369"]]);
      assert.deepEqual(await currentRows.last().locator(":scope > .board-row").evaluateAll(rows => rows.map(row => getComputedStyle(row).borderInlineStartWidth)),
        ["0px", mobile ? "0px" : "1px"]);
      assert.match(await heading(pipeline).innerText(), /1\/4 已完成/);
      assert.equal(await heading(historical).getAttribute("aria-expanded"), "false");
      assert.equal(await heading(historical).locator("strong").innerText(), "只读复审");
      await heading(historical).click();
      assert.deepEqual(await visibleIds(historical), [375, 378, 376]);
      await heading(historical).click();
      assert.deepEqual(await visibleIds(pipeline), [380, 381, 382, 383]);
      await noOverflow();
      await shot("all");
      await heading(pipeline).click();
      assert.equal(await heading(pipeline).getAttribute("aria-expanded"), "false");
      assert.deepEqual(await visibleIds(pipeline), []);
      await board.getByRole("button", { name: "关闭", exact: true }).click();
      await board.waitFor({ state: "hidden" });
      await opener.click();
      assert.equal(await heading(pipeline).getAttribute("aria-expanded"), "false", "remember on drawer reopen");
      await board.getByRole("button", { name: "进行中", exact: true }).click();
      assert.equal(await heading(pipeline).getAttribute("aria-expanded"), "true", "filters initially reveal matches");
      assert.deepEqual(await visibleIds(board), [384, 381, 382, 383, 373, 369]);
      assert.equal(await row(pipeline, 381).getAttribute("data-match"), "yes");
      assert.equal(await row(pipeline, 383).getAttribute("data-match"), "yes");
      assert.equal(await row(pipeline, 383).locator(".subtask-state").innerText(), "已暂停");
      const context = pipeline.getByRole("button", { name: /查看完整流程|收起其他任务/ });
      await context.focus();
      await page.keyboard.press("Enter");
      assert.equal(await context.getAttribute("aria-expanded"), "true");
      assert.ok(await context.evaluate(node => document.activeElement === node));
      assert.deepEqual(await visibleIds(pipeline), [380, 381, 382, 383]);
      assert.equal(await row(pipeline, 380).getAttribute("data-match"), "no");
      await context.click();
      assert.deepEqual(await visibleIds(pipeline), [381, 382, 383]);
      await noOverflow();
      await context.blur();
      await shot("active");
      await board.getByRole("button", { name: "失败/取消", exact: true }).click();
      assert.deepEqual(await visibleIds(board), [376, 372, 370]);
      await board.getByRole("button", { name: /查看完整流程/ }).click();
      assert.deepEqual(await visibleIds(board), [375, 378, 376, 372, 370]);
      await noOverflow();
      await shot("error");
      await row(board, 372).getByRole("button", { name: "重试", exact: true }).click();
      await row(board, 372).waitFor({ state: "hidden" });
      await board.getByRole("button", { name: "进行中", exact: true }).click();
      await row(pipeline, 381).locator(".subtask-bar").click();
      const runningDrawer = page.locator("dialog.execution[open]");
      await runningDrawer.getByRole("button", { name: "停止子任务", exact: true }).click();
      await runningDrawer.waitFor({ state: "hidden" });
      await row(pipeline, 381).waitFor({ state: "hidden" });
      assert.deepEqual(actions, [[372, "retry", "POST"], [381, "cancel", "POST"]]);
      opened.length = 0;
      await board.getByRole("button", { name: "已完成", exact: true }).click();
      assert.deepEqual(await visibleIds(board), [380, 377, 375, 378, 374, 371]);
      const report = row(board, 374).getByRole("button", { name: "查看报告", exact: true });
      await report.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
      const reportBox = await report.boundingBox();
      assert.equal(reportBox.height, 44);
      assert.equal(await report.evaluate(el => getComputedStyle(el).borderWidth), "0px");
      await report.click();
      await page.getByRole("heading", { name: "控件尺寸验证报告" }).waitFor();
      await page.locator("dialog.subtask-report-viewer").getByRole("button", { name: mobile ? "关闭抽屉" : "关闭报告" }).click();
      await page.locator("dialog.subtask-report-viewer").waitFor({ state: "hidden" });
      assert.deepEqual(opened, [], "group/context/stop/retry/report must not open execution");
      const request = page.waitForRequest("**/api/subtasks/374/execution");
      await row(board, 374).locator(".subtask-bar").click();
      await request;
      await page.locator("dialog.execution[open]").waitFor();
      // A sync event may refresh the open drawer. Every request must target the clicked row.
      const previous = page.locator(".previous-conclusion");
      await previous.waitFor();
      assert.equal(await previous.evaluate(e => e.open), false);
      assert.ok(await previous.evaluate(e => e.scrollWidth <= e.clientWidth + 1));
      await previous.locator("summary").click();
      await previous.getByText("原任务的结论").waitFor();
      assert.deepEqual([...new Set(opened)], [374]);
      await previous.getByRole("button", { name: "查看原任务 #371" }).click();
      const original = page.locator("dialog.execution").filter({ has: page.locator(".execution-task-number", { hasText: "#371" }) });
      await original.waitFor();
      await original.getByRole("button", { name: "关闭执行记录" }).click();
      await original.waitFor({ state: "hidden" });
      await page.locator("dialog.execution").getByRole("button", { name: "关闭执行记录" }).click();
      await page.locator("dialog.execution").waitFor({ state: "hidden" });
      await board.getByRole("button", { name: "进行中", exact: true }).click();
      await row(pipeline, 383).locator(".subtask-bar").click();
      const pausedDrawer = page.locator("dialog.execution[open]");
      await pausedDrawer.getByText("任务已达到 Token 消耗保护上限，请先在主聊天的确认卡中选择继续或停下。", { exact: true }).waitFor();
      assert.equal(await pausedDrawer.locator(".execution-status-pill").innerText(), "已达到 Token 消耗保护上限");
      assert.equal(await pausedDrawer.locator(".execution-composer form").count(), 0);
      await pausedDrawer.getByRole("button", { name: "关闭执行记录" }).click();
      await pausedDrawer.waitFor({ state: "hidden" });
      const create = board.getByRole("button", { name: "新建任务", exact: true });
      await create.click();
      await board.getByText("新建后台任务", { exact: true }).waitFor();
      await board.getByRole("button", { name: "收起新建" }).click();
      await board.getByText("新建后台任务", { exact: true }).waitFor({ state: "hidden" });
      assert.deepEqual(errors, []);
    });
  }
}
