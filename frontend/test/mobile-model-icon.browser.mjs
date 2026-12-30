import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer, preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const host = "127.0.0.1";
const baseModel = "gemini-2.5-flash";
const channel = "Codex Copilot";

test("the header keeps the brand, effort and chevron on mobile even for channel models", async (t) => {
  const app = process.env.NEKO_UI_PRODUCTION
    ? await preview({ root, preview: { host, port: 0 } })
    : await createServer({ root, server: { host, port: 0, hmr: false, watch: null } });
  t.after(() => app.close());
  if ("listen" in app) await app.listen();
  const browser = await chromium.launch();
  t.after(() => browser.close());

  for (const withChannel of [true, false]) {
    await t.test(withChannel ? "channel model" : "plain model", async (t) => {
      const model = withChannel ? `mycodex/codex-copilot/${baseModel}` : baseModel;
      const stats = {
        model, models: { codex: model }, usage: {},
        settings: { main_provider: "codex", effective_effort: "medium" },
        provider_efforts: { codex: { [model]: ["low", "medium", "high"] } },
        codex_channels: withChannel ? { [model]: { kind: "provider", channel, base_model: baseModel } } : {},
      };
      const page = await browser.newPage({ viewport: { width: 390, height: 844 }, serviceWorkers: "block" });
      t.after(() => page.close());
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      page.setDefaultTimeout(5000);
      await page.addInitScript(() => localStorage.agentToken = "fixture-only");
      await page.route("**/api/**", route => {
        const { pathname } = new URL(route.request().url());
        if (pathname === "/api/events") return route.fulfill({
          contentType: "text/event-stream", body: 'data: {"type":"sync","online_count":1}\n\n',
        });
        if (pathname === "/api/messages") return route.fulfill({ json: { ...stats, messages: [] } });
        if (pathname === "/api/chat/stats") return route.fulfill({ json: stats });
        if (pathname === "/api/spaces") return route.fulfill({ json: [] });
        if (pathname === "/api/subtasks") return route.fulfill({ json: { items: [], routes: {} } });
        return route.fulfill({ json: { items: [] } });
      });
      await page.goto(`http://${host}:${app.httpServer.address().port}/`, { waitUntil: "domcontentloaded" });
      const trigger = page.getByRole("button", { name: /切换主会话模型，当前 .*Gemini 2\.5 Flash，推理强度 Medium/ });
      await trigger.waitFor({ timeout: 8000 });
      assert.equal(await trigger.getAttribute("data-channel"), withChannel ? channel : null);

      for (const width of [320, 390, 639, 640, 768, 769, 1312]) {
        await page.setViewportSize({ width, height: 844 });
        const mobile = width <= 768;
        assert.ok(await trigger.locator(".mp-brand img").isVisible(), `${width}px: brand icon is hidden`);
        assert.ok(await trigger.locator(".mp-trigger-chevron").isVisible(), `${width}px: chevron is hidden`);
        assert.equal(await trigger.locator(".mp-mobile-effort").isVisible(), mobile, `${width}px: effort visibility`);
        const title = trigger.locator(".mp-trigger-title");
        assert.equal(await title.isVisible(), !mobile, `${width}px: title visibility`);
        if (!mobile)         assert.equal(await title.textContent(), withChannel ? `${channel} · Gemini 2.5 Flash` : "Codex · Gemini 2.5 Flash");
      }
      assert.deepEqual(errors, []);
    });
  }
});
