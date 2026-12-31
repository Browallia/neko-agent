import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { chromium } from "playwright";
import { createServer } from "vite";

const today = "2026-12-31";
const older = "2026-12-12";
const entries = ["回复长度：优先简洁", "详细解释：始终说明细节", "总结方式：只用一句"];
const pairs = [[0, 1], [0, 2]].map(([a, b]) => ({
  kind: "behavior", pair_hash: [String(a).repeat(16), String(b).repeat(16)],
  a_text: entries[a], b_text: entries[b],
}));

for (const width of [1360, 390]) {
  test(`memory conflict review, edit and live closure at ${width}px`, async t => {
    const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
      server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
    t.after(() => server.close());
    await server.listen();
    const browser = await chromium.launch();
    t.after(() => browser.close());
    for (const theme of ["light", "dark"]) {
      const day = width === 390 ? older : today;
      let active = [...pairs];
      let dismissCount = 0;
      let editCount = 0;
      const texts = [...entries];
      const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 },
        hasTouch: width === 390, isMobile: width === 390, reducedMotion: theme === "light" ? "reduce" : "no-preference" });
      page.setDefaultTimeout(8_500);
      await page.addInitScript(theme => {
        localStorage.theme = theme;
        localStorage.agentToken = "browser-test";
        const original = window.fetch;
        window.fetch = (url, init) => {
          if (new URL(url, location.href).pathname !== "/api/events") return original(url, init);
          return Promise.resolve(new Response(new ReadableStream({ start(controller) {
            const send = type => controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({ type })}\n\n`));
            window.emitBriefing = () => send("briefing");
            send("sync");
            init.signal.addEventListener("abort", () => controller.close(), { once: true });
          } }), { headers: { "Content-Type": "text/event-stream" } }));
        };
      }, theme);
      const brief = () => active.length ? [{ kind: "behavior", day, count: active.length,
        summary: active.length === 2 ? "「回复长度」与另外 2 条规则存在冲突" : "「回复长度」与「总结方式」存在冲突" }] : [];
      const turn = () => ({ id: 1, content: "", reply: "", created_at: `${day}T09:00:00+08:00`, system_record: true,
        morning_briefing: { date: day, layout_version: 2, sections: active.length ? [{ kind: "memory_conflicts", items: brief() }] : [] } });
      const dream = d => ({ day: d, memory: "", report: { version: 2, day: d, headline: "记忆已整理",
        topics: [], todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
        stats: { active_topics: 0, open_todos: 0, proposals: 0, reclassified_turns: 0 }, memory_conflicts: d === day ? active : [] } });
      await page.route("**/api/**", async route => {
        const { pathname, searchParams } = new URL(route.request().url());
        const reply = json => route.fulfill({ json });
        if (pathname === "/api/messages") return reply({ messages: [turn()], models: {} });
        if (pathname === "/api/messages/1") return reply(turn());
        if (pathname === "/api/dreams") return reply(searchParams.get("day") === older ? [dream(today), dream(older)] : [dream(today)]);
        if (pathname === "/api/briefing") {
          const selected = searchParams.get("date") || today;
          return reply({ date: selected, cards: [], has_snapshot: true, morning_briefing: {
            date: selected, headline: "昨日动态与今日待办", memory_conflicts: selected === day ? brief() : [],
          } });
        }
        if (pathname === "/api/memory/conflicts/dismiss") {
          assert.deepEqual(route.request().postDataJSON(), { kind: "behavior", pair_hash: pairs[0].pair_hash });
          active = active.slice(1);
          dismissCount++;
          await reply({ ok: true });
          return page.evaluate(() => window.emitBriefing());
        }
        if (pathname === "/api/memory/entry") {
          const body = route.request().postDataJSON();
          assert.equal(route.request().method(), "PATCH");
          assert.equal(body.old_text, entries[2]);
          texts[2] = body.new_text;
          active = [];
          editCount++;
          await reply({ ok: true, snapshot_id: 2, undo_snapshot_id: 1 });
          return page.evaluate(() => window.emitBriefing());
        }
        if (pathname === "/api/memory/behavior" || pathname === "/api/memory/profile") {
          const kind = pathname.split("/").at(-1);
          const lines = kind === "behavior" ? texts : [];
          return reply({ kind, content: lines.map(text => `- ${text}\n`).join(""),
            entries: lines.map((text, i) => ({ text, line_no: i + 1, entry_hash: String(i).repeat(16), source_type: "legacy" })),
            latest_snapshot_id: editCount + 1, can_undo: editCount > 0 });
        }
        if (["/api/spaces", "/api/tasks", "/api/schedules", "/api/skills", "/api/echoes"].includes(pathname)) return reply([]);
        return route.fulfill({ status: 404, json: {} });
      });
      await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
      const morning = page.locator(".morning-briefing");
      const morningRow = morning.locator(".morning-action-conflict");
      await morningRow.waitFor();
      await page.waitForFunction(() => Boolean(window.emitBriefing));
      assert.equal(await morningRow.count(), 1);
      assert.match(await morningRow.textContent(), /2 处规则冲突待核对/);
      assert.match(await morning.textContent(), /1 项(需要你处理|待处理)/);
      assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
      assert.equal(await morningRow.evaluate(el => {
        const rect = el.getBoundingClientRect(), cta = el.querySelector(".morning-action-conflict-cta").getBoundingClientRect();
        return rect.height >= 44 && rect.left >= 0 && rect.right <= innerWidth && cta.right <= rect.right
          && el.scrollWidth <= el.clientWidth;
      }), true);
      const screenshots = process.env.NEKO_BROWSER_SCREENSHOTS;
      if (screenshots) {
        await mkdir(screenshots, { recursive: true });
        await morning.screenshot({ path: `${screenshots}/briefing-${width}-${theme}.png` });
      }
      if (width === 390) {
        await morning.getByRole("button", { name: "简报回看" }).click();
        await page.locator(".briefing-history-body .morning-action-conflict").click();
      } else {
        await morningRow.click();
      }
      const review = page.locator("#dream-review-conflicts");
      const rows = review.locator(".dream-conflict-card");
      await rows.nth(1).waitFor();
      await page.waitForFunction(() => document.activeElement?.id === "dream-review-conflicts");
      assert.equal(await page.locator('.dream-date-list [aria-pressed="true"]').getAttribute("aria-label"), day);
      assert.equal(await review.evaluate(el => el.scrollWidth <= el.clientWidth), true);
      await page.waitForFunction(() => {
        const section = document.getElementById("dream-review-conflicts");
        const viewport = section.closest(".app-drawer-body").getBoundingClientRect();
        const heading = section.querySelector("h3").getBoundingClientRect();
        return heading.top >= viewport.top - 1 && heading.bottom < viewport.bottom;
      });
      if (screenshots) await review.screenshot({ path: `${screenshots}/review-${width}-${theme}.png` });
      await rows.first().getByRole("button", { name: "确认无冲突" }).click();
      await rows.nth(1).waitFor({ state: "detached" });
      assert.equal(dismissCount, 1);
      await morning.getByText(/有 1 处规则冲突待核对/).waitFor({ state: "attached" });
      await rows.first().getByRole("button", { name: "去编辑偏好" }).click();
      const editor = page.locator("#memory-setting-behavior");
      await editor.locator(".is-conflict-entry").nth(1).waitFor();
      assert.equal(await editor.locator(".is-conflict-entry").count(), 2);
      const target = editor.locator(".is-conflict-entry").filter({ hasText: entries[2] });
      await target.getByRole("button", { name: new RegExp(entries[2]) }).click();
      await target.getByRole("button", { name: "修改", exact: true }).click();
      await target.getByRole("textbox", { name: "修改这条偏好" }).fill("总结方式：按需要详细说明");
      await target.getByRole("button", { name: "保存", exact: true }).click();
      await review.waitFor({ state: "detached" });
      await morningRow.waitFor({ state: "detached" });
      assert.equal(editCount, 1);
      await page.keyboard.press("Escape");
      await morning.getByRole("button", { name: "简报回看" }).click();
      await page.locator(".briefing-history-headline").getByText("昨日动态与今日待办").waitFor();
      assert.equal(await page.locator(".briefing-history-body .morning-action-conflict").count(), 0);
      await page.close();
    }
  });
}
