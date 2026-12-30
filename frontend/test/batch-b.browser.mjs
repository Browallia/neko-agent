import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import test, { after, before } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
let server, base, browser;
before(async () => {
  server = await preview({ root, preview: { host: "127.0.0.1", port: 0 } });
  base = `http://127.0.0.1:${server.httpServer.address().port}/`;
  browser = await chromium.launch({ executablePath: process.env.NEKO_CHROMIUM_PATH });
});
after(async () => { await browser?.close(); await server?.close(); });

const today = "2026-12-26T05:00:00Z";
const yesterday = "2026-12-25T05:00:00Z";
const sha = "aeca961caeee970c4b62111b719d6422b5a995f0";
const profile = "出行时优先选高铁，尽量留足换乘时间";
const habit = "回复先给结论，再列三条必要信息";
const oldHabit = "回复先写一段背景";
const sourceText = "以后回复请先给结论，出行尽量坐高铁。";
const current = {
  id: 18, slug: "travel", space_slug: "life", title: "周末出行手册", updated_at: today, summary: "换乘时留足两小时。", entities: [],
  conclusions: "## 出发前\n先确认车次。\n\n" + "计划。\n\n".repeat(35) + "### 返程安排\n提前两小时离开。",
  links: [], backlinks: [], timeline: [{ at: today, kind: "edit", delta: "更新返程安排" }], sources: [],
};
const past = {
  ...current, found: true, historical: true, snapshot_date: yesterday, resolved_sha: sha,
  summary: "换乘时留足一小时。", updated_at: yesterday, conclusions: current.conclusions.replace("提前两小时离开。", "提前一小时离开。"),
};
const turn = { id: 1, content: sourceText, reply: "记下了。", archived: 1, filed: 0, created_at: yesterday };
const referenced = { ...turn, id: 2, created_at: today, content: "帮我梳理周末旅行安排。", reply: "建议先订高铁，再按手册预留返程时间。", memory_refs: [
  { kind: "behavior", text: habit, source_message_id: 1 }, { kind: "behavior", text: oldHabit },
  { kind: "profile", text: profile, source_message_id: 1 }, { kind: "wiki", title: current.title, page_id: 18, as_of: sha },
] };

const daytime = '**日间模型路由习惯**：编写或修改代码（`task_kind="code"`）默认使用 `example-dev`（`sample-code`），设计评审走 `sample-review`，简单杂活走 `codex`。';
const nighttime = '**凌晨之后自动切夜间通道**：过了 `00:00` 将 `task_kind="code"` 与设计评审统一切换到 `sample` 系列模型；涉及界面改动时，先出桌面与手机高保真预览图给用户拍板，再进入编码。';
const review = '**评审与上线节奏**：较大改动完成后自动挂接只读评审，评审确认后一站式完成合入、构建核验与平滑重启。';
const isolate = '**工程隔离要求**：统一基于主仓库开独立 feature 分支与 `git worktree`，绝不直接改动主运行目录，较大改动自动挂接只读评审。';
const sceneTurn = { ...referenced, reply: "如果现在按你的习惯派一个新任务，日间写代码会优先走 **example-dev**，过了凌晨自动切 **sample** 系列，并统一开独立 worktree。", memory_refs: [
  { kind: "behavior", text: daytime, source_message_id: 1 }, { kind: "behavior", text: nighttime, source_message_id: 1 },
  { kind: "profile", text: isolate }, { kind: "wiki", title: "任务派发与评审上线清单", page_id: 18, as_of: sha },
] };
const sceneExcerpt = "以后过了凌晨十二点帮我自动切到 sample 系列，涉及界面改动都先出预览图给我拍板。";

