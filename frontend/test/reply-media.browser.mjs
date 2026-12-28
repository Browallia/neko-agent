import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

// Keep the test independent of README screenshots.
const png = readFileSync(new URL("../src/assets/02-curled.png", import.meta.url));
const token = "reply-media-test";
const largeSizes = [[2880, 2162], [2880, 3168]];
const media = Array.from({ length: 4 }, (_, index) => ({
  id: "img_" + String(index + 1).padStart(32, "0"),
  name: `preview-${index + 1}.png`,
  caption: `示意图 ${index + 1}` + (index < 2 ? " · 不应把工具栏和关闭按钮挤出屏幕的长标题".repeat(6) : ""),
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

async function assertFitted(lightbox, { width, height }, mobile) {
  await lightbox.getByRole("link", { name: "下载原图" }).waitFor();
  const layout = await lightbox.evaluate(async dialog => {
    await Promise.all(dialog.getAnimations().map(animation => animation.finished));
    const [toolbar, stage, footer] = dialog.children;
    const img = stage.querySelector("img");
    const rect = element => element.getBoundingClientRect().toJSON();
    const caption = footer.querySelector(".image-lightbox-label > :last-child");
    const row = bar => [...bar.querySelectorAll("button, a")].map(rect);
    return {
      width: innerWidth, height: innerHeight, frames: [dialog, toolbar, stage, footer].map(rect),
      toolbar: row(toolbar), footer: row(footer), close: rect(toolbar.querySelector(".dialog-close")),
      img: rect(img), natural: [img.naturalWidth, img.naturalHeight],
      truncated: caption.scrollWidth > caption.clientWidth,
    };
  });
  assert.deepEqual(layout.natural, [width, height]);
  if (mobile) assert.deepEqual([layout.width, layout.height], [390, 844]);
  for (const [index, bounds] of layout.frames.entries()) {
    assert.ok(bounds.left >= 0 && bounds.right <= layout.width,
      `${["dialog", "toolbar", "stage", "footer"][index]} extends to ${bounds.right} in viewport ${layout.width}`);
    assert.ok(bounds.top >= 0 && bounds.bottom <= layout.height);
  }
  assert.ok(layout.close.right <= layout.width && layout.close.width >= 44 && layout.close.height >= 44);
  assert.ok(Math.abs(layout.close.right - (layout.frames[1].right - 4)) < 1);
  assert.equal(layout.toolbar.length, 6);
  assert.equal(layout.footer.length, 3);
  for (const row of [layout.toolbar, layout.footer]) {
    assert.ok(row.every(rect => rect.left >= 0 && rect.right <= layout.width));
    assert.ok(row.every(rect => Math.abs(rect.top + rect.height / 2 - row[0].top - row[0].height / 2) < 1));
  }
  const stage = layout.frames[2];
  const scale = Math.min(1, stage.width / width, stage.height / height);
  assert.ok(Math.abs(layout.img.width - width * scale) < 1, `${layout.img.width} vs ${width * scale}`);
  assert.ok(Math.abs(layout.img.height - height * scale) < 1, `${layout.img.height} vs ${height * scale}`);
  assert.ok(Math.abs(layout.img.left + layout.img.width / 2 - stage.left - stage.width / 2) < 1);
  assert.ok(Math.abs(layout.img.top + layout.img.height / 2 - stage.top - stage.height / 2) < 1);
  if (mobile) assert.equal(layout.truncated, true);
}

// Chromium can send browser-native multi-touch. WebKit's Playwright touchscreen
// only exposes tap(), so drive its PointerEvents directly for continuous gestures.
async function touchGesture(stage, cdp, ...frames) {
  if (cdp) {
    for (const [index, frame] of frames.entries()) {
      await cdp.send("Input.dispatchTouchEvent", {
        type: index === 0 ? "touchStart" : frame.length ? "touchMove" : "touchEnd",
        touchPoints: frame.map(([x, y], id) => ({ x, y, id })),
      });
    }
    return;
  }
  await stage.evaluate((stage, frames) => {
    let previous = [];
    for (const frame of frames) {
      const type = !previous.length ? "pointerdown" : frame.length ? "pointermove" : "pointerup";
      for (const [id, [clientX, clientY]] of (frame.length ? frame : previous).entries()) {
        const target = document.elementFromPoint(clientX, clientY) ?? stage;
        target.dispatchEvent(new PointerEvent(type, {
          bubbles: true, pointerId: id + 1, pointerType: "touch", isPrimary: id === 0,
          clientX, clientY, button: type === "pointermove" ? -1 : 0,
        }));
      }
      previous = frame;
    }
  }, frames);
}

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
      const cdp = mobile && engine === chromium ? await context.newCDPSession(page) : null;
      const bitmaps = (await page.evaluate(sizes => sizes.map(([width, height]) => {
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "#09458a";
        ctx.fillRect(0, 0, width, height);
        ctx.fillStyle = "#b5d2ee";
        ctx.fillRect(0, 0, width / 2, height / 2);
        return canvas.toDataURL("image/png").split(",")[1];
      }), largeSizes)).map(base64 => Buffer.from(base64, "base64"));
      const galleryMedia = media.map((item, index) => bitmaps[index] ? {
        ...item, width: largeSizes[index][0], height: largeSizes[index][1], size_bytes: bitmaps[index].length,
      } : item);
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
        created_at: "2026-01-01T00:00:00", archived: 0, filed: 0, reply_media: [galleryMedia[0]],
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
          const index = galleryMedia.findIndex(item => url.pathname.endsWith(item.id));
          return route.fulfill({ contentType: "image/png", body: bitmaps[index] ?? png });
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
        for (const bitmap of galleryMedia.slice(1)) {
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
        await lightbox.getByAltText(galleryMedia[0].caption).waitFor();
        await assertFitted(lightbox, galleryMedia[0], mobile);
        assert.equal(await lightbox.getByText("1 / 4").count(), 1);
        const enlarge = lightbox.getByRole("button", { name: "放大", exact: true });
        await enlarge.click();
        const percentage = lightbox.getByRole("button", { name: "重置缩放" });
        assert.equal(await percentage.textContent(), "125%");
        await lightbox.getByRole("button", { name: "缩小", exact: true }).click();
        assert.equal(await percentage.textContent(), "100%");
        const close = lightbox.getByRole("button", { name: "关闭预览" });
        if (mobile) await close.tap();
        else await close.click();
        await lightbox.waitFor({ state: "detached" });
        await first.click();
        await lightbox.getByRole("link", { name: "下载原图" }).waitFor();
        if (mobile) {
          await page.touchscreen.tap(195, 422);
          await page.touchscreen.tap(195, 422);
          await lightbox.getByText("200%", { exact: true }).waitFor();
          await lightbox.getByRole("button", { name: "适配屏幕" }).tap();
          await touchGesture(stage, cdp, [[125, 422], [225, 422]], [[125, 422], [325, 422]], []);
          await lightbox.getByText("200%", { exact: true }).waitFor();
          const translation = () => stage.locator("img").evaluate(img => new DOMMatrix(getComputedStyle(img).transform).m41);
          const before = await translation();
          await touchGesture(stage, cdp, [[195, 422]], [[165, 442]], [[125, 472]], []);
          assert.ok(await translation() < before, "single-finger drag should change x translation");
          await lightbox.getByText("1 / 4").waitFor();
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
        await lightbox.getByAltText(galleryMedia[1].caption).waitFor();
        await assertFitted(lightbox, galleryMedia[1], mobile);
        await page.keyboard.press("ArrowLeft");
        await lightbox.getByAltText(galleryMedia[0].caption).waitFor();
        const save = lightbox.getByRole("link", { name: "下载原图" });
        assert.match(await save.getAttribute("href"), /^blob:/);
        assert.equal(await save.getAttribute("download"), "preview-1.png");
        if (!mobile) {
          const download = page.waitForEvent("download");
          await save.click();
          assert.equal((await download).suggestedFilename(), "preview-1.png");
        }
        if (mobile) {
          await touchGesture(stage, cdp, [[200, 422]], [[80, 422]], []);
          await lightbox.getByAltText(galleryMedia[1].caption).waitFor();
          await lightbox.getByRole("link", { name: "下载原图" }).waitFor();
          await touchGesture(stage, cdp, [[200, 422]], [[320, 422]], []);
          await lightbox.getByAltText(galleryMedia[0].caption).waitFor();
          await lightbox.getByRole("link", { name: "下载原图" }).waitFor();
          await touchGesture(stage, cdp, [[200, 422]], [[200, 545]], []);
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
        await page.getByPlaceholder("输入访问口令，或 8 位配对码").waitFor();
        await page.waitForFunction(() => window.activeImageUrls.size === 0);
      } finally {
        release();
      }
    } finally {
      await browser.close();
    }
  });
}

test("removing an attachment while another image decodes does not restore it", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(10000);
  await page.addInitScript(() => {
    window.createImageBitmap = () => new Promise((_, reject) => {
      window.finishDecode = () => reject(new Error("unsupported image"));
    });
  });
  await page.route("**/api/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: ": ready\n\n" });
    const state = { messages: [], model: "test", models: {}, usage: {} };
    const fixtures = { "/api/messages": state, "/api/chat/stats": state, "/api/tasks": [], "/api/spaces": [],
      "/api/briefing": { cards: [] }, "/api/subtasks": { items: [], routes: {} } };
    return route.fulfill({ json: fixtures[path] ?? { items: [] } });
  });
  await page.goto(base);
  const picker = page.locator('.tools input[type="file"]');
  await picker.setInputFiles({ name: "first.txt", mimeType: "text/plain", buffer: Buffer.from("draft") });
  const files = page.locator(".draft-attachments .file");
  await files.first().waitFor();
  await picker.setInputFiles({ name: "second.png", mimeType: "image/png", buffer: Buffer.alloc(5 << 20) });
  await page.waitForFunction(() => !!window.finishDecode);
  await files.first().click();
  await page.evaluate(() => window.finishDecode());
  await files.filter({ hasText: "second.png" }).waitFor();
  assert.deepEqual(await files.allTextContents(), ["second.png"]);
});
