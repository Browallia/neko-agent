import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

test("390px: simultaneous proposals isolate resources, double taps and a late conflict", async t => {
  const server = await preview({ root: fileURLToPath(new URL("..", import.meta.url)),
    preview: { host: "127.0.0.1", port: 0 } });
  const gate = Promise.withResolvers();
  let browser;
  t.after(async () => {
    gate.resolve();
    await browser?.close();
    await server.close();
  });
  browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 390, height: 844 },
    isMobile: true, hasTouch: true, reducedMotion: "reduce", serviceWorkers: "block" });
  page.setDefaultTimeout(6000);
  const sends = [];
  const messages = ["a", "a", "b"].map((key, i) => ({
    id: i + 1, content: "请求", reply: "请选择", created_at: "2026-01-01T00:00:00", filed: 0, archived: 0,
    decision: { card_id: `c${i}`, state_version: 1, status: "pending", resource_key: `repo:${key}:main`,
      title: "选择", questions: [{ id: "q", prompt: "下一步？", options: [{id: "yes", label: "继续"}, {id: "no", label: "暂停"}] }] },
  }));
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/chat/send") {
      const reply = route.request().postDataJSON().decision_reply;
      sends.push(reply.message_id);
      if (reply.message_id === 1) {
        await gate.promise;
        return route.fulfill({status: 409, json: {detail: {code: "RESOURCE_BUSY", node: "task:4"}}});
      }
      const turn = messages[reply.message_id - 1];
      turn.decision = {...turn.decision, status: "resolved", state_version: 2, resolution: reply};
      return route.fulfill({json: {turn: {...turn, resolved_decision_turn: turn}}});
    }
    if (path === "/api/events") return route.fulfill({contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n'});
    const stats = { messages, model: "测试模型", models: {}, usage: {} };
    const fixtures = { "/api/messages": stats, "/api/chat/stats": stats, "/api/spaces": [], "/api/tasks": [],
      "/api/briefing": { cards: [] }, "/api/subtasks": { items: [], routes: {} }, "/api/subtasks/events": [] };
    return route.fulfill({json: fixtures[path] ?? {items: []}});
  });
  await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
  const card = id => page.locator(`#decision-${id}`);
  const choose = async id => {
    await card(id).getByRole("radio", {name: "继续"}).tap();
    await card(id).locator(".dc-inline-confirm").tap();
  };
  await choose(1);
  await card(1).getByText("提交中…").waitFor();
  await card(1).locator(".dc-inline-confirm").dispatchEvent("click");
  assert.equal(await card(2).getByRole("radio").first().isDisabled(), true);
  await choose(3);
  await page.locator("#turn3 .proposal-row[data-phase=done]").waitFor();
  gate.resolve();
  await page.locator("#turn1 .proposal-row[data-phase=failed]").waitFor();
  assert.equal(await card(1).getByRole("radio").first().getAttribute("aria-checked"), "true");
  assert.deepEqual(sends,[1,3]);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 390));
});
