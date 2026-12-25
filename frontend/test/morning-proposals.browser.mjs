import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

test("375px morning briefing resolves proposals in both the feed and the Dreaming drawer", async (t) => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  t.after(() => server.close());
  await server.listen();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 375, height: 812 }, hasTouch: true });
  page.setDefaultTimeout(8_500);

  const day = "2026-12-22";
  const items = [
    { id: "skill", kind: "skill", title: "发布验证".repeat(12), text: "准备发布时先核对变更记录" },
    { id: "rule", kind: "route", text: "将工作发布记录归入工作空间" },
    { id: "pref", kind: "preference", text: "保留简洁的发布说明" },
  ];
  const resolved = new Map();
  const pending = () => items.filter((item) => !resolved.has(item.id));
  const turn = () => ({
    id: 1, content: "", reply: "", created_at: day + "T09:00:00+08:00", system_record: true,
    morning_briefing: { date: day, sections: [{ kind: "proposals", count: pending().length, items: pending() }] },
  });
  await page.addInitScript(() => localStorage.setItem("agentToken", "browser-test"));
  await page.route("**/api/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const reply = (json) => route.fulfill({ json });
    const id = /^\/api\/proposals\/(.+)\/resolve$/.exec(pathname)?.[1];
    if (id) {
      const { action } = route.request().postDataJSON();
      resolved.set(id, action);
      return reply({ id, action });
    }
    if (pathname === "/api/messages") return reply({ messages: [turn()], models: {} });
    if (pathname === "/api/messages/1") return reply(turn());
    if (pathname === "/api/chat/stats") return reply({ models: {}, model: "test" });
    if (pathname === "/api/briefing") return reply({
      date: day, morning_enabled: false,
      cards: pending().map((item) => ({ ...item, proposal_kind: item.kind, kind: "proposal" })),
    });
    if (pathname === "/api/dreams") return reply([{ day, memory: "", report: {
      version: 2, day, headline: "发布摘要", topics: [], todos: [], insights: [],
      stats: { active_topics: 0, open_todos: 0, proposals: pending().length, reclassified_turns: 0 },
      proposals: items.map((item) => ({ ...item, status: resolved.get(item.id) === "accept" ? "accepted"
        : resolved.has(item.id) ? "rejected" : "pending" })),
      brief_note: "", conflicts_text: "",
    } }]);
    if (["/api/spaces", "/api/tasks", "/api/skills", "/api/echoes"].includes(pathname)) return reply([]);
    return route.fulfill({ status: 404, json: {} });
  });

  await page.goto("http://127.0.0.1:" + server.httpServer.address().port);
  const proposals = page.locator(".morning-proposals");
  const rows = proposals.locator(".morning-proposal");
  await rows.nth(1).waitFor();
  assert.equal(await rows.count(), 2);
  assert.equal(await rows.evaluateAll((elements) => elements.every((row) => {
    const actions = Array.from(row.querySelectorAll("button"), (button) => button.getBoundingClientRect());
    const bounds = row.getBoundingClientRect();
    return bounds.right <= 375 && actions.every((button) => button.right <= bounds.right)
      && actions[0].top === actions[1].top;
  })), true);
  await proposals.getByRole("button", { name: "展开其余 1 条" }).click();
  await rows.nth(2).waitFor();
  await rows.nth(0).getByRole("button", { name: "先不用" }).click();
  await rows.nth(2).waitFor({ state: "detached" });
  assert.equal(resolved.get("skill"), "dismiss");

  await proposals.getByRole("button", { name: "查看详情" }).click();
  const drawer = page.getByRole("dialog").filter({ has: page.getByText("偏好建议", { exact: true }) });
  const rule = drawer.locator(".card").filter({ hasText: items[1].text });
  await rule.getByRole("button", { name: "记下来" }).click();
  await rule.waitFor({ state: "detached" });
  assert.equal(resolved.get("rule"), "accept");
  assert.equal(await rows.count(), 1);
  assert.match(await rows.first().textContent(), /保留简洁的发布说明/);
});

