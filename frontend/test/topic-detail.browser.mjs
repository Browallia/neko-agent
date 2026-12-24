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
  url = `http://127.0.0.1:${server.httpServer.address().port}`;
});
after(async () => server?.close());

const stamp = "2026-12-23T16:20:00+08:00";
const headline = "版本交接与验证";
const waiting = "供应商确认交接日期";
const summary = {
  id: 25, space_slug: "pa", title: headline, status: "active", pinned: true, locked: false,
  summary: "已跑完回归，待确认交接日期。", progress: "前端与后端构建均已核验。", conclusion: "", last_activity_at: stamp,
  subtask_count: 1, turn_count: 2, todo_count: 1, open_todo_count: 1, wait_state: "waiting_external", wait_note: waiting,
};
const detail = {
  turns: [
    { id: 72, content: "请执行版本交接检查", reply_excerpt: "已派发 · " + "UnbrokenText".repeat(20), created_at: stamp, subtask_ids: [8] },
    { id: 71, content: "收到", reply_excerpt: "", created_at: stamp, is_noise: true, subtask_ids: [] },
  ],
  subtasks: [{ id: 8, title: "执行全量回归", status: "done", message_id: 72, anchor_message_id: 72,
    result_message_id: 73, conclusion: "全量通过。" }],
  todos: [{ message_id: 72, status: "todo", content: "安排发布", created_at: stamp }],
  next_action_items: [{ text: "等待供应商确认后交接", evidence_kind: "external_wait", source_message_id: 72 }],
};

