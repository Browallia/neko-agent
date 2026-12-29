import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer, preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
let server;
let base;
const prod = process.env.NEKO_TEST_WORKBENCH_DIST === "1";
const streams = new Set();
let activeSandbox = true;

function events(value) { for (const stream of streams) stream.write(`data: ${JSON.stringify(value)}\n\n`); }
before(async () => {
  const middleware = app => {
    app.middlewares.use((req, res, next) => {
      if (req.url === "/api/events") {
        res.writeHead(200, { "content-type": "text/event-stream" });
        res.write('data: {"type":"sync"}\n\n');
        streams.add(res);
        res.on("close", () => streams.delete(res));
      } else if (req.url === "/api/plugins/sample/api/chunks") {
        res.writeHead(200, { "content-type": "text/plain" });
        res.write("first\n");
        const timer = setTimeout(() => res.end("second"), 100);
        res.on("close", () => clearTimeout(timer));
      } else next();
    });
  };
  const config = { root, server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
    plugins: [{ name: "workbench-streams", configureServer: middleware, configurePreviewServer: middleware }] };
  if (prod) server = await preview({ ...config, preview: { host: "127.0.0.1", port: 0 } });
  else { server = await createServer(config); await server.listen(); }
  base = "http://127.0.0.1:" + server.httpServer.address().port;
});
after(() => { for (const stream of streams) stream.end(); return server?.close(); });

const day = "2026-12-24";
const makePlugin = (id, tier) => {
  const active = id !== "trust-sandbox" && id !== "trust-same-origin";
  const manifest = { id, name: id, description: "示例工作台", version: "1.0", schema_version: "2.0", permissions: ["storage:own"],
    capabilities: ["api", "ui_slots", "views"], ui_slots: [{ slot: "workspace.nav", isolation: tier }], views: [{ id: "chart" }] };
  return { manifest, enabled: active, requires_trust: !active, status: active ? "active" : "disabled", trust_level: "local",
    config: {}, actions: {}, actions_without_config: [], missing: [], fingerprint: "a".repeat(64),
    views: [{ id: "chart", enabled: true, ready: true, title: "项目图表" }],
    workspace_nav: active ? [{ id: "view", label: id, plugin_id: id, route_hash: "#" + id, isolation: tier,
      entry: "ui/workbench.js", style: "ui/workbench.css", fingerprint: "a".repeat(64) }] : [] };
};
const sandbox = makePlugin("sample", "sandbox_iframe");
const trusted = makePlugin("compatible", "trusted_esm");
const trustSandbox = makePlugin("trust-sandbox", "sandbox_iframe");
const trustTrusted = makePlugin("trust-same-origin", "trusted_esm");
const section = { plugin_id: "sample", section_id: "board", title: "项目简报", deep_link: "#sample/room?tab=gate", ask_prompt: "解读" };
const briefing = { id: 1, content: "", reply: "", created_at: day, system_record: true, morning_briefing: {
  date: day, sections: [{ kind: "plugin_sections", items: [section, { ...section, section_id: "bad", title: "无效直达", deep_link: "#compatible/room" }] }],
} };
const stats = { messages: [briefing], models: {}, model: "test", settings: {} };