test("Tide brief switches from live actions to the matching day and keeps the report readable at 390px", async (t) => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  t.after(() => server.close());
  await server.listen();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce" });
  page.setDefaultTimeout(8500);
  await page.addInitScript(() => { localStorage.theme = "dark"; localStorage.agentToken = "browser-test"; });
  const day = "2026-12-21";
  const brief = { date: day, headline: "当天摘要", sections: [
    { kind: "echoes", items: [{ id: 7 }] },
    { kind: "plugin_sections", items: [{ plugin_id: "health", section_id: "sleep", title: "健康与运动",
      metrics: [{ label: "昨夜睡眠", value: "7时42分" }, { label: "昨日步数", value: "8,426步" }, { label: "运动时长", value: "36分钟" }],
      sparkline: { label: "近 7 天睡眠", values: [6.6, 7.3, 6.9, 8.1, 7.4, 7.1, 7.7], unit: "小时" },
      ask_prompt: "解读本周睡眠", detail_view: { view_id: "health" },
    }] },
  ] };
  await page.route("**/api/**", route => {
    const { pathname, searchParams } = new URL(route.request().url());
    const responses = {
      "/api/messages": { messages: [{ id: 1, created_at: day, content: "", reply: "", morning_briefing: brief }], models: {} },
      "/api/briefing": { cards: [], date: searchParams.get("date") || "2026-12-22", morning_briefing: brief },
      "/api/briefing/calendar": { month: "2026-12", dates: [day], days: [{ date: day, has_plugin: true }] },
      "/api/dreams": [{ day, memory: "记忆内容", report: null }],
      "/api/spaces": [], "/api/tasks": [], "/api/schedules": [], "/api/skills": [],
    };
    return responses[pathname] ? route.fulfill({ json: responses[pathname] }) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
  const briefCard = page.locator(".morning-briefing");
  await briefCard.getByText("当天摘要").waitFor();
  const columns = () => briefCard.locator(".morning-columns").evaluate(el => getComputedStyle(el).gridTemplateColumns.split(" ").length);
  assert.equal(await columns(), 1);
  await briefCard.getByRole("button", { name: "插件与记忆" }).click();
  const trend = briefCard.getByRole("img", { name: /近 7 天睡眠/ });
  assert.equal(await trend.locator("circle").count(), 7);
  assert.equal(await briefCard.locator(".briefing-trend-axis").textContent(), "二三四五六日一");
  for (const width of [390, 320, 768, 1360]) {
    await page.setViewportSize({ width, height: 844 });
    assert.equal(await columns(), width < 700 ? 1 : 2);
    const chart = await trend.boundingBox();
    assert.ok(chart.width > 210 && chart.height > 28);
    assert.ok(await briefCard.locator(".briefing-plugin-metrics").evaluate(el =>
      new Set([...el.children].map(child => child.offsetTop)).size === 1 && el.scrollWidth <= el.clientWidth));
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await briefCard.getByRole("button", { name: "让 Neko 解读" }).click();
  assert.equal(await page.locator(".composer textarea[aria-label=消息]").inputValue(), "解读本周睡眠");
  await briefCard.getByText("简报回看").click();
  const selected = page.locator('.briefing-day-pill[aria-pressed="true"]');
  assert.equal(await selected.getAttribute("title"), `${day} · 含插件内容`);
  assert.equal(await selected.evaluate(el => getComputedStyle(el, "::after").content), "none");
  assert.equal(await page.getByLabel("选择简报日期").inputValue(), day);
  await page.keyboard.press("Escape");
  await briefCard.getByRole("button", { name: "查看完整 Dreaming" }).click();
  await page.locator(".dream-details").getByText("记忆内容").waitFor();
  await page.locator(".dream-hero").click();
  assert.ok(await page.locator(".dream-details").evaluate(el => el.inert && !el.offsetHeight));
  assert.ok(await page.locator("dialog[open] > .app-drawer-body").evaluate(el => el.scrollWidth === el.clientWidth));
  await page.keyboard.press("Escape");
  await page.setViewportSize({ width: 1360, height: 900 });
  assert.equal(await columns(), 2);
});
