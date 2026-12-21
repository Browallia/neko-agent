import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";
import { createServer } from "vite";

let server, url;
before(async () => {
  server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  url = "http://127.0.0.1:" + server.httpServer.address().port;
});
after(async () => server?.close());

const space = { slug: "work", name: "工作", page_count: 2, archived: 0 };
const mainPage = {
  id: 39, slug: "architecture", title: "架构决策", space_slug: "work", pinned: 1,
  updated_at: "2026-12-22", summary: "迭代记录", entities: ["架构"],
  conclusions: "### 架构概览\n\n参照 [[work/spec|底层规范]]。\n\n> [!tip] 提示\n> 请查阅来源。\n\n#### H4 细节\n\n" + "长文内容。\n\n".repeat(45),
  sources: [{ label: "原始讨论", message_id: 12 }],
  timeline: [{ at: "2026-12-21", kind: "auto_append", delta: "设计已补齐" }],
  links: [{ id: 40, title: "底层规范", relation_label: "依赖" }], backlinks: [],
};
const other = { ...mainPage, id: 40, slug: "spec", title: "底层规范", summary: "来源说明",
  conclusions: "### 规范正文", pinned: 0, links: [], backlinks: [{ id: 39, title: "架构决策" }] };

async function setup(browser, width, height, touch = false) {
  const page = await browser.newPage({ viewport: { width, height }, hasTouch: touch, deviceScaleFactor: touch ? 2 : 1 });
  page.setDefaultTimeout(8500);
  const requests = [];
  const errors = [];
  let records = new Map([[39, mainPage], [40, other]]);
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url());
    const method = route.request().method();
    requests.push([method, path.pathname, path.search]);
    const ok = (json) => route.fulfill({ json });
    if (path.pathname === "/api/wiki/graph") return ok({
      nodes: [...records.values()].map((node) => ({ ...node, degree: 1, space_name: "工作" })),
      edges: records.has(40) ? [{ source: 39, target: 40, kind: "wikilink", relation: "depends_on", relation_label: "依赖" }] : [],
      spaces: [{ slug: "work", name: "工作", count: records.size }],
    });
    if (path.pathname === "/api/wiki") return ok(path.searchParams.get("q") === "全文命中" ? [{ ...other, _via_link: true }] : [...records.values()]);
    if (path.pathname === "/api/wiki/lint") return ok({ issues: [{ code: "broken_link", wiki_page_id: 39, text: "失效链接" }] });
    if (path.pathname === "/api/wiki/snapshots") return ok({ snapshots: [{ sha: "a1b2c3d", date: "2026-12-21", message: "保存快照" }] });
    if (path.pathname === "/api/wiki/rollback") {
      assert.deepEqual(route.request().postDataJSON(), { sha: "a1b2c3d" });
      records = new Map([[39, mainPage], [40, other]]);
      return ok({ pages: records.size });
    }
    if (path.pathname === "/api/wiki/compile") {
      const body = route.request().postDataJSON();
      const created = { ...other, id: 41, ...body, slug: "created" };
      records.set(41, created);
      return ok(created);
    }
    const id = Number(/^\/api\/wiki\/(\d+)$/.exec(path.pathname)?.[1]);
    if (id) {
      if (method === "PUT") records.set(id, { ...records.get(id), ...route.request().postDataJSON(), edit_lock: "manual_body" });
      if (method === "DELETE") { records.delete(id); return ok({ deleted: id }); }
      if (records.has(id)) return ok(records.get(id));
      return route.fulfill({ status: 404, json: { detail: "Wiki 页面不存在" } });
    }
    if (path.pathname === "/api/spaces") return ok([space]);
    if (path.pathname === "/api/messages") return ok({ messages: [], models: {} });
    if (path.pathname === "/api/messages/12") return ok({ id: 12, content: "原对话内容", reply: "", domain: "work" });
    if (path.pathname === "/api/chat/stats") return ok({ models: {}, model: "test" });
    if (path.pathname === "/api/briefing") return ok({ cards: [] });
    if (path.pathname === "/api/tasks") return ok([]);
    if (path.pathname === "/api/plugins") return ok({ items: [], available: [] });
    if (path.pathname === "/api/events") return route.fulfill({ body: "", contentType: "text/event-stream" });
    return route.fulfill({ status: 404, json: {} });
  });
  await page.addInitScript(() => {
    localStorage.setItem("agentToken", "browser-test");
    window.resizeKeyboardViewport = (height) => {
      Object.defineProperty(window.visualViewport, "height", { configurable: true, value: height });
      window.visualViewport.dispatchEvent(new Event("resize"));
    };
    const arc = CanvasRenderingContext2D.prototype.arc;
    const clear = CanvasRenderingContext2D.prototype.clearRect;
    CanvasRenderingContext2D.prototype.clearRect = function (...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) window.wikiPoints = [];
      return clear.apply(this, args);
    };
    CanvasRenderingContext2D.prototype.arc = function (x, y, ...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) window.wikiPoints?.push({ x, y });
      return arc.call(this, x, y, ...args);
    };
  });
  const heading = (name) => page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
  return { page, requests, errors, heading };
}

