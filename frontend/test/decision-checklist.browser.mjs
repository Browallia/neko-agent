import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const labels = [
  "有变化才开口的定时巡检", "消息与提醒「打扰守门员」", "偏好与规则可溯源、可撤回", "主聊框 @ 引用与全站快搜",
  "回答引用明示与大纲速读", "归档「待定区」与私密保护", "任务与调研「已核验」标记", "夜间整理「烂尾线头雷达」",
  "手机随手投递与连发合并", "外部技能导入与安全初筛", "一键体检与手机语音速记",
];
const description = "后台完成、巡检和提醒推送前先过安静门禁：免打扰时段自动静音收纳，非紧急消息合并为摘要，重要事项立刻直达。";
const question = {
  id: "improvements", prompt: "勾选这一轮要采纳的改进建议", selection_mode: "multiple",
  min_select: 5, max_select: 6,
  options: labels.map((label, i) => ({
    id: "item" + i, label,
    group: i < 4 ? "优先推荐" : i < 8 ? "知识库与可信度" : "移动端与日常工具",
    recommended: i < 4, default_selected: i < 4,
    description: i === 1 ? description : i < 10 ? "点击后可阅读这一项的补充说明。" : "",
    detail_meta: i === 1 ? "显著降低弹窗打扰 · 见效快" : "",
  })),
};
const decision = { title: question.prompt, status: "pending", questions: [question] };
const turn = {
  id: 54, content: "给出可采纳的改进建议", reply: "两轮调研共提炼 11 条改进建议，可以勾选想先做的几项。",
  decision, created_at: "2026-01-01T00:00:00", archived: 0, filed: 0,
};

