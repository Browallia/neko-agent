import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { preview } from "vite";

const stats = { model: "gpt-5", models: { codex: "gpt-5" }, settings: { main_provider: "codex" }, usage: {} };
const start = new Date(Date.now() - 293_000).toISOString();
const stageTitles = ["定位现网刷屏来源", "已有事件通知，无需另开连接", "过程播报没有进入实时输出", "补充说明已有两种送达方式"];
const stageDetails = ["原界面逐条显示执行步骤；短暂思考与探查命令挤占了结果的阅读空间。", "步骤变化会触发详情刷新，耗时与文件可以复用。", "Codex 能发出过程播报，但现网没有把这类消息送进实时输出。", "补充说明可以排队，也可以即时调整任务。"];
const stages = stageTitles.map((summary, i) => ({ id: i + 1, summary, detail: stageDetails[i], elapsed_ms: (34 + i * 58) * 1000, created_at: start }));
const prompt = [
  "请对照现有的任务列表和聊天卡片，整理轻量的改版建议。",
  "先梳理用户在执行期间最常查看的信息。",
  "核对阶段进展和工具日志是否容易区分。",
  "检查窄屏下的换行与对齐。",
  "对照浅色和深色主题的可读性。",
  "最后列出可独立验收的修改项。",
  "将完整结论整理成一份简短报告。",
].join("\n");
const shortPrompt = "请检查窄屏布局。";
const followUp = "也请检查键盘操作。";
const threadMessage = (content, i = 0) => ({ id: i + 1, turn_seq: i + 1, role: "user",
  source: i ? "drawer" : "main_chat", mode: "queue", content, status: "done", created_at: start });
const makeTask = (message_id, id, title, status, fields) => ({ id, title, status, message_id, started_at: start,
  created_at: start, attempt: 1, tokens: 0, target_provider: "codex", target_model: "gpt-5", runner_meta: '{"duration_ms":272000}', ...fields });
const tasks = [
  makeTask(1, 11, "梳理现网组件与样式", "done", { pipeline_key: "design" }),
  makeTask(1, 12, "子任务卡片设计调研", "running", { pipeline_key: "design", dependency_mode: "pipeline", latest_milestone: stageTitles.at(-1) }),
  makeTask(1, 13, "校验浅色和深色排版", "queued", { depends_on: [12], pipeline_key: "design" }),
  makeTask(1, 14, "同步发布清单", "failed"),
  makeTask(1, 15, "收集使用反馈", "done"),
  makeTask(1, 16, "整理界面设计报告", "done", { depends_on: [15], report_path: "report.md" }),
  makeTask(1, 17, "确认草稿的发送范围", "waiting_approval"),
  makeTask(1, 18, "排查窄屏布局", "running", { latest_milestone: "正在核对移动端的文字对齐" }),
  makeTask(1, 19, "发布界面对照报告", "done", { report_path: "report.md" }),
];
const standalone = [
  makeTask(2, 21, "合并本周阅读笔记", "running", { latest_milestone: "正在合并重复条目" }),
  makeTask(2, 22, "整理测试结果", "done", { report_path: "report.md" }),
  makeTask(2, 23, "确认草稿的收件范围", "waiting_approval"),
  makeTask(2, 24, "同步附件", "cancelled"),
];
const trace = [{ id: 31, summary: "排查现网组件与样式", operations: [
  { id: 31, kind: "command", label: "git status", duration_ms: 160 },
  { id: 32, kind: "file_read", label: "读取任务组件", duration_ms: 640 },
] }, { id: 33, summary: "核对事件通知字段", operations: [{ id: 33, kind: "file_read", label: "读取事件定义", running: true }] }];

