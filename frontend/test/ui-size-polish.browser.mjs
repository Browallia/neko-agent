import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer, preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const host = "127.0.0.1";
const shots = process.env.NEKO_UI_SHOTS;
const day = new Date().toISOString().slice(0, 10);
const model = "route/Gemini-4";
const task = {
  id: 373, message_id: 3, status: "running", title: "核查主题归类覆盖情况", progress: "整理本地审计结果",
  target_provider: "codex", target_model: model, step_count: 2, attempt: 1, tokens: 0,
  started_at: new Date(Date.now() - 94000).toISOString(),
};
const execution = { ...task, messages: [], steps: [], live_output: [
  "已读取主题与会话索引。", "正在核对实时归类、离线回填与主题详情的筛选条件。", "下一步：整理漏归类样本与改进建议。",
].join("\n") };
const stats = {
  model, models: { codex: model }, provider_efforts: { codex: { [model]: ["low", "high"] } },
  settings: { main_provider: "codex", effective_effort: "high" }, usage: {},
  context_state: { usage_pct: 48, context_tokens: 4800, rotate_limit_tokens: 10000, uncompacted_turns: 3 },
};
const decision = {
  status: "pending", title: "选择验证范围", allow_custom: true, allow_delegate: true,
  questions: [{ id: "scope", prompt: "下一步先核对哪部分？", options: [
    { id: "sample", label: "先核对一批样本", description: "检查近期会话，核实漏归类原因。", recommended: true },
    { id: "report", label: "先整理现状", description: "汇总当前链路与已有校验。" },
  ] }],
};
const brief = { date: day, headline: "今天的健康摘要", sections: [{ kind: "plugin_sections", items: [{
  plugin_id: "health", section_id: "sleep", title: "健康与运动",
  metrics: [{ label: "昨夜睡眠", value: "7时42分" }, { label: "昨日步数", value: "8,426步" }, { label: "运动时长", value: "36分钟" }],
  sparkline: { values: [6.6, 7.3, 6.9, 8.1, 7.4, 7.1, 7.7], unit: "小时" },
  ask_prompt: "解读本周睡眠", detail_view: { view_id: "health" },
}] }] };
const turns = [
  { id: 1, content: "", reply: "", morning_briefing: brief },
  { id: 2, content: "看一下归类记录。", reply: "可以。先选一个核对范围。", decision },
  { id: 3, content: "为什么只有三条会话？", reply: "我先对照实时归类与离线回填记录。", subtasks: [task] },
].map(turn => ({ ...turn, created_at: `${day}T09:30:00`, archived: 0, filed: 0 }));
const wiki = [
  { id: 39, slug: "architecture", title: "归类链路", summary: "实时归类和离线回填的职责边界。" },
  { id: 40, slug: "review", title: "校验清单", summary: "对照最近一批会话。" },
].map(item => ({ ...item, space_slug: "work", space_name: "工作", updated_at: day, conclusions: "### 记录\n\n归类结果需要与会话索引核对。", degree: 1 }));
const approval = { id: "approval-demo", scope_type: "main_chat", message_id: 3, adapter: "codex", risk_level: "L2",
  category: "schedule_change", tool_name: "manage_schedule", action_summary: "修改本地测试提醒时间", status: "pending",
  expires_at: new Date(Date.now() + 3600000).toISOString() };

async function box(locator) {
  await locator.waitFor();
  return locator.boundingBox();
}
async function size(locator, w, h = w) {
  const b = await box(locator);
  assert.deepEqual([b.width, b.height], [w, h], await locator.getAttribute("class"));
  return b;
}
function center(box) { return box.y + box.height / 2; }
async function hits(locator, x, y) {
  assert.ok(await locator.evaluate((node, [x, y]) => node.contains(document.elementFromPoint(x, y)), [x, y]),
    `${await locator.getAttribute("class")}: missing hit at (${x}, ${y})`);
}