test("desktop Wiki visits, edits, searches, creates, deletes and rolls back through the real app", async () => {
  const browser = await chromium.launch();
  try {
    const { page, requests, errors, heading } = await setup(browser, 1440, 900);
    const loaded = [];
    page.on("request", (request) => loaded.push(new URL(request.url()).pathname));
    await page.goto(url);
    await page.getByRole("button", { name: "知识库", exact: true }).waitFor();
    assert.ok(!loaded.some((name) => name.includes("/components/wiki/")));
    await page.getByRole("button", { name: "知识库", exact: true }).click();
    await heading("架构决策");
    assert.equal(await page.locator(".wiki-sidebar").evaluate((el) => Math.round(el.getBoundingClientRect().width)), 260);
    assert.equal(await page.locator(".wiki-inspector").evaluate((el) => Math.round(el.getBoundingClientRect().width)), 300);
    await page.getByRole("button", { name: "H4 细节", exact: true }).click();
    await page.waitForFunction(() => document.querySelector(".wiki-toc [aria-current=location]")?.textContent === "H4 细节");
    const link = page.locator(".wiki-wikilink").getByText("底层规范", { exact: true });
    await link.hover();
    await page.getByRole("tooltip").getByText("来源说明").waitFor();
    await link.click();
    await heading("底层规范");
    assert.match(page.url(), /#wiki\/page\/40$/);
    await page.goBack();
    await heading("架构决策");
    await page.locator(".wiki-inspector").getByRole("button", { name: /原对话 #12/ }).click();
    await page.goBack();
    await heading("架构决策");

    await page.setViewportSize({ width: 1024, height: 768 });
    assert.equal(await page.locator(".wiki-inspector").isVisible(), false);
    await page.getByRole("button", { name: "关联与大纲" }).click();
    await page.getByRole("dialog", { name: "关联与大纲" }).getByText("出链 · 1").waitFor();
    await page.keyboard.press("Escape");

    await page.locator(".wiki-page-actions").getByRole("button", { name: "编辑" }).click();
    const editor = page.getByRole("textbox", { name: "Markdown 正文" });
    await editor.waitFor();
    await editor.press("Control+Home");
    await editor.pressSequentially("[[spec");
    await page.getByRole("option", { name: /底层规范/ }).click();
    assert.match(await editor.textContent(), /\[\[work\/spec\|底层规范\]\]/);
    await editor.press("Control+z");
    assert.ok(loaded.some((name) => name.endsWith("/wiki-editor.tsx")));
    const title = page.getByRole("textbox", { name: "专页标题" });
    await title.fill("已修订架构");
    page.once("dialog", (dialog) => dialog.dismiss());
    await page.goBack();
    await page.waitForURL("**/#wiki/page/39?edit=1");
    assert.equal(await title.inputValue(), "已修订架构");
    await page.getByRole("button", { name: "保存", exact: true }).click();
    await heading("已修订架构");
    assert.equal(requests.filter(([method]) => method === "PUT").length, 1);

    const search = page.getByRole("searchbox", { name: "搜索 Wiki" });
    await search.fill("全文命中");
    await page.getByText("关联扩展", { exact: true }).waitFor();
    assert.equal(requests.filter(([method, path, query]) => method === "GET" && path === "/api/wiki" && query).length, 1);
    await search.clear();
    await page.getByRole("button", { name: "新建专页" }).click();
    const create = page.getByRole("dialog", { name: "新建专页" });
    await create.getByRole("textbox", { name: "标题" }).fill("独立专页");
    await create.getByRole("textbox", { name: "初始正文" }).fill("独立专页的正文");
    await create.getByRole("button", { name: "创建专页" }).click();
    await heading("独立专页");
    await page.locator(".wiki-page-actions").getByRole("button", { name: "删除" }).click();
    await page.getByRole("button", { name: "确认删除" }).click();
    await page.waitForURL("**/#wiki");

    await page.locator(".wiki-directory").getByRole("button", { name: "快照历史" }).click();
    await page.getByRole("button", { name: "回滚到此版本" }).click();
    assert.equal(requests.some(([, path]) => path.endsWith("/rollback")), false);
    await page.getByRole("button", { name: "确认回滚整个知识库" }).click();
    await heading("架构决策");
    await page.getByRole("button", { name: "在图谱中定位 ↗" }).click();
    const canvas = page.locator(".wiki-graph-canvas");
    await canvas.waitFor();
    await page.getByRole("complementary", { name: "图谱节点预览" }).getByText("底层规范").waitFor();
    await page.getByRole("button", { name: "放大" }).click();
    await page.getByRole("button", { name: "底层规范", exact: false }).last().click();
    await page.getByRole("button", { name: "打开专页 →" }).click();
    await heading("底层规范");
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

for (const type of [chromium, webkit]) {
  test(`${type.name()} Wiki reader, sheets and editing above the mobile visual viewport`, async () => {
    for (const [width, height] of [[390, 844], [320, 568]]) {
      const browser = await type.launch();
      try {
        const { page, heading, errors } = await setup(browser, width, height, true);
        await page.goto(url + "/#wiki");
        await page.getByRole("searchbox", { name: "搜索 Wiki" }).waitFor();
        assert.equal(await page.getByRole("searchbox", { name: "搜索 Wiki" }).evaluate((el) => getComputedStyle(el).fontSize), "16px");
        await page.locator(".wiki-tree").getByRole("button", { name: /架构决策/ }).tap();
        await heading("架构决策");
        assert.equal(await page.locator(".wiki-main").evaluate((el) => el.scrollWidth), width);
        assert.ok(await page.locator(".wiki-bottom button").first().evaluate((el) => el.getBoundingClientRect().height) >= 44);
        await page.getByRole("button", { name: "预览 底层规范" }).tap();
        await page.getByRole("dialog", { name: "底层规范" }).getByText("来源说明").waitFor();
        await page.getByRole("button", { name: "关闭", exact: true }).tap();
        await page.locator(".wiki-wikilink").tap();
        await heading("底层规范");
        await page.goBack();
        await heading("架构决策");
        await page.locator(".wiki-bottom").getByRole("button", { name: "大纲与关联" }).tap();
        await page.getByRole("dialog", { name: "关联与大纲" }).getByRole("button", { name: "H4 细节" }).tap();
        await page.locator(".wiki-bottom").getByRole("button", { name: "编辑" }).tap();
        const editor = page.getByRole("textbox", { name: "Markdown 正文" });
        await editor.focus();
        await page.evaluate(() => window.resizeKeyboardViewport(310));
        await page.waitForFunction(() => document.documentElement.classList.contains("is-keyboard-open"));
        const toolbar = await page.locator(".wiki-edit-tools").boundingBox();
        assert.ok(toolbar.y >= 0 && toolbar.y + toolbar.height <= 311, JSON.stringify(toolbar));
        await editor.press("End");
        await editor.pressSequentially(" update");
        assert.match(await editor.textContent(), /update/);
        assert.deepEqual(errors, []);
      } finally { await browser.close(); }
    }
  });
}

test("Chromium touch graph pans, pinches, long-drags and opens the tapped node", async () => {
  const browser = await chromium.launch();
  try {
    const { page, errors } = await setup(browser, 390, 844, true);
    await page.goto(url + "/#wiki/page/39");
    const session = await page.context().newCDPSession(page);
    const touch = (type, ...touchPoints) => session.send("Input.dispatchTouchEvent", { type, touchPoints });
    const link = page.locator(".wiki-wikilink");
    await link.waitFor();
    const linkBox = await link.boundingBox();
    await touch("touchStart", { x: linkBox.x + linkBox.width / 2, y: linkBox.y + linkBox.height / 2, id: 0 });
    await page.getByRole("dialog", { name: "底层规范" }).waitFor();
    await touch("touchEnd");
    assert.match(page.url(), /#wiki\/page\/39$/);
    await page.getByRole("button", { name: "关闭", exact: true }).tap();
    await page.goto(url + "/#wiki/graph?space=work");
    const canvas = page.locator(".wiki-graph-canvas");
    await canvas.waitFor();
    await page.waitForFunction(() => window.wikiPoints?.length === 2);
    await page.waitForTimeout(1300);
    const bounds = await canvas.boundingBox();
    const points = () => page.evaluate(() => window.wikiPoints);
    const start = await points();
    assert.equal(await canvas.evaluate((el) => el.width), Math.round(bounds.width * 2));
    const toPage = (x, y, id) => ({ x: bounds.x + x, y: bounds.y + y, id });
    await touch("touchStart", toPage(10, 60, 0));
    await touch("touchMove", toPage(55, 60, 0));
    await touch("touchEnd");
    await page.waitForTimeout(220);
    const panned = await points();
    assert.ok(panned[0].x - start[0].x >= 40);
    await touch("touchStart", toPage(120, 180, 0), toPage(240, 180, 1));
    await touch("touchMove", toPage(90, 180, 0), toPage(270, 180, 1));
    await touch("touchEnd");
    await page.waitForTimeout(100);
    const zoomed = await points();
    const separation = ([a, b]) => Math.hypot(a.x - b.x, a.y - b.y);
    assert.ok(separation(zoomed) > separation(panned) * 1.3);
    await page.getByRole("button", { name: "自适应居中" }).tap();
    await page.waitForTimeout(320);
    const [node] = await points();
    await touch("touchStart", toPage(node.x, node.y, 0));
    await page.waitForTimeout(340);
    await touch("touchMove", toPage(node.x + 30, node.y + 45, 0));
    await page.waitForTimeout(170);
    const dragged = await points();
    assert.ok(dragged[0].y > node.y + 35);
    await touch("touchEnd");
    assert.equal(await page.getByRole("dialog").count(), 0);
    await page.waitForTimeout(1400);
    const [tap] = await points();
    await page.touchscreen.tap(bounds.x + tap.x, bounds.y + tap.y);
    const preview = page.getByRole("dialog");
    await preview.getByRole("button", { name: "打开专页 →" }).tap();
    await page.waitForURL(/#wiki\/page\/\d+$/);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
