import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

// Keep the test independent of README screenshots.
const png = readFileSync(new URL("../src/assets/02-curled.png", import.meta.url));
const token = "reply-media-test";
const media = Array.from({ length: 4 }, (_, index) => ({
  id: "img_" + String(index + 1).padStart(32, "0"),
  name: `preview-${index + 1}.png`, caption: `示意图 ${index + 1}`,
  mime: "image/png", width: png.readUInt32BE(16), height: png.readUInt32BE(20), size_bytes: png.length,
}));
let server;
let base;
let revoked = false;
const streams = new Set();
const publish = event => {
  for (const stream of streams) stream.write(`data: ${JSON.stringify(event)}\n\n`);
};

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
    plugins: [{
      name: "media-test-events",
      configureServer(vite) {
        vite.middlewares.use("/api/events", (_, res) => {
          if (revoked) {
            res.writeHead(401, { "X-Neko-Auth": "invalid_token" });
            res.end();
            return;
          }
          res.writeHead(200, { "Content-Type": "text/event-stream" });
          streams.add(res);
          res.once("close", () => streams.delete(res));
          res.write('data: {"type":"sync"}\n\n');
        });
      },
    }],
  });
  await server.listen();
  base = `http://127.0.0.1:${server.httpServer.address().port}`;
});
after(async () => {
  for (const stream of streams) stream.end();
  await server?.close();
});

