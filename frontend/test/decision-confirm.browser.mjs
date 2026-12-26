import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const recommended = "直接合并到 main 并构建上线";
const alternate = "保留分支，暂不合并";
const decision = {
  title: "行动方案", status: "pending",
  questions: [{ id: "next", prompt: "下一步怎么推进？", options: [
    { id: "merge", label: recommended, recommended: true,
      description: "先合并分支并构建上线；清理临时分支和工作区。" },
    { id: "keep", label: alternate },
  ] }],
};
const report = {
  filename: "message-42-report.md", title: "完整调研",
  content: "## 实现明细\n\n以下是归档正文中的完整论证。", chars: 1430,
};
const turn = {
  id: 42, content: "请给出选择", reply: "请选择后续步骤。", decision,
  created_at: "2026-01-01T00:00:00", archived: 0, filed: 0,
  report_path: report.filename, report_chars: report.chars,
};

test("inline decision confirmation fits both Tide themes and sends exactly one intentional reply", async t => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    cacheDir: "node_modules/.vite-decision-confirm",
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null } });
  await server.listen();
  let browser;
  t.after(async () => {
    await browser?.close();
    await server.close();
  });
  browser = await chromium.launch();

  for (const width of [390, 1280]) {
    for (const theme of ["light", "dark"]) {
      await t.test(`${width}px ${theme}`, async () => {
        const mobile = width === 390;
        const page = await browser.newPage({ viewport: { width, height: 844 },
          isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
        const sends = [];
        const fixture = mobile ? turn : {
          ...turn, decision: {
            ...decision, questions: decision.questions.map(question => ({
              ...question, options: question.options.map(option => option.description ? {
                ...option, description: `${option.description} 上线前需完成生产构建、日夜主题和移动端检查。核验前端静态资源可以正常加载后，再清理临时工作区。`,
              } : option),
            })),
          },
        };
        let currentTurn = fixture;
        const responseGate = Promise.withResolvers();
        try {
          page.setDefaultTimeout(8000);
          await page.addInitScript(value => { localStorage.theme = value; }, theme);
          await page.route("**/api/**", async route => {
            const path = new URL(route.request().url()).pathname;
            if (path === "/api/chat/send") {
              const body = route.request().postDataJSON();
              sends.push(body);
              await responseGate.promise;
              currentTurn = { ...fixture, decision: {
                ...fixture.decision, status: "resolved", resolution: body.decision_reply,
              } };
              return route.fulfill({ json: { turn: currentTurn } });
            }
            if (path === "/api/messages/42/report") return route.fulfill({ json: report });
            if (path === "/api/events") return route.fulfill({ contentType: "text/event-stream", body: 'data: {"type":"sync"}\n\n' });
            const stats = { messages: [currentTurn], model: "测试模型", models: {}, usage: {} };
            const responses = { "/api/messages": stats, "/api/chat/stats": stats,
              "/api/spaces": [], "/api/tasks": [], "/api/briefing": { cards: [] },
              "/api/subtasks": { items: [], routes: {} }, "/api/subtasks/events": [] };
            return route.fulfill({ json: responses[path] ?? { items: [] } });
          });
          await page.goto(`http://127.0.0.1:${server.httpServer.address().port}`);
          const card = page.locator("#decision-42.dc-card");
          const first = card.getByRole("radio", { name: new RegExp(recommended) });
          const second = card.getByRole("radio", { name: alternate });
          await first.waitFor();
          const article = page.locator("#turn42");
          await article.getByText(turn.reply).waitFor();
          await article.getByRole("button", { name: /阅读完整报告/ }).click();
          const viewer = page.getByRole("dialog", { name: report.title });
          await viewer.getByText("以下是归档正文中的完整论证。").waitFor();
          await viewer.getByRole("button", { name: mobile ? "关闭抽屉" : "关闭报告" }).click();
          await viewer.waitFor({ state: "hidden" });
          assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
          assert.equal(await card.locator(".dc-inline-confirm").count(), 0);
          if (mobile) await first.tap();
          else {
            // The second click lands on the newly revealed confirm button at this coordinate.
            await card.evaluate(card => {
              card.addEventListener("click", event => {
                if (event.target.closest(".dc-inline-confirm")) card.dataset.confirmClick = event.detail;
              }, true);
            });
            const row = await first.boundingBox();
            await page.mouse.dblclick(row.x + row.width - 40, row.y + row.height / 2);
            assert.equal(await card.getAttribute("data-confirm-click"), "2");
          }
          const visibleConfirm = card.getByRole("button", { name: `确认选择：${recommended}` });
          await visibleConfirm.waitFor();
          assert.equal(await first.getAttribute("aria-checked"), "true");
          assert.equal(sends.length, 0);
          const geometry = await card.locator(".dc-option-row:has(.dc-inline-confirm)").evaluate(row => {
            const bounds = selector => row.querySelector(selector).getBoundingClientRect().toJSON();
            const button = row.querySelector(".dc-inline-confirm");
            const painted = getComputedStyle(button, "::before");
            return { row: row.getBoundingClientRect().toJSON(), label: bounds(".dc-option-label"),
              badge: bounds(".dc-rec-badge"), desc: bounds(".dc-option-desc"), confirm: bounds(".dc-inline-confirm"),
              descPadding: parseFloat(getComputedStyle(row.querySelector(".dc-option-desc")).paddingInlineEnd),
              paintHeight: button.offsetHeight - parseFloat(painted.top) - parseFloat(painted.bottom) };
          });
          const { row, label, badge, desc, confirm, descPadding, paintHeight } = geometry;
          assert.ok(row.right <= width && confirm.right < row.right);
          assert.ok(label.right < badge.left && Math.abs(label.y - badge.y) < 4, "title and recommendation share a line");
          assert.ok(confirm.left > desc.right - descPadding);
          if (mobile) assert.ok(confirm.top >= desc.top);
          assert.equal(confirm.height, mobile ? 44 : 34);
          assert.equal(paintHeight, 28);

          if (mobile) await second.tap();
          else {
            await second.focus();
            await page.keyboard.press("Space");
          }
          assert.equal(await visibleConfirm.count(), 0);
          assert.equal(await second.getAttribute("aria-checked"), "true");
          assert.equal(sends.length, 0);
          const submit = card.getByRole("button", { name: `确认选择：${alternate}` });
          if (mobile) await submit.tap();
          else {
            await page.keyboard.press("Tab");
            assert.equal(await submit.evaluate(button => button === document.activeElement), true);
            await page.keyboard.press("Enter");
          }
          await card.getByText("提交中…").waitFor();
          assert.equal(await submit.isDisabled(), true);
          await submit.dispatchEvent("click");
          await second.dispatchEvent("click");
          responseGate.resolve();
          const receipt = page.getByRole("button", { name: `已确认：${alternate}，展开详情` });
          await receipt.click();
          assert.equal(await page.locator(".dc-card.resolved [aria-checked='true']").textContent(), alternate);
          assert.equal(await page.locator(".dc-inline-confirm").count(), 0);
          assert.equal(sends[0].decision_reply.item_uid, "decision:42:legacy_42");
          assert.equal(sends[0].decision_reply.expected_version, 1);
          assert.match(sends[0].decision_reply.idempotency_key, /^[a-f0-9]{32}$/);
          assert.deepEqual(sends.map(({ text, decision_reply: { item_uid, expected_version, idempotency_key, ...reply } }) => [text, reply]), [[`选择：${alternate}`, {
            message_id: 42, mode: "option", answers: [{ question_id: "next", mode: "option",
              option_id: "keep", label: alternate, custom_text: "" }],
          }]]);
        } finally {
          responseGate.resolve();
          await page.close();
        }
      });
    }
  }
});