const sandboxSource = `export function createWorkbench(bridge, root, routeHash) {
  const heading = document.createElement('h2');
  heading.textContent = '沙箱样板 ' + routeHash;
  const detail = document.createElement('output');
  detail.id = 'detail';
  const write = value => detail.textContent = value;
  const action = (name, run) => {
    const button = document.createElement('button');
    button.textContent = name;
    button.onclick = () => Promise.resolve(run()).catch(e => write(e.message));
    root.append(button);
  };
  root.append(heading, detail);
  root.dataset.hash = bridge.nav.getHash();
  bridge.nav.subscribe(hash => root.dataset.hash = hash);
  bridge.theme.subscribe(theme => {
    root.dataset.themeEvents = theme.theme;
    root.dataset.chart2 = theme.tokens['--neko-chart-2'];
  });
  bridge.events.subscribe(event => {
    if (event.type === 'plugin_event') root.dataset.lastPluginEvent = event.event;
    else if (event.type !== 'sync') root.dataset.otherEvent = event.type;
  });
  action('隔离自检', async () => {
    const allowed = [];
    try { void parent.document.body; allowed.push('parent'); } catch {}
    try { void localStorage.length; allowed.push('storage'); } catch {}
    try { await fetch('NETWORK_PROBE'); allowed.push('fetch'); } catch {}
    const inline = document.createElement('script');
    inline.textContent = 'window.inlineScriptRan = true';
    document.body.append(inline);
    if (window.inlineScriptRan) allowed.push('inline');
    const url = URL.createObjectURL(new Blob(['self.postMessage("bad")'], {type: 'text/javascript'}));
    try {
      const worker = new Worker(url);
      if (await new Promise(resolve => { worker.onmessage = () => resolve(true); worker.onerror = () => resolve(false); setTimeout(() => resolve(false), 200); })) allowed.push('worker');
      worker.terminate();
    } catch {} finally { URL.revokeObjectURL(url); }
    write(JSON.stringify({origin: self.origin, allowed, marker: '</script>'}));
  });
  action('桥接往返', async () => {
    await bridge.storage.set('sample', 'state');
    const response = await bridge.api.fetch('value', {headers: {Authorization: 'not-host'}});
    const text = await response.text();
    let chunks = '';
    const stream = await bridge.api.stream('chunks', undefined, value => { chunks += new TextDecoder().decode(value); });
    let denied = false;
    try { await bridge.api.fetch('plugins/compatible/api/value'); } catch { denied = true; }
    await bridge.nav.setHash('#sample/room?tab=other');
    await bridge.ui.toast('样板已保存', 'ok');
    await bridge.ui.toast('重复提示');
    write(JSON.stringify([await bridge.storage.get('sample'), text, response.headers.get('x-neko-auth'), denied, stream.status, chunks]));
  });
  action('打开看板', () => bridge.ui.openView('chart'));
  action('问 Neko', () => bridge.chat.compose({text: '请帮我解读这条门禁', quote: {label: '门禁 3', summary: '等待项目确认', deep_link: '#sample/room?tab=gate'}}));
  action('开始慢请求', () => bridge.api.fetch('slow'));
  action('撤销鉴权', () => bridge.api.fetch('expired'));
}`;

async function mock(page) {
  const sent = [], enables = [];
  const bundle = process.env.NEKO_DEV_PROJECTS_BUNDLE;
  let probe = 0;
  let startSlow;
  let finishSlow;
  const slow = new Promise(resolve => { startSlow = resolve; });

  await page.addInitScript(() => {
    if (window !== window.top) return;
    localStorage.setItem("agentToken", "bridge-browser-test");
    localStorage.theme = "light";
    const original = window.fetch;
    window.fetch = (url, init) => {
      if (String(url).endsWith("/slow")) init.signal.addEventListener("abort", () => {
        document.documentElement.dataset.slowAborted = "yes";
        document.documentElement.dataset.framePresentOnAbort = String(!!document.querySelector(".sandbox-workbench-frame"));
      }, { once: true });
      return original(url, init);
    };
  });
  await page.route("**/network-probe", route => { probe++; return route.fulfill({ body: "not allowed" }); });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (pathname === "/api/events" || pathname.endsWith("/api/chunks")) return route.continue();
    if (bundle && pathname.startsWith("/api/plugins/neko-plugin-dev-projects/")) {
      if (pathname.endsWith("/ui/ui/workbench.js")) return route.fulfill({ contentType: "application/javascript", body: await readFile(bundle + "/ui/workbench.js", "utf8") });
      if (pathname.endsWith("/ui/ui/workbench.css")) return route.fulfill({ contentType: "text/css", body: await readFile(bundle + "/ui/workbench.css", "utf8") });
      if (pathname.endsWith("/api/projects")) return route.fulfill({ json: { items: [] } });
    }
    if (pathname === "/api/plugins/sample/ui/ui/workbench.js") {
      assert.equal(searchParams.get("fingerprint"), sandbox.fingerprint);
      return route.fulfill({ contentType: "text/javascript", body: sandboxSource.replace("NETWORK_PROBE", base + "/network-probe") });
    }
    if (pathname === "/api/plugins/compatible/ui/ui/workbench.js") return route.fulfill({ contentType: "text/javascript", body:
      `export default sdk => props => sdk.React.createElement('button', {onClick: async event => {
        const button = event.currentTarget;
        button.textContent = props.bridge.bridgeVersion + ':' + await (await props.api('plugins/compatible/api/value')).text();
      }}, '旧工作台');` });
    if (pathname.endsWith("/ui/ui/workbench.css")) return route.fulfill({ contentType: "text/css", body: "h2{padding:8px}" });
    if (pathname.endsWith("/api/value")) {
      assert.equal(request.headers().authorization, "Bearer bridge-browser-test");
      assert.ok(request.headers()["x-neko-client-id"]);
      return route.fulfill({ body: "proxied", headers: { "X-Neko-Auth": "not relayed" } });
    }
    if (pathname.endsWith("/api/slow")) {
      await new Promise(resolve => { finishSlow = resolve; startSlow(); });
      return route.abort().catch(() => {});
    }
    if (pathname.endsWith("/api/expired")) return route.fulfill({ status: 401, headers: { "X-Neko-Auth": "invalid_token" } });
    if (pathname === "/api/plugins/sample/views/chart/render") return route.fulfill({ json: { view: {
      plugin_id: "sample", view_id: "chart", title: "项目图表", mode: "declarative", spec: { blocks: [] },
    } } });
    if (pathname.endsWith("/enable")) {
      enables.push([pathname, request.postDataJSON()]);
      const item = pathname.includes("trust-sandbox") ? trustSandbox : trustTrusted;
      return route.fulfill({ json: { ...item, enabled: true, requires_trust: false } });
    }
    if (pathname === "/api/chat/send") {
      sent.push(request.postDataJSON());
      return route.fulfill({ json: { turn: { id: 2, created_at: day, content: sent.at(-1).text, reply: "收到" } } });
    }
    const packages = [activeSandbox ? sandbox : { ...sandbox, enabled: false, status: "disabled", workspace_nav: [] }, trusted, trustSandbox, trustTrusted];
    if (bundle) {
      const project = makePlugin("neko-plugin-dev-projects", "trusted_esm");
      project.manifest.schema_version = "1.0";
      project.manifest.ui_slots = [];
      project.workspace_nav[0].route_hash = "#projects";
      delete project.workspace_nav[0].isolation;
      packages.push(project);
    }
    const data = { "/api/messages": stats, "/api/chat/stats": stats, "/api/plugins": { items: packages, available: [] },
      "/api/spaces": [], "/api/tasks": [], "/api/subtasks": { items: [], cursor: 0, routes: {} }, "/api/briefing": { cards: [] } };
    return route.fulfill({ json: data[pathname] ?? { items: [] } });
  });
  return { sent, enables, slow, finishSlow: () => finishSlow?.(), probe: () => probe };
}

