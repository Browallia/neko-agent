import assert from "node:assert/strict";
import test, { before, after } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

// Setup from frontend/: npx playwright install chromium webkit
const id = "neko-apple-health-test";
const plugin = {
  manifest: {
    id,
    name: "苹果健康与健身记录",
    version: "1.0.0",
    description: "同步健康记录",
    permissions: ["storage:own", "secrets:own", "network:outbound"],
    config_schema: {
      required: ["directory", "email", "password"],
      properties: {
        source: {
          type: "string", title: "同步方案", default: "pull", enum: ["pull", "push"],
          "x-widget": "segmented", "x-enum-labels": { pull: "坚果云", push: "Reverse-Bark" },
        },
        directory: { type: "string", title: "目录地址", "x-widget": "url" },
        email: { type: "string", title: "坚果云邮箱" },
        password: { type: "string", title: "应用专用密码", "x-secret": true },
        note: { type: "string", title: "说明", "x-widget": "textarea", "x-group": "其他设置" },
      },
    },
  },
  config: {}, enabled: false, status: "disabled", fingerprint: "a".repeat(64),
  missing: ["directory", "email", "password"],
  actions: { test_pull: "测试拉取连接", pull_now: "立即拉取同步" },
  actions_without_config: [], has_docs: true,
  docs_meta: { title: "使用教程", entry: "README.md" },
  status_panel: { summary: "等待连接", checklist: [{ id: "pull", label: "检查连接", status: "warn" }] },
};
const items = [plugin, ...Array.from({ length: 7 }, (_, index) => ({
  ...plugin, manifest: { ...plugin.manifest, id: "test-plugin-" + index, name: "测试插件 " + index },
}))];

let server;
let url;
before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
  });
  await server.listen();
  url = "http://127.0.0.1:" + server.httpServer.address().port;
});
after(async () => { await server?.close(); });

async function assertInScrollport(locator) {
  const geometry = await locator.evaluate((element) => {
    const scrollport = element.closest("main").getBoundingClientRect();
    const box = element.getBoundingClientRect();
    const x = (box.left + box.right) / 2;
    const hits = [box.top + 2, (box.top + box.bottom) / 2, box.bottom - 2].map((y) =>
      document.elementFromPoint(x, y));
    return { top: box.top, bottom: box.bottom, viewportTop: scrollport.top, viewportBottom: scrollport.bottom,
      hits: hits.map((hit) => element.contains(hit) ? true : hit?.outerHTML.slice(0, 120) ?? null) };
  });
  assert.ok(geometry.top >= geometry.viewportTop && geometry.bottom <= geometry.viewportBottom
    && geometry.hits.every((hit) => hit === true), JSON.stringify(geometry));
}

