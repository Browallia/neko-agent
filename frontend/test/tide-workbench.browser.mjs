import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { chromium } from "playwright";

const model = "route/Gemini-2.5";
const tasks = ["done", "running", "queued"].map((status, i) => ({
  id: i + 1, depends_on: i ? [i] : [], message_id: 2, status, title: ["检查日程", "查找交通方案", "整理行程"][i],
  target_provider: "codex", target_model: model, step_count: i < 2 ? 3 : 0,
  progress: i === 1 ? "正在读取出发时刻" : null, attempt: 1, tokens: 0,
  runner_meta: i === 0 ? JSON.stringify({ duration_ms: 32000 }) : null,
}));
const context = {
  active_turns: 3, uncompacted_turns: 3, uncompacted_chars: 3200, usage_pct: 48,
  context_tokens: 4800, soft_limit_tokens: 7000, rotate_limit_tokens: 10000, keep_recent_turns: 4,
};
const stats = {
  model, provider_efforts: { codex: { [model]: ["low", "high"] } }, models: { codex: model, claude: "default", agy: "default" },
  settings: { effective_effort: "high", main_provider: "codex", context_rotate_max_tokens: "10000", context_idle_rotate_hours: "4" },
  usage: {}, remaining: null, context_state: context,
};
const pluginSlot = {
  plugin_id: "demo", id: "projects", label: "项目工作台", route_hash: "#demo-projects",
  entry: "ui/workbench.js", style: "ui/workbench.css", fingerprint: "sample", badge_count: 1,
};
const plugins = { items: [{
  manifest: { id: "demo", name: "示例插件" }, status: "active", enabled: true, workspace_nav: [pluginSlot],
}], available: [] };
const messages = [
  { id: 1, content: "周末的日程安排", reply: "这周末可以安排一次短途旅行。" },
  { id: 2, content: "把交通也加上", reply: "我会核对交通时间。", subtasks: tasks },
  { id: 3, content: "再加一个备选", reply: "", steer_status: "running" },
  { id: 4, content: "", reply: "", steer_status: "done",
    attention_cards: [{ title: "项目状态已更新", summary: "来自插件", receipts: ["检查完成"] }] },
].map(turn => ({ ...turn, created_at: new Date().toISOString(), archived: 0, filed: 0 }));