for (const [browserType, width] of [[chromium, 1280], [webkit, 390]]) {
  test(`${browserType.name()} ${width}px: opaque sandbox, theme/RPC, manual composer, deep link and 401 teardown`, { timeout: 45_000 }, async t => {
    t.after(() => { activeSandbox = true; });
    const browser = await browserType.launch();
    t.after(() => browser.close());
    const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch: width === 390, serviceWorkers: "block", reducedMotion: "reduce" });
    page.setDefaultTimeout(7500);
    const api = await mock(page);
    t.after(() => api.finishSlow());
    await page.goto(base);
    const editor = page.getByRole("textbox", { name: "消息" });
    await editor.fill("不要覆盖我的草稿");
    const links = page.getByRole("button", { name: "进入工作台" });
    await links.first().waitFor();
    assert.equal(await links.count(), 1);
    if (width === 390) assert.ok((await links.first().boundingBox()).height >= 44);
    await links.first().click();
    await page.waitForURL(/#sample\/room\?tab=gate$/);
    const frame = page.frameLocator(".sandbox-workbench-frame");
    await frame.getByRole("heading", { name: "沙箱样板 #sample" }).waitFor();
    assert.equal(await page.locator(".sandbox-workbench-frame").getAttribute("sandbox"), "allow-scripts allow-forms allow-downloads");
    assert.equal(await frame.locator("#workbench").getAttribute("data-hash"), "#sample/room?tab=gate");
    events({ type: "plugin_event", plugin_id: "other", event: "hidden", payload: {} });
    events({ type: "chat_delta", delta: "private" });
    events({ type: "plugin_event", plugin_id: "sample", event: "own", payload: {} });
    await frame.locator('[data-last-plugin-event="own"]').waitFor();
    assert.equal(await frame.locator("#workbench").getAttribute("data-other-event"), null);
    assert.equal(await frame.locator("html").evaluate(el => getComputedStyle(el).getPropertyValue("--domain-work-bg").trim()), "#ebf1f6");
    assert.equal(await frame.locator("html").evaluate(el => getComputedStyle(el).getPropertyValue("--bg-surface").trim()),
      await page.locator("html").evaluate(el => getComputedStyle(el).getPropertyValue("--bg-surface").trim()));
    await page.evaluate(() => document.documentElement.dataset.resolvedTheme = "dark");
    await frame.locator('[data-theme-events="dark"]').waitFor();
    assert.equal(await frame.locator("html").evaluate(el => getComputedStyle(el).getPropertyValue("--domain-work-bg").trim()), "#243447");
    await page.addStyleTag({ content: ':root[data-palette][data-resolved-theme] { --domain-work: #123456; }' });
    await page.evaluate(() => { document.documentElement.dataset.themeRevision = "100"; });
    await frame.locator('[data-chart2="#123456"]').waitFor();
    assert.equal(await frame.locator("html").evaluate(el => getComputedStyle(el).getPropertyValue("--neko-chart-2").trim()), "#123456");
    await frame.getByRole("button", { name: "隔离自检" }).click();
    await frame.locator('#detail').filter({ hasText: /"origin":"null","allowed":\[\]/ }).waitFor();
    assert.equal(api.probe(), 0);
    await frame.getByRole("button", { name: "桥接往返" }).click();
    await frame.locator('#detail').filter({ hasText: /state.*proxied.*null.*true.*200.*second/ }).waitFor();
    await page.getByRole("status").getByText("样板已保存").waitFor();
    assert.equal(await page.getByText("重复提示").count(), 0);
    await page.waitForURL(/#sample\/room\?tab=other$/);
    await frame.getByRole("button", { name: "打开看板" }).click();
    await page.getByRole("dialog", { name: "项目图表" }).getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();
    await frame.getByRole("button", { name: "问 Neko" }).click();
    await page.getByText("已保留你未发送的内容，不会自动覆盖。").waitFor();
    assert.equal(await editor.inputValue(), "不要覆盖我的草稿");
    assert.deepEqual(api.sent, []);
    await page.getByRole("button", { name: "仅附加引用" }).click();
    await page.getByText("门禁 3", { exact: true }).waitFor();
    assert.equal(await editor.inputValue(), "不要覆盖我的草稿");
    assert.deepEqual(api.sent, []);
    if (width === 390) assert.ok((await page.getByRole("button", { name: "取消插件引用" }).boundingBox()).height >= 44);
    await page.getByRole("button", { name: "返回工作台" }).click();
    await page.waitForURL(/#sample\/room\?tab=gate$/);
    await frame.getByRole("button", { name: "问 Neko" }).click();
    await page.getByRole("button", { name: "替换草稿" }).click();
    assert.equal(await editor.inputValue(), "请帮我解读这条门禁");
    assert.deepEqual(api.sent, []);
    const send = page.waitForResponse(res => res.url().endsWith("/api/chat/send"));
    await page.getByRole("button", { name: "发送", exact: true }).click();
    await send;
    assert.equal(api.sent[0]?.text, "［sample · 门禁 3］ 等待项目确认\n\n请帮我解读这条门禁");
    await page.goto(base + "/#compatible");
    await page.getByRole("button", { name: "旧工作台" }).click();
    await page.getByRole("button", { name: "1.0:proxied" }).waitFor();
    await page.goto(base + "/#sample");
    await frame.getByRole("heading").waitFor();
    const oldFrame = await page.locator(".sandbox-workbench-frame").elementHandle();
    events({ type: "plugins", id: "sample" });
    await page.waitForFunction(node => !node.isConnected, oldFrame);
    await frame.getByRole("heading").waitFor();
    activeSandbox = false;
    events({ type: "plugins", id: "sample" });
    await page.locator(".sandbox-workbench-frame").waitFor({ state: "detached" });
    await page.waitForURL(base + "/");
    activeSandbox = true;
    events({ type: "plugins", id: "sample" });
    await page.getByRole("button", { name: "进入工作台" }).waitFor();
    await page.goto(base + "/#sample");
    await frame.getByRole("button", { name: "开始慢请求" }).click();
    await api.slow;
    await frame.getByRole("button", { name: "撤销鉴权" }).click();
    await page.locator(".sandbox-workbench-frame").waitFor({ state: "detached" });
    await page.locator('html[data-slow-aborted="yes"]').waitFor({ state: "attached" });
    assert.equal(await page.evaluate(() => localStorage.getItem("agentToken")), null);
    assert.equal(await page.locator("html").getAttribute("data-frame-present-on-abort"), "false");
    api.finishSlow();
  });
}

test("Trust confirmation distinguishes a sandbox from same-origin opt-in on a 390px Tide sheet", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, serviceWorkers: "block", reducedMotion: "reduce" });
  page.setDefaultTimeout(7500);
  const api = await mock(page);
  for (const [item, tier, buttonLabel] of [[trustSandbox, "sandbox_iframe", "信任并启用"], [trustTrusted, "trusted_esm", "确认风险并启用"]]) {
    await page.goto(base + `/#plugins/${item.manifest.id}`);
    const toggle = page.getByRole("switch", { name: `启用 ${item.manifest.name}` });
    assert.equal(await toggle.getAttribute("data-neko-protected"), "plugin-controls");
    await toggle.click();
    const dialog = page.getByRole("dialog", { name: `启用「${item.manifest.id}」` });
    const details = dialog.getByText("核对来源", { exact: true });
    const rawTier = dialog.getByText(tier, { exact: true });
    assert.equal(await rawTier.isVisible(), false);
    await details.click();
    await dialog.getByText(tier === "trusted_esm" ? /共享访问权限/ : /页面运行方式：独立运行/).waitFor();
    assert.equal(await rawTier.count(), 0);
    await details.click();
    assert.equal(await dialog.getAttribute("data-neko-protected"), "plugin-trust-dialog");
    const confirm = dialog.getByRole("button", { name: buttonLabel, exact: true });
    const box = await confirm.boundingBox();
    assert.ok(box.height >= 44 && box.x + box.width <= 390);
    if (tier === "trusted_esm") {
      assert.equal(await confirm.isEnabled(), false);
      await dialog.getByRole("checkbox").check();
    } else assert.equal(await dialog.getByRole("checkbox").count(), 0);
    const request = page.waitForRequest(req => req.url().endsWith("/enable"));
    await confirm.click();
    await request;
    await dialog.waitFor({ state: "detached" });
    await page.locator('button[role="switch"]:enabled').filter({ visible: true })
      .and(toggle).waitFor();
  }
  assert.deepEqual(api.enables.map(([, body]) => body.fingerprint), [trustSandbox.fingerprint, trustTrusted.fingerprint]);
});