async function setup(t, theme, width, scene = false) {
  const mobile = width === 390;
  const page = await browser.newPage({ viewport: { width, height: mobile ? (scene ? 1000 : 844) : 900 },
    isMobile: mobile, hasTouch: mobile, timezoneId: "Asia/Shanghai", reducedMotion: "reduce", serviceWorkers: "block" });
  t.after(() => page.close());
  page.setDefaultTimeout(6500);
  const requests = [], errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.addInitScript(theme => {
    localStorage.setItem("agentToken", "browser-test");
    localStorage.setItem("theme", theme);
    const original = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(input, location.href).pathname !== "/api/events") return original(input, init);
      const stream = new ReadableStream({ start(controller) {
        init.signal.addEventListener("abort", () => controller.close(), { once: true });
      } });
      return Promise.resolve(new Response(stream, { headers: { "Content-Type": "text/event-stream" } }));
    };
  }, theme);
  const instructions = "任务使用备用模型";
  const docs = { profile, behavior: habit, instructions };
  const snapshots = { profile: 11, behavior: 21, instructions: 31 };
  const versions = { profile: {}, behavior: { 20: oldHabit, 21: habit }, instructions: { 30: "任务使用已停用的旧模型" } };
  let wiki = current;
  const stats = { model: "default", models: { codex: "default" }, settings: { main_provider: "codex" }, usage: {} };
  const view = (kind) => {
    if (scene && kind !== "instructions") {
      const entries = (kind === "profile" ? [isolate] : [daytime, nighttime, review]).map((text, i) => ({
        text, line_no: i + 1, source_type: kind === "behavior" && i < 2 ? "user_chat" : "user_edit",
        ...(kind === "behavior" && i < 2 && { source_message_id: 1, source_excerpt: sceneExcerpt, message_available: true }),
        updated_at: i ? yesterday : today,
      }));
      return { kind, entries, content: entries.map(({ text }) => `- ${text}\n`).join(""), latest_snapshot_id: snapshots[kind], can_undo: true };
    }
    return {
      kind, content: docs[kind] ? `- ${docs[kind]}\n` : "", latest_snapshot_id: snapshots[kind], can_undo: true,
      entries: docs[kind] ? [{ text: docs[kind], line_no: 1, source_type: "user_chat", source_message_id: 1,
        source_excerpt: sourceText, message_available: true, updated_at: today }] : [],
    };
  };
  const remember = (kind, text) => {
    const previous = snapshots[kind];
    versions[kind][previous] = docs[kind];
    docs[kind] = text;
    snapshots[kind]++;
    return { ok: true, snapshot_id: snapshots[kind], undo_snapshot_id: previous };
  };
  await page.route("**/api/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.slice(5), method = request.method();
    const body = request.postData() ? request.postDataJSON() : undefined;
    requests.push({ path, method, body, query: url.search });
    const ok = json => route.fulfill({ json });
    const kind = /^memory\/(profile|behavior|instructions)(?:\/(snapshots|rollback))?$/.exec(path);
    if (kind) {
      const [, type, action] = kind;
      if (action === "snapshots") {
        const oldest = type === "instructions" ? versions.instructions[30] : oldHabit;
        return ok({ snapshots: [
          { id: snapshots[type], actor: "assistant", created_at: today, source_message_id: 1, added_lines: [`- ${docs[type]}`], removed_lines: [`- ${oldest}`] },
          { id: type === "instructions" ? 30 : 20, actor: "baseline", created_at: yesterday, added_lines: [`- ${oldest}`], removed_lines: [] },
        ] });
      }
      if (action === "rollback") {
        if (type === "instructions" && !body.skip_invalid_routes) return route.fulfill({ status: 409, json: {
          detail: { message: "历史版本包含不可用路由", invalid_routes: [{ text: "任务使用已停用的旧模型" }] },
        } });
        const receipt = remember(type, type === "instructions" ? "" : versions[type][body.snapshot_id ?? snapshots[type] - 1] ?? "");
        return ok({ ...view(type), ...receipt });
      }
      return ok(view(type));
    }
    if (path === "behavior" && method === "PUT") {
      remember("behavior", body.behavior.trim().replace(/^- /, ""));
      return ok({ behavior: view("behavior").content });
    }
    if (path === "memory/entry") {
      if (docs[body.kind] !== (body.text ?? body.old_text)) return route.fulfill({ status: 409, json: { detail: "记忆已变更" } });
      return ok(remember(body.kind, method === "PATCH" ? body.new_text : ""));
    }
    if (path === "wiki/18/history") return ok({ page_id: 18, snapshots: [{ sha: sha.slice(0, 8), date: yesterday, message: "不显示内部说明" }] });
    if (path === "wiki/18") {
      const asOf = url.searchParams.get("as_of");
      if (asOf === "2020-01-01") return ok({ found: false, historical: true, reason: "no_snapshot_before", earliest_snapshot_date: yesterday });
      return ok(asOf ? past : wiki);
    }
    if (path === "wiki/18/restore") {
      assert.deepEqual(body, { sha });
      wiki = { ...current, conclusions: past.conclusions, summary: past.summary };
      return ok(wiki);
    }
    const fixtures = {
      "messages": { ...stats, messages: [turn, scene ? sceneTurn : referenced] }, "chat/stats": stats, "messages/1": turn, "messages/2": scene ? sceneTurn : referenced,
      "spaces": [{ slug: "life", name: "生活", page_count: 1, archived: 0 }], "wiki": [wiki], "wiki/graph": { nodes: [], edges: [], spaces: [] }, "wiki/lint": { issues: [] },
      "briefing": { cards: [] }, "plugins": { items: [], available: [] }, "tasks": [], "echoes": [], "skills": [], "schedules": [],
      "subtasks": { items: [], cursor: 0, routes: {} },
    };
    return Object.hasOwn(fixtures, path) ? ok(fixtures[path]) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(base);
  await page.locator("#turn2").waitFor();
  assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
  return { page, requests, errors, docs };
}

