import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const token = "neko_dev_" + "a".repeat(43);
const events = new Set();
let server;
let base;

function publish(payload) {
  for (const stream of events) stream.write("data: " + JSON.stringify(payload) + "\n\n");
}

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
    plugins: [{
      name: "devices-test-events",
      configureServer(vite) {
        vite.middlewares.use("/api/events", (req, res) => {
          if (req.headers.authorization === "Bearer revoked") {
            res.writeHead(401, { "X-Neko-Auth": "invalid_token" });
            res.end();
            return;
          }
          res.writeHead(200, { "Content-Type": "text/event-stream" });
          events.add(res);
          res.once("close", () => events.delete(res));
          res.write('data: {"type":"sync","online_count":2}\n\n');
        });
      },
    }],
  });
  await server.listen();
  base = "http://127.0.0.1:" + server.httpServer.address().port;
});
after(async () => {
  for (const stream of events) stream.end();
  await server?.close();
});

async function mockApi(page, handler) {
  await page.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/events") return route.continue();
    if (path === "/api/messages") return route.fulfill({ json: { messages: [], models: {} } });
    if (path === "/api/spaces" || path === "/api/tasks") return route.fulfill({ json: [] });
    if (path === "/api/plugins") return route.fulfill({ json: { items: [], available: [] } });
    if (path === "/api/briefing") return route.fulfill({ json: { cards: [] } });
    await handler(route, path);
  });
}

test("device launcher works expanded, on the 40px rail, and in the mobile drawer", async () => {
  const browser = await chromium.launch();
  try {
    for (const layout of ["expanded", "rail", "mobile"]) {
      const page = await browser.newPage({ viewport: { width: layout === "mobile" ? 390 : 1280, height: 760 } });
      let codes = 0;
      let used = false;
      let alias = "";
      let paired = true;
      const issued = ["ABCD2345", "ABCD2346", "ABCD2347"];
      await page.addInitScript(rail => { if (rail) localStorage.setItem("rail", "true"); }, layout === "rail");
      await mockApi(page, async (route, path) => {
        if (path === "/api/devices") {
          assert.ok(route.request().headers()["x-neko-client-id"]);
          return route.fulfill({ json: {
            auth_mode: "token", bind_host: "127.0.0.1", listen_restricted: true, current_key: "client:owner",
            endpoints: [
              { scope: "remote", label: "Tunnel", url: "https://example.net/neko/", ephemeral: true },
              { scope: "configured", label: "Other", url: "https://other.example.net/" },
            ],
            devices: paired ? [{ id: "dev_phone", name: "Phone", alias, key: "dev:dev_phone",
              online: true, tabs: 2, last_seen_at: 1 }] : [],
            active_clients: [{ key: "client:owner", name: "Owner", tabs: 1, last_seen_at: 1 }],
          } });
        }
        if (path === "/api/devices/pair-code") {
          return route.fulfill({ json: { code: issued[codes++], ttl_seconds: 600 } });
        }
        if (path === "/api/devices/pair-code/status") {
          const { code } = route.request().postDataJSON();
          return route.fulfill({ json: { status: code === issued[0] && used ? "used" : "pending" } });
        }
        if (path === "/api/devices/dev_phone") {
          if (route.request().method() === "PATCH") alias = route.request().postDataJSON().alias;
          if (route.request().method() === "DELETE") paired = false;
          return route.fulfill({ status: 204 });
        }
        return route.fulfill({ status: 404, json: {} });
      });
      const sse = page.waitForRequest(request => new URL(request.url()).pathname === "/api/events");
      await page.goto(base);
      const headers = (await sse).headers();
      assert.match(headers["x-neko-client-id"], /^[0-9a-f]{32}$/);
      assert.ok(headers["x-neko-client-name"]);
      if (layout === "mobile") await page.getByRole("button", { name: "打开侧边栏" }).last().click();
      const launcher = page.getByRole("button", { name: "设备 · 2 在线" });
      await launcher.waitFor();
      if (layout === "rail") assert.equal(Math.round((await launcher.boundingBox()).width), 40);
      await launcher.click();
      const dialog = page.getByRole("dialog", { name: "设备与连接" });
      await dialog.getByRole("img", { name: "设备连接二维码" }).waitFor();
      assert.equal(await dialog.getAttribute("data-neko-protected"), "device-pairing");
      assert.equal(await dialog.getByText(/当前仅允许本机访问/).count(), 0);
      const link = dialog.getByRole("textbox", { name: "设备连接链接" });
      assert.equal(await link.inputValue(), "https://example.net/neko/?pair=ABCD2345");
      if (layout === "expanded") {
        await dialog.getByLabel("连接地址").selectOption("https://other.example.net/");
        assert.equal(await link.inputValue(), "https://other.example.net/?pair=ABCD2345");
        used = true;
        publish({ type: "devices", online_count: 3, pair_changed: true });
        await dialog.getByText("新设备已接入，二维码已刷新").waitFor();
        assert.equal(await link.inputValue(), "https://other.example.net/?pair=ABCD2346");
        await dialog.getByRole("button", { name: "换一个" }).click();
        await page.waitForFunction(() => document.querySelector('input[aria-label="设备连接链接"]')?.value.includes("ABCD2347"));
        await dialog.getByRole("button", { name: "重命名" }).click();
        await dialog.getByRole("textbox", { name: "设备备注名" }).fill("Mobile");
        await dialog.getByRole("button", { name: "保存", exact: true }).click();
        await dialog.getByText("Mobile", { exact: true }).waitFor();
        await dialog.getByRole("button", { name: "移除", exact: true }).click();
        await dialog.getByRole("button", { name: "确认移除" }).click();
        await dialog.getByText("Mobile", { exact: true }).waitFor({ state: "hidden" });
      }
      await dialog.getByRole("button", { name: "关闭设备与连接" }).click();
      if (layout === "expanded") await page.getByRole("button", { name: "设备 · 3 在线" }).waitFor();
      await page.close();
    }
  } finally {
    await browser.close();
  }
});