test("unchanged dev-projects package mounts on legacy ESM props and reads its scoped project list",
  { skip: !process.env.NEKO_DEV_PROJECTS_BUNDLE }, async t => {
    const browser = await chromium.launch();
    t.after(() => browser.close());
    const page = await browser.newPage({ serviceWorkers: "block" });
    await mock(page);
    const loaded = page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/neko-plugin-dev-projects/api/projects"));
    await page.goto(base + "/#projects");
    assert.equal((await loaded).status(), 200);
    await page.getByRole("heading", { name: "还没有进行中的项目" }).waitFor();
    assert.equal(await page.locator(".sandbox-workbench-frame").count(), 0);
  });

test("language changes reach an already mounted workbench without replacing its document", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ serviceWorkers: "block" });
  page.setDefaultTimeout(8000);
  activeSandbox = true;
  await mock(page);
  await page.goto(base + "/#sample");
  const frame = page.frameLocator(".sandbox-workbench-frame");
  await frame.locator("#detail").waitFor({ state: "attached" });
  const composeError = () => frame.locator("html").evaluate(async () => {
    Object.defineProperty(navigator, "userActivation", { configurable: true, value: { isActive: false } });
    try { return await window.nekoBridge.chat.compose({ text: "draft" }).catch(error => error.message); }
    finally { delete navigator.userActivation; }
  });
  assert.equal(await composeError(), "请从工作台交互发起草稿");
  assert.equal(await frame.locator("html").evaluate(el => {
    window.nekoBridge.locale.subscribe(value => el.dataset.received = value);
    return window.nekoBridge.locale.get();
  }), "zh-CN");
  await page.route("**/api/runtime/usage", r => r.fulfill({ json: [] }));
  await page.route("**/api/messages", r => r.fulfill({ json: { ...stats, usage: {} } }));
  await page.locator(".sidebar-settings").click();
  await page.locator("#settings-languages > summary").click();
  await page.route("**/api/settings", r => r.fulfill({ json: { ui_locale: "en", reply_language: "zh-CN" } }));
  await page.locator(".language-picker fieldset").first().getByText("English").click();
  await frame.locator('html[lang="en"][data-received="en"]').waitFor({ state: "attached" });
  assert.equal(await frame.locator("html").evaluate(() => window.nekoBridge.locale.get()), "en");
  assert.equal(await composeError(), "Start a draft from the workspace");
});
