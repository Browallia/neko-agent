import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer } from "vite";

test("queued chat sends during generation and two tabs converge with a refreshed timeline", async () => {
  const server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
  });
  await server.listen();
  const browser = await chromium.launch();
  try {
    const { port } = server.httpServer.address();
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    const requests = [];
    const clients = new Set();
    const state = {
      messages: [{
        id: 10, content: "第一条", reply: "", steer_status: "running",
        created_at: "2026-01-01T00:00:00", archived: 0, filed: 0,
      }],
      generating_message_id: 10,
      generating_reply: "已有前缀",
      generating_delta_seq: 3,
      model: "测试模型",
      models: {},
      usage: {},
      remaining: null,
    };
    const publish = (event) => {
      const frame = `data: ${JSON.stringify(event)}\n\n`;
      for (const res of clients) res.write(frame);
    };
    // Use the real fetch/SSE connection and hold it open across POST requests.
    server.middlewares.stack.unshift({
      route: "/api/events",
      handle(_req, res) {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
        clients.add(res);
        res.on("close", () => clients.delete(res));
        res.write('data: {"type":"sync"}\n\n');
      },
    });
    await context.addInitScript(() => localStorage.setItem("agentToken", "browser-test"));
    let submitted;
    let allowAck;
    const ackGate = new Promise((resolve) => { allowAck = resolve; });
    await context.route(/\/api\/(?!events(?:\?|$))/, async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === "/api/messages") {
        requests.push(path);
        return route.fulfill({ json: state });
      }
      if (path === "/api/chat/stats") {
        const { messages: _messages, ...stats } = state;
        return route.fulfill({ json: stats });
      }
      if (path === "/api/chat/send") {
        assert.equal(request.headers().accept, "*/*");
        submitted = request.postDataJSON();
        const turn = {
          ...state.messages[0], id: 11, content: submitted.text, steer_status: "queued", reply: "",
        };
        state.messages.push(turn);
        publish({ type: "chat_user_message", id: 11, turn });
        await ackGate;
        return route.fulfill({ json: { turn, status: "queued" } });
      }
      if (path === "/api/spaces" || path === "/api/tasks") return route.fulfill({ json: [] });
      if (path === "/api/briefing") return route.fulfill({ json: { cards: [] } });
      if (path === "/api/subtasks") return route.fulfill({ json: { items: [], routes: {} } });
      if (path === "/api/quotas") return route.fulfill({ json: {} });
      return route.fulfill({ json: { items: [] } });
    });
    const pages = await Promise.all([context.newPage(), context.newPage()]);
    for (const page of pages) {
      page.setDefaultTimeout(5000);
      page.on("pageerror", (error) => assert.fail(error.stack));
    }
    await Promise.all(pages.map((page) => page.goto(`http://127.0.0.1:${port}`)));
    try {
      await Promise.all(pages.map((page) => page.locator("#turn10 .cat-thinking").waitFor()));
      const [sender, other] = pages;
      publish({ type: "chat_delta", id: 10, seq: 2, delta: "过时文本" });
      publish({ type: "chat_delta", id: 10, seq: 4, delta: "新增草稿" });
      publish({ type: "chat_status", id: 10, status: "正在联网检索…" });
      await other.locator("#turn10 .cat-thinking").getByRole("button", { name: /正在联网检索/ }).waitFor();
      assert.doesNotMatch(await other.locator("#turn10 .reply").textContent(), /已有前缀|过时文本|新增草稿/);
      const reads = requests.length;
      const input = sender.getByRole("textbox", { name: "消息", exact: true });
      await input.fill("追加消息");
      const send = sender.getByRole("button", { name: "发送", exact: true });
      assert.equal(await send.isEnabled(), true);
      await send.click();
      assert.equal(await input.inputValue(), "");
      for (const page of pages) {
        await page.locator("#turn11 .mine-row").waitFor();
        await page.locator("#turn11 .chat-queue-label").getByText("排队中").waitFor();
        assert.equal(await page.locator(".chat-pending, #turn11 .reply").count(), 0);
      }
      assert.equal(submitted.text, "追加消息");
      const firstDone = { ...state.messages[0], steer_status: "done", reply: "第一条的回复" };
      state.messages[0] = firstDone;
      publish({ type: "chat_done", id: 10, turn: firstDone });
      const running = { ...state.messages[1], steer_status: "running" };
      state.messages[1] = running;
      state.generating_message_id = 11;
      publish({ type: "chat_started", id: 11, turn: running });
      publish({ type: "chat_delta", id: 11, seq: 1, delta: "草稿不应显示" });
      await other.locator("#turn11 .cat-thinking").waitFor();
      assert.doesNotMatch(await other.locator("#turn11 .reply").textContent(), /草稿不应显示/);
      const done = { ...running, steer_status: "done", reply: "长报告正文", reply_preview: "最终回复",
        report_path: "message-11-report.md", report_chars: 700 };
      state.messages[1] = done;
      state.generating_message_id = null;
      publish({ type: "chat_done", id: 11, turn: done });
      allowAck();
      const timeline = (page) => page.locator("article[data-turn-id]").evaluateAll((articles) =>
        articles.map((article) => ({
          id: article.id,
          user: article.querySelector(".mine-row .mine")?.textContent,
          reply: article.querySelector(".reply .reply-body p")?.textContent ?? null,
          blocks: article.querySelectorAll(".reply").length,
        })),
      );
      for (const page of pages) {
        await page.locator("#turn10 .reply").getByText("第一条的回复").waitFor();
        await page.locator("#turn11 .reply").getByText("最终回复").waitFor();
        assert.doesNotMatch(await page.locator("#turn11 .reply").textContent(), /长报告正文/);
        await page.waitForFunction(() => !document.querySelector(".stop-reply-btn"));
        assert.equal(await page.locator("#turn11 .chat-queue-label").count(), 0);
      }
      assert.equal(requests.length, reads);
      const live = await timeline(sender);
      assert.deepEqual(await timeline(other), live);
      await other.reload();
      await other.locator("#turn11 .reply").getByText("最终回复").waitFor();
      assert.deepEqual(await timeline(other), live);
    } finally {
      allowAck();
    }
  } finally {
    await browser.close();
    await server.close();
  }
});