test("the checklist keeps separate touch targets and replays the submitted receipt in both themes", async t => {
  const screenshots = process.env.NEKO_CHECKLIST_SCREENSHOTS;
  if (screenshots) await mkdir(screenshots, { recursive: true });
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    cacheDir: "node_modules/.vite-decision-checklist",
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  let browser;
  t.after(async () => {
    await browser?.close();
    await server.close();
  });
  browser = await chromium.launch();

  for (const width of [1440, 390]) {
    for (const theme of ["light", "dark"]) {
      await t.test(width + "px " + theme, async () => {
        const mobile = width === 390;
        const page = await browser.newPage({ viewport: { width, height: 1460 }, deviceScaleFactor: 2,
          isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
        const sends = [];
        let currentTurn = turn;
        const responseGate = Promise.withResolvers();
        const save = (state, locator) => screenshots && locator.screenshot({
          path: join(screenshots, (mobile ? "mobile" : "desktop") + "-" + theme + "-" + state + ".png"),
          animations: "disabled",
        });
        const activate = locator => mobile ? locator.tap() : locator.click();
        try {
          page.setDefaultTimeout(8000);
          await page.addInitScript(value => { localStorage.theme = value; }, theme);
          await page.route("**/api/**", async route => {
            const path = new URL(route.request().url()).pathname;
            if (path === "/api/chat/send") {
              const body = route.request().postDataJSON();
              sends.push(body);
              await responseGate.promise;
              const answer = body.decision_reply.answers[0];
              currentTurn = { ...turn, decision: { ...decision, status: "resolved",
                resolution: { mode: "option", answers: [{ ...answer,
                  labels: answer.option_ids.map(id => question.options.find(option => option.id === id).label),
                }] },
              } };
              return route.fulfill({ json: { turn: currentTurn } });
            }
            if (path === "/api/events") return route.fulfill({
              contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n',
            });
            const stats = { messages: [currentTurn], model: "测试模型", models: {}, usage: {} };
            const responses = { "/api/messages": stats, "/api/chat/stats": stats,
              "/api/spaces": [], "/api/tasks": [], "/api/briefing": { cards: [] },
              "/api/subtasks": { items: [], routes: {} }, "/api/subtasks/events": [] };
            return route.fulfill({ json: responses[path] ?? { items: [] } });
          });
          await page.goto("http://127.0.0.1:" + server.httpServer.address().port);
          const card = page.locator("#decision-54.dc-card");
          const checkboxes = card.getByRole("checkbox");
          await checkboxes.first().waitFor();
          assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
          assert.equal(await checkboxes.count(), 11);
          assert.equal(await card.locator(".dc-check-detail:visible").count(), 0);
          const appearance = await card.locator(".dc-check-main").evaluateAll(rows => rows.map(row => {
            const select = row.querySelector(".dc-check-select").getBoundingClientRect();
            const title = row.querySelector(".dc-check-label");
            const badge = row.querySelector(".dc-rec-badge")?.getBoundingClientRect();
            const detail = row.querySelector(".dc-check-detail-toggle")?.getBoundingClientRect();
            const bounds = title.getBoundingClientRect();
            const text = document.createRange();
            text.selectNodeContents(title);
            return {
              singleLine: text.getClientRects().length === 1,
              titleFits: title.scrollWidth <= title.clientWidth,
              titleRight: bounds.right,
              badgeLeft: badge?.left,
              badgeRight: badge?.right,
              select: select.toJSON(),
              detail: detail?.toJSON(),
            };
          }));
          for (const row of appearance) {
            assert.ok(row.singleLine && row.titleFits, JSON.stringify(row));
            if (row.badgeLeft !== undefined) assert.ok(row.titleRight <= row.badgeLeft && row.badgeRight <= row.select.right);
            if (row.detail) {
              assert.ok(row.select.right <= row.detail.left && row.detail.right <= width);
              if (mobile) assert.ok(row.detail.width >= 44 && row.detail.height >= 44);
            }
            if (mobile) assert.ok(row.select.height >= 44 && row.select.width >= 44);
          }
          const submit = card.getByRole("button", { name: /确认采纳/ });
          assert.equal(await submit.isDisabled(), true);
          await save("collapsed", card);

          const detail = card.getByRole("button", { name: "展开详情：" + labels[1] });
          await activate(detail);
          assert.equal(await checkboxes.nth(1).getAttribute("aria-checked"), "true");
          await card.getByText(description).waitFor();
          const layout = await card.locator(".dc-check-item:has(.dc-check-detail:visible)").evaluate(item => {
            const title = item.querySelector(".dc-check-label").getBoundingClientRect();
            const panel = item.querySelector(".dc-check-detail");
            const text = panel.firstElementChild.getBoundingClientRect();
            const row = item.querySelector(".dc-check-main").getBoundingClientRect();
            return { alignment: Math.abs(text.left - title.left), panelTop: panel.getBoundingClientRect().top,
              rowBottom: row.bottom, overflow: panel.scrollWidth > panel.clientWidth };
          });
          assert.ok(layout.alignment < 1 && layout.panelTop >= layout.rowBottom && !layout.overflow, JSON.stringify(layout));
          await save("expanded", card);
          await activate(card.getByRole("button", { name: "收起详情：" + labels[1] }));
          assert.equal(await checkboxes.nth(1).getAttribute("aria-checked"), "true");

          await activate(checkboxes.nth(4).locator(".dc-check-label"));
          assert.equal(await submit.isDisabled(), false);
          await activate(checkboxes.nth(5));
          assert.equal(await checkboxes.nth(6).isDisabled(), true);
          await activate(checkboxes.nth(5));
          assert.equal(await checkboxes.nth(6).isDisabled(), false);
          await activate(card.getByRole("button", { name: "添加补充说明" }));
          await card.getByRole("textbox", { name: "补充说明" }).fill("前两项先出方案，第 4 项先做 @ 引用。");
          await save("selected", card);
          assert.equal(sends.length, 0);
          await activate(submit);
          await card.getByText("提交中…").waitFor();
          assert.equal(await submit.isDisabled(), true);
          assert.deepEqual(sends[0].decision_reply.answers[0].option_ids, labels.slice(0, 5).map((_, i) => "item" + i));
          assert.equal(sends[0].decision_reply.answers[0].custom_text, "前两项先出方案，第 4 项先做 @ 引用。");
          assert.equal(sends.length, 1);
          responseGate.resolve();
          const receipt = page.locator("#decision-54.dc-check-receipt");
          await receipt.waitFor();
          assert.equal(await receipt.getAttribute("aria-expanded"), "false");
          if (mobile) assert.ok((await receipt.boundingBox()).height >= 44);
          await page.reload();
          await receipt.waitFor();
          assert.match(await receipt.textContent(), /已选 5 项 · 含补充说明/);
          await activate(receipt);
          const list = page.locator(".dc-card.resolved .dc-check-receipt-list");
          await list.waitFor();
          assert.deepEqual(await list.locator("li > span:first-of-type").allTextContents(), labels.slice(0, 5));
          assert.equal((await list.evaluate(node => getComputedStyle(node).gridTemplateColumns)).split(" ").length,
            mobile ? 1 : 2);
          await save("receipt", page.locator(".reply-body").filter({ has: receipt }));
        } finally {
          responseGate.resolve();
          await page.close();
        }
      });
    }
  }
});
