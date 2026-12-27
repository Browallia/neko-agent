import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const screenshots = process.env.NEKO_UI_SHOTS;
const highlights = [
  "新增通用插件工作台、API 路由与关注提醒卡片。",
  "优化流式输出，生成期间也能查看实时工具进度。",
  "Markdown 预览超时后可重试，不必重新打开页面。",
  "模型选择器优先显示渠道徽章，余额环按可用模型源展示。",
];

test("version dialog fits both themes, and the mobile header supports swipe dismissal", async (t) => {
  const app = await createServer({ root, server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await app.listen();
  t.after(() => app.close());
  const url = `http://127.0.0.1:${app.httpServer.address().port}/`;
  const browser = await chromium.launch();
  t.after(() => browser.close());
  if (screenshots) await mkdir(screenshots, { recursive: true });
  for (const mobile of [false, true]) {
    for (const theme of ["light", "dark"]) {
      const width = mobile ? 390 : 1440;
      const height = mobile ? 430 : 900;
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2,
        isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
      try {
        page.setDefaultTimeout(8000);
        page.on("pageerror", error => t.diagnostic(error.stack));
        await page.addInitScript(mode => {
          localStorage.theme = mode;
          localStorage.agentToken = "fixture-only";
        }, theme);
        let items = highlights;
        await page.route("**/api/**", route => {
          const path = new URL(route.request().url()).pathname;
          if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream",
            body: 'data: {"type":"sync","online_count":1}\n\n' });
          const info = {
            current_version: "1.2.0", latest_version: "1.3.0", update_available: true,
            can_check: true, can_apply: true, can_restart: true, pending_update: {}, disk_version: "1.3.0", restart_required: true,
            latest_release: { version: "1.3.0", published_at: "2026-12-24T10:00:00Z", highlights: items,
              notes_url: "https://example.test/notes" },
          };
          const responses = {
            "/api/version": info, "/api/system/update/check": info, "/api/messages": { messages: [], models: {}, provider_efforts: {}, settings: { main_provider: "codex" }, usage: {} },
            "/api/subtasks": { items: [], routes: {} }, "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] },
          };
          return route.fulfill({ json: responses[path] ?? { items: [] } });
        });
        await page.goto(url, { waitUntil: "domcontentloaded" });
        await page.locator(".release-notice").getByRole("button", { name: "详情", exact: true }).click();
        const dialog = page.getByRole("dialog", { name: "应用版本" });
        await dialog.waitFor();
        assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
        const rect = await dialog.boundingBox();
        assert.equal(rect.width, mobile ? width : 440);
        assert.ok(rect.height <= (mobile ? height * .82 : 620) + 1);
        const body = dialog.locator(".version-panel-content");
        assert.ok(await body.evaluate(el => el.scrollWidth <= el.clientWidth));
        if (mobile) assert.ok(await body.evaluate(el => el.scrollHeight > el.clientHeight));
        assert.equal(await dialog.locator(".version-highlights li").count(), 4);
        const name = `${mobile ? "mobile" : "desktop"}-${theme}`;
        if (screenshots) await page.screenshot({ path: join(screenshots, `${name}-highlights.png`) });
        const apply = dialog.getByRole("button", { name: "一键平滑更新" });
        assert.ok(await apply.evaluate(el => {
          const box = el.getBoundingClientRect();
          return el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        }));
        if (mobile) assert.ok((await apply.boundingBox()).height >= 44);
        items = [];
        await dialog.getByRole("button", { name: "检查更新" }).click();
        await dialog.getByRole("link", { name: /完整发布说明/ }).waitFor();
        assert.equal(await dialog.locator(".version-highlights").count(), 0);
        if (screenshots) await page.screenshot({ path: join(screenshots, `${name}-link-only.png`) });

        if (mobile) {
          const handle = await dialog.getByRole("button", { name: "关闭抽屉" }).boundingBox();
          const x = Math.round(handle.x + handle.width / 2);
          const y = Math.round(handle.y + handle.height / 2);
          const cdp = await page.context().newCDPSession(page);
          await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
          for (const delta of [24, 52, 90]) {
            await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y + delta }] });
          }
          await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
        } else {
          await page.keyboard.press("Escape");
        }
        await dialog.waitFor({ state: "hidden" });
      } catch (error) {
        t.diagnostic((await page.locator("body").innerText()).slice(0, 1000));
        throw error;
      } finally {
        await page.close();
      }
    }
  }
});