test("Tide workbench keeps real controls accessible at desktop and phone widths", async () => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  const browser = await chromium.launch();
  try {
    for (const width of [1312, 768, 390, 320]) {
      const phone = width <= 768;
      const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: "reduce" });
      const errors = [];
      const sent = [];
      let offlineDecisions;
      page.on("pageerror", e => errors.push(e.message));
      page.setDefaultTimeout(8000);
      await page.addInitScript(theme => localStorage.theme = theme, width === 390 ? "dark" : "light");
      await page.route("**/api/**", async route => {
        const path = new URL(route.request().url()).pathname;
        if (route.request().method() === "POST") {
          sent.push([path, route.request().postData()]);
          if (path === "/api/chat/send") {
            return route.fulfill({ json: { turn: { id: 7, content: "批准", reply: "已记录你的决定。", created_at: new Date().toISOString(), steer_status: "done" } } });
          }
          return route.fulfill({ json: {} });
        }
        if (path === "/api/plugins/demo/ui/ui/workbench.js") return route.fulfill({
          contentType: "text/javascript", body: 'export default sdk => () => sdk.React.createElement("h2", {className:"demo-projects"}, "独立项目页面");',
        });
        if (path === "/api/plugins/demo/ui/ui/workbench.css") return route.fulfill({
          contentType: "text/css", body: ".demo-projects { padding: 8px; }",
        });
        const data = {
          "/api/messages": { ...stats, messages, generating_message_id: 3, generating_status: "读取候选路线" },
          "/api/chat/stats": stats, "/api/context": context,
          "/api/subtasks": { items: tasks, cursor: 1, routes: {} }, "/api/subtasks/events": [],
          "/api/subtasks/2/execution": { ...tasks[1], steps: [], messages: [] },
          "/api/providers/auth": { agy: { status: "ready" }, codex: { status: "ready" }, deepseek: { status: "ready" } },
          "/api/quotas": {
            ...Object.fromEntries(Object.keys(stats.models).map(key => [key, { source: key, rings: [
              { label: "5h", percent: 78, reset: new Date(Date.now() + 5_400_000).toISOString() },
              { label: "weekly", percent: 42 },
            ] }])),
            deepseek: { source: "API", rings: [{ label: "CNY", amount: "9.30" }] },
          },
          "/api/tasks": [], "/api/spaces": [], "/api/briefing": { cards: [] },
          "/api/runtime/usage": [{ provider: "claude", runs: 21, failed: 1, ttft_ms: 840, input_tokens: 310,
            output_tokens: 119, cached_input_tokens: 80, cache_observed_input_tokens: 100, tool_calls: 5, tool_errors: 1 }], "/api/version": { current_version: "1.1.0", pending_update: {} }, "/api/plugins": plugins,
        };
        if (offlineDecisions && ["/api/messages", "/api/chat/stats"].includes(path)) {
          return route.fulfill({ json: { ...stats, model: null, models: {}, messages: offlineDecisions } });
        }
        if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync","online_count":2}\n\n' });
        return route.fulfill({ json: data[path] ?? { items: [] } });
      });
      await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
      const track = page.locator(".task-track");
      await track.waitFor();
      const workbenchNav = page.locator(phone ? ".workspace-mobile-nav" : "aside .workspace-nav");
      await workbenchNav.getByText("1", { exact: true }).waitFor();
      const reminder = page.locator("#turn4");
      assert.equal(await reminder.locator(".attention-card").count(), 1);
      assert.equal(await reminder.locator(".mine, .reply").count(), 0);
      assert.equal(await reminder.locator("details").getAttribute("open"), null);
      const trigger = page.locator(".mp-trigger");
      assert.equal(await trigger.locator(".mp-trigger-title").isVisible(), !phone);
      assert.equal(await trigger.locator(".mp-mobile-effort").isVisible(), phone);
      assert.equal(await trigger.locator(".mp-mobile-effort").textContent(), "High");
      const logo = await trigger.locator("img").getAttribute("src");
      assert.match(logo, /gemini/i);
      assert.equal(await track.locator(".subtask-model-tag").count(), 0);
      assert.equal(await track.locator(".subtask-bar").count(), 3);
      assert.equal(await page.locator(".workspace > header, .thread, .task-track, .composer").evaluateAll(els =>
        els.every(el => el.scrollWidth <= el.clientWidth)), true, `${width}: overflow`);
      const thread = await page.locator(".thread").boundingBox();
      const composer = await page.locator(".composer").boundingBox();
      assert.ok(thread.width <= 744 && Math.abs(thread.width - composer.width) <= 1);
      assert.ok(Math.abs(thread.x - composer.x) <= 1);
      assert.equal(await page.locator(".cc-trigger").textContent(), "");
      const actions = page.locator("#turn1 .turn-actions button");
      assert.equal(await actions.count(), 6);
      assert.ok(await actions.evaluateAll((els, phone) => els.every(el => phone ? el.offsetWidth >= 44 && el.offsetHeight >= 44 : el.offsetHeight === 24), phone));
      await track.locator(".track-heading").click();
      assert.equal(await track.locator(".task-rail").evaluate(el => el.hidden && el.offsetHeight === 0), true);
      await track.locator(".track-heading").click();
      await track.locator(".running .subtask-bar").click();
      await page.locator(".exec-mode-bar").waitFor();
      assert.equal(await page.locator(".exec-mode-bar input[type=radio]").count(), 2);
      const steer = page.getByRole("radio", { name: "立刻调整" });
      await steer.check();
      assert.equal(await steer.isChecked(), true);
      await page.locator(".exec-input-row textarea").fill("补充任务信息");
      await page.locator(".exec-send-btn").click();
      await page.waitForFunction(() => !document.querySelector(".exec-input-row textarea").disabled);
      assert.equal(sent.at(-1)[0], "/api/subtasks/2/messages");
      assert.deepEqual(JSON.parse(sent.at(-1)[1]), { mode: "steer", content: "补充任务信息" });
      await page.keyboard.press("Escape");
      await page.locator(".execution").waitFor({ state: "hidden" });
      assert.equal(await page.locator(".cat-thinking__caption").textContent(), "滚着毛线球找线索…");
      await page.locator(".cat-thinking__toggle").click();
      await page.getByText("读取候选路线").waitFor();
      await page.locator(".composer textarea[aria-label=消息]").fill("补充要求");
      assert.equal(await page.locator(".composer button.send").count(), 1);
      assert.equal(await page.locator(".composer .stop-reply-btn").count(), 0);
      const thinking = page.locator("#turn3 .cat-thinking");
      const stop = thinking.getByRole("button", { name: "停止回复" });
      const face = stop.locator(".cat-thinking__stop-face");
      assert.doesNotMatch(await thinking.textContent(), /\b\d{2}:\d{2}\b/);
      assert.equal(await stop.textContent(), "");
      assert.equal(await stop.getAttribute("title"), "停止回复");
      const targetSize = phone ? 44 : 24;
      assert.deepEqual(await stop.evaluate(el => [el.offsetWidth, el.offsetHeight]), [targetSize, targetSize]);
      assert.deepEqual(await face.evaluate(el => [el.offsetWidth, el.offsetHeight]), [24, 24]);
      await page.locator(".cat-thinking__toggle").focus();
      await page.keyboard.press("Tab");
      assert.ok(await stop.evaluate(el => el.matches(":focus-visible")));
      assert.equal(await face.evaluate(el => getComputedStyle(el).outlineWidth), "2px");
      const cancel = page.waitForRequest("**/api/chat/3/cancel");
      if (phone) {
        // Exercise the transparent hit area outside the visible circle.
        await thinking.locator(".stop-reply-btn").click({ position: { x: 4, y: 22 } });
      } else {
        await page.keyboard.press("Enter");
      }
      assert.equal((await cancel).method(), "POST");
      assert.equal(await page.locator(".composer textarea[aria-label=消息]").inputValue(), "补充要求");
      await page.locator(".cc-trigger").click();
      assert.equal(await page.locator(".cc-breakdown dd").nth(1).textContent(), "2.2K");
      await page.keyboard.press("Escape");
      if (phone) await page.locator("header .brand").click();
      const nav = page.locator("aside");
      await nav.waitFor();
      if (phone) assert.ok((await nav.boundingBox()).width <= Math.min(210, .54 * width));
      assert.ok(await nav.evaluate(el => el.scrollWidth === el.clientWidth));
      assert.ok(await nav.locator(".space-heading").evaluate(el => el.offsetHeight <= 48));
      assert.equal(await nav.locator(".sidebar-version-number").textContent(), "v1.1.0");
      assert.equal(await nav.evaluate(el => getComputedStyle(el).transitionDuration), "0s");
      assert.equal(await nav.locator(".space-toggle").getAttribute("aria-expanded"), "false");
      await nav.locator(".space-toggle").click();
      assert.equal(await nav.locator("#nav-spaces").getAttribute("inert"), null);
      const footer = nav.locator(".sidebar-footer");
      assert.ok(await footer.evaluate(el => el.clientHeight <= 100 && el.scrollWidth <= el.clientWidth), `${width}: compact footer`);
      const [quota, devices, version, appearance, install, settings] = await Promise.all(
        [".qr-trigger", ".sidebar-devices", ".sidebar-version", ".sidebar-theme", ".pwa-install-button", ".sidebar-settings"]
          .map(selector => footer.locator(selector).boundingBox()),
      );
      const target = phone ? 44 : 40;
      const center = box => box.x + box.width / 2;
      for (const row of [[quota, devices, version], phone ? [appearance, settings] : [appearance, install, settings]]) {
        assert.ok(row.every(box => box.y === row[0].y && box.width >= target && box.height >= target), `${width}: ${JSON.stringify(row)}`);
        assert.ok(row.slice(1).every((box, i) => box.x >= row[i].x + row[i].width + 4));
      }
      assert.ok(appearance.y >= quota.y + quota.height);
      assert.ok(settings.y + settings.height <= (await nav.boundingBox()).height, `${width}: footer below fold`);
      assert.ok(Math.abs(center(quota) - center(appearance)) <= 1);
      assert.ok(Math.abs(center(version) - center(settings)) <= 1);
      if (phone) assert.equal(install, null);
      else assert.ok(Math.abs(center(devices) - center(install)) <= 1);
      assert.ok(await footer.locator(".sidebar-version-number").evaluate(el => el.scrollWidth <= el.clientWidth && el.clientHeight <= 20));
      if (!phone) {
        await footer.locator(".qr-trigger").hover();
        const card = await page.locator(".qr-hover-card").boundingBox();
        assert.ok(card.y >= 0 && card.y + card.height <= quota.y);
        await page.keyboard.press("Escape");
      }
      const theme = footer.locator(".sidebar-theme");
      await theme.click();
      const picker = footer.getByRole("group", { name: "切换外观主题" });
      assert.equal(await picker.getByRole("button").count(), 6);
      await picker.getByRole("button", { name: "深色" }).click();
      assert.ok(await picker.isVisible());
      await page.keyboard.press("Escape");
      await picker.waitFor({ state: "hidden" });
      assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
      const rings = nav.locator(".qr-svg");
      assert.equal((await rings.boundingBox()).width, 28);
      assert.equal(await rings.locator("g").count(), 3);
      assert.equal(await rings.locator("text, image").count(), 0);
      assert.deepEqual(await rings.locator(".qr-arc").evaluateAll(els => els.map(el => el.getAttribute("stroke-dashoffset"))), ["58", "58", "58"]);
      await nav.locator(".qr-trigger").click();
      await page.locator('.gauges img[data-provider="claude"]').waitFor();
      for (const [provider, filter] of [["codex", "invert(1)"], ["agy", "none"]]) {
        const mark = page.locator(`.gauges img[data-provider="${provider}"]`);
        assert.equal(await mark.evaluate(img => getComputedStyle(img).filter), filter);
      }
      assert.equal(await page.locator(".gauges .quota-track").count(), 6);
      assert.equal(await page.locator("[data-deepseek-connection] .bucket b").textContent(), "¥9.30");
      assert.match(await page.locator(".bucket time").first().textContent(), /小时 .*分钟后重置/);
      assert.equal(await page.locator(".gauges .quota-track > div").first().evaluate(el => getComputedStyle(el).transitionDuration), "0s");
      assert.ok(await page.locator(".app-drawer-body .gauges").evaluateAll(els => els.every(el => el.scrollWidth <= el.clientWidth)));
      await page.locator(".quota-nav").getByText("运行统计").click();
      await page.getByText("近 30 天运行统计").waitFor();
      await page.locator(".usage-provider").waitFor();
      assert.deepEqual(await page.locator(".usage-provider dt").allTextContents(),
        ["运行", "未正常完成", "平均首字", "输入", "输出", "缓存命中", "工具成功"]);
      assert.deepEqual(await page.locator(".usage-provider dd").allTextContents(),
        ["21 次", "1 次", "840 ms", "310 tokens", "119 tokens", "80.0%", "4/5"]);
      await Promise.all([
        page.waitForResponse(res => res.url().endsWith("/api/runtime/usage")),
        page.locator("#limits .refresh-pill").click(),
      ]);
      if (width === 390) {
        const decision = { title: "请确认", status: "pending", questions: [{ id: "gate", prompt: "是否批准？",
          options: [{ id: "yes", label: "批准" }, { id: "no", label: "拒绝" }] }] };
        offlineDecisions = [
          { ...messages[3], id: 5, reply: "项目需要确认", attention_cards: undefined,
            decision: { ...decision, attention_source: { plugin_id: "demo", deep_link: "#demo/item" } } },
          { ...messages[3], id: 6, reply: "普通确认", attention_cards: undefined, decision },
        ];
        await page.reload();
        const gate = page.locator("#turn5");
        assert.equal(await gate.getByRole("link", { name: "查看详情" }).getAttribute("href"), "#demo/item");
        assert.equal(await page.locator("#turn6 .dc-option").first().isDisabled(), true);
        const select = gate.getByRole("radio", { name: "批准" });
        const previousPosts = sent.length;
        await select.click();
        assert.equal(sent.length, previousPosts);
        const posted = page.waitForRequest("**/api/chat/send");
        await gate.getByRole("button", { name: "确认选择：批准" }).click();
        const { item_uid, expected_version, idempotency_key, ...reply } = (await posted).postDataJSON().decision_reply;
        assert.equal(item_uid, "decision:5:legacy_5");
        assert.equal(expected_version, 1);
        assert.match(idempotency_key, /^[a-f0-9]{32}$/);
        assert.deepEqual(reply, {
          message_id: 5, mode: "option", answers: [{ question_id: "gate", mode: "option", option_id: "yes", label: "批准", custom_text: "" }],
        });
        await page.getByText("已记录你的决定。").waitFor();
        await workbenchNav.click();
        await page.locator("main.workbench-main").getByRole("heading", { name: "独立项目页面" }).waitFor();
        assert.match(page.url(), /#demo-projects$/);
        const pluginStyle = page.locator('style[data-plugin-workbench="demo:projects"]');
        assert.equal(await pluginStyle.count(), 1);
        await page.goBack();
        await page.locator("#chat-feed").waitFor();
        await pluginStyle.waitFor({ state: "detached" });
      }
      assert.deepEqual(errors, []);
      await page.close();
    }
  } finally {
    await browser.close();
    await server.close();
  }
});
