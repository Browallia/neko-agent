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
  conclusions: "### 架构概览\n\n参照 [[work/spec|底层规范]]。往后补齐 [[work/follow-up|待建页]]。\n\n> [!tip] 提示\n> 请查阅来源。\n\n#### H4 细节\n\n" + "长文内容。\n\n".repeat(45),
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
  let nextDetail;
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
      if (method === "PUT" && records.has(id)) {
        const { expected, ...patch } = route.request().postDataJSON();
        const current = records.get(id);
        if (Object.entries(expected ?? {}).some(([key, value]) => (current[key] ?? "") !== value && current[key] !== patch[key])) {
          return route.fulfill({ status: 409, json: { detail: "本次修改的字段已被其他更新更改。" } });
        }
        records.set(id, { ...current, ...patch, edit_lock: "manual_body" });
      }
      if (method === "DELETE") { records.delete(id); return ok({ deleted: id }); }
      const record = records.get(id);
      if (id === 39 && method === "GET" && nextDetail) {
        const waiting = nextDetail;
        nextDetail = undefined;
        waiting.started();
        await waiting.release;
        return ok(record);
      }
      if (record) return ok(record);
      return route.fulfill({ status: 404, json: { detail: "Wiki 页面不存在" } });
    }
    if (path.pathname === "/api/spaces") return ok([space]);
    if (path.pathname === "/api/messages") return ok({ messages: [], models: {} });
    if (path.pathname === "/api/messages/12") return ok({ id: 12, content: "原对话内容", reply: "", domain: "work" });
    if (path.pathname === "/api/chat/stats") return ok({ models: {}, model: "test" });
    if (path.pathname === "/api/briefing") return ok({ cards: [] });
    if (path.pathname === "/api/echoes") return ok([{
      id: 1, space_slug: "work", status: "resolved", wiki_page_id: 40,
      due_date: "2026-12-21", decision_quote: "采用现有规范", actual_outcome: "已完成", reflection: "查阅规范",
    }]);
    if (path.pathname === "/api/tasks") return ok([]);
    if (path.pathname === "/api/plugins") return ok({ items: [], available: [] });
    return route.fulfill({ status: 404, json: {} });
  });
  await page.addInitScript((standalone) => {
    if (standalone) Object.defineProperty(navigator, "standalone", { value: true });
    localStorage.setItem("agentToken", "browser-test");
    const fetchApi = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(input, location.href).pathname !== "/api/events") return fetchApi(input, init);
      const stream = new ReadableStream({ start(controller) {
        window.emitWikiEvent = (type) => controller.enqueue(new TextEncoder().encode(
          "data: " + JSON.stringify({ type }) + "\n\n"));
        init.signal.addEventListener("abort", () => controller.close(), { once: true });
      } });
      return Promise.resolve(new Response(stream, { headers: { "Content-Type": "text/event-stream" } }));
    };
    window.resizeKeyboardViewport = (height, offsetTop) => {
      Object.defineProperty(window.visualViewport, "height", { configurable: true, value: height });
      Object.defineProperty(window.visualViewport, "offsetTop", { configurable: true, value: offsetTop });
      window.visualViewport.dispatchEvent(new Event("resize"));
    };
    const arc = CanvasRenderingContext2D.prototype.arc;
    const clear = CanvasRenderingContext2D.prototype.clearRect;
    const fill = CanvasRenderingContext2D.prototype.fill;
    const fillText = CanvasRenderingContext2D.prototype.fillText;
    CanvasRenderingContext2D.prototype.fillText = function (...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) window.wikiLabelFont = this.font;
      return fillText.apply(this, args);
    };
    CanvasRenderingContext2D.prototype.fill = function (...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) window.wikiInks?.push(this.fillStyle);
      return fill.apply(this, args);
    };
    CanvasRenderingContext2D.prototype.clearRect = function (...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) {
        window.wikiPoints = [];
        window.wikiInks = [];
      }
      return clear.apply(this, args);
    };
    CanvasRenderingContext2D.prototype.arc = function (x, y, ...args) {
      if (this.canvas.matches(".wiki-graph-canvas")) window.wikiPoints?.push({ x, y, radius: args[0] });
      return arc.call(this, x, y, ...args);
    };
  }, touch);
  const heading = (name) => page.getByRole("heading", { level: 1, name, exact: true }).waitFor();
  const pauseDetail = () => {
    const started = Promise.withResolvers();
    const release = Promise.withResolvers();
    nextDetail = { started: started.resolve, release: release.promise };
    return { started: started.promise, release: release.resolve };
  };
  return { page, requests, errors, heading, pauseDetail,
    setRecord: (id, record) => record ? records.set(id, record) : records.delete(id) };
}

