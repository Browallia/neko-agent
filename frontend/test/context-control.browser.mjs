import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer } from "vite";

const waterline = (pct, rotation_state = "idle") => ({
  active_turns: 5, uncompacted_turns: 5, uncompacted_chars: 2000,
  context_tokens: pct * 100, rotate_limit_tokens: 10000, soft_limit_tokens: 7500,
  context_window: 16000, usage_pct: pct, token_source: "measured",
  session_mode: "native_thread", rotation_state, pending_summary: null,
  estimated_tokens: pct * 100, keep_recent_turns: 4, auto_compact_turns: 0,
  auto_compact_chars: 14000, needs_compact: false, compaction: null, handoff: null,
});

test("context bar and management panel match the context API on desktop and mobile", async () => {
  const server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
  });
  await server.listen();
  const browser = await chromium.launch();
  try {
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    for (const [width, height] of [[1280, 800], [320, 700], [390, 844], [700, 800]]) {
      const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: "block" });
      const page = await context.newPage();
      page.setDefaultTimeout(6000);
      await page.addInitScript(() => localStorage.setItem("agentToken", "context-test"));
      let state = waterline(38);
      let settings = { main_provider: "codex", effective_provider: "codex", effective_model: "test-model",
        context_rotate_max_tokens: "160000", context_idle_rotate_hours: "4" };
      const writes = [];
      let holdNextContext = false;
      let rejectNextContext = false;
      let releaseContext;
      await page.route(/\/api\//, async (route) => {
        const request = route.request();
        const path = new URL(request.url()).pathname;
        if (path === "/api/messages" || path === "/api/chat/stats") {
          return route.fulfill({ json: { messages: [], model: "test-model", models: { codex: "test-model" },
            usage: {}, remaining: null, settings, context_state: state } });
        }
        if (path === "/api/context" && request.method() === "GET") {
          if (rejectNextContext) {
            rejectNextContext = false;
            return route.fulfill({ status: 401, headers: { "X-Neko-Auth": "invalid_token" }, json: { detail: "访问令牌无效" } });
          }
          const snapshot = state;
          if (holdNextContext) {
            holdNextContext = false;
            await new Promise(resolve => { releaseContext = resolve; });
          }
          return route.fulfill({ json: snapshot });
        }
        if (path === "/api/context/compact") {
          writes.push(path);
          state = { ...waterline(15), compaction: { id: 1, source_count: 4, summary: "已保留关键事实", mode: "manual", created_at: "2026-12-23T12:00:00" } };
          return route.fulfill({ json: { compacted: true, message: "已压缩 4 轮对话", state } });
        }
        if (path === "/api/settings" && request.method() === "PUT") {
          const patch = request.postDataJSON();
          writes.push(patch);
          if (patch.context_rotate_max_tokens === 4100) return route.fulfill({ status: 400, json: { detail: "阈值暂不可用" } });
          settings = { ...settings, ...Object.fromEntries(Object.entries(patch).map(([key, value]) => [key, String(value)])) };
          if (patch.context_idle_rotate_hours === 1) state = waterline(15);
          return route.fulfill({ json: { ...settings, context_state: state } });
        }
        // This scenario drives refreshes through the panel, not a reconnecting SSE fixture.
        if (path === "/api/events") return route.fulfill({ status: 204 });
        if (["/api/spaces", "/api/tasks"].includes(path)) return route.fulfill({ json: [] });
        if (path === "/api/briefing") return route.fulfill({ json: { cards: [] } });
        if (path === "/api/subtasks") return route.fulfill({ json: { items: [], routes: {} } });
        if (path === "/api/quotas") return route.fulfill({ json: {} });
        return route.fulfill({ json: { items: [] } });
      });
      await page.goto(base);
      const trigger = page.locator(".cc-trigger");
      await trigger.waitFor();
      assert.equal(await trigger.locator(".cc-segments > span").count(), 6);
      assert.equal(await trigger.locator(".cc-segments > .lit").count(), 3);
      assert.equal((await trigger.textContent()).trim(), "");
      assert.match(await trigger.getAttribute("aria-label"), /38%/);
      if (width < 768) {
        const box = await trigger.boundingBox();
        assert.equal(box.height, 34);
        assert.ok(await trigger.evaluate((el, [x, y]) => el.contains(document.elementFromPoint(x, y)),
          [box.x + box.width / 2, box.y - 4]));
      }
      const noOverflow = () => document.querySelector(".workspace > header").scrollWidth <= document.documentElement.clientWidth;
      assert.equal(await page.evaluate(noOverflow), true, `${width}px header overflow`);
      await trigger.click();
      const panel = page.getByRole("dialog", { name: "对话记忆管理" });
      await panel.waitFor();
      assert.equal(await panel.getByText(/原生线程|模式说明/).count(), 0);
      assert.equal(await panel.getByText("38%").count(), 1);
      assert.equal(await panel.getByText("实测 3.8K / 10K tokens", { exact: true }).count(), 1);
      const rect = await panel.boundingBox();
      const anchor = await trigger.boundingBox();
      assert.ok(rect.width <= 320 && rect.x + rect.width <= width);
      assert.ok(Math.abs(rect.y - anchor.y - anchor.height - 4) <= 2);
      if (width < 768) {
        assert.equal(await panel.evaluate(el => el.scrollWidth <= el.clientWidth), true);
        assert.ok(await panel.getByRole("button", { name: "关闭对话记忆管理" }).evaluate(el => {
          const { x, y, width, height } = el.getBoundingClientRect();
          return width === 30 && height === 30 && el.contains(document.elementFromPoint(x + width / 2, y - 6));
        }));
      }
      assert.equal(await panel.getByLabel("Token 上限").isVisible(), false);
      await panel.getByText("高级设置", { exact: true }).click();
      await panel.getByLabel("无对话多久后整理（小时）").fill("0");
      await panel.getByRole("button", { name: "保存设置" }).click();
      assert.deepEqual(writes.at(-1), { context_rotate_max_tokens: 160000, context_idle_rotate_hours: 0 });
      await panel.getByRole("button", { name: "现在整理对话" }).click();
      await panel.getByText("已保留关键事实").waitFor();
      assert.equal(writes.at(-1), "/api/context/compact");
      await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
      state = waterline(74);
      await trigger.click();
      await page.waitForFunction(() => document.querySelector(".cc-trigger")?.getAttribute("aria-label")?.includes("74%"));
      assert.equal(await trigger.locator(".cc-segments > .lit").count(), 5);
      assert.match(await trigger.getAttribute("class"), /cc-level-high/);
      await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
      state = waterline(92, "ready_to_rotate");
      await trigger.click();
      await page.waitForFunction(() => document.querySelector(".cc-trigger")?.getAttribute("aria-label")?.includes("92%"));
      assert.equal(await trigger.locator(".cc-segments > .lit").count(), 6);
      assert.match(await trigger.getAttribute("class"), /cc-level-critical/);
      assert.equal(await panel.getByText("摘要已备好，下次对话时沿用").count(), 1);
      await panel.getByText("高级设置", { exact: true }).click();
      await panel.getByLabel("Token 上限").fill("100");
      assert.equal(await panel.getByRole("button", { name: "保存设置" }).isDisabled(), true);
      await panel.getByLabel("Token 上限").fill("4100");
      await panel.getByRole("button", { name: "保存设置" }).click();
      await panel.getByRole("alert").filter({ hasText: "请求失败，请检查服务并重试" }).waitFor();
      assert.deepEqual(writes.at(-1), { context_rotate_max_tokens: 4100, context_idle_rotate_hours: 0 });
      assert.equal(await panel.getByText("阈值暂不可用", { exact: true }).count(), 0);
      state = waterline(150);
      await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
      await trigger.click();
      await page.waitForFunction(() => document.querySelector(".cc-trigger")?.getAttribute("aria-label")?.includes("100%"));
      assert.equal(await trigger.locator(".cc-segments > .lit").count(), 6);
      assert.equal(await panel.getByRole("progressbar", { name: "对话记忆容量" }).getAttribute("aria-valuenow"), "100");
      assert.equal(await panel.locator(".cc-meter-fill").evaluate(el => el.style.transform), "scaleX(1)");
      state = waterline(-20);
      await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
      await trigger.click();
      await page.waitForFunction(() => document.querySelector(".cc-trigger")?.getAttribute("aria-label")?.endsWith("已用 0%"));
      assert.equal(await trigger.locator(".cc-segments > .lit").count(), 0);
      assert.equal(await panel.getByRole("progressbar", { name: "对话记忆容量" }).getAttribute("aria-valuenow"), "0");
      assert.equal(await panel.locator(".cc-meter-fill").evaluate(el => el.style.transform), "scaleX(0)");
      if (width === 1280) {
        state = waterline(92);
        holdNextContext = true;
        await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
        const staleGet = page.waitForRequest(request => new URL(request.url()).pathname === "/api/context");
        await trigger.click();
        await staleGet;
        assert.equal(typeof releaseContext, "function");
        await panel.getByText("高级设置", { exact: true }).click();
        await panel.getByLabel("无对话多久后整理（小时）").fill("1");
        await panel.getByRole("button", { name: "保存设置" }).click();
        await page.waitForFunction(() => document.querySelector(".cc-trigger")?.getAttribute("aria-label")?.endsWith("已用 15%"));
        const staleResponse = page.waitForResponse(response => new URL(response.url()).pathname === "/api/context");
        releaseContext();
        await staleResponse;
        assert.equal(await trigger.locator(".cc-segments > .lit").count(), 1);
        assert.equal(await panel.getByRole("progressbar", { name: "对话记忆容量" }).getAttribute("aria-valuenow"), "15");
        await panel.getByRole("button", { name: "关闭对话记忆管理" }).click();
        rejectNextContext = true;
        await trigger.click();
        await page.getByRole("heading", { name: "访问主会话" }).waitFor();
        assert.equal(await page.locator(".cc-popover").count(), 0);
      }
      await context.close();
    }
  } finally {
    await browser.close();
    await server.close();
  }
});
