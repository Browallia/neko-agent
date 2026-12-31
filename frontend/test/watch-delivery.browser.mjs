import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

let server, browser, url;
const eventClients = new Set();
function publish(event) {
  assert.ok(eventClients.size, "the page has an open event stream");
  for (const res of eventClients) res.write(`data: ${JSON.stringify(event)}\n\n`);
}

before(async () => {
  server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  server.middlewares.stack.unshift({
    route: "/api/events",
    handle(_req, res) {
      res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
      eventClients.add(res);
      res.on("close", () => eventClients.delete(res));
      res.write('data: {"type":"sync"}\n\n');
    },
  });
  await server.listen();
  url = `http://127.0.0.1:${server.httpServer.address().port}`;
  browser = await chromium.launch({ executablePath: process.env.NEKO_TEST_CHROMIUM });
});
after(async () => { await browser?.close(); await server?.close(); });

async function open(t, { width, height, colorScheme, existingWatch = false, briefing, approvals = [], locale = "zh-CN", extraMessages = [] }) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1,
    colorScheme, reducedMotion: "reduce", hasTouch: width === 390 });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && message.text().includes('unique "key" prop')) errors.push(message.text());
  });
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  await page.addInitScript(locale => {
    localStorage.agentToken = "browser-test";
    localStorage.theme = "system";
    localStorage.setItem("neko.ui_locale", locale);
  }, locale);
  const now = new Date().toISOString();
  const messages = [{ id: 1, content: "", reply: "", created_at: now, morning_briefing: briefing ?? { date: now.slice(0, 10), sections: [{
    kind: "watch_digest", overflow_count: 0, items: [{ source_kind: "custom_watch", title: "咖啡豆补货", summary: "浅烘焙重新到货", occurrence_count: 2 }],
  }] } }, { id: 2, content: "", reply: "新书到馆", created_at: now,
    delivery_event: { source_kind: "custom_watch", title: "新书到馆", summary: "新增两本书" } }, ...extraMessages];
  const routines = [{ id: 1, kind: "morning", at: "09:00", enabled: 1, last_run: null, result: "" }];
  const settings = { ui_locale: locale, context_rotate_max_tokens: "", context_idle_rotate_hours: "4", delivery_gate_enabled: "true", delivery_quiet_enabled: "true", delivery_quiet_start: "23:00", delivery_quiet_end: "08:00",
    budget_preset: "balanced", budget_daily_tokens: "120000000", budget_daily_runs: "900", budget_dreaming_tokens: "4500000", budget_dreaming_calls: "90",
    delivery_daily_preset: "balanced", delivery_daily_limit: "30", delivery_dedup_hours: "24", delivery_urgent_reserve: "9",
    delivery_suppress_when_web_active: "true" };
  const calls = { create: [], patch: [], delete: [], run: 0, history: 0, settings: [], messages: [], review: [] };
  let eventReview = { revision: "initial", repos: [] };
  const liveMessages = new Map();
  function resolveBriefing() {
    const updated = structuredClone(messages[0]);
    const digest = updated.morning_briefing.sections.find(section => section.kind === "watch_digest");
    digest.actionable.forEach(item => { item.live_status = "resolved"; });
    liveMessages.set("/api/messages/1", updated);
    publish({ type: "briefing" });
  }
  function sendNotice(id, source_kind, title, summary) {
    // New notices are only available from the detail endpoint, never the initial message list.
    liveMessages.set(`/api/messages/${id}`, { id, content: "", reply: title, created_at: now, archived: 0,
      system_record: 1, delivery_event: { source_kind, title, summary } });
    publish({ type: "message", id });
  }
  let job = existingWatch ? { id: 7, kind: "custom_watch", at: "00:00", enabled: 1, last_run: null, result: "",
    watch: { name: "图书馆新书到馆", instruction: "有新书上架时告诉我。", schedule_mode: "interval", interval_minutes: 120,
      gate_type: "web_hash", gate_config: { url: "https://example.com/books" }, notify_policy: "feed_only" },
  } : undefined;
  function removeExternally() {
    job = undefined;
    publish({ type: "briefing" });
  }
  await page.route("**/api/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const method = request.method();
    if (pathname === "/api/events") return route.continue();
    if (liveMessages.has(pathname)) {
      calls.messages.push(pathname);
      return route.fulfill({ json: liveMessages.get(pathname) });
    }
    if (pathname === "/api/schedules") {
      if (method === "GET") return route.fulfill({ json: [...routines, ...(job ? [job] : [])] });
      const data = request.postDataJSON();
      calls.create.push(data);
      job = { id: 7, at: "00:00", ...data, enabled: 1, last_run: null, result: "" };
      return route.fulfill({ json: job });
    }
    if (pathname === "/api/schedules/7" && method === "PATCH") {
      const data = request.postDataJSON();
      calls.patch.push(data);
      job = { ...job, ...data, enabled: data.enabled == null ? job.enabled : Number(data.enabled) };
      return route.fulfill({ json: job });
    }
    if (pathname === "/api/schedules/7" && method === "DELETE") {
      calls.delete.push(pathname);
      if (calls.delete.length === 1) return route.fulfill({ status: 500, json: { detail: "internal" } });
      removeExternally();
      return route.fulfill({ json: { deleted: 7 } });
    }
    if (pathname === "/api/schedules/7/run" && method === "POST") {
      if (++calls.run === 1) return route.fulfill({ status: 409, json: { detail: "盯梢正在错误退避" } });
      const changed = calls.run > 2;
      job = { ...job, last_run: now, result: changed ? "changed_feed" : "baseline_init" };
      if (changed) sendNotice(33, "custom_watch", "立即检查：新书上架", "手动检查发现一本新书");
      const { watch, ...row } = job;
      return route.fulfill({ json: { ...row, run_id: 12 } });
    }
    if (pathname === "/api/schedules/7/runs") {
      calls.history++;
      return route.fulfill({ json: job.last_run ? [{ id: 12, started_at: now, status: "done", outcome: job.result, summary: "" }] : [] });
    }
    if (pathname === "/api/settings/event-review") {
      if (method === "PUT") {
        const body = request.postDataJSON();
        calls.review.push(body);
        eventReview = { revision: "saved", repos: body.repos };
      }
      return route.fulfill({ json: eventReview });
    }
    if (pathname === "/api/settings" && method === "PUT") {
      const data = request.postDataJSON();
      calls.settings.push(data);
      if (calls.settings.length === 1) return route.fulfill({ status: 503, json: { detail: "服务正在更新" } });
      for (const [key, value] of Object.entries(data)) settings[key] = String(value);
      return route.fulfill({ json: settings });
    }
    const responses = {
      "/api/messages": { messages, models: {}, settings }, "/api/chat/stats": { models: {}, settings, usage: {} },
      "/api/spaces": [], "/api/tasks": [], "/api/quotas": {}, "/api/instructions": { content: "" },
      "/api/version": { current_version: "1.7.0", update_available: false, pending_update: {} },
      "/api/briefing": { cards: [], morning_enabled: true, morning_briefing: { scheduled_at: "09:00" } },
      "/api/pending-decisions": { items: approvals, count: approvals.length, proposal_count: 0 },
      "/api/plugins": { items: [], available: [] }, "/api/subtasks": { items: [], cursor: 0, routes: {} }, "/api/subtasks/events": [],
    };
    return pathname in responses ? route.fulfill({ json: responses[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  await Promise.all([page.waitForResponse("**/api/events"), page.goto(url)]);
  await page.locator(`html[data-resolved-theme="${colorScheme}"]`).waitFor();
  return { page, calls, sendNotice, removeExternally, resolveBriefing };
}

test("main chat keeps the notice reply without an empty user bubble and discloses the completed timeline", async t => {
  const created_at = new Date().toISOString();
  const { page } = await open(t, { width: 390, height: 844, colorScheme: "dark", extraMessages: [
    { id: 3, created_at, content: "", reply: "Finished", system_record: 1, pipeline_nodes: {
      11: { id: 11, title: "Prepare", status: "done", task_mode: "execute" },
      12: { id: 12, title: "Review", status: "done", task_mode: "review" },
    } },
    { id: 4, created_at, content: "", reply: "Received", attachments: [{ id: 1, name: "notes.txt", mime: "text/plain" }] },
  ] });
  const notice = page.locator("#turn3");
  await notice.getByText("Finished", { exact: true }).waitFor();
  assert.equal(await notice.locator(".mine-row").count(), 0);
  await page.locator("#turn4 .mine-row").getByText("notes.txt").waitFor();
  const summary = notice.locator(".plan-chain > summary");
  assert.equal(await summary.textContent(), "协作时间线 · 2 步");
  const chevron = summary.locator("svg.plan-chain-chevron");
  const transform = () => chevron.evaluate(el => getComputedStyle(el).transform);
  assert.equal(await transform(), "none");
  await summary.click();
  await notice.locator(".relay-flow").getByText("Review", { exact: true }).waitFor();
  assert.equal(await transform(), "matrix(0, 1, -1, 0, 0, 0)");
  await summary.click();
  await notice.locator(".relay-flow").waitFor({ state: "hidden" });
  assert.equal(await transform(), "none");
});

async function openPanel(page, name) {
  const menu = page.getByRole("button", { name: "打开侧边栏" });
  if (await menu.isVisible()) await menu.click();
  const sidebar = page.locator('[data-neko-part="sidebar"]');
  await (name === "模型与额度" ? sidebar.locator(".sidebar-settings") : sidebar.getByRole("button", { name, exact: true })).click();
  return page.getByRole("dialog", { name });
}

async function checkFit(page, dialog, locator) {
  const width = page.viewportSize().width;
  const box = await locator.boundingBox();
  assert.ok(box && box.x >= 0 && box.x + box.width <= width + 1, JSON.stringify(box));
  assert.ok(await dialog.locator(".app-drawer-body").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  assert.ok(await locator.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
}

async function shot(page, name) {
  if (process.env.NEKO_WATCH_SHOTS) await page.screenshot({ path: `${process.env.NEKO_WATCH_SHOTS}/${name}.png` });
}

test("host can edit external event review settings on desktop and mobile in both themes", async t => {
  for (const width of [1440, 390]) for (const colorScheme of ["light", "dark"]) {
    const { page, calls } = await open(t, { width, height: width === 390 ? 844 : 900, colorScheme });
    const dialog = await openPanel(page, "模型与额度");
    const section = dialog.locator("#settings-event-review");
    await section.locator("summary").press("Enter");
    await section.getByRole("button", { name: "添加仓库" }).click();
    assert.equal(await section.getByLabel("启用两段式评审").isChecked(), false);
    assert.equal(await section.getByLabel("复审回执").inputValue(), "silent");
    await section.getByRole("textbox", { name: "评审仓库", exact: true }).fill("github:github.com:org/repo");
    await section.getByLabel("启用两段式评审").check();
    await section.getByLabel("复审回执").selectOption("summary");
    await section.getByLabel("非私密 Wiki 白名单（逗号或换行分隔）").fill("eng/standards,eng/red-lines");
    await section.getByRole("button", { name: "保存评审设置" }).click();
    await section.getByRole("status").filter({ hasText: "评审设置已保存。" }).waitFor();
    assert.deepEqual(calls.review, [{ revision: "initial", repos: [{
      repo: "github:github.com:org/repo", two_stage_review: true, delivery: "summary", path: "",
      wiki_pages: ["eng/standards", "eng/red-lines"],
    }] }]);
    await checkFit(page, dialog, section);
    await section.evaluate(el => el.scrollIntoView({ block: "start" }));
    await shot(page, `event-review-${width}-${colorScheme}`);
    await section.getByRole("button", { name: "移除仓库" }).click();
    await section.getByRole("button", { name: "保存评审设置" }).click();
    await section.getByRole("status").filter({ hasText: "评审设置已保存。" }).waitFor();
    assert.deepEqual(calls.review[1], { revision: "saved", repos: [] });
  }
});

test("models and limits fits search, budget and delivery controls across drawer widths", async t => {
  for (const { width, height, colorScheme } of [
    { width: 1440, height: 900, colorScheme: "light" },
    { width: 390, height: 844, colorScheme: "dark" },
  ]) {
    const { page } = await open(t, { width, height, colorScheme });
    const scheduled = await openPanel(page, "定时任务");
    assert.equal((await scheduled.boundingBox()).width, width === 390 ? 390 : 380);
    await page.keyboard.press("Escape");
    await scheduled.waitFor({ state: "hidden" });
    const dialog = await openPanel(page, "模型与额度");
    assert.ok(await dialog.evaluate(el => el.classList.contains("settings-drawer")));
    const headers = dialog.locator(".settings-section > summary");
    await headers.first().waitFor();
    assert.ok(await headers.count() >= 10);
    assert.equal(await dialog.locator(".settings-section[open]").count(), 0);
    await shot(page, `settings-folded-${width}-${colorScheme}`);
    assert.ok(await headers.evaluateAll(rows => rows.every(row => row.offsetHeight >= 44 && row.offsetHeight < 60
      && row.scrollWidth <= row.clientWidth + 1 && row.querySelector("span").textContent.trim())));
    for (const id of ["budget", "web-search", "privacy", "delivery-settings"]) {
      await dialog.locator(`#settings-${id} > summary`).click();
    }
    assert.equal(await dialog.locator(".settings-section[open]").count(), 4);
    const delivery = dialog.locator(".delivery-settings");
    await delivery.waitFor();
    await page.evaluate(() => document.fonts.ready);
    const review = dialog.locator("#settings-web-search form details");
    assert.equal(await review.evaluate(el => el.open), false);
    await review.locator("summary").click();
    assert.equal(await review.locator("input").count(), 2);
    const selects = dialog.locator(".web-search-settings select");

    async function checkLayout(viewportWidth, drawerWidth, columns) {
      assert.equal((await dialog.boundingBox()).width, drawerWidth);
      await checkFit(page, dialog, delivery);
      assert.equal(await dialog.locator(".app-drawer-body").evaluate(el => el.scrollWidth - el.clientWidth), 0);
      assert.equal(await delivery.locator(".delivery-presets").evaluate(el =>
        getComputedStyle(el).gridTemplateColumns.split(" ").length), columns);
      assert.equal(await dialog.locator(".web-search-settings input[type=checkbox], .privacy-check-row input")
        .evaluateAll(inputs => inputs.filter(input => input.offsetWidth === 18 && input.offsetHeight === 18).length), 3);
      const fields = await selects.evaluateAll(controls => {
        const canvas = document.createElement("canvas").getContext("2d");
        return controls.map(control => {
          const style = getComputedStyle(control);
          const label = control.previousElementSibling;
          const range = document.createRange();
          range.selectNodeContents(label);
          const lines = new Set([...range.getClientRects()].map(rect => rect.top)).size;
          canvas.font = `${style.fontSize} ${style.fontFamily}`;
          const text = control.selectedOptions[0].text;
          const textWidth = canvas.measureText(text).width;
          // Reserve space for the native arrow as well as the field padding.
          const usableWidth = control.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 24;
          const fieldRect = control.getBoundingClientRect();
          const labelRect = label.getBoundingClientRect();
          return { text, textWidth, usableWidth, lines, margin: style.margin, height: fieldRect.height,
            stacked: fieldRect.top >= labelRect.bottom && fieldRect.left === labelRect.left };
        });
      });
      assert.deepEqual(fields.map(field => field.text), ["日常默认（推荐）", "标准权限", "关闭", "优先用模型自带搜索", "DuckDuckGo · 无需密钥", "关闭"]);
      for (const field of fields) {
        assert.equal(field.margin, "0px");
        assert.ok(field.usableWidth >= field.textWidth, JSON.stringify(field));
        assert.equal(field.stacked, viewportWidth <= 767, JSON.stringify(field));
        if (viewportWidth >= 1024) assert.equal(field.lines, 1, JSON.stringify(field));
        if (viewportWidth <= 767) assert.ok(field.height >= 44);
      }
    }

    await checkLayout(width, width === 1440 ? 700 : 390, width === 1440 ? 4 : 2);
    if (width === 390) {
      await dialog.getByRole("button", { name: "关闭抽屉", exact: true }).waitFor();
      await dialog.getByRole("button", { name: "推送防刷屏", exact: true }).click();
      await shot(page, "settings-delivery-390-dark");
      await dialog.getByRole("button", { name: "联网搜索", exact: true }).click();
    } else {
      await dialog.getByRole("button", { name: "推送防刷屏", exact: true }).click();
    }
    await shot(page, `settings-drawer-${width}-${colorScheme}`);
    if (width === 1440) {
      for (const [viewportWidth, drawerWidth, columns] of [[1024, 700, 4], [1023, 600, 2], [768, 600, 2], [767, 767, 2]]) {
        await page.setViewportSize({ width: viewportWidth, height });
        await checkLayout(viewportWidth, drawerWidth, columns);
      }
    }
  }
});

test("scheduled watch and local trigger notices appear from SSE without a page refresh", async t => {
  const { page, calls, sendNotice } = await open(t, { width: 1440, height: 1000, colorScheme: "light" });
  await page.locator(".watch-event").getByText("新书到馆").waitFor();
  sendNotice(31, "custom_watch", "实时补货提醒", "仓库新增库存");
  sendNotice(32, "local_trigger", "实时本机提醒", "备份已完成");
  const watchNotice = page.locator(".watch-event").filter({ hasText: "实时补货提醒" });
  const localNotice = page.locator(".watch-event").filter({ hasText: "实时本机提醒" });
  await watchNotice.getByText("定时盯梢", { exact: true }).waitFor();
  await localNotice.getByText("本机事件", { exact: true }).waitFor();
  assert.match(await watchNotice.textContent(), /仓库新增库存/);
  assert.match(await localNotice.textContent(), /备份已完成/);
  assert.deepEqual(calls.messages.sort(), ["/api/messages/31", "/api/messages/32"]);
});

test("an external deletion unlocks the watch panel, and retry clears the old load error", async t => {
  const { page, removeExternally } = await open(t, { width: 1440, height: 1000, colorScheme: "light", existingWatch: true });
  const dialog = await openPanel(page, "定时任务");
  const editor = dialog.locator(".watch-editor");
  const start = dialog.getByRole("button", { name: "新建盯梢" });
  await dialog.getByRole("button", { name: "编辑", exact: true }).click();
  await editor.waitFor();
  removeExternally();
  await editor.waitFor({ state: "detached" });
  await start.click();
  await editor.getByRole("button", { name: "取消" }).click();

  const refresh = dialog.getByRole("button", { name: "刷新状态" });
  const alert = dialog.getByText("没能读取最新状态，请刷新重试。");
  await page.route("**/api/schedules", route => route.fulfill({ status: 503, json: {} }), { times: 1 });
  await refresh.click();
  await alert.waitFor();
  let finish;
  const delayed = new Promise(resolve => { finish = resolve; });
  await page.route("**/api/schedules", async route => {
    await delayed;
    await route.fallback();
  }, { times: 1 });
  try {
    await refresh.click();
    await dialog.getByText("正在读取盯梢…").waitFor();
    assert.equal(await alert.isVisible(), false);
  } finally {
    finish();
  }
  await dialog.getByText(/还没有定时盯梢/).waitFor();
});

for (const [width, height, colorScheme] of [[1440, 1000, "light"], [390, 844, "dark"]]) {
  test(`watch and notification flows on ${width}px ${colorScheme}`, async t => {
    const { page, calls } = await open(t, { width, height, colorScheme });
    await page.getByRole("heading", { name: /盯梢与昨夜动态/ }).waitFor();
    await page.locator(".watch-event").getByText("新增两本书").waitFor();
    let dialog = await openPanel(page, "定时任务");
    await dialog.getByText(/还没有定时盯梢/).waitFor();
    const start = dialog.getByRole("button", { name: "新建盯梢" });
    await start.click();
    const editor = dialog.locator(".watch-editor");
    assert.equal(await editor.getByLabel("盯梢名称").evaluate(el => document.activeElement === el), true);
    assert.equal(await editor.locator("details").evaluate(el => el.open), false);
    await editor.getByRole("button", { name: "开始盯梢" }).click();
    await editor.getByRole("alert").getByText(/起个名字/).waitFor();
    await editor.getByLabel("盯梢名称").fill("图书馆新书到馆");
    await editor.getByLabel("网页链接").fill("https://example.com/books");
    await editor.getByLabel("什么变化值得提醒？").fill("有新书上架时告诉我。");
    await editor.getByRole("radio", { name: /安静留在聊天里/ }).check();
    await checkFit(page, dialog, editor);
    await editor.getByLabel("盯梢名称").scrollIntoViewIfNeeded();
    await shot(page, `watch-${width}-${colorScheme}`);
    await editor.getByRole("button", { name: "开始盯梢" }).click();
    const row = dialog.locator(".watch-item", { hasText: "图书馆新书到馆" });
    await row.waitFor();
    await page.waitForFunction(() => document.activeElement?.textContent === "新建盯梢");
    assert.equal(calls.create.length, 1);
    assert.equal(calls.create[0].kind, "custom_watch");
    assert.equal(calls.create[0].watch.notify_policy, "feed_only");
    assert.equal(calls.create[0].watch.interval_minutes, 120);
    assert.equal(calls.history, 0);
    await row.getByRole("button", { name: "立即查一次" }).click();
    await row.getByRole("alert").getByText(/稍后再试/).waitFor();
    await row.getByRole("button", { name: "立即查一次" }).click();
    await row.getByRole("status").getByText(/先不提醒/).waitFor();
    await row.getByText("检查记录", { exact: true }).click();
    await row.locator(".watch-history-list").getByText(/先不提醒/).waitFor();
    assert.equal(calls.run, 2);
    assert.equal(calls.history, 1);
    await row.getByRole("button", { name: "暂停" }).click();
    await row.getByText("已暂停", { exact: true }).waitFor();
    assert.ok(await row.getByRole("button", { name: "立即查一次" }).isDisabled());
    await row.getByRole("button", { name: "编辑" }).click();
    await editor.getByRole("radio", { name: "每周定时" }).check();
    await editor.getByRole("checkbox", { name: "周五" }).check();
    await editor.getByLabel("几点检查").fill("10:00");
    await editor.getByRole("button", { name: "保存盯梢" }).click();
    await row.getByText(/周一、周五 10:00/).waitFor();
    assert.deepEqual(calls.patch.map(patch => Object.keys(patch)), [["enabled"], ["at", "watch"]]);
    assert.deepEqual(calls.patch[1].watch.weekdays, [0, 4]);
    await row.getByRole("button", { name: "恢复", exact: true }).click();
    await row.getByText("已开启", { exact: true }).waitFor();
    assert.deepEqual(calls.patch[2], { enabled: true });
    await row.getByRole("button", { name: "立即查一次" }).click();
    await row.getByRole("status").getByText(/已留在聊天里/).waitFor();
    await dialog.getByRole("button", { name: "早报与定时整理" }).click();
    await dialog.getByLabel("每日早报执行时间", { exact: true }).waitFor();
    assert.ok(!await row.isVisible());
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();

    await page.locator(".watch-event").getByText("手动检查发现一本新书").waitFor();
    assert.deepEqual(calls.messages, ["/api/messages/33"]);
    dialog = await openPanel(page, "模型与额度");
    await dialog.getByRole("button", { name: "推送防刷屏", exact: true }).click();
    const form = dialog.locator(".delivery-settings");
    assert.ok(await form.getByRole("switch", { name: "开启推送防刷屏" }).isChecked());
    const save = form.getByRole("button", { name: "保存推送设置" });
    await form.getByRole("radio", { name: /宽松/ }).check();
    await form.getByRole("radio", { name: "自定义上限" }).check();
    assert.equal(await form.getByLabel("每天最多推送（条）").inputValue(), "60");
    await form.getByRole("radio", { name: /省心/ }).check();
    assert.equal(await save.isDisabled(), true);
    assert.equal(await form.getByRole("button", { name: "撤销改动" }).count(), 0);

    await form.getByLabel("开始", { exact: true }).fill("22:30");
    assert.equal(await form.getByLabel("次日结束").inputValue(), "08:00");
    await form.getByRole("radio", { name: "自定义上限" }).check();
    const limit = form.getByLabel("每天最多推送（条）");
    await limit.fill("101");
    await save.click();
    await form.getByRole("alert").getByText(/1 到 100/).waitFor();
    assert.equal(calls.settings.length, 0);
    await limit.fill("12");
    await save.click();
    await form.getByRole("alert").getByText(/改动已保留/).waitFor();
    assert.equal(await limit.inputValue(), "12");
    await save.click();
    await form.getByRole("status").getByText(/设置已保存/).waitFor();
    assert.deepEqual(calls.settings[1], { delivery_quiet_start: "22:30", delivery_daily_preset: "custom", delivery_daily_limit: 12 });
    assert.equal(await save.isDisabled(), true);
    await checkFit(page, dialog, form);
    await dialog.getByRole("button", { name: "推送防刷屏", exact: true }).click();
    await shot(page, `delivery-${width}-${colorScheme}`);
    await form.getByRole("switch", { name: "开启推送防刷屏" }).uncheck();
    assert.ok(await form.getByRole("switch", { name: "使用免打扰时段" }).isDisabled());
    await save.click();
    await form.getByRole("status").getByText(/设置已保存/).waitFor();
    assert.deepEqual(calls.settings[2], { delivery_gate_enabled: false });
    const deliveryHeader = dialog.locator("#settings-delivery-settings > summary");
    assert.ok(await form.isVisible());
    await deliveryHeader.click();
    assert.match(await deliveryHeader.innerText(), /已关闭/);

    const other = colorScheme === "dark" ? "light" : "dark";
    await page.emulateMedia({ colorScheme: other });
    await page.locator(`html[data-resolved-theme="${other}"]`).waitFor();
    await checkFit(page, dialog, form);
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();
    dialog = await openPanel(page, "定时任务");
    await dialog.locator(".watch-item").waitFor();
    await checkFit(page, dialog, row);
    const remove = row.getByRole("button", { name: /删除盯梢/ });
    page.once("dialog", async confirm => {
      assert.match(confirm.message(), /图书馆新书到馆/);
      await confirm.dismiss();
    });
    await remove.click();
    assert.equal(calls.delete.length, 0);
    page.once("dialog", confirm => confirm.accept());
    await remove.click();
    await row.getByRole("alert").getByText("没能删除盯梢，请重试。").waitFor();
    page.once("dialog", confirm => confirm.accept());
    await remove.click();
    await row.waitFor({ state: "detached" });
    await dialog.getByRole("status").getByText("盯梢已删除。").waitFor();
    assert.deepEqual(calls.delete, ["/api/schedules/7", "/api/schedules/7"]);
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();
    await page.locator(".morning-footer").getByRole("button", { name: /调整/ }).click();
    await page.waitForFunction(() => document.activeElement?.labels?.[0]?.textContent === "每日早报执行时间");
  });
}

for (const width of [1280, 390]) {
  for (const colorScheme of ["light", "dark"]) {
    test(`briefing reconciles in place at ${width}px ${colorScheme}`, async t => {
      const english = colorScheme === "dark";
      const briefing = { date: "2026-12-27", sections: [
        { kind: "watch_digest", schema_version: 2, overflow_count: 0, actionable: [
          { id: 11, source_kind: "subtask", title: english ? "[Needs review] Language rollout (gpt-5)" : "[需确认] 多语言版本复核（gpt-5）",
            summary: english ? "Review the proposed changes." : "确认是否将第一阶段双语界面改动合入主线",
            item_kind: "decision", live_status: "open", target: { kind: "message", message_id: 2 } },
          { id: 12, source_kind: "subtask", title: english ? "Language support" : "后端多语言基础改造",
            summary: english ? "Type check failed." : "类型检查未通过", affected_count: 2,
            item_kind: "subtask_failed", live_status: "open", target: { kind: "subtask", subtask_id: 9 } },
        ], watches: [{ id: 13, source_kind: "custom_watch", title: english ? "Coffee back in stock" : "浅烘咖啡豆补货",
          summary: english ? "The Yirgacheffe is available again." : "耶加雪菲日晒批次已重新上架，当前库存充足。", occurrence_count: 2,
          url: "https://example.com/coffee" }],
        overnight: { completed_count: 4, recovered_count: 0, dismissed_stale_count: 2,
          items: [{ id: 14, source_kind: "local_trigger", title: english ? "Backup finished" : "本机备份已完成" }], overflow_count: 0 } },
        { kind: "wiki", items: Array.from({ length: 6 }, (_, i) => ({
          id: 20 + i, title: (english ? ["Neko localization", "Plugin discovery"] : ["Neko 国际化整体设计", "开源插件市场与一键导入方案"])[i % 2],
          space_slug: i % 2 ? "work" : "daily", space_name: english ? "Notes" : i % 2 ? "工作" : "日常",
          evolution_delta: english ? "The English interface is available, with room to add more languages as needed."
            : "已完成前端双语切换与英文核心界面，后续可按需扩展更多语言。",
        })) },
      ] };
      if (width > 390) briefing.sections.push(
        { kind: "todos", items: [
          { id: 81, content: english ? "Check the palette" : "确认英文版首页截图配色", due_at: "2026-12-27T14:00" },
          { id: 82, content: english ? "Review subscriptions" : "整理年底订阅续费清单" },
        ] },
        { kind: "echoes", items: [{ id: 83, decision_quote: english ? "Keep the first screen focused." : "控制首屏密度，只展示当前需要行动的事。" }] },
      );
      const { page, resolveBriefing } = await open(t, { width, height: 980, colorScheme, briefing, locale: english ? "en" : "zh-CN" });
      const card = page.locator(".morning-briefing");
      await card.locator(".morning-action-row").last().waitFor();
      assert.equal(await card.locator(".morning-action-row").count(), 2);
      const summary = card.locator(".morning-weekly-headline span:visible");
      assert.match(await summary.textContent(), width === 390
        ? (english ? /^2 to review/ : /^2 项待处理/)
        : (english ? /^Needs your attention: 5/ : /^5 项需要你处理/));
      assert.doesNotMatch(await card.textContent(), /gpt-5/);
      assert.ok(await card.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      const columns = await card.locator(".morning-columns").evaluate(el => getComputedStyle(el).gridTemplateColumns.split(" ").length);
      const measuredWidth = (await card.boundingBox()).width;
      assert.equal(columns, measuredWidth >= 702 ? 2 : 1);
      assert.equal(await card.locator(".morning-wiki-item:visible").count(), width === 390 ? 1 : 2);
      const overnight = card.locator(".morning-overnight");
      assert.equal(await overnight.evaluate(el => el.open), false);
      if (process.env.NEKO_BRIEFING_SHOTS) {
        await card.screenshot({ path: `${process.env.NEKO_BRIEFING_SHOTS}/${width}-${colorScheme}.png` });
      }
      await overnight.locator("summary").click();
      await overnight.getByText(english ? "Backup finished" : "本机备份已完成").waitFor();
      await overnight.locator("summary").click();
      resolveBriefing();
      await card.locator(".morning-action-row").first().waitFor({ state: "detached" });
      assert.equal(await card.locator(".morning-watch-list li").count(), 1);
      if (width === 390) {
        const clear = card.locator(".morning-all-clear");
        await clear.waitFor();
        assert.equal((await clear.boundingBox()).height, 44);
        if (process.env.NEKO_BRIEFING_SHOTS) {
          await card.screenshot({ path: `${process.env.NEKO_BRIEFING_SHOTS}/${width}-${colorScheme}-clear.png` });
        }
      } else {
        assert.match(await summary.textContent(), english ? /^Needs your attention: 3/ : /^3 项需要你处理/);
      }
      await overnight.locator("summary").click();
      await overnight.getByText(english ? "Language rollout" : "多语言版本复核", { exact: true }).waitFor();
    });
  }
}

test("a briefing approval focuses and scrolls to the matching inbox card", async t => {
  const stamp = new Date().toISOString();
  const approvals = ["other", "target"].map(id => ({
    kind: "approval", item_uid: `approval:${id}`, state_version: 1, message_id: 2, created_at: stamp,
    approval: { id, version: 1, scope_type: "main_chat", message_id: 2, risk_level: "L2",
      action_summary: id === "target" ? "目标审批" : "其他审批", category: "destructive_delete", status: "pending",
      expires_at: new Date(Date.now() + 120_000).toISOString() },
  }));
  const briefing = { date: stamp.slice(0, 10), sections: [{
    kind: "watch_digest", schema_version: 2, overflow_count: 0, watches: [],
    overnight: { completed_count: 0, recovered_count: 0, dismissed_stale_count: 0, items: [], overflow_count: 0 },
    actionable: [{ id: 11, source_kind: "approval", title: "目标审批", item_kind: "approval", live_status: "open",
      target: { kind: "approval", approval_id: "target" } }],
  }] };
  const { page } = await open(t, { width: 1280, height: 980, colorScheme: "light", briefing, approvals });
  await page.evaluate(() => {
    const scrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (options) {
      if (this.matches(".decision-inbox-card")) this.dataset.scrollBlock = options?.block;
      scrollIntoView.call(this, options);
    };
  });
  await page.locator(".morning-action-row").filter({ hasText: "目标审批" }).click();
  const drawer = page.getByRole("dialog", { name: "待我拍板" });
  await drawer.locator('[data-inbox-row="approval:target"] .decision-inbox-card[data-scroll-block="nearest"]:focus').waitFor();
});