async function checkLayout(page, selector) {
  const diagnostics = await page.locator(selector).evaluateAll(nodes => ({
    width: document.documentElement.scrollWidth, viewport: innerWidth,
    elements: nodes.filter(el => el.getClientRects().length).map(el => ({ width: el.clientWidth, scrollWidth: el.scrollWidth, name: el.className })),
  }));
  assert.ok(diagnostics.elements.length > 0);
  assert.ok(diagnostics.width <= diagnostics.viewport + 1, JSON.stringify(diagnostics));
  assert.deepEqual(diagnostics.elements.filter(el => el.scrollWidth > el.width + 1), [], JSON.stringify(diagnostics));
}
async function shot(page, name) {
  if (!process.env.NEKO_UI_SHOTS) return;
  await mkdir(process.env.NEKO_UI_SHOTS, { recursive: true });
  await page.screenshot({ path: join(process.env.NEKO_UI_SHOTS, `${name}.png`), animations: "disabled" });
}

test("desktop light: original message, old references, safe forget and preference history", async t => {
  const { page, requests, errors, docs } = await setup(t, "light", 1440);
  assert.equal(await page.locator("#turn1 .memory-capsule").count(), 0);
  assert.equal(requests.filter(({ path }) => path.startsWith("memory/")).length, 0);
  const capsule = page.locator("#turn2 .memory-capsule");
  await capsule.locator("summary").press("Enter");
  await capsule.getByText("后来已改", { exact: true }).waitFor();
  await checkLayout(page, ".memory-capsule, .memory-capsule-body");
  await shot(page, "batch-b-capsule-1440-light");
  const behavior = capsule.locator("li").filter({ hasText: habit });
  await behavior.locator(".memory-row-toggle").click();
  await behavior.getByRole("button", { name: "看原话" }).click();
  await page.locator("#turn1.flash").waitFor();
  await behavior.getByRole("button", { name: "修改" }).click();
  await behavior.getByRole("textbox").fill("回复先给结论，再列两条必要信息");
  await behavior.getByRole("button", { name: "保存", exact: true }).click();
  await page.getByText("已更新这条偏好").waitFor();
  await behavior.getByText(/这条偏好后来已变更/).waitFor();
  assert.equal(await behavior.getByRole("button", { name: "修改" }).count(), 0);

  const route = capsule.locator("li").filter({ hasText: profile });
  await route.locator(".memory-row-toggle").click();
  await route.getByRole("button", { name: "忘掉", exact: true }).click();
  await route.getByRole("button", { name: "确认忘掉" }).click();
  await page.getByText("已忘掉这条偏好").waitFor();
  await page.getByRole("button", { name: "撤销", exact: true }).click();
  await page.getByText("已找回这条偏好").waitFor();
  assert.equal(docs.profile, profile);
  assert.ok(requests.some(({ path, body }) => path === "memory/profile/rollback" && body.snapshot_id === 11));
  await route.getByRole("button", { name: "忘掉", exact: true }).click();
  await route.getByRole("button", { name: "确认忘掉" }).click();
  await page.getByText("已忘掉这条偏好").waitFor();
  docs.profile = "之后刚刚新增的记录";
  await page.getByRole("button", { name: "撤销", exact: true }).click();
  await page.getByText(/后来又有改动，未撤销/).waitFor();
  assert.equal(docs.profile, "之后刚刚新增的记录");

  await capsule.locator("summary").click();
  await page.locator("aside nav").getByRole("button", { name: "Dreaming 记忆", exact: true }).click();
  const settings = page.getByRole("region", { name: "回复风格与习惯" });
  const drawer = page.getByRole("dialog", { name: "Dreaming 记忆" });
  const row = settings.locator(".memory-row-toggle");
  const expectTraffic = async (from, expected) => {
    await settings.getByText("正在处理…", { exact: true }).waitFor({ state: "hidden" });
    // Let any follow-up revision effect run before inspecting the requests.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.deepEqual(requests.slice(from).filter(({ path }) => /^(memory\/(profile|behavior|entry|behavior\/rollback)|behavior)$/.test(path))
      .map(({ method, path }) => `${method} ${path}`), expected);
  };
  const check = "GET memory/behavior";
  const rollback = "POST memory/behavior/rollback";
  await row.waitFor();
  await drawer.getByRole("region", { name: "关于我" }).locator(".memory-row-toggle").waitFor();
  let start = requests.length;
  await settings.getByRole("button", { name: "撤回", exact: true }).click();
  await row.getByText(habit, { exact: true }).waitFor();
  await expectTraffic(start, [check, rollback]);
  await settings.getByRole("button", { name: "历史", exact: true }).click();
  const history = page.getByRole("dialog", { name: "回复风格与习惯 · 历史版本" });
  await history.getByRole("button", { name: /对话更新/ }).click();
  await history.getByText(oldHabit, { exact: true }).waitFor();
  await checkLayout(page, ".memory-history, .memory-history-body");
  await shot(page, "batch-b-memory-history-1440-light");
  await history.getByRole("button", { name: /原有版本/ }).click();
  await history.getByRole("button", { name: "恢复到此版本" }).click();
  start = requests.length;
  await history.getByRole("button", { name: "确认恢复" }).click();
  await row.getByText(oldHabit, { exact: true }).waitFor();
  await expectTraffic(start, [check, rollback]);

  await row.click();
  assert.equal(await row.getAttribute("aria-expanded"), "true");
  assert.equal(await row.locator(".memory-sr-only").innerText(), oldHabit);
  await settings.getByRole("button", { name: "修改", exact: true }).press("Enter");
  const editor = settings.getByRole("textbox");
  start = requests.length;
  await editor.fill("取消的草稿");
  await editor.press("Escape");
  await editor.waitFor({ state: "detached" });
  assert.equal(await drawer.isVisible(), true);
  await expectTraffic(start, []);
  await settings.getByRole("button", { name: "修改", exact: true }).press("Enter");
  assert.equal(await editor.inputValue(), oldHabit);
  const edited = "****更新后的偏好****：仍然先给结论";
  await editor.fill(edited);
  await editor.press("Control+Enter");
  await row.getByText("更新后的偏好", { exact: true }).waitFor();
  await expectTraffic(start, [check, "PATCH memory/entry", check]);
  await row.click();
  assert.equal(await row.innerText(), "更新后的偏好");

  await settings.getByRole("button", { name: "忘掉", exact: true }).click();
  start = requests.length;
  await settings.getByRole("button", { name: "确认忘掉", exact: true }).click();
  await row.waitFor({ state: "detached" });
  await expectTraffic(start, [check, "DELETE memory/entry", check]);
  await drawer.getByRole("button", { name: "撤销", exact: true }).click();
  await drawer.getByText("已找回这条偏好").waitFor();
  await row.getByText("更新后的偏好", { exact: true }).waitFor();
  await settings.getByRole("button", { name: "纯文本" }).click();
  await settings.getByRole("textbox").fill("- 回复先给一行结论");
  assert.equal(await settings.getByRole("button", { name: "撤回", exact: true }).isDisabled(), true);
  start = requests.length;
  await settings.getByRole("button", { name: "保存回复风格与习惯" }).click();
  await settings.getByRole("button", { name: "保存回复风格与习惯" }).waitFor();
  await settings.getByRole("button", { name: /^条目/ }).click();
  await settings.getByText("回复先给一行结论", { exact: true }).waitFor();
  await expectTraffic(start, [check, "PUT behavior", check]);
  assert.deepEqual(errors, []);
});