// Exercise actual Markdown tokens and the first visible content, not just list/code wrappers.
const headingFollowers = [
  ["p", "正文段落"],
  ["ul > li:first-child", "- **多形态入口适配**：列表首项\n- 列表第二项"],
  ["ol > li:first-child", "1. **多形态入口适配**：列表首项\n2. 列表第二项"],
  ["blockquote", "> 引用正文"],
  [".md-code > pre", "```text\n代码示例\n```"],
  [".md-table-wrap > table", "| 字段 | 说明 |\n| --- | --- |\n| 示例 | 内容 |"],
  ["hr", "---"],
];
const headingCases = [1, 2, 3, 4, 5, 6].flatMap(level => headingFollowers.map(([selector, markdown], i) => ({
  selector, level, title: `标题 ${level}.${i + 1} 多端设备在线统计与连接地址聚合适配示例`, markdown,
})));

for (const engine of [chromium, webkit]) {
  test(`Wiki Markdown headings leave room for rules and following blocks (${engine.name()})`, async () => {
    const browser = await engine.launch();
    try {
      for (const width of [1440, 390]) {
        const { page, heading, setRecord, errors } = await setup(browser, width, 844, width === 390);
        await page.emulateMedia({ reducedMotion: "reduce" });
        const conclusions = headingCases.map(({ level, title, markdown }) =>
          `---\n\n${"#".repeat(level)} ${title}\n\n${markdown}`).join("\n\n");
        setRecord(39, { ...mainPage, conclusions });
        await page.goto(url + "/#wiki/page/39");
        await heading("架构决策");
        for (const theme of ["light", "dark"]) {
          if (theme === "dark") await page.getByRole("button", { name: "切换日夜主题" }).click();
          await page.waitForFunction(theme => document.documentElement.dataset.theme === theme, theme);
          await page.evaluate(() => document.fonts.ready.then(() => undefined));
          const boxes = await page.locator(".wiki-prose .md > .md-h").evaluateAll((headings, cases) =>
            headings.map((heading, i) => {
              const before = heading.previousElementSibling;
              const block = heading.nextElementSibling;
              const selector = cases[i].selector;
              const after = block.matches(selector) ? block : block.querySelector(selector);
              const rect = heading.getBoundingClientRect();
              const range = document.createRange();
              range.selectNodeContents(heading);
              return {
                tag: heading.tagName, text: heading.textContent, beforeTag: before?.tagName,
                height: rect.height, textLines: range.getClientRects().length,
                lineHeight: parseFloat(getComputedStyle(heading).lineHeight),
                beforeGap: rect.top - before?.getBoundingClientRect().bottom,
                afterGap: after?.getBoundingClientRect().top - rect.bottom,
                blockGap: block.getBoundingClientRect().top - rect.bottom,
              };
            }), headingCases);
          assert.equal(boxes.length, headingCases.length);
          for (const [i, box] of boxes.entries()) {
            const { level, title, selector } = headingCases[i];
            const context = `${width}px ${theme} h${level} + ${selector}: ${JSON.stringify(box)}`;
            assert.equal(box.tag, `H${level}`, context);
            assert.equal(box.text, title, context);
            assert.equal(box.beforeTag, "HR", context);
            assert.ok(box.height >= box.lineHeight * box.textLines - 1, context);
            assert.ok(box.beforeGap >= 18 && box.beforeGap <= 28, context);
            assert.ok(box.blockGap >= 7 && box.blockGap <= 18, context);
            assert.ok(box.afterGap >= 7, context);
            if (selector.includes("li:first-child")) assert.ok(box.afterGap <= 18, context);
          }
        }
        assert.deepEqual(errors, []);
        await page.close();
      }
    } finally { await browser.close(); }
  });
}

test("Wiki hides the sidebar footer on the 56px rail and restores it in the drawer", async () => {
  const browser = await chromium.launch();
  try {
    const { page, heading } = await setup(browser, 1024, 768);
    await page.goto(url + "/#wiki/page/39");
    await heading("架构决策");
    const sidebar = page.locator(".shell > aside");
    const footer = sidebar.locator(".sidebar-footer");
    const devices = sidebar.locator(".sidebar-devices");
    const install = sidebar.locator(".pwa-install-button");
    assert.equal(await sidebar.isVisible(), false);
    await page.getByRole("button", { name: "打开主导航" }).click();
    await footer.waitFor();
    await install.waitFor();
    await page.getByRole("button", { name: "收起侧边栏" }).click();
    await sidebar.waitFor({ state: "hidden" });

    for (const width of [1023, 900, 840]) {
      await page.setViewportSize({ width, height: 768 });
      await page.waitForFunction(() => document.querySelector(".shell > aside").getBoundingClientRect().width === 56);
      assert.ok(await sidebar.isVisible());
      assert.equal((await sidebar.boundingBox()).x, 0);
      assert.equal(await footer.evaluate(el => getComputedStyle(el).display), "none", `${width}px footer`);
      assert.equal(await devices.isVisible(), false, `${width}px devices`);
      assert.equal(await install.isVisible(), false, `${width}px install`);
    }

    await page.setViewportSize({ width: 839, height: 768 });
    await page.getByRole("button", { name: "打开主导航" }).click();
    await devices.waitFor();
    assert.equal(await footer.isVisible(), true);
    assert.equal(await install.isVisible(), false);
  } finally { await browser.close(); }
});

