import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

const tasks = ["done", "running"].map((status, i) => ({
  id: i + 1, depends_on: i ? [i] : [], message_id: 3, status, title: ["核对日期", "整理本周日程"][i], progress: i ? "读取日程中" : "",
  target_provider: "codex", target_model: "gpt-5", step_count: 3, attempt: 1, tokens: 0,
}));
const messages = ["done", "cancelled"].map((status, i) => ({
  id: i + 1, content: "", reply: ["日程清单已整理完成。", "已停止同步，保留本次执行记录。"][i],
  continuation_meta: { plan_id: i + 1, status: i ? "cancelled" : "triggered", subtasks: [{
    id: 368 + i, title: "同步日程", status, callback_status: i ? "partial" : "done",
    callback_meta: { executor: "codex", elapsed_ms: i ? 42000 : 161000 }, report_path: "report.md",
  }] },
})).concat({ id: 3, content: "整理本周日程", reply: "我会先核对日期，再整理日程。", subtasks: tasks });

const cy = box => box.y + box.height / 2;
function near(a, b, label) { assert.ok(Math.abs(a - b) <= 0.5, `${label}: ${a} vs ${b}`); }
async function bounds(locator) { await locator.waitFor(); return locator.boundingBox(); }

for (const engine of [chromium, webkit]) {
  test(`${engine.name()}: delivery chips share a center line and wrap flush left`, async () => {
    const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
      // Production stamps the loaded build into index.html; Vite dev does not.
      plugins: [{ name: "test-build-id", transformIndexHtml: () => [
        { tag: "meta", attrs: { name: "neko-build-id", content: "initial" }, injectTo: "head" },
      ] }],
      server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
    await server.listen();
    const browser = await engine.launch();
    try {
      for (const width of [390, 320, 1280]) {
        const page = await browser.newPage({ viewport: { width, height: 1050 }, reducedMotion: "reduce" });
        page.setDefaultTimeout(8000);
        const stats = { model: "gpt-5", models: { codex: "gpt-5" }, settings: { main_provider: "codex" }, usage: {} };
        await page.route("**/api/**", route => {
          const path = new URL(route.request().url()).pathname;
          if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream",
            body: 'data: {"type":"sync","build_id":"updated"}\n\n' });
          const data = { "/api/messages": { ...stats, messages: messages.map(turn => ({ ...turn,
            created_at: "2026-12-24T09:30:00", archived: 0, filed: 0 })) }, "/api/chat/stats": stats,
            "/api/subtasks": { items: tasks, routes: {} }, "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] } };
          return route.fulfill({ json: data[path] ?? { items: [] }, headers: { "X-Neko-Build": "updated" } });
        });
        await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
        const rail = page.locator(".task-track .subtask-capsule.running");
        const [row, dot, stop] = await Promise.all([rail, rail.locator(".subtask-pulse-dot"), rail.locator(".subtask-stop-btn")].map(bounds));
        near(cy(row), cy(stop), "stop center");
        if (width <= 768) {
          near(cy(dot), cy(stop), "status center");
          assert.ok(row.x + row.width - stop.x - stop.width >= 6, "stop has an end gutter");
          near((await bounds(rail.locator(".subtask-title"))).x, (await bounds(rail.locator(".subtask-meta"))).x, "text column");
        }
        for (const id of [1, 2]) {
          const plan = page.locator(`#turn${id} .plan-chain > summary`);
          await plan.click();
          const footer = page.locator(`#turn${id} .callback-delivery`);
          const summary = footer.locator("summary");
          // Read each row in one layout snapshot; expanding details can scroll the chat.
          const [outer, first, second, third] = await footer.evaluate(el => [el, ...el.querySelectorAll("summary, button")]
            .map(node => node.getBoundingClientRect().toJSON()));
          if (width === 390) {
            near(cy(first), cy(second), "summary/trace center");
            near(third.x, outer.x, "report wraps to the start");
          }
          if (width === 1280) near(cy(first), cy(third), "all three chips fit on desktop");
          for (const [previous, next] of [[first, second], [second, third]]) {
            near(first.height, next.height, "chip height");
            if (next.x > previous.x) near(cy(previous), cy(next), "same-row centers");
            else { near(next.x, outer.x, "wrap start"); near(next.y - previous.bottom, 6, "wrap gap"); }
          }
          await summary.click();
          assert.ok(await footer.locator("details[open] .callback-details-body").isVisible());
          assert.ok(await footer.evaluate(el => el.querySelector(".callback-execution").getBoundingClientRect().top
            >= el.querySelector("details").getBoundingClientRect().bottom));
          await summary.click();
          await plan.click();
        }
        const banner = page.getByRole("region", { name: "界面更新" });
        const [notice, text, refresh] = await Promise.all([banner, banner.getByRole("status"), banner.getByRole("button")].map(bounds));
        near(cy(text), cy(refresh), "update centers");
        near(text.x - notice.x, notice.x + notice.width - refresh.x - refresh.width, "update gutters");
        await page.close();
      }
    } finally { await browser.close(); await server.close(); }
  });
}