for (const browserType of [chromium, webkit]) {
  test(browserType.name() + " keeps plugin controls usable in a short viewport", async () => {
    const browser = await browserType.launch();
    try {
      for (const width of [390, 1280]) {
        const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch: width === 390 });
        const saved = [];
        await page.route("**/api/**", async (route) => {
          const path = new URL(route.request().url()).pathname;
          if (path === "/api/plugins") return route.fulfill({ json: { items, available: [] } });
          if (path === "/api/messages") return route.fulfill({ json: { messages: [], models: {} } });
          if (path === "/api/spaces" || path === "/api/tasks") return route.fulfill({ json: [] });
          if (path === "/api/briefing") return route.fulfill({ json: { cards: [] } });
          if (path === "/api/events") return route.fulfill({ body: "", contentType: "text/event-stream" });
          if (path === "/api/plugins/" + id + "/config") {
            saved.push(route.request().postDataJSON());
            return route.fulfill({ json: { ...plugin, config: { email: saved.at(-1).config.email } } });
          }
          return route.fulfill({ status: 404, json: {} });
        });
        await page.addInitScript(() => {
          localStorage.setItem("agentToken", "browser-test");
          // Mobile keyboards can shrink only the visual viewport, with layout media queries unchanged.
          window.resizeKeyboardViewport = (height) => {
            Object.defineProperty(window.visualViewport, "height", { configurable: true, value: height });
            window.visualViewport.dispatchEvent(new Event("resize"));
          };
        });
        await page.goto(url + "/#plugins/" + id);
        const main = page.locator(".workspace > main");
        const header = page.locator(".workspace > header");
        const email = page.getByRole("textbox", { name: /坚果云邮箱/ });
        const note = page.getByRole("textbox", { name: "说明" });
        const save = page.getByRole("button", { name: "保存配置" });

        // Bring a near-bottom field into focus without the browser scrolling it for the test.
        await note.scrollIntoViewIfNeeded();
        await note.evaluate((field) => field.focus({ preventScroll: true }));
        await assertInScrollport(note);
        assert.ok((await note.boundingBox()).y > 420, "the keyboard will cover the focused field");
        await page.evaluate(() => window.resizeKeyboardViewport(420));
        await page.waitForFunction(() => document.querySelector(".shell").getBoundingClientRect().height === 420);
        assert.deepEqual(await page.evaluate(() => [innerHeight, visualViewport.height]), [844, 420]);
        await assertInScrollport(note);
        await note.pressSequentially("typing above the keyboard");
        assert.equal(await note.inputValue(), "typing above the keyboard");
        assert.ok(await main.evaluate((element) => element.scrollTop > 0));
        assert.equal((await header.boundingBox()).y, 0);
        assert.equal((await header.boundingBox()).height, 48);

        // Also exercise a short layout viewport and scroll back to another field.
        await page.setViewportSize({ width, height: 420 });
        await email.scrollIntoViewIfNeeded();
        await email.click();
        await email.pressSequentially("reader@example.org");
        await assertInScrollport(email);
        assert.equal(await email.inputValue(), "reader@example.org");
        assert.equal(await email.evaluate((element) => getComputedStyle(element).fontSize), "16px");
        assert.equal(await page.locator(".plugin-config-body").evaluate((element) =>
          getComputedStyle(element).overflowY), "visible");
        assert.equal(await main.evaluate((element) => getComputedStyle(element).overflowY), "auto");
        await save.scrollIntoViewIfNeeded();
        await assertInScrollport(save);
        assert.ok((await page.locator(".plugin-config-header").boundingBox()).y < 0);
        await save.click();
        assert.deepEqual(saved, [{
          config: { note: "typing above the keyboard", email: "reader@example.org" }, clear_secrets: [],
        }]);

        await page.getByRole("tab", { name: "权限与管理" }).click();
        const uninstall = page.getByRole("button", { name: "卸载插件" });
        await uninstall.scrollIntoViewIfNeeded();
        await assertInScrollport(uninstall);
        await page.getByRole("tab", { name: "运行与诊断" }).click();
        await assertInScrollport(page.getByText("检查连接"));
        await page.getByRole("button", { name: "插件中心", exact: true }).click();
        await page.getByRole("tab", { name: "插件市场" }).click();
        const registry = page.getByRole("textbox", { name: "索引 URL 或宿主机文件" });
        await registry.scrollIntoViewIfNeeded();
        await registry.click();
        await registry.pressSequentially("https://example.org/index.json");
        await assertInScrollport(registry);
        assert.equal(await registry.inputValue(), "https://example.org/index.json");
        await page.getByRole("tab", { name: "已安装 (8)" }).click();
        const lastPlugin = page.locator(".plugin-tile").last().getByRole("button", { name: "配置" });
        await lastPlugin.scrollIntoViewIfNeeded();
        await assertInScrollport(lastPlugin);
        await lastPlugin.click();
        await assertInScrollport(page.getByRole("heading", { name: "测试插件 6" }));
        await page.close();
      }
    } finally {
      await browser.close();
    }
  });
}