test("sidebar footer adapts version and install controls to expanded, rail, and mobile layouts", async () => {
  const browser = await chromium.launch();
  try {
    for (const layout of ["expanded", "rail", "mobile"]) {
      const mobile = layout === "mobile";
      const page = await browser.newPage({ viewport: { width: mobile ? 320 : 1280, height: 760 } });
      const version = mobile ? "0.9.4-beta.20261223+abcdef123456" : "0.9.4";
      await page.addInitScript(rail => {
        localStorage.setItem("agentToken", "browser-test-token");
        if (rail) localStorage.setItem("rail", "true");
      }, layout === "rail");
      let checks = 0;
      await mockApi(page, (route, path) => {
        if (path === "/api/system/update/check") checks++;
        if (path === "/api/version" || path === "/api/system/update/check") {
          return route.fulfill({ json: {
            current_version: version, latest_version: checks ? "0.9.5" : null,
            update_available: checks > 0, can_check: true, can_apply: false, pending_update: {},
          } });
        }
        return route.fulfill({ status: 404, json: {} });
      });
      await page.goto(base);
      async function openSidebar() {
        if (mobile) await page.getByRole("button", { name: "打开侧边栏" }).last().click();
      }
      await openSidebar();
      const sidebar = page.locator("aside");
      const install = sidebar.getByRole("button", { name: "安装到桌面" });
      const initial = sidebar.getByRole("button", { name: `v${version} · 检查更新` });
      await initial.waitFor();
      assert.equal(await sidebar.getByRole("button", { name: "退出登录" }).count(), 0);
      assert.equal(await initial.textContent(), `v${version}`);
      assert.equal(await initial.getAttribute("title"), `v${version} · 检查更新`);
      assert.equal(await initial.locator(".sidebar-version-dot").count(), 0);
      if (mobile) {
        assert.equal(await install.isVisible(), false);
        assert.ok((await initial.boundingBox()).height >= 40);
        const number = initial.locator(".sidebar-version-number");
        assert.equal(await number.textContent(), `v${version}`);
        assert.ok(await number.evaluate(el => el.scrollWidth === el.clientWidth && el.scrollHeight === el.clientHeight));
        const devices = sidebar.getByRole("button", { name: /设备 · / });
        assert.ok((await devices.boundingBox()).height >= 40);
      } else {
        await install.waitFor();
        assert.equal(await install.textContent(), "");
        assert.ok((await install.boundingBox()).width <= 40);
        await install.click();
        const guide = page.getByRole("dialog", { name: "安装到桌面" });
        await guide.waitFor();
        await guide.getByRole("button", { name: "关闭安装指南" }).click();
        await page.evaluate(() => window.dispatchEvent(new Event("appinstalled")));
        await install.waitFor({ state: "detached" });
      }
      if (layout === "rail") {
        assert.equal(Math.round((await initial.boundingBox()).width), 40);
        assert.ok(await initial.locator(".sidebar-version-number").evaluate(number =>
          number.scrollWidth === number.clientWidth));
      }
      await initial.click();
      const dialog = page.getByRole("dialog", { name: "应用版本" });
      const target = dialog.locator(".version-target");
      await target.waitFor();
      assert.equal(await target.getAttribute("aria-label"), "可更新到 v0.9.5");
      assert.equal(checks, 1);
      if (mobile) await sidebar.waitFor({ state: "hidden" });
      await dialog.getByRole("button", { name: mobile ? "关闭抽屉" : "关闭", exact: true }).click();
      await openSidebar();
      const available = sidebar.getByRole("button", { name: `v${version} · 有新版本` });
      await available.locator(".sidebar-version-dot").waitFor();
      assert.equal(await available.getAttribute("title"), `v${version} · 有新版本`);
      await available.click();
      await target.waitFor();
      assert.equal(await target.getAttribute("aria-label"), "可更新到 v0.9.5");
      assert.equal(checks, 1);
      await page.close();
    }
  } finally {
    await browser.close();
  }
});