test("desktop Wiki visits, edits, searches, creates, deletes and rolls back through the real app", async () => {
  const browser = await chromium.launch();
  try {
    const { page, requests, errors, heading } = await setup(browser, 1440, 900);
    const loaded = [];
    page.on("request", (request) => loaded.push(new URL(request.url()).pathname));
    await page.goto(url);
    await page.getByRole("button", { name: "Wiki", exact: true }).waitFor();
    assert.ok(!loaded.some((name) => name.includes("/components/wiki/")));
    await page.getByRole("button", { name: "Wiki", exact: true }).click();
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
    await page.getByRole("dialog", { name: "关联与大纲" }).getByRole("group", { name: "引用了 · 1" }).waitFor();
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
    await page.locator(".wiki-more summary").click();
    await page.locator(".wiki-page-actions").getByRole("button", { name: "删除" }).click();
    await page.getByRole("button", { name: "确认删除" }).click();
    await page.waitForURL("**/#wiki");

    await page.locator(".wiki-directory").getByRole("button", { name: "快照历史" }).click();
    await page.getByRole("button", { name: "回滚到此版本" }).click();
    assert.equal(requests.some(([, path]) => path.endsWith("/rollback")), false);
    await page.getByRole("button", { name: "确认回滚整个 Wiki" }).click();
    await heading("架构决策");
    await page.locator(".wiki-more summary").click();
    await page.getByRole("button", { name: "在图谱中定位 ↗" }).click();
    const canvas = page.locator(".wiki-graph-canvas");
    await canvas.waitFor();
    await page.getByRole("complementary", { name: "图谱节点预览" }).getByText("底层规范").waitFor();
    await page.waitForFunction(() => window.wikiInks?.includes("#236b64"));
    await page.getByRole("button", { name: "打开主导航" }).click();
    await page.locator(".sidebar-theme").click();
    await page.getByRole("button", { name: /琥珀暖纸 Hearth/ }).click();
    // Check the actual selected node ink, without a mode or route change that could remount the canvas.
    await page.waitForFunction(() => window.wikiInks?.includes("#9e4a1f"));
    const originalCanvas = await canvas.elementHandle();
    await page.addStyleTag({ content: ':root[data-palette][data-resolved-theme] { --font-sans: Georgia, serif; --accent-primary: #123456; }' });
    await page.evaluate(() => { document.documentElement.dataset.themeRevision = "100"; });
    await page.waitForFunction(() => window.wikiInks?.includes("#123456") && window.wikiLabelFont?.includes("Georgia"));
    assert.equal(await originalCanvas.evaluate(el => el === document.querySelector(".wiki-graph-canvas")), true);
    await page.keyboard.press("Escape");
    await page.locator(".theme-picker").waitFor({ state: "hidden" });
    await page.keyboard.press("Escape");
    await page.getByText("筛选", { exact: true }).click();
    const semantic = page.getByRole("checkbox", { name: "共现连线" });
    await semantic.uncheck();
    const graphSearch = page.getByRole("searchbox", { name: "查找图谱节点" });
    await graphSearch.fill("底层");
    await page.locator(".wiki-space-chips").getByRole("button", { name: /工作/ }).click();
    await page.waitForURL("**/#wiki/graph?space=work");
    assert.equal(await semantic.isChecked(), false);
    assert.equal(await graphSearch.inputValue(), "底层");
    await page.goBack();
    await page.waitForURL("**/#wiki/graph?focus=39");
    assert.equal(await semantic.isChecked(), false);
    assert.equal(await graphSearch.inputValue(), "底层");
    await page.getByRole("button", { name: "放大" }).click();
    await page.locator(".wiki-graph-preview").getByRole("button", { name: /底层规范/ }).click();
    await page.getByRole("button", { name: "打开专页 →" }).click();
    await heading("底层规范");
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test("dirty Wiki previews guard red links, main navigation and history while SSE preserves the edit session", async () => {
  const browser = await chromium.launch();
  try {
    const { page, requests, errors, heading, pauseDetail, setRecord } = await setup(browser, 1440, 900);
    await page.goto(url + "/#wiki/page/39?edit=1");
    const title = page.getByRole("textbox", { name: "专页标题" });
    await title.waitFor();
    const main = page.getByRole("button", { name: "返回主会话", exact: true });
    await main.click();
    await page.waitForURL(url + "/");
    await page.goBack();
    await title.fill("保留草稿");
    const reject = async (action) => {
      const prompt = page.waitForEvent("dialog");
      const result = action();
      const dialog = await prompt;
      assert.match(dialog.message(), /未保存/);
      await dialog.dismiss();
      await result;
      await page.waitForURL("**/#wiki/page/39?edit=1");
      assert.equal(await title.inputValue(), "保留草稿");
    };
    await reject(() => main.click());
    await reject(() => page.goForward());
    await page.getByRole("button", { name: "预览 Markdown" }).click();
    assert.equal(await page.locator(".wiki-edit-preview .wiki-page-meta span").first().textContent(), "工作");
    const redLink = page.getByRole("button", { name: "待建页" });
    await reject(() => redLink.click());
    assert.equal(await page.getByRole("dialog", { name: "新建专页" }).count(), 0);
    page.once("dialog", (dialog) => dialog.accept());
    await redLink.click();
    await page.getByRole("dialog", { name: "新建专页" }).getByRole("button", { name: "关闭" }).click();
    assert.equal(await title.inputValue(), "保留草稿");
    assert.equal(requests.filter(([, path]) => path.endsWith("/compile")).length, 0);

    const emit = (event) => page.evaluate((type) => window.emitWikiEvent(type), event);
    setRecord(39, { ...mainPage, title: "另一终端的标题" });
    await emit("wiki");
    await page.getByText(/后台已更新专页/).waitFor();
    assert.equal(await title.inputValue(), "保留草稿");
    const conflict = page.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === "/api/wiki/39");
    await page.getByRole("button", { name: "保存", exact: true }).click();
    assert.equal((await conflict).status(), 409);
    await page.getByRole("alert").filter({ hasText: "请求失败，请检查服务并重试" }).waitFor();
    assert.equal(await page.getByText("本次修改的字段已被其他更新更改。", { exact: true }).count(), 0);
    assert.equal(await title.inputValue(), "保留草稿");

    setRecord(39, undefined);
    await emit("briefing");
    await page.getByRole("alert").filter({ hasText: /无法同步专页.*草稿仍保留/ }).waitFor();
    assert.equal(await title.inputValue(), "保留草稿");

    setRecord(39, { ...mainPage, summary: "后台修订的摘要" });
    const delayed = pauseDetail();
    await emit("sync");
    await delayed.started;
    const detailGets = () => requests.filter(([method, path]) => method === "GET" && path === "/api/wiki/39").length;
    const beforeSave = detailGets();
    const catalogRefreshed = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/wiki/graph");
    await page.getByRole("button", { name: "保存", exact: true }).click();
    await heading("保留草稿");
    await catalogRefreshed;
    delayed.release();
    await page.locator(".wiki-summary").getByText("后台修订的摘要").waitFor();
    assert.equal(detailGets(), beforeSave);
    await page.locator(".wiki-page-actions").getByRole("button", { name: "编辑" }).click();
    await title.fill("确认放弃的草稿");
    await page.getByRole("button", { name: "预览 Markdown" }).click();
    page.once("dialog", (dialog) => dialog.accept());
    await redLink.click();
    const create = page.getByRole("dialog", { name: "新建专页" });
    assert.equal(await create.getByRole("textbox", { name: "标题" }).inputValue(), "follow-up");
    await create.getByRole("textbox", { name: "初始正文" }).fill("从预览红链创建。");
    await create.getByRole("button", { name: "创建专页" }).click();
    await heading("follow-up");
    await page.waitForURL("**/#wiki/page/41");
    await page.locator(".wiki-page-actions").getByRole("button", { name: "编辑" }).click();
    await title.fill("离开时丢弃的草稿");
    page.once("dialog", (dialog) => dialog.accept());
    await main.click();
    await page.waitForURL(url + "/");
    await page.locator(".wiki-workspace").waitFor({ state: "detached" });
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test("Dreaming decision review opens its page in the full-screen Wiki", async () => {
  const browser = await chromium.launch();
  try {
    const { page, heading } = await setup(browser, 1440, 900);
    await page.goto(url);
    await page.locator("aside nav").getByRole("button", { name: "Dreaming 记忆", exact: true }).click();
    const library = page.locator(".library");
    assert.deepEqual(await library.locator(".tabs button").allTextContents(), ["记忆", "决策复盘", "空间"]);
    await library.getByRole("button", { name: "决策复盘" }).click();
    await library.getByRole("button", { name: "查看 Wiki ↗" }).click();
    await page.waitForURL("**/#wiki/page/40");
    await heading("底层规范");
    assert.equal(await library.isVisible(), false);
  } finally { await browser.close(); }
});

test("WebKit keeps topic actions and long follow-ups aligned across all three surfaces", async () => {
  const browser = await webkit.launch();
  try {
    const { page, errors } = await setup(browser, 320, 700, true);
    const now = new Date().toISOString();
    const day = now.slice(0, 10);
    const active = {
      id: 7, topic_id: 7, space_slug: "work", space_name: "工作", space_label: "工作",
      title: "上线复盘", status: "active", summary: "", progress: "", conclusion: "", last_activity_at: now,
      next_actions: ["和供应商确认复审时间，并把评审发现、风险和提测安排写入交接记录".repeat(2), "通知复审参与者"],
      key_conclusions: [], todos: [], turns: [], subtasks: [],
    };
    const done = { ...active, id: 8, topic_id: 8, title: "已上线主题", status: "done", done: true };
    const responses = {
      "/api/messages": { messages: [{ id: 90, created_at: now, content: "", reply: "",
        morning_briefing: { date: day, sections: [{ kind: "topics", items: [active, done] }] } }], models: {} },
      "/api/dreams": [{ day, memory: "", report: {
        version: 2, day, headline: "每日摘要", stats: { active_topics: 1 },
        topics: [active], todos: [], insights: [], proposals: [],
      } }],
      "/api/schedules": [],
      "/api/skills": [],
      "/api/spaces/work/topics": { space_slug: "work", topics: [active, done], ungrouped_turns: [] },
    };
    await page.route(/\/api\/(messages|dreams|schedules|skills|spaces\/work\/topics)(\?|$)/, (route) =>
      route.fulfill({ json: responses[new URL(route.request().url()).pathname] }));
    async function checkControl(button) {
      await button.waitFor();
      const style = await button.evaluate((el) => {
        const css = getComputedStyle(el);
        return [css.fontSize, css.lineHeight, css.minHeight];
      });
      assert.deepEqual(style, ["12px", "15px", "32px"]);
    }
    async function checkActive(root, withFollowups = true) {
      for (const name of ["标记完成", "暂停"]) {
        await checkControl(root.getByRole("button", { name, exact: true }));
      }
      if (!withFollowups) return; // Summary lists deliberately do not hydrate follow-ups.
      const rows = await root.locator(".topic-followups li").evaluateAll((elements) => elements.map((el) => {
        const text = el.firstElementChild.getBoundingClientRect();
        const dismiss = el.lastElementChild.getBoundingClientRect();
        return [dismiss.left - text.right,
          (dismiss.top + dismiss.height / 2) - (text.top + text.height / 2),
          dismiss.width, dismiss.height, getComputedStyle(el).borderTopWidth];
      }));
      assert.equal(rows.length, 2);
      for (const [gap, centerOffset, width, height, border] of rows) {
        assert.ok(Math.abs(gap - 4) < 1 && Math.abs(centerOffset) < 1);
        assert.deepEqual([width, height, border], [32, 32, "0px"]);
      }
    }
    async function checkDone(root) {
      const restore = root.getByRole("button", { name: "恢复进行" });
      await checkControl(restore);
      const badge = await root.getByText("已完成", { exact: true }).boundingBox();
      const button = await restore.boundingBox();
      assert.ok(button.x >= badge.x + badge.width);
      assert.ok(Math.abs((button.y + button.height / 2) - (badge.y + badge.height / 2)) < 1);
    }
    await page.goto(url);
    const briefing = page.locator(".morning-briefing");
    await checkActive(briefing);
    await checkDone(briefing.locator(".topic-followup-actions").filter({ hasText: "已完成" }));
    await briefing.getByRole("button", { name: "查看完整 Dreaming" }).click();
    const dream = page.locator(".dream-report");
    // Sample the final layout, not WebKit's fractional coordinates during sheet entrance.
    await dream.evaluate(el => Promise.all(el.closest("dialog").getAnimations().map(animation => animation.finished)));
    await checkActive(dream);
    await dream.getByRole("button", { name: "进入空间" }).click();
    const topics = page.locator(".space-topics");
    await checkActive(topics, false);
    await checkDone(topics.locator(".topic-followup-actions").filter({ hasText: "已完成" }));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test("WebKit applies the saved PWA theme before the app loads", async () => {
  const browser = await webkit.launch();
  try {
    const cases = [
      ["dark", "light", "dark", "tide", "#181e25", "rgb(24, 30, 37)"],
      ["light", "dark", "light", "tide", "#fffefa", "rgb(255, 254, 250)"],
      ["system", "dark", "dark", "hearth", "#1c1816", "rgb(28, 24, 22)"],
      ["system", "light", "light", "hearth", "#faf6f0", "rgb(250, 246, 240)"],
      ["light", "dark", "light", "ink", "#f8f8f8", "rgb(248, 248, 248)"],
      ["dark", "light", "dark", "ink", "#121212", "rgb(18, 18, 18)"],
    ];
    for (const [saved, system, theme, palette, themeColor, background] of cases) {
      const page = await browser.newPage({ colorScheme: system });
      await page.route("**/src/main.tsx", (route) => route.abort());
      await page.addInitScript(([theme, palette]) => {
        localStorage.setItem("theme", theme);
        localStorage.setItem("palette", palette);
      }, [saved, palette]);
      await page.goto(url);
      assert.equal(await page.locator("html").getAttribute("data-theme"), saved);
      assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
      assert.equal(await page.locator("html").getAttribute("data-palette"), palette);
      assert.equal(await page.locator("html").evaluate((el) => getComputedStyle(el).backgroundColor), background);
      assert.equal(await page.locator('meta[name="theme-color"]').getAttribute("content"), themeColor);
      assert.equal(await page.locator('meta[name="apple-mobile-web-app-status-bar-style"]').getAttribute("content"), "black-translucent");
      assert.match(await page.locator('meta[name="viewport"]').getAttribute("content"), /viewport-fit=cover/);
      assert.equal(await page.locator("#root").innerHTML(), "");
      await page.close();
    }
  } finally { await browser.close(); }
});

test("WebKit standalone toolbars cover the inset and keep controls below it", async () => {
  const browser = await webkit.launch();
  try {
    const { page, errors } = await setup(browser, 390, 844, true);
    await page.emulateMedia({ colorScheme: "dark" });
    await page.addInitScript(() => localStorage.setItem("theme", "system"));
    const shell = page.locator(".shell");
    const header = page.locator(".workspace > header");
    const themeColor = page.locator('meta[name="theme-color"]');
    async function checkToolbar(toolbar, minimumHeight) {
      await toolbar.waitFor();
      const box = await toolbar.boundingBox();
      assert.equal(box.y, 0);
      assert.ok(box.height >= minimumHeight, JSON.stringify(box));
      const buttons = await toolbar.getByRole("button").evaluateAll((elements) =>
        elements.filter((el) => el.getClientRects().length).map((el) => el.getBoundingClientRect().top));
      assert.ok(buttons.length > 0 && buttons.every((top) => top >= 59), JSON.stringify(buttons));
    }
    await page.goto(url);
    await page.evaluate(() => document.documentElement.style.setProperty("--safe-area-top", "59px"));
    await checkToolbar(header, 111);
    assert.equal((await shell.boundingBox()).height, 844);
    assert.equal(await themeColor.getAttribute("content"), "#181e25");
    assert.equal(await page.locator("body").evaluate((el) => getComputedStyle(el).backgroundColor), "rgb(24, 30, 37)");
    await page.getByRole("button", { name: "打开侧边栏" }).click();
    const logo = page.locator("aside .logo");
    await checkToolbar(logo, 119);
    await page.emulateMedia({ colorScheme: "light" });
    await page.waitForFunction(() => document.querySelector('meta[name="theme-color"]')?.content === "#fffefa");
    assert.match(await logo.evaluate((el) => getComputedStyle(el).backgroundImage), /linear-gradient.*59px/);
    await page.getByRole("button", { name: "关闭导航", exact: true }).click({ position: { x: 380, y: 100 } });
    await page.goto(url + "/#plugins");
    await page.locator(".plugins-view").waitFor();
    await checkToolbar(header, 107);
    await page.goto(url + "/#wiki");
    const wiki = page.locator(".wiki-toolbar");
    await checkToolbar(wiki, 115);
    assert.match(await wiki.evaluate((el) => getComputedStyle(el).backgroundImage), /linear-gradient.*59px/);
    await page.setViewportSize({ width: 1100, height: 834 });
    await checkToolbar(wiki, 115);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

for (const type of [chromium, webkit]) {
  test(`${type.name()} Wiki sheet keeps its handle and drag styles through the 840px breakpoint`, async () => {
    const browser = await type.launch();
    try {
      const { page, heading } = await setup(browser, 768, 844, true);
      await page.goto(url + "/#wiki/page/39");
      await heading("架构决策");
      for (const width of [768, 839]) {
        await page.setViewportSize({ width, height: 844 });
        await page.locator(".wiki-bottom").getByRole("button", { name: "大纲与关联" }).tap();
        const dialog = page.getByRole("dialog", { name: "关联与大纲" });
        const handle = dialog.getByRole("button", { name: "关闭抽屉" });
        assert.deepEqual(await handle.evaluate((el) => {
          const { display, borderTopWidth, backgroundColor } = getComputedStyle(el);
          return { display, borderTopWidth, backgroundColor };
        }), { display: "flex", borderTopWidth: "0px", backgroundColor: "rgba(0, 0, 0, 0)" });
        assert.equal(await dialog.evaluate((el) => getComputedStyle(el).animationName), "tide-sheet");
        await dialog.evaluate((el) => Promise.all(el.getAnimations().map((animation) => animation.finished)));
        const { x, y, width: w, height: h } = await handle.boundingBox();
        await page.mouse.move(x + w / 2, y + h / 2);
        await page.mouse.down();
        await page.mouse.move(x + w / 2, y + h / 2 + 100, { steps: 5 });
        assert.equal(await dialog.getAttribute("data-sheet-motion"), "dragging");
        assert.equal(await dialog.evaluate((el) => getComputedStyle(el).userSelect), "none");
        await page.mouse.up();
        await dialog.waitFor({ state: "hidden" });
      }
      await page.setViewportSize({ width: 840, height: 844 });
      await page.locator(".wiki-toolbar").getByRole("button", { name: "关联与大纲" }).tap();
      assert.equal(await page.locator(".wiki-dialog .sheet-handle").isVisible(), false);
    } finally { await browser.close(); }
  });
}

for (const type of [chromium, webkit]) {
  test(`${type.name()} Wiki reader, sheets and editing above the mobile visual viewport`, async () => {
    for (const [width, height] of [[390, 844], [375, 812], [320, 568]]) {
      const browser = await type.launch();
      try {
        const { page, heading, errors } = await setup(browser, width, height, true);
        await page.goto(url + "/#wiki");
        await page.getByRole("searchbox", { name: "搜索 Wiki" }).waitFor();
        assert.equal(await page.getByRole("searchbox", { name: "搜索 Wiki" }).evaluate((el) => getComputedStyle(el).fontSize), "16px");
        assert.deepEqual(await page.locator(".wiki-tree-controls select").evaluateAll((els) =>
          els.map((el) => getComputedStyle(el).fontSize)), ["16px", "16px"]);
        await page.locator(".wiki-tree").getByRole("button", { name: /架构决策/ }).tap();
        await heading("架构决策");
        assert.equal(await page.locator(".wiki-main").evaluate((el) => el.scrollWidth), width);
        assert.ok(await page.locator(".wiki-toolbar").evaluate((el) => el.scrollWidth <= el.clientWidth
          && [...el.querySelectorAll("button")].filter((button) => button.getClientRects().length)
            .every((button) => button.getBoundingClientRect().height >= (button.closest(".wiki-mode") ? 34 : 44))));
        assert.equal(await page.locator(".wiki-wikilink").first().evaluate((el) => getComputedStyle(el).userSelect), "none");
        assert.ok(await page.locator(".wiki-bottom button").first().evaluate((el) => {
          const { x, y, width, height } = el.getBoundingClientRect();
          return height === 34 && el.contains(document.elementFromPoint(x + width / 2, y - 4));
        }));
        await page.getByRole("button", { name: "预览 底层规范" }).tap();
        await page.getByRole("dialog", { name: "底层规范" }).getByText("来源说明").waitFor();
        await page.getByRole("button", { name: "关闭", exact: true }).tap();
        await page.locator(".wiki-wikilink").first().tap();
        await heading("底层规范");
        await page.goBack();
        await heading("架构决策");
        await page.locator(".wiki-bottom").getByRole("button", { name: "大纲与关联" }).tap();
        await page.getByRole("dialog", { name: "关联与大纲" }).getByRole("button", { name: "H4 细节" }).tap();
        await page.locator(".wiki-bottom").getByRole("button", { name: "编辑" }).tap();
        const editor = page.getByRole("textbox", { name: "Markdown 正文" });
        await editor.focus();
        assert.equal(await page.locator("html").evaluate((el) => el.classList.contains("is-standalone")), true);
        await page.evaluate(() => window.resizeKeyboardViewport(310, 18));
        await page.waitForFunction(() => document.documentElement.classList.contains("is-keyboard-open"));
        const toolbar = await page.locator(".wiki-edit-tools").boundingBox();
        const shell = await page.locator(".shell").boundingBox();
        assert.equal(shell.y, 18);
        assert.ok(toolbar.y >= shell.y && toolbar.y + toolbar.height <= shell.y + shell.height + 1, JSON.stringify(toolbar));
        await editor.press("End");
        await editor.pressSequentially(" update");
        assert.match(await editor.textContent(), /update/);
        await page.evaluate(() => window.resizeKeyboardViewport(window.innerHeight, 0));
        page.once("dialog", (dialog) => dialog.accept());
        await page.getByRole("button", { name: "返回主会话", exact: true }).tap();
        await page.waitForURL(url + "/");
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
    const link = page.locator(".wiki-wikilink").first();
    await link.waitFor();
    // CDP touch coordinates must be sampled after the reading pane has finished entering.
    await page.locator(".wiki-paper").evaluate(el => Promise.all(el.getAnimations().map(a => a.finished)));
    const linkBox = await link.boundingBox();
    assert.ok(linkBox);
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
    await page.waitForTimeout(100);
    const zoomed = await points();
    await canvas.evaluate((el) => {
      // End just the second pointer. CDP's touchEnd ends all active touches.
      el.addEventListener("pointermove", function endSecond(event) {
        const { pointerId, pointerType, isPrimary } = event;
        if (isPrimary) return;
        el.removeEventListener("pointermove", endSecond);
        el.dispatchEvent(new PointerEvent("pointerup", { pointerId, pointerType }));
      });
    });
    await touch("touchMove", toPage(90, 180, 0), toPage(273, 180, 1));
    await page.waitForTimeout(100);
    const beforeRelease = await points();
    await touch("touchMove", toPage(130, 220, 0), toPage(273, 180, 1));
    await page.waitForTimeout(100);
    assert.deepEqual(await points(), beforeRelease);
    await touch("touchEnd");
    const separation = ([a, b]) => Math.hypot(a.x - b.x, a.y - b.y);
    assert.ok(separation(zoomed) > separation(panned) * 1.3);
    await page.getByRole("button", { name: "自适应居中" }).tap();
    await page.waitForTimeout(320);
    const [node] = await points();
    await touch("touchStart", toPage(node.x, node.y, 0));
    await page.waitForFunction(() => window.wikiPoints?.length === 3);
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

test("Tide Wiki keeps the directory reversible and phone graph previews non-modal", async () => {
  const browser = await chromium.launch();
  try {
    const { page, errors, heading } = await setup(browser, 390, 844, true);
    await page.goto(url + "/#wiki/page/39");
    await heading("架构决策");
    const open = page.locator(".wiki-toolbar").getByRole("button", { name: "打开目录" });
    await open.click();
    const directory = page.getByRole("dialog", { name: "Wiki 目录" });
    assert.equal(await directory.evaluate(el => getComputedStyle(el).animationName), "tide-left");
    const group = directory.locator(".wiki-tree-group");
    await group.click();
    assert.equal(await directory.locator(".tide-fold").evaluate(el => el.inert), true);
    await group.click();
    assert.equal(await directory.locator(".tide-fold").evaluate(el => el.inert), false);
    await directory.getByRole("button", { name: "关闭", exact: true }).click();
    await directory.waitFor({ state: "hidden" });
    assert.equal(await open.evaluate(el => el === document.activeElement), true);
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(url + "/#wiki/graph?focus=39");
    const preview = page.locator(".wiki-graph-sheet");
    await preview.waitFor();
    assert.deepEqual(await preview.evaluate(el => [el.matches(":modal"), getComputedStyle(el).animationName]), [false, "none"]);
    const legend = page.locator(".wiki-legend");
    assert.equal(await legend.locator("i").evaluateAll(els => new Set(els.map(el => getComputedStyle(el).backgroundColor)).size), 4);
    const canvas = await page.locator(".wiki-graph-canvas").boundingBox();
    assert.ok(canvas.height > 120 && canvas.y + canvas.height <= (await legend.boundingBox()).y);
    const local = page.getByRole("button", { name: "局部", exact: true });
    await local.click();
    assert.equal(await local.getAttribute("aria-pressed"), "true");
    await page.getByRole("button", { name: "一跳", exact: true }).click();
    await page.getByRole("button", { name: "两跳", exact: true }).waitFor();
    await page.getByRole("button", { name: "全局", exact: true }).click();
    assert.equal(await local.getAttribute("aria-pressed"), "false");
    await page.getByRole("button", { name: "节点列表" }).click();
    await page.locator(".wiki-graph-results").getByText(/底层规范/).click();
    await preview.getByRole("heading", { name: "底层规范" }).waitFor();
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