async function setup(page, theme = "light", palette = "tide") {
  const errors = [], requests = [];
  let topic = { ...summary };
  let openTodo = true;
  const msg = (id, fields) => ({ id, content: "测试内容", reply: "原文回复。", created_at: stamp, domain: "pa", archived: 1, filed: 0, ...fields });
  let turns = [msg(70, { content: "补充话题验证记录" }),
    msg(71, { content: "仅聊天内容", domain: null, archived: 0 }),
    msg(72, { content: "请执行版本交接检查", topic_id: 25, topic_title: headline, topic_status: "active" }),
    msg(73, { content: "", reply: "全量通过。", callback_subtask_id: 8, callback_status: "done" })];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.addInitScript(([theme, palette]) => {
    localStorage.setItem("agentToken", "browser-test");
    localStorage.setItem("theme", theme);
    localStorage.setItem("palette", palette);
    const fetch = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(input, location.href).pathname !== "/api/events") return fetch(input, init);
      return Promise.resolve(new Response(new ReadableStream({ start(controller) {
        window.emitTopicEvent = (type) => controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({ type })}\n\n`));
        init.signal.addEventListener("abort", () => controller.close(), { once: true });
      } }), { headers: { "Content-Type": "text/event-stream" } }));
    };
  }, [theme, palette]);
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    const body = method === "PATCH" ? route.request().postDataJSON() : null;
    requests.push({ pathname, method, params: Object.fromEntries(searchParams), body });
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/spaces") return ok([{ slug: "pa", name: "PA", archived: 0, page_count: 0 }]);
    if (pathname === "/api/messages") return ok({ models: {}, messages: turns });
    if (pathname === "/api/chat/stats") return ok({ models: {} });
    if (pathname === "/api/briefing") return ok({ cards: [] });
    if (pathname === "/api/plugins") return ok({ items: [], available: [], workspace_nav: [] });
    if (["/api/dreams", "/api/tasks", "/api/schedules", "/api/skills"].includes(pathname)) return ok([]);
    if (pathname === "/api/spaces/pa/topics") {
      const topics = [topic];
      if (searchParams.get("status") === "active") {
        topics.push(...Array.from({ length: 20 }, (_, n) => ({ ...summary, id: 100 + n, title: `其他进行中的话题 ${n + 1}` })));
      }
      return ok({ space_slug: "pa", topics, ungrouped_turns: [] });
    }
    if (pathname === "/api/topics/25") {
      if (method === "PATCH") { topic = { ...topic, ...body }; return ok(topic); }
      return ok({ ...topic, ...detail, todos: detail.todos.map((todo) => ({ ...todo, status: openTodo ? "todo" : "done" })) });
    }
    if (pathname === "/api/tasks/72" && method === "PATCH") {
      openTodo = !body.done;
      return ok({ id: 72, status: openTodo ? "todo" : "done" });
    }
    if (pathname.startsWith("/api/messages/")) {
      const id = Number(pathname.split("/").pop());
      if (method === "PATCH") turns = turns.map((turn) => turn.id === id ? { ...turn, ...body, topic_title: headline } : turn);
      const turn = turns.find((turn) => turn.id === id);
      if (turn) return ok(turn);
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto(url);
  return { requests, errors, section: page.locator(".topic-detail"), list: page.locator(".space-topics") };
}

test("desktop: footer and summary list open the two tracks; progress bursts never fetch the list", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 940 } });
    const { section, list, requests, errors } = await setup(page);
    const entry = page.getByRole("button", { name: `进入话题：${headline}` });
    await entry.waitFor();
    const wiki = page.locator("#turn72").getByRole("button", { name: "写入 Wiki", exact: true });
    const style = (button) => button.evaluate((node) => {
      const { color, backgroundColor, borderRadius, fontSize, height, gap } = getComputedStyle(node);
      return { color, backgroundColor, borderRadius, fontSize, height, gap };
    });
    assert.equal(await entry.textContent().then((text) => text.trim()), "话题");
    assert.equal(await entry.getAttribute("title"), headline);
    assert.deepEqual(await style(entry), await style(wiki));
    const hover = async (button) => {
      await button.hover();
      await button.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)));
      return style(button);
    };
    const wikiRest = await style(wiki);
    const wikiHover = await hover(wiki);
    assert.notEqual(wikiHover.backgroundColor, wikiRest.backgroundColor);
    assert.deepEqual(await hover(entry), wikiHover);
    assert.equal(requests.filter((request) => /\/api\/(topics\/|spaces\/pa\/topics)/.test(request.pathname)).length, 0);
    assert.equal(await page.locator("#turn71 .turn-topic-entry").count(), 0);
    await entry.click();
    await page.waitForURL("**/#topic/25?message=72");
    await section.getByRole("heading", { name: headline }).waitFor();
    const left = await section.locator(".topic-detail-turns").boundingBox();
    const right = await section.locator(".topic-detail-background").boundingBox();
    assert.ok(right.x > left.x + left.width && Math.abs(right.y - left.y) < 1);
    await section.getByRole("button", { name: "返回主会话" }).click();
    await entry.waitFor();

    const toggle = page.locator("aside").getByRole("button", { name: "自动归类", exact: true });
    if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
    await page.locator("#nav-spaces").getByRole("button", { name: "PA", exact: true }).click();
    await list.waitFor();
    const listRequests = () => requests.filter((request) => request.pathname === "/api/spaces/pa/topics");
    assert.equal(listRequests()[0].params.view, "summary");
    assert.equal(await list.locator(".topic-card details").count(), 0);
    const beforeProgress = listRequests().length;
    await page.evaluate(() => {
      for (let i = 0; i < 25; i++) {
        window.emitTopicEvent("subtasks");
        window.emitTopicEvent("subtask_progress");
      }
    });
    await page.waitForTimeout(430);
    assert.equal(listRequests().length, beforeProgress);
    await page.evaluate(() => { for (let i = 0; i < 10; i++) window.emitTopicEvent("topics"); });
    await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/spaces/pa/topics");
    assert.equal(listRequests().length, beforeProgress + 1);
    const search = page.getByRole("searchbox", { name: "搜索空间记录" });
    await search.fill("交接");
    await page.waitForResponse((response) => new URL(response.url()).searchParams.get("q") === "交接");
    await list.getByRole("button", { name: /进入话题/ }).click();
    await page.waitForURL("**/#topic/25?space=pa");
    await section.getByRole("button", { name: "返回自动归类" }).waitFor();
    await page.goBack();
    await list.waitFor();
    assert.equal(await search.inputValue(), "交接");
    await list.getByRole("button", { name: /进入话题/ }).click();
    await section.getByRole("button", { name: "查看回传结果" }).click();
    const callback = page.locator("#turn73.callback-turn");
    await callback.locator(".turn-toolbar").waitFor();
    assert.equal(await callback.locator(".turn-topic-entry").count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

for (const [name, engine] of [["Chromium", chromium], ["WebKit", webkit]]) {
  test(`${name}: topic picker closes outside and on Escape, but allows scrolling, search and assignment`, async () => {
    const browser = await engine.launch();
    try {
      const page = await browser.newPage({ viewport: { width: 1440, height: 940 } });
      const { requests, errors } = await setup(page);
      const turn = page.locator("#turn70");
      const trigger = turn.getByRole("button", { name: "归入话题", exact: true });
      const popup = turn.locator(".turn-topic-picker");
      const search = popup.getByRole("searchbox", { name: "搜索话题" });
      const option = popup.getByRole("button", { name: new RegExp(headline) });
      await trigger.click();
      await option.waitFor();
      await turn.getByText("补充话题验证记录", { exact: true }).click();
      await popup.waitFor({ state: "detached" });
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");

      await trigger.click();
      await option.waitFor();
      await page.keyboard.press("Escape");
      await popup.waitFor({ state: "detached" });
      assert.equal(await trigger.evaluate((node) => node === document.activeElement), true);

      await trigger.press("Enter");
      await option.waitFor();
      await popup.click({ position: { x: 3, y: 10 } }); // non-focusable padding in the scroll container
      await popup.hover();
      await page.mouse.wheel(0, 120);
      await page.waitForFunction(() => document.querySelector("#turn70 .turn-topic-picker")?.scrollTop > 0);
      await search.click();
      await search.fill(" 交接 ");
      assert.equal(await popup.getByRole("button").count(), 1);
      await option.click();
      await popup.waitFor({ state: "detached" });
      await turn.getByRole("button", { name: `进入话题：${headline}` }).waitFor();
      assert.deepEqual(requests.filter(({ method, pathname }) => method === "PATCH" && pathname === "/api/messages/70")
        .map(({ body }) => body), [{ topic_id: 25 }]);
      assert.deepEqual(errors, []);
    } finally { await browser.close(); }
  });
}

for (const palette of ["tide", "hearth", "ink"]) {
  test(`WebKit 390px: tabs, task link, todo and zero overflow in ${palette} light/dark`, async () => {
    const browser = await webkit.launch();
    try {
      for (const theme of ["light", "dark"]) {
        const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true });
        const { section, errors } = await setup(page, theme, palette);
        const entry = page.getByRole("button", { name: `进入话题：${headline}` });
        await entry.waitFor();
        const noOverflow = async () => {
          assert.deepEqual(await page.evaluate(() => [document.documentElement.scrollWidth, document.querySelector("main").scrollWidth]), [390, 390]);
          assert.equal(await page.locator("html").getAttribute("data-palette"), palette);
          assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
        };
        await noOverflow();
        const assertActionRow = async (turn, name) => {
          const actions = await Promise.all(["写入 Wiki", "转为待办", name].map((label) =>
            turn.getByRole("button", { name: label, exact: true }).evaluate((node) => {
              const { x, y, width, height } = node.getBoundingClientRect();
              return { x, y, width, height, fontSize: getComputedStyle(node).fontSize };
            })));
          assert.ok(actions.every(({ y, width, height, fontSize }) =>
            Math.abs(y - actions[0].y) < 1 && width >= 44 && height >= 44 && fontSize === "12px"));
          assert.ok(actions[0].x < actions[1].x && actions[1].x < actions[2].x);
        };
        await assertActionRow(page.locator("#turn72"), `进入话题：${headline}`);
        const unassigned = page.locator("#turn70");
        await assertActionRow(unassigned, "归入话题");
        await unassigned.getByRole("button", { name: "归入话题" }).tap();
        const picker = unassigned.getByRole("searchbox", { name: "搜索话题" });
        await picker.waitFor();
        await noOverflow();
        await page.keyboard.press("Escape");
        await picker.waitFor({ state: "detached" });
        await entry.click();
        const tabs = section.getByRole("tablist");
        await tabs.waitFor();
        assert.deepEqual(await tabs.getByRole("tab").allTextContents(), ["对话 2", "子任务 1", "待办 2"]);
        assert.equal(await section.getByRole("heading", { name: "后台子任务" }).isVisible(), false);
        await noOverflow();
        await section.getByRole("button", { name: /#8 执行全量回归/ }).click();
        assert.equal(await tabs.getByRole("tab", { name: "子任务 1" }).getAttribute("aria-selected"), "true");
        await section.getByRole("button", { name: "定位派发原文" }).waitFor();
        await noOverflow();
        await tabs.getByRole("tab", { name: "待办 2" }).click();
        const todo = section.getByRole("checkbox", { name: "安排发布" });
        await todo.check();
        assert.equal(await todo.isChecked(), true);
        await noOverflow();
        await section.getByRole("button", { name: "标记完成" }).click();
        await section.getByRole("button", { name: "恢复进行" }).waitFor();
        await section.getByRole("button", { name: "恢复进行" }).click();
        await section.getByRole("button", { name: "标记完成" }).waitFor();
        assert.deepEqual(errors, []);
        await page.close();
      }
    } finally { await browser.close(); }
  });
}