test("WebKit keeps the composer above the keyboard and approval receipts in the chat", async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true });
    page.setDefaultTimeout(5000);
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    const state = {
      messages: [{
        id: 10, content: "检查审批回执", reply: "已完成",
        created_at: "2026-01-01T00:00:00", archived: 0, filed: 0,
      }],
      model: "测试模型",
      models: {},
      usage: {},
      remaining: null,
    };
    const approvalReceipts = ["once", "session", "rule"].map((scope) => ({
      id: scope, scope_type: "main_chat", message_id: 10, risk_level: "L2",
      category: "outbound", status: "approved", decision_scope: scope,
      action_summary: "测试插件工具",
    }));
    await page.route("**/api/**", async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/messages" || path === "/api/chat/stats") return route.fulfill({ json: state });
      if (path === "/api/approvals") return route.fulfill({ json: { items: approvalReceipts } });
      if (path === "/api/subtasks") return route.fulfill({ json: { items: [], routes: {} } });
      if (path === "/api/spaces" || path === "/api/tasks") return route.fulfill({ json: [] });
      if (path === "/api/briefing") return route.fulfill({ json: { cards: [] } });
      if (path === "/api/events") return route.fulfill({ body: "", contentType: "text/event-stream" });
      return route.fulfill({ json: { items: [] } });
    });
    await page.addInitScript(() => {
      localStorage.setItem("agentToken", "browser-test");
      let viewportHeight = 844;
      let viewportOffset = 0;
      Object.defineProperties(visualViewport, {
        height: { get: () => viewportHeight },
        offsetTop: { get: () => viewportOffset },
      });
      window.resizeKeyboardViewport = (height, offset) => {
        viewportHeight = height;
        viewportOffset = offset;
        visualViewport.dispatchEvent(new Event("resize"));
        visualViewport.dispatchEvent(new Event("scroll"));
      };
      window.scrollResets = 0;
      const scrollTo = window.scrollTo;
      window.scrollTo = (...args) => {
        window.scrollResets++;
        return scrollTo.apply(window, args);
      };
    });
    await page.goto(url);
    const receipts = page.locator("#turn10 .ac-receipt[role='status']");
    await receipts.last().waitFor().catch(async (error) => {
      assert.fail(`${error.message}\n${pageErrors.join("\n")}\n${await page.locator("body").innerText()}`);
    });
    assert.equal(await receipts.count(), 3);
    const receiptBoxes = await receipts.evaluateAll((nodes) => nodes.map((node) => {
      const { top, bottom } = node.getBoundingClientRect();
      return { top, bottom, position: getComputedStyle(node).position };
    }));
    assert.ok(receiptBoxes.every((box, index) =>
      box.position === "static" && (index === 0 || box.top >= receiptBoxes[index - 1].bottom)));

    const input = page.getByRole("textbox", { name: "消息", exact: true });
    const footer = page.locator(".workspace > footer");
    const originalHeight = (await input.boundingBox()).height;
    await input.focus();
    await page.evaluate(() => window.resizeKeyboardViewport(460, 120));
    await page.waitForFunction(() => document.documentElement.classList.contains("is-keyboard-open"));
    let box = await footer.boundingBox();
    assert.ok(box.y >= 120 && box.y + box.height === 580, JSON.stringify(box));
    assert.equal(await footer.evaluate((element) => getComputedStyle(element).paddingBottom), "8px");
    await input.pressSequentially("typing without jumps");
    assert.equal(await input.inputValue(), "typing without jumps");
    assert.equal((await input.boundingBox()).height, originalHeight);

    await input.fill("第一行\n第二行\n第三行");
    assert.ok((await input.boundingBox()).height > originalHeight);
    await page.evaluate(() => window.resizeKeyboardViewport(416, 124));
    await page.waitForFunction(() => document.querySelector(".shell").getBoundingClientRect().height === 416);
    box = await input.boundingBox();
    assert.ok(box.y >= 124 && box.y + box.height < 540, JSON.stringify(box));
    assert.equal(await page.evaluate(() => window.scrollResets), 0);
    await input.fill("一行");
    assert.equal((await input.boundingBox()).height, originalHeight);

    await input.blur();
    await page.evaluate(() => window.resizeKeyboardViewport(844, 0));
    await page.waitForFunction(() => !document.documentElement.classList.contains("is-keyboard-open"));
    box = await footer.boundingBox();
    assert.equal(box.y + box.height, 844);
  } finally {
    await browser.close();
  }
});