for (const [engine, mobile] of [[chromium, false], [chromium, true], [webkit, true]]) {
  test(`${engine.name()} ${mobile ? "mobile" : "desktop"} media gallery, gestures and auth lifecycle`, async () => {
    revoked = false;
    const browser = await engine.launch();
    try {
      const context = await browser.newContext({
        viewport: mobile ? { width: 390, height: 844 } : { width: 1280, height: 800 },
        isMobile: mobile, hasTouch: mobile, acceptDownloads: true, serviceWorkers: "block",
      });
      const page = await context.newPage();
      page.setDefaultTimeout(6000);
      await page.addInitScript(value => {
        localStorage.setItem("agentToken", value);
        window.activeImageUrls = new Set();
        const create = URL.createObjectURL.bind(URL);
        const revoke = URL.revokeObjectURL.bind(URL);
        URL.createObjectURL = blob => {
          const url = create(blob);
          window.activeImageUrls.add(url);
          return url;
        };
        URL.revokeObjectURL = url => {
          window.activeImageUrls.delete(url);
          revoke(url);
        };
      }, token);
      let release;
      const bitmapGate = new Promise(resolve => { release = resolve; });
      const requests = [];
      let failFourth = true;
      const turn = {
        id: 9, content: "请发预览图", reply: "可以查看预览。", steer_status: "running",
        created_at: "2026-01-01T00:00:00", archived: 0, filed: 0, reply_media: [media[0]],
        attachments: [{ id: 51, name: "用户图.png", mime: "image/png" }],
      };
      const state = {
        messages: [turn], generating_message_id: 9, generating_reply: turn.reply,
        model: "测试模型", models: {}, usage: {},
      };
      await page.route(/\/api\/(?!events(?:\?|$))/, async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.pathname === "/api/messages") return route.fulfill({ json: state });
        if (url.pathname === "/api/chat/stats") return route.fulfill({ json: state });
        if (url.pathname === "/api/spaces" || url.pathname === "/api/tasks") return route.fulfill({ json: [] });
        if (url.pathname === "/api/briefing") return route.fulfill({ json: { cards: [] } });
        if (url.pathname === "/api/subtasks") return route.fulfill({ json: { items: [], routes: {} } });
        if (url.pathname.startsWith("/api/media/") || url.pathname.includes("/attachments/")) {
          requests.push({ path: url.pathname, query: url.search, authorization: request.headers().authorization });
          await bitmapGate;
          if (url.pathname.endsWith(media[2].id)) {
            return route.fulfill({ status: 404, json: { detail: "图片已清理或不可用" } });
          }
          if (failFourth && url.pathname.endsWith(media[3].id)) {
            failFourth = false;
            return route.fulfill({ status: 503, json: { detail: "网络暂不可用" } });
          }
          return route.fulfill({ contentType: "image/png", body: png });
        }
        return route.fulfill({ json: { items: [] } });
      });

      try {
        await page.goto(base);
        const gallery = page.locator("#turn9 .reply-media-gallery");
        const first = gallery.locator(".reply-media-frame").first();
        await first.waitFor();
        const skeleton = await first.boundingBox();
        assert.equal(await first.locator("img").count(), 0);
        release();
        await first.locator("img").waitFor();
        assert.equal(Math.round((await first.boundingBox()).height), Math.round(skeleton.height));
        for (const bitmap of media.slice(1)) {
          turn.reply_media.push(bitmap);
          publish({ type: "chat_meta", id: 9, reply_media: bitmap });
          await gallery.locator(`[aria-label="查看图片 ${bitmap.caption}"], [aria-label="重试加载 ${bitmap.name}"], .reply-media-tile:has([title="${bitmap.caption}"]) [role=status]`).waitFor();
          const bounds = await gallery.boundingBox();
          assert.ok(bounds.x + bounds.width <= (mobile ? 390 : 1280));
        }
        await gallery.getByRole("button", { name: "重试加载 preview-4.png" }).click();
        await gallery.getByAltText("示意图 4").waitFor();
        assert.equal(await gallery.locator("img").count(), 3);
        await gallery.getByText("图片已清理或不可用").waitFor();
        assert.equal(await gallery.getByRole("button", { name: /preview-3/ }).count(), 0);
        await first.click();
        const lightbox = page.getByRole("dialog", { name: "图片预览" });
        const stage = lightbox.locator(".image-lightbox-stage");
        await lightbox.getByAltText("示意图 1").waitFor();
        assert.equal(await lightbox.getByText("1 / 4").count(), 1);
        const enlarge = lightbox.getByRole("button", { name: "放大", exact: true });
        await enlarge.click();
        assert.equal(await lightbox.getByRole("button", { name: "重置缩放" }).textContent(), "125%");
        await lightbox.getByRole("button", { name: "适配屏幕" }).click();
        if (mobile) {
          await stage.evaluate(element => {
            const send = (type, id, x, y) => element.dispatchEvent(new PointerEvent(type, {
              bubbles: true, pointerId: id, pointerType: "touch", clientX: x, clientY: y,
            }));
            const capture = element.setPointerCapture;
            element.setPointerCapture = () => {};
            send("pointerdown", 1, 100, 300);
            send("pointerdown", 2, 200, 300);
            send("pointermove", 2, 300, 300);
            send("pointerup", 2, 300, 300);
            send("pointerup", 1, 100, 300);
            element.setPointerCapture = capture;
          });
          await lightbox.getByText("200%", { exact: true }).waitFor();
        } else {
          await stage.hover();
          await page.mouse.wheel(0, -280);
          await page.waitForFunction(() => document.querySelector(".image-lightbox-stage").classList.contains("is-zoomed"));
          const before = await stage.locator("img").evaluate(img => img.style.transform);
          const bounds = await stage.boundingBox();
          const x = bounds.x + bounds.width / 2;
          const y = bounds.y + bounds.height / 2;
          await page.mouse.move(x, y);
          await page.mouse.down();
          await page.mouse.move(x + 90, y + 50, { steps: 4 });
          await page.mouse.up();
          assert.notEqual(await stage.locator("img").evaluate(img => img.style.transform), before);
        }
        await lightbox.getByRole("button", { name: "下一张" }).click();
        await lightbox.getByAltText("示意图 2").waitFor();
        await page.keyboard.press("ArrowLeft");
        await lightbox.getByAltText("示意图 1").waitFor();
        const save = lightbox.getByRole("link", { name: "下载原图" });
        assert.match(await save.getAttribute("href"), /^blob:/);
        assert.equal(await save.getAttribute("download"), "preview-1.png");
        if (!mobile) {
          const download = page.waitForEvent("download");
          await save.click();
          assert.equal((await download).suggestedFilename(), "preview-1.png");
        }
        if (mobile) {
          const swipe = (endX, endY) => stage.evaluate((element, [x, y]) => {
            element.setPointerCapture = () => {};
            for (const [type, clientX, clientY] of [
              ["pointerdown", 200, 300], ["pointermove", x, y], ["pointerup", x, y],
            ]) {
              element.dispatchEvent(new PointerEvent(type, {
                bubbles: true, pointerId: 10, pointerType: "touch", clientX, clientY,
              }));
            }
          }, [endX, endY]);
          await swipe(80, 300);
          await lightbox.getByAltText("示意图 2").waitFor();
          await swipe(200, 420);
        } else {
          await stage.locator("img").dblclick();
          await lightbox.getByText("200%", { exact: true }).waitFor();
          await page.keyboard.press("Escape");
        }
        await lightbox.waitFor({ state: "detached" });
        await page.getByRole("button", { name: "查看图片 用户图.png" }).click();
        await lightbox.getByAltText("用户图.png").waitFor();
        assert.ok(requests.length >= 5);
        assert.ok(requests.every(request => request.authorization === `Bearer ${token}` && !request.query));
        assert.equal(requests.filter(request => request.path.endsWith(media[2].id)).length, 1);
        assert.equal(requests.filter(request => request.path.endsWith(media[0].id)).length, 1);
        revoked = true;
        publish({ type: "device_revoked" });
        await page.getByPlaceholder("访问令牌或 8 位配对码").waitFor();
        await page.waitForFunction(() => window.activeImageUrls.size === 0);
      } finally {
        release();
      }
    } finally {
      await browser.close();
    }
  });
}
