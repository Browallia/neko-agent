import assert from "node:assert/strict";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

let server, browser, url;
before(async () => {
  server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  url = `http://127.0.0.1:${server.httpServer.address().port}`;
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); await server?.close(); });

async function open(t, { width, height, colorScheme }) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1,
    colorScheme, reducedMotion: "reduce", hasTouch: width === 390 });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  await page.addInitScript(() => { localStorage.agentToken = "browser-test"; localStorage.theme = "system"; });
  const now = new Date().toISOString();
  const messages = [{ id: 1, content: "", reply: "", created_at: now, morning_briefing: { date: now.slice(0, 10), sections: [{
    kind: "watch_digest", overflow_count: 0, items: [{ id: 6, source_kind: "custom_watch", title: "咖啡豆补货", summary: "浅烘焙重新到货", occurrence_count: 2 }],
  }] } }, { id: 2, content: "", reply: "新书到馆", created_at: now,
    delivery_event: { source_kind: "custom_watch", title: "新书到馆", summary: "新增两本书" } }];
  const routines = [{ id: 1, kind: "morning", at: "09:00", enabled: 1, last_run: null, result: "" }];
  const settings = { delivery_gate_enabled: "true", delivery_quiet_enabled: "true", delivery_quiet_start: "23:00", delivery_quiet_end: "08:00",
    delivery_daily_preset: "balanced", delivery_daily_limit: "10", delivery_dedup_hours: "24", delivery_urgent_reserve: "3",
    delivery_suppress_when_web_active: "true" };
  const calls = { create: [], patch: [], run: 0, history: 0, settings: [] };
  let job;
  await page.route("**/api/**", async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const method = request.method();
    if (pathname === "/api/events") return route.fulfill({ status: 200, contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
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
    if (pathname === "/api/schedules/7/run" && method === "POST") {
      if (++calls.run === 1) return route.fulfill({ status: 409, json: { detail: "盯梢正在错误退避" } });
      job = { ...job, last_run: now, result: "baseline_init" };
      const { watch, ...row } = job;
      return route.fulfill({ json: { ...row, run_id: 12 } });
    }
    if (pathname === "/api/schedules/7/runs") {
      calls.history++;
      return route.fulfill({ json: job.last_run ? [{ id: 12, started_at: now, status: "done", outcome: job.result, summary: "" }] : [] });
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
      "/api/briefing": { cards: [], morning_enabled: true, morning_briefing: { scheduled_at: "09:00" } },
      "/api/plugins": { items: [], available: [] }, "/api/subtasks": { items: [], cursor: 0, routes: {} }, "/api/subtasks/events": [],
    };
    return pathname in responses ? route.fulfill({ json: responses[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(url);
  await page.locator(`html[data-resolved-theme="${colorScheme}"]`).waitFor();
  return { page, calls };
}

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

for (const [width, height, colorScheme] of [[1440, 1000, "light"], [390, 844, "dark"]]) {
  test(`watch and notification flows on ${width}px ${colorScheme}`, async t => {
    const { page, calls } = await open(t, { width, height, colorScheme });
    await page.getByRole("heading", { name: "昨夜汇总与盯梢变化" }).waitFor();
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
    await dialog.getByRole("button", { name: "早报与定时整理" }).click();
    await dialog.getByLabel("每日早报执行时间", { exact: true }).waitFor();
    assert.ok(!await row.isVisible());
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();

    dialog = await openPanel(page, "模型与额度");
    await dialog.getByRole("button", { name: "推送防刷屏", exact: true }).click();
    const form = dialog.locator(".delivery-settings");
    assert.ok(await form.getByRole("switch", { name: "开启推送防刷屏" }).isChecked());
    await form.getByLabel("开始", { exact: true }).fill("22:30");
    assert.equal(await form.getByLabel("次日结束").inputValue(), "08:00");
    await form.getByRole("radio", { name: "自定义上限" }).check();
    const limit = form.getByLabel("每天最多推送（条）");
    await limit.fill("101");
    const save = form.getByRole("button", { name: "保存推送设置" });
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

    const other = colorScheme === "dark" ? "light" : "dark";
    await page.emulateMedia({ colorScheme: other });
    await page.locator(`html[data-resolved-theme="${other}"]`).waitFor();
    await checkFit(page, dialog, form);
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();
    dialog = await openPanel(page, "定时任务");
    await dialog.locator(".watch-item").waitFor();
    await checkFit(page, dialog, dialog.locator(".watch-item"));
    await dialog.getByRole("button", { name: width === 390 ? "关闭抽屉" : "关闭", exact: true }).click();
    await page.getByRole("button", { name: /调整时间/ }).click();
    await page.waitForFunction(() => document.activeElement?.labels?.[0]?.textContent === "每日早报执行时间");
  });
}