test("pairing cleans the address before redemption and locks on device revocation", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    let activeToken = token;
    await mockApi(page, async (route, path) => {
      if (path === "/api/devices/pair") {
        assert.equal(new URL(page.url()).search, "?source=qr");
        assert.equal(route.request().headers().authorization, undefined);
        assert.equal(route.request().postDataJSON().code, "ABCD2345");
        return route.fulfill({ json: { token } });
      }
      return route.fulfill({ status: 404, json: {} });
    });
    await page.route("**/api/events", async route => {
      const request = route.request();
      assert.equal(request.headers().authorization, "Bearer " + token);
      await route.continue({ headers: { ...request.headers(), authorization: "Bearer " + activeToken } });
    });
    await page.goto(base + "/?pair=ABCD2345&source=qr");
    await page.getByRole("button", { name: "设备 · 2 在线" }).waitFor();
    assert.equal(await page.evaluate(() => localStorage.getItem("agentToken")), token);
    activeToken = "revoked";
    publish({ type: "device_revoked" });
    await page.getByRole("heading", { name: "访问主会话" }).waitFor();
    assert.equal(await page.locator("form.login").getAttribute("data-neko-protected"), "login-gate");
    assert.equal(await page.evaluate(() => localStorage.getItem("agentToken")), null);
  } finally {
    await browser.close();
  }
});


test("fresh browsers omit Authorization and show a safe message when QR pairing is rejected", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const detail = "配对尝试过多，请稍后再试";
    await page.route("**/api/**", async route => {
      const request = route.request();
      assert.equal(request.headers().authorization, undefined);
      const path = new URL(request.url()).pathname;
      if (path === "/api/events") return route.continue();
      if (path === "/api/devices/pair") return route.fulfill({ status: 429, json: { detail } });
      if (path === "/api/messages") return route.fulfill({ json: { messages: [], models: {} } });
      if (path === "/api/spaces" || path === "/api/tasks") return route.fulfill({ json: [] });
      return route.fulfill({ status: 404, json: {} });
    });
    const loadMessages = page.waitForResponse(response => new URL(response.url()).pathname === "/api/messages");
    await page.goto(base + "/?pair=ABCD2345");
    await page.getByRole("alert").filter({ hasText: "设备配对失败，请重新扫码" }).waitFor();
    assert.equal(await page.getByText(detail, { exact: true }).count(), 0);
    assert.equal((await loadMessages).status(), 200);
  } finally {
    await browser.close();
  }
});