for (const [layout, width, height, mobile] of [["mobile-390", 390, 844, true], ["desktop", 1360, 900, false]]) {
  test(`${layout}: compact surfaces preserve input, focus and non-overlapping touch targets`, async (t) => {
    const app = process.env.NEKO_UI_PRODUCTION
      ? await preview({ root, preview: { host, port: 0 } })
      : await createServer({ root, server: { host, port: 0, hmr: false, watch: null } });
    if ("listen" in app) await app.listen();
    t.after(() => app.close());
    const url = `http://${host}:${app.httpServer.address().port}/`;
    const browser = await chromium.launch();
    t.after(() => browser.close());
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2,
      hasTouch: mobile, isMobile: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
    page.setDefaultTimeout(15000);
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    t.after(() => { if (errors.length) t.diagnostic(errors.join("\n")); });
    if (shots) await mkdir(shots, { recursive: true });
    const shot = async name => {
      if (shots) await page.screenshot({ path: join(shots, `${layout}-${name}.png`), animations: "disabled" });
    };
    await page.addInitScript(theme => {
      localStorage.theme = theme;
      localStorage.agentToken = "fixture-only";
    }, mobile ? "dark" : "light");
    await page.route("**/api/**", route => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (pathname === "/api/events") return route.fulfill({ contentType: "text/event-stream",
        body: 'data: {"type":"sync","online_count":1}\n\n' });
      const responses = {
        "/api/messages": { ...stats, messages: turns }, "/api/messages/1": turns[0], "/api/chat/stats": stats,
        "/api/pending-decisions": { items: [{ kind: "approval", item_uid: "approval:approval-demo",
          state_version: 1, approval, message_id: 3 }], count: 1, proposal_count: 0 },
        "/api/context": stats.context_state, "/api/approvals": { items: [approval] },
        "/api/subtasks": { items: [task], routes: {} }, "/api/subtasks/373/execution": execution,
        "/api/briefing": { date: searchParams.get("date") ?? day, cards: [], morning_briefing: brief, plugin_sections: brief.sections[0].items },
        "/api/briefing/calendar": { month: day.slice(0, 7), dates: [day], days: [{ date: day, has_plugin: true }] },
        "/api/tasks": [], "/api/schedules": [], "/api/skills": [], "/api/echoes": [],
        "/api/runtime/usage": [], "/api/dreams": [], "/api/quotas": {}, "/api/providers/auth": {},
        "/api/spaces": [{ slug: "work", name: "工作", page_count: 2 }], "/api/wiki": wiki, "/api/wiki/39": wiki[0],
        "/api/wiki/graph": { nodes: wiki, edges: [{ source: 39, target: 40, kind: "wikilink", relation: "depends_on", relation_label: "依赖" }],
          spaces: [{ slug: "work", name: "工作", count: 2 }] },
        "/api/devices": { auth_mode: "token", current_key: "client:test", endpoints: [], devices: [], active_clients: [] },
        "/api/wiki/lint": { issues: [] }, "/api/plugins": { items: [], available: [] },
        "/api/profile": { profile: "" }, "/api/behavior": { behavior: "" },
        "/api/version": { current_version: "1.1.0" },
      };
      return route.fulfill({ json: responses[pathname] ?? { items: [] } });
    });
    await page.goto(url, { waitUntil: "domcontentloaded" });
    const turn = page.locator("#turn3");
    await turn.locator(".subtask-bar").click();
    const sheet = page.locator("dialog.execution");
    const stop = sheet.getByRole("button", { name: "停止子任务" });
    const stopBox = await size(stop, 32);
    const status = await box(sheet.locator(".execution-status-pill"));
    assert.ok(Math.abs(center(stopBox) - center(status)) < 1);
    const follow = sheet.getByRole("button", { name: "暂停跟随" });
    const fbox = await box(follow);
    assert.equal(fbox.height, 32);
    const send = sheet.getByRole("button", { name: "发送给子任务" });
    const sendBox = await size(send, 34);
    const steer = sheet.getByRole("radio", { name: /立刻调整方向/ });
    const steerBox = await box(steer);
    assert.equal(steerBox.height, 32);
    assert.ok(await stop.evaluate(el => getComputedStyle(el).borderTopWidth === "0px"));
    assert.ok(await sheet.evaluate(el => el.scrollWidth === el.clientWidth));
    await shot("01-execution");
    if (mobile) {
      for (const [loc, b] of [[stop, stopBox], [follow, fbox], [send, sendBox], [steer, steerBox]]) {
        await hits(loc, b.x + b.width / 2, center(b) - 21);
        await hits(loc, b.x + b.width / 2, center(b) + 21);
      }
      await hits(stop, stopBox.x - 5, center(stopBox));
      await hits(send, sendBox.x - 4, center(sendBox));
      await page.touchscreen.tap(fbox.x + fbox.width / 2, center(fbox) - 21);
    } else {
      await page.keyboard.press("Tab");
      assert.ok(await stop.evaluate(el => el.matches(":focus-visible")));
      await follow.click();
    }
    await sheet.getByRole("button", { name: "自动滚底" }).waitFor();
    await steer.click();
    assert.equal(await steer.getAttribute("aria-checked"), "true");
    await sheet.locator("textarea").fill("补充一条本地验证说明");
    const sent = page.waitForRequest("**/api/subtasks/373/messages");
    if (mobile) await page.touchscreen.tap(sendBox.x + sendBox.width + 4, center(sendBox));
    else await send.click();
    assert.deepEqual((await sent).postDataJSON(), { mode: "steer", content: "补充一条本地验证说明" });
    const cancel = page.waitForRequest("**/api/subtasks/373/cancel");
    if (mobile) await page.touchscreen.tap(stopBox.x + stopBox.width + 5, center(stopBox));
    else await stop.click();
    assert.equal((await cancel).method(), "POST");
    if (mobile) await sheet.locator(".sheet-handle").tap();
    else await page.keyboard.press("Escape");
    await sheet.waitFor({ state: "hidden" });

    const footer = page.locator(".dc-footer-secondary");
    await footer.scrollIntoViewIfNeeded();
    for (const button of await footer.getByRole("button").all()) assert.equal((await box(button)).height, 34);
    if (mobile) {
      await size(page.locator(".cc-trigger"), 52, 34);
      assert.equal((await box(page.locator(".approval-top-pill"))).height, 34);
      assert.equal((await box(page.locator(".mp-trigger"))).height, 34);
      await size(page.locator(".composer .send"), 44);
    }
    await shot("02-chat-confirmation");
    await page.locator(".approval-top-pill").click();
    const approvalButton = page.locator(".decision-inbox .ac-actions .primary");
    if (mobile) assert.ok((await box(approvalButton)).height >= 44);
    await approvalButton.waitFor();
    await shot("03-approval");
    await page.keyboard.press("Escape");
    await page.locator(".cc-trigger").click();
    await size(page.locator(".cc-close"), 30);
    await shot("04-context");
    await page.locator(".cc-close").click();

    if (mobile) await page.locator("header .brand").click();
    await shot("05-sidebar");
    await page.locator(".sidebar-settings").click();
    await page.locator("dialog.app-drawer[open] #settings-main-model > summary").first().waitFor();
    await shot("06-settings");
    await page.keyboard.press("Escape");
    if (mobile && !await page.locator("aside").isVisible()) await page.locator("header .brand").click();
    await page.locator(".sidebar-devices").click();
    await size(page.locator(".devices-dialog .dialog-close"), 30);
    await shot("07-devices");
    await page.locator(".devices-dialog .dialog-close").click();
    if (mobile && await page.locator("aside").isVisible()) await page.locator(".mask").click({ position: { x: width - 24, y: 90 } });

    const briefCard = page.locator(".morning-briefing");
    const health = briefCard.getByRole("button", { name: "让 Neko 解读" });
    await health.waitFor();
    await briefCard.evaluate(el => el.scrollIntoView({ block: "start", behavior: "instant" }));
    if (mobile) {
      assert.equal((await box(health)).height, 34);
      const jump = page.locator(".chat-return:not([inert]) button");
      const jumpBox = await size(jump, 34);
      await hits(jump, jumpBox.x + jumpBox.width / 2, center(jumpBox) - 21);
    }
    await shot("08-briefing-health");
    await briefCard.getByText("简报回看").click();
    const date = page.locator(".briefing-nav-btn").first();
    await size(date, mobile ? 34 : 28);
    await shot("09-briefing-history");
    await page.keyboard.press("Escape");

    await page.goto(`${url}#wiki/page/39`);
    await page.getByRole("heading", { name: "归类链路", level: 1 }).waitFor();
    if (mobile) assert.equal((await box(page.locator(".wiki-bottom button").first())).height, 34);
    await shot("10-wiki-reader");
    await page.locator(".wiki-toolbar").getByRole("button", { name: "图谱", exact: true }).click();
    const zoom = page.getByRole("button", { name: "放大", exact: true });
    const zoomBox = await size(zoom, mobile ? 34 : 28);
    if (mobile) {
      await hits(zoom, zoomBox.x + zoomBox.width / 2, center(zoomBox) - 21);
      const search = await box(page.locator(".wiki-graph-search"));
      const toggle = await size(page.getByRole("button", { name: "节点列表" }), 34);
      assert.ok(toggle.y >= search.y && toggle.y + toggle.height <= search.y + search.height);
    }
    await shot("11-wiki-graph");
    const ratio = page.locator(".wiki-graph-controls span");
    const initial = await ratio.textContent();
    await zoom.click();
    await page.waitForFunction(previous => document.querySelector(".wiki-graph-controls span")?.textContent !== previous, initial);
    assert.deepEqual(errors, []);
    await page.close();
  });
}
