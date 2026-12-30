import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const created_at = "2026-12-29T09:00:00";
const makeTask = (id, status, title) => ({ id, status, title, message_id: 1, anchor_message_id: 1,
  delivery_mode: "callback", target_provider: "codex", target_model: "default", task_mode: "review",
  attempt: 1, report_path: "report.md", step_count: 2, progress: status === "running" ? "正在核对" : null,
  ...(id === 1001 && { resumed_from_subtask_id: 999, resumed_from_summary: {
    id: 999, title: "前一轮评审", summary: "原始评审结论", status: "done", finished_at: created_at,
  } }),
});

for (const width of [390, 1280]) for (const colorScheme of ["light", "dark"]) {
  test(`${width}px ${colorScheme}: the plan updates in place, while the summary links to original drawers`, async () => {
    const clients = new Set();
    const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
      server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
    server.middlewares.stack.unshift({ route: "/api/events", handle(_req, res) {
      res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
      clients.add(res);
      res.on("close", () => clients.delete(res));
      res.write('data: {"type":"sync"}\n\n');
    } });
    await server.listen();
    const browser = await chromium.launch({ executablePath: process.env.NEKO_TEST_CHROMIUM });
    try {
      const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme, reducedMotion: "reduce" });
      page.setDefaultTimeout(15000);
      await page.addInitScript(() => { localStorage.agentToken = "browser-test"; localStorage.theme = "system"; });
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      let tasks = [makeTask(1000, "running", "初次评审"), makeTask(1001, "running", "独立核验")];
      const stats = { model: "test-model", models: { codex: "test-model" }, settings: { main_provider: "codex", ui_locale: "zh-CN" }, usage: {} };
      const plan = { plan_id: 113, status: "pending" };
      const dispatch = { id: 1, created_at, content: "请复核", reply: "已派发两项核查。", scheduled_continuations: [plan],
        tool_calls: [{ name: "schedule_continuation", ok: true, summary: "自动续跑计划 #113（pending）" }] };
      let summary;
      await page.route("**/api/**", route => {
        const { pathname: path, searchParams } = new URL(route.request().url());
        if (path === "/api/events") return route.continue();
        const sourceTurn = { ...dispatch, subtasks: tasks };
        const execution = /^\/api\/subtasks\/(\d+)\/execution$/.exec(path);
        if (execution) return route.fulfill({ json: { ...tasks.find(task => task.id === Number(execution[1])), steps: [], messages: [] } });
        const data = { "/api/messages": { ...stats, messages: summary ? [sourceTurn, summary] : [sourceTurn] },
          "/api/messages/1": sourceTurn, "/api/chat/stats": stats, "/api/subtasks": { items: tasks, routes: {}, cursor: summary ? 2 : 0 },
          "/api/subtasks/events": summary && searchParams.get("after") === "0"
            ? tasks.map((task, i) => ({ ...task, event_id: i + 1 })) : [], "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] } };
        return route.fulfill({ json: data[path] ?? { items: [] } });
      });
      await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`, { waitUntil: "domcontentloaded" });
      const origin = page.locator("#turn1");
      await origin.getByText("等待触发", { exact: true }).waitFor();
      await origin.locator(".subtask-capsule.running").first().waitFor();
      assert.equal(await origin.locator(".subtask-capsule.running").count(), 2);
      assert.ok(clients.size);
      tasks = tasks.map(task => ({ ...task, status: "done", progress: null }));
      Object.assign(plan, { status: "triggered", completed_at: created_at });
      summary = { id: 2, created_at, content: "【自动续跑 #113】\n## 摘要\n**内部说明**", reply: "## 评审结果\n**核查已完成。**",
        continuation_meta: { ...plan, subtasks: tasks.map(task => ({ ...task, callback_status: "done" })) },
        decision: { status: "pending", title: "下一步", questions: [{ id: "next", prompt: "如何处理？", options: [
          { id: "wait", label: "等待独立评审", recommended: true }, { id: "close", label: "结束" },
        ] }] } };
      for (const res of clients) {
        res.write('data: {"type":"subtasks"}\n\n');
        res.write(`data: ${JSON.stringify({ type: "message", id: 1 })}\n\n`);
        res.write(`data: ${JSON.stringify({ type: "chat_done", id: 2, turn: summary })}\n\n`);
      }
      const receipt = page.locator("#turn2");
      const checkDone = async () => {
        await origin.locator(".scheduled-continuation").getByText("已完成", { exact: true }).waitFor();
        await origin.locator(".subtask-capsule.done").nth(1).waitFor();
        assert.equal(await origin.getByRole("button", { name: "查看报告", exact: true }).count(), 2);
        assert.doesNotMatch(await origin.textContent(), /pending/);
        await receipt.getByRole("heading", { name: "评审结果" }).waitFor();
        await receipt.getByText("等待独立评审", { exact: true }).waitFor();
        assert.equal(await receipt.locator(".plan-chain, .continuation-banner, .callback-delivery, .subtask-capsule").count(), 0);
        assert.doesNotMatch(await receipt.textContent(), /##|\*\*|内部说明/);
        const sources = receipt.locator(".continuation-sources");
        assert.equal(await sources.textContent(), "汇总自 #1000、#1001");
        assert.ok(await sources.evaluate(el => el.scrollWidth <= el.clientWidth));
      };
      await checkDone();
      await receipt.getByRole("button", { name: "查看子任务 #1001" }).click();
      const drawer = page.getByRole("dialog", { name: "后台任务执行记录" });
      await drawer.getByRole("heading", { name: "独立核验", exact: true }).waitFor();
      await drawer.getByText("子任务 #1001", { exact: true }).waitFor();
      await drawer.locator(".previous-conclusion summary").click();
      await drawer.getByText("原始评审结论", { exact: true }).waitFor();
      await drawer.getByRole("button", { name: "查看原任务 #999", exact: true }).waitFor();
      await page.reload({ waitUntil: "domcontentloaded" });
      await checkDone();
      assert.deepEqual(errors, []);
    } finally { await browser.close(); await server.close(); }
  });
}
