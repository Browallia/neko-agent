import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

test("a shared repo allows submission while a shared plan still waits", async t => {
  const server = await preview({ root: fileURLToPath(new URL("..", import.meta.url)),
    preview: { host: "127.0.0.1", port: 0 } });
  let browser;
  t.after(async () => {
    await browser?.close();
    await server.close();
  });
  browser = await chromium.launch();
  const screenshots = process.env.NEKO_PROPOSAL_SCREENSHOTS;
  if (screenshots) await mkdir(screenshots, { recursive: true });

  for (const width of [390, 1280]) {
    for (const theme of ["light", "dark"]) {
      await t.test(`${width}px ${theme}`, async t => {
        const mobile = width === 390;
        const page = await browser.newPage({ viewport: { width, height: 844 },
          isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
        const gate = Promise.withResolvers();
        t.after(async () => {
          gate.resolve();
          await page.close();
        });
        page.setDefaultTimeout(6000);
        await page.addInitScript(theme => { localStorage.theme = theme; }, theme);
        const sends = [];
        const messages = [["a", 1], ["a", 2], ["b", 1]].map(([key, plan_id], i) => ({
          id: i + 1, content: "请求", reply: "请选择", created_at: "2026-01-01T00:00:00", filed: 0, archived: 0,
          decision: { card_id: `c${i}`, state_version: 1, status: "pending", resource_key: `repo:${key}:main`, plan_id,
            title: "选择", questions: [{ id: "q", prompt: "下一步？", options: [{id: "yes", label: "继续"}, {id: "no", label: "暂停"}] }] },
        }));
        await page.route("**/api/**", async route => {
          const path = new URL(route.request().url()).pathname;
          if (path === "/api/chat/send") {
            const { text, decision_reply: reply } = route.request().postDataJSON();
            sends.push(reply.message_id);
            if (reply.message_id === 1) {
              await gate.promise;
              return route.fulfill({status: 409, json: {detail: {code: "RESOURCE_BUSY", node: "wake:1"}}});
            }
            const source = messages[reply.message_id - 1];
            const turn = { id: 4, content: text, reply: "", steer_status: "queued", created_at: source.created_at, filed: 0, archived: 0 };
            source.decision = {...source.decision, status: "resolved", state_version: 2,
              resolution: { ...reply, summary: "继续", reply_message_id: turn.id }};
            messages.push(turn);
            return route.fulfill({json: {turn: {...turn, resolved_decision_turn: source}, status: "queued"}});
          }
          if (path === "/api/events") return route.fulfill({contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n'});
          const stats = { messages, model: "测试模型", models: {}, usage: {} };
          const fixtures = { "/api/messages": stats, "/api/chat/stats": stats, "/api/spaces": [], "/api/tasks": [],
            "/api/briefing": { cards: [] }, "/api/subtasks": { items: [], routes: {} }, "/api/subtasks/events": [] };
          return route.fulfill({json: fixtures[path] ?? {items: []}});
        });
        await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
        const card = id => page.locator(`#decision-${id}`);
        const row = id => page.locator(`#turn${id} .proposal-row`);
        const choose = async id => {
          await card(id).getByRole("radio", {name: "继续"}).click();
          await card(id).locator(".dc-inline-confirm").click();
        };
        await choose(1);
        await card(1).getByText("提交中…").waitFor();
        await card(1).locator(".dc-inline-confirm").dispatchEvent("click");
        assert.equal(await card(3).getByRole("radio").first().isDisabled(), true);
        assert.equal(await card(2).getByRole("radio").first().isDisabled(), false);
        await choose(2);
        await row(2).getByText("选择已排队").waitFor();
        gate.resolve();
        await row(1).getByText("另一项相关操作正在处理，请稍后重试").waitFor();
        assert.doesNotMatch(await row(1).innerText(), /wake:1/);
        assert.equal(await card(1).getByRole("radio").first().getAttribute("aria-checked"), "true");
        assert.equal(await card(3).getByRole("radio").first().isDisabled(), false);
        assert.deepEqual(sends, [1, 2]);
        assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
        if (screenshots) {
          await row(1).screenshot({ path: join(screenshots, `${width}-${theme}-busy.png`) });
          await row(2).screenshot({ path: join(screenshots, `${width}-${theme}-queued.png`) });
        }
      });
    }
  }
});