test("390px dark: historical citation, outline, date fallback, comparison and single-page restore", async t => {
  const { page, requests, errors } = await setup(t, "dark", 390);
  const capsule = page.locator("#turn2 .memory-capsule");
  await capsule.locator("summary").tap();
  await capsule.locator(".memory-row-toggle").first().tap();
  await capsule.getByRole("button", { name: "修改" }).waitFor();
  await checkLayout(page, ".memory-capsule, .memory-capsule-body");
  await shot(page, "batch-b-capsule-390-dark");
  await capsule.getByRole("button", { name: "看旧版" }).tap();
  await page.waitForURL(`**/#wiki/page/18?version=${sha}`);
  await page.getByText("提前一小时离开。", { exact: true }).waitFor();
  assert.equal(await page.locator(".wiki-bottom").getByRole("button", { name: "编辑", exact: true }).count(), 0);
  await checkLayout(page, ".wiki-toolbar, .wiki-version-strip, .wiki-version-actions, .wiki-bottom");
  await shot(page, "batch-b-wiki-history-390-dark");
  await page.locator(".wiki-bottom").getByRole("button", { name: "大纲" }).tap();
  await page.getByRole("dialog", { name: "专页大纲" }).getByRole("button", { name: "返程安排" }).tap();
  await page.waitForFunction(() => document.activeElement?.textContent === "返程安排");
  await page.getByRole("button", { name: "与最新版对比" }).tap();
  await page.getByRole("heading", { name: "与最新版对比" }).waitFor();
  await page.locator(".trust-removed").getByText("提前一小时离开。", { exact: true }).waitFor();
  await page.locator(".trust-added").getByText("提前两小时离开。", { exact: true }).waitFor();
  await checkLayout(page, ".wiki-version-comparison, .wiki-change");
  await shot(page, "batch-b-wiki-compare-390-dark");
  assert.ok(requests.every(({ path, method }) => !path.startsWith("wiki") || method === "GET"));

  await page.locator(".wiki-bottom").getByRole("button", { name: "此页历史" }).tap();
  const history = page.getByRole("dialog", { name: "此页历史" });
  await history.getByLabel("回看日期").fill("2020-01-01");
  await history.getByRole("button", { name: "查看这一天" }).tap();
  await page.getByText(/所选日期还没有历史记录/).waitFor();
  await page.getByRole("button", { name: "选择其他日期" }).tap();
  await history.locator(".wiki-page-history-list button").tap();
  await page.getByText("提前一小时离开。", { exact: true }).waitFor();
  page.once("dialog", dialog => dialog.dismiss());
  await page.getByRole("button", { name: "仅恢复此页" }).tap();
  assert.equal(requests.filter(({ path }) => path === "wiki/18/restore").length, 0);
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: "仅恢复此页" }).tap();
  await page.waitForURL("**/#wiki/page/18");
  await page.getByText("已恢复这一页，其他专页未改动").waitFor();
  assert.deepEqual(requests.filter(({ path, method }) => path.startsWith("wiki") && method !== "GET").map(({ path }) => path), ["wiki/18/restore"]);

  await page.getByRole("button", { name: "返回主会话" }).tap();
  await page.locator("header .brand").tap();
  await page.locator(".sidebar-settings").tap();
  await page.locator("#settings-routing > summary").tap();
  const routing = page.getByRole("region", { name: "模型分配偏好" });
  await routing.getByRole("button", { name: "历史", exact: true }).tap();
  const routingHistory = page.getByRole("dialog", { name: "模型分配偏好 · 历史版本" });
  await routingHistory.getByRole("button", { name: /原有版本/ }).tap();
  await routingHistory.getByText("任务使用已停用的旧模型", { exact: true }).waitFor();
  await checkLayout(page, ".memory-history, .memory-history-body");
  const sheet = await routingHistory.boundingBox();
  assert.ok(Math.abs(sheet.y + sheet.height - 844) <= 2, JSON.stringify(sheet));
  await shot(page, "batch-b-memory-history-390-dark");
  await routingHistory.getByRole("button", { name: "关闭", exact: true }).tap();
  await routing.getByRole("button", { name: "撤回", exact: true }).tap();
  await routing.getByText("任务使用已停用的旧模型").waitFor();
  await routing.getByRole("button", { name: "跳过不可用项并恢复" }).tap();
  await routing.getByText("暂无可单独查看的条目。", { exact: false }).waitFor();
  await checkLayout(page, ".memory-setting, .memory-setting-tools");
  assert.deepEqual(requests.filter(({ path }) => path === "memory/instructions/rollback").map(({ body }) => body), [{}, { skip_invalid_routes: true }]);
  assert.deepEqual(errors, []);
});