test("built chat, mixed workflows, stage updates and execution drawer", async t => {
  const clients = new Set();
  const app = await preview({ root: fileURLToPath(new URL("..", import.meta.url)),
    preview: { host: "127.0.0.1", port: 0 }, plugins: [{ name: "stage-fixture",
      configurePreviewServer(server) { server.middlewares.use("/api/events", (_req, res) => {
        clients.add(res);
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write('data: {"type":"sync"}\n\n');
        res.on("close", () => clients.delete(res));
      }); },
    }],
  });
  t.after(() => { for (const res of clients) res.end(); return app.close(); });
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const [layout, width, height] of [["mobile", 390, 844], ["desktop", 1360, 900]]) {
    for (const theme of ["light", "dark"]) await t.test(`${layout} ${theme}`, async t => {
      const page = await browser.newPage({ viewport: { width, height }, isMobile: width === 390, hasTouch: width === 390,
        deviceScaleFactor: 2, reducedMotion: "reduce", serviceWorkers: "block" });
      t.after(() => page.close());
      page.setDefaultTimeout(5000);
      await page.addInitScript(theme => { localStorage.theme = theme; localStorage.agentToken = "fixture-only"; }, theme);
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      let running = tasks[1];
      let milestones = stages;
      let submitted;
      await page.route(/\/api\/(?!events(?:\?|$))/, route => {
        const path = new URL(route.request().url()).pathname;
        const items = tasks.map(task => task.id === running.id ? running : task);
        const messages = [{ id: 1, content: "帮我调研子任务的界面。", reply: "我先对照现有界面，再整理改版建议。",
          subtasks: items, created_at: start, archived: 0, filed: 0 },
          { id: 2, content: "这些任务可以分别处理。", reply: "已分开安排。", subtasks: standalone, created_at: start, archived: 0, filed: 0 }];
        if (path.endsWith("/messages") && route.request().method() === "POST") {
          submitted = route.request().postDataJSON();
          return route.fulfill({ json: {} });
        }
        if (path.endsWith("/report")) return route.fulfill({ json: { title: "界面验收报告", content: "报告正文", chars: 4 } });
        if (path === "/api/subtasks/12/execution") return route.fulfill({ json: { ...running, prompt, steps: [], milestones,
          execution_trace: trace, workspace: { path: "/workspace/sample", branch: "sample" },
          messages: [prompt, followUp].map(threadMessage),
        } });
        if (path === "/api/subtasks/18/execution") return route.fulfill({ json: { ...tasks.find(task => task.id === 18),
          prompt: shortPrompt, steps: [], messages: [threadMessage(shortPrompt)] } });
        const data = { "/api/messages": { ...stats, messages }, "/api/chat/stats": stats,
          "/api/subtasks": { items, routes: {}, cursor: 0 }, "/api/subtasks/events": [], "/api/subtasks/12": running,
          "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] } };
        return route.fulfill({ json: data[path] ?? { items: [] } });
      });
      await page.goto(`http://127.0.0.1:${app.httpServer.address().port}`);
      const stack = page.locator("#turn1 .chat-subtask-stack");
      await stack.waitFor();
      const workflow = stack.locator(".task-track");
      const heading = workflow.locator(".track-heading");
      const drawer = page.locator("dialog.execution[open]");
      assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
      assert.match(await heading.first().innerText(), /梳理现网组件与样式\s+进行中\s*第2步\s*1\/3 已完成/);
      assert.equal(await heading.last().getAttribute("aria-expanded"), "false");
      assert.equal(await stack.locator(".subtask-stop-btn, .subtask-workspace, .track-meter, .plan-chain").count(), 0);
      assert.doesNotMatch(await stack.innerText(), /依赖链|Codex|#\d+/);
      await heading.first().click();
      assert.equal(await stack.getByText("子任务卡片设计调研", { exact: true }).isVisible(), false);
      assert.equal(await stack.getByText("同步发布清单", { exact: true }).isVisible(), true);
      await heading.first().click();
      const collapsedReport = workflow.last().getByRole("button", { name: "查看报告" });
      await collapsedReport.click();
      await page.getByRole("heading", { name: "界面验收报告" }).waitFor();
      await page.keyboard.press("Escape");
      await page.locator("dialog.subtask-report-viewer").waitFor({ state: "hidden" });
      const shot = async name => {
        if (!process.env.NEKO_UI_SHOTS) return;
        await mkdir(process.env.NEKO_UI_SHOTS, { recursive: true });
        await page.evaluate(() => document.fonts.ready);
        await page.screenshot({ path: join(process.env.NEKO_UI_SHOTS, `${name}-${layout}-${theme}.png`), animations: "disabled" });
      };
      const singleStack = page.locator("#turn2 .chat-subtask-stack");
      await singleStack.scrollIntoViewIfNeeded();
      assert.equal(await singleStack.locator(":scope > .subtask-capsule").count(), 4);
      await shot("chat-single");
      await stack.scrollIntoViewIfNeeded();
      await shot("chat-mixed");
      await stack.getByRole("button", { name: /子任务卡片设计调研/ }).click();
      await drawer.getByText(stageTitles[0], { exact: true }).waitFor();
      assert.ok(await drawer.evaluate(el => el.querySelector(".execution-title-wrap").getBoundingClientRect().bottom
        <= el.querySelector(".execution-scroll").getBoundingClientRect().top));
      const request = drawer.locator(".execution-blocks > :first-child");
      const requestHeading = request.getByRole("heading", { name: "派发给子任务的请求" });
      assert.equal((await requestHeading.boundingBox()).x,
        (await drawer.getByRole("heading", { name: "阶段进展" }).boundingBox()).x);
      const toggle = request.getByRole("button", { name: "展开全部" });
      await toggle.waitFor();
      assert.equal(await toggle.getAttribute("aria-expanded"), "false");
      const viewport = request.locator(".content-fold-viewport");
      assert.ok(await viewport.evaluate(el => el.scrollHeight > el.clientHeight &&
        Math.abs(el.clientHeight - 5 * parseFloat(getComputedStyle(el).lineHeight)) <= 1));
      await shot("drawer");
      await toggle.press("Enter");
      const collapse = request.getByRole("button", { name: "收起", exact: true });
      assert.equal(await collapse.getAttribute("aria-expanded"), "true");
      assert.ok(await viewport.evaluate(el => el.scrollHeight === el.clientHeight));
      await collapse.click();
      assert.equal(await toggle.getAttribute("aria-expanded"), "false");
      const thread = drawer.locator(".exec-thread-section");
      await thread.locator("summary").click();
      await thread.getByText(followUp, { exact: true }).waitFor();
      assert.deepEqual(await thread.locator(".exec-msg-body").allTextContents(), [followUp]);
      await thread.locator("summary").click();
      const traceDetails = drawer.locator(".execution-trace details").first();
      assert.equal(await traceDetails.evaluate(el => el.open), false);
      await traceDetails.locator("summary").press("Enter");
      await traceDetails.getByText("git status", { exact: true }).waitFor();
      const overflowing = await page.locator("html, .chat-subtask-stack, .subtask-bar, .subtask-meta, .execution-scroll, .execution-composer")
        .evaluateAll(elements => elements.filter(el => el.getClientRects().length && el.scrollWidth > el.clientWidth + 1).map(el => [el.className, el.scrollWidth - el.clientWidth]));
      assert.deepEqual(overflowing, []);
      const latest = "正在核对交付范围";
      running = { ...running, latest_milestone: latest };
      milestones = [...stages, { ...stages.at(-1), id: 5, summary: latest, detail: "", elapsed_ms: 280000 }];
      assert.ok(clients.size > 0);
      for (const res of clients) res.write('data: {"type":"subtask_progress","id":12}\n\n');
      await drawer.getByRole("heading", { name: latest }).waitFor();
      assert.equal(await traceDetails.evaluate(el => el.open), true, "a live update keeps trace disclosure open");
      await drawer.getByRole("radio", { name: "立刻调整" }).check();
      await drawer.getByRole("textbox", { name: "补充说明" }).fill("再核对窄屏");
      await Promise.all([
        page.waitForResponse(res => res.request().method() === "POST" && res.url().endsWith("/subtasks/12/messages")),
        drawer.getByRole("textbox", { name: "补充说明" }).press("Enter"),
      ]);
      assert.deepEqual(submitted, { content: "再核对窄屏", mode: "steer" });
      await page.keyboard.press("Escape");
      await drawer.waitFor({ state: "hidden" });
      await stack.getByText(latest, { exact: true }).waitFor();
      await stack.getByRole("button", { name: /排查窄屏布局/ }).click();
      await drawer.getByText(shortPrompt, { exact: true }).waitFor();
      assert.equal(await drawer.locator(".execution-request button").count(), 0);
      assert.equal(await drawer.locator(".exec-thread-section").count(), 0);
      await drawer.getByRole("textbox", { name: "补充说明" }).fill(shortPrompt);
      await drawer.getByRole("textbox", { name: "补充说明" }).press("Enter");
      await drawer.locator(".exec-thread-section[open]").getByText(shortPrompt, { exact: true }).waitFor();
      assert.deepEqual(errors, []);
    });
  }
});