for (const [theme, width] of [["light", 1440], ["light", 390], ["dark", 390]]) {
  test(`${width}px ${theme}: memory redesign clamps previews, reveals excerpts and keeps tools on one line`, async t => {
    const { page, errors } = await setup(t, theme, width, true);
    const capsule = page.locator("#turn2 .memory-capsule");
    await capsule.locator("summary").click();
    assert.deepEqual(await capsule.evaluate(el => {
      const css = getComputedStyle(el);
      return [css.fontSize, css.lineHeight, css.whiteSpace];
    }), ["13px", "19.76px", "normal"]);
    const capsuleToggles = capsule.locator(".memory-row-toggle");
    await capsuleToggles.first().waitFor();
    assert.equal(await capsuleToggles.filter({ has: page.locator(".is-clamped") }).count(), 3);
    assert.equal(await capsule.locator("[aria-expanded=true]").count(), 0);
    assert.equal(await capsule.locator("blockquote").count(), 0);
    await capsuleToggles.nth(1).press("Enter");
    await capsule.locator("blockquote").getByText(sceneExcerpt, { exact: true }).waitFor();
    assert.equal(await capsule.locator("[aria-expanded=true]").count(), 1);
    assert.equal(await capsuleToggles.nth(0).locator(".is-clamped").evaluate(el => getComputedStyle(el).webkitLineClamp), "2");
    assert.doesNotMatch(await capsule.innerText(), /\*\*|`/);
    await checkLayout(page, ".memory-capsule, .memory-capsule-body, .memory-capsule-detail, .memory-entry-actions");
    assert.equal(await capsuleToggles.nth(1).evaluate(el => el === document.activeElement), true);
    await capsuleToggles.nth(1).blur();
    await page.mouse.move(0, 0);
    await memoryShot(page.locator("#turn2 .reply-body"), `memory-capsule-${width}-${theme}`);
    await capsule.getByRole("button", { name: "修改", exact: true }).click();
    const editor = capsule.getByRole("textbox");
    assert.equal(await editor.inputValue(), nighttime);
    const height = (await editor.boundingBox()).height;
    await editor.fill(nighttime.repeat(4));
    assert.ok((await editor.boundingBox()).height > height);
    await capsule.getByRole("button", { name: "取消", exact: true }).click();

    if (width === 390) await page.locator("header .brand").tap();
    await page.locator("aside nav").getByRole("button", { name: "Dreaming 记忆", exact: true }).click();
    const settings = page.getByRole("region", { name: "回复风格与习惯" });
    const settingsToggles = settings.locator(".memory-row-toggle");
    await settingsToggles.first().waitFor();
    assert.equal(await settings.locator("blockquote").count(), 0);
    await settingsToggles.nth(1).click();
    await settings.locator("blockquote").getByText(sceneExcerpt, { exact: true }).waitFor();
    assert.doesNotMatch(await settings.innerText(), /\*\*|`/);
    await checkLayout(page, ".memory-setting, .memory-setting-tools, .memory-setting-detail, .memory-source-card");
    const positions = await settings.locator(".memory-setting-tools button").evaluateAll(buttons => buttons.map(el => el.getBoundingClientRect().top));
    assert.ok(Math.max(...positions) - Math.min(...positions) <= 3, JSON.stringify(positions));
    await memoryShot(settings.locator(".."), `memory-settings-${width}-${theme}`);
    await settings.getByRole("button", { name: "修改", exact: true }).press("Enter");
    const settingsEditor = settings.getByRole("textbox");
    const focus = await settingsEditor.evaluate(el => {
      const css = getComputedStyle(el);
      const luminance = color => color.match(/\d+/g).slice(0, 3).map(value => {
        const c = Number(value) / 255;
        return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
      }).reduce((sum, value, i) => sum + value * [0.2126, 0.7152, 0.0722][i], 0);
      const outline = luminance(css.outlineColor);
      const background = luminance(getComputedStyle(el.closest(".memory-setting-detail")).backgroundColor);
      return { visible: el.matches(":focus-visible"), style: css.outlineStyle, width: css.outlineWidth,
        contrast: (Math.max(outline, background) + 0.05) / (Math.min(outline, background) + 0.05) };
    });
    assert.ok(focus.visible && focus.style === "solid" && focus.width === "2px" && focus.contrast >= 3, JSON.stringify(focus));
    await settingsEditor.press("Escape");
    await settingsEditor.waitFor({ state: "detached" });
    assert.equal(await page.getByRole("dialog", { name: "Dreaming 记忆" }).isVisible(), true);
    assert.deepEqual(errors, []);
  });
}

async function memoryShot(locator, name) {
  if (!process.env.NEKO_UI_SHOTS) return;
  await mkdir(process.env.NEKO_UI_SHOTS, { recursive: true });
  await locator.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
  await locator.page().screenshot({ path: join(process.env.NEKO_UI_SHOTS, `${name}.png`), animations: "disabled" });
}
