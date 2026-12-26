import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const theme = process.env.NEKO_INBOX_THEME ?? "light";
const stamp = new Date().toISOString();
const highRisk = id => ({
  kind: "approval", item_uid: `approval:${id}`, state_version: 1, message_id: 10, created_at: stamp,
  approval: { id, version: 1, scope_type: "main_chat", message_id: 10, risk_level: "L2",
    action_summary: id === "first" ? "清理旧导出包" : "删除第二份测试归档",
    category: "destructive_delete", status: "pending", expires_at: new Date(Date.now() + 120_000).toISOString() },
});
const decision = (id, created_at = stamp) => ({
  kind: "decision", item_uid: `decision:${id}:test`, state_version: 1, message_id: id, created_at,
  decision: { card_id: "test", state_version: 1, status: "pending", title: "确认计划",
    questions: [{ id: "q1", prompt: id === 4 ? "旧消息里的计划" : "下一步怎么安排？",
      options: [{ id: "yes", label: "按原计划", recommended: true,
        description: "保持原定时间，先整理现有记录，再核对每项验收结果并汇总需要跟进的事项。" },
      { id: "no", label: "改到下周" }] }] },
});
const toTurn = item => ({ id: item.message_id, content: "", reply: "测试记录", filed: 0, archived: 0,
  created_at: item.created_at, decision: item.decision });
const old = decision(4, "2026-01-01T00:00:00Z");
const choice = decision(11);
const approvals = [highRisk("first"), highRisk("second")];
const approvalPath = /^\/api\/approvals\/([^/]+)\/resolve$/;

test("desktop and 390px inbox preserve remote receipts, send guard fields, and locate older messages", async t => {
  const streams = new Map();
  const records = new Map();
  const items = new Map();
  const posts = [];
  let staleNext = false;
  const push = event => {
    for (const stream of streams.values()) stream.write(`data: ${JSON.stringify(event)}\n\n`);
  };
  const add = item => {
    items.set(item.item_uid, item);
    if (item.kind === "decision") records.set(item.message_id, toTurn(item));
    push({ type: "decision_updated", item_uid: item.item_uid, state_version: 1, status: "pending", inbox_item: item });
  };
  const apiPlugin = {
    name: "inbox-browser-fixtures",
    configurePreviewServer(server) {
      server.middlewares.use((req, res, next) => {
        const url = new URL(req.url, "http://localhost");
        const path = url.pathname;
        if (!path.startsWith("/api/")) return next();
        const send = (data, status = 200) => {
          res.statusCode = status;
          res.setHeader("Content-Type", "application/json");
          res.end(JSON.stringify(data));
        };
        const clientId = req.headers["x-neko-client-id"];
        if (path === "/api/events") {
          res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
          streams.set(clientId, res);
          res.write('data: {"type":"sync"}\n\n');
          res.on("close", () => { if (streams.get(clientId) === res) streams.delete(clientId); });
          return;
        }
        const approvalMatch = path.match(approvalPath);
        if (approvalMatch || path === "/api/chat/send") {
          const chunks = [];
          req.on("data", chunk => chunks.push(chunk));
          req.on("end", () => {
            const body = JSON.parse(Buffer.concat(chunks));
            const guard = approvalMatch ? body : body.decision_reply;
            const item = items.get(guard.item_uid);
            posts.push({ path, body });
            assert.equal(guard.expected_version, 1);
            assert.match(guard.idempotency_key, /^[a-f0-9]{32}$/);
            assert.ok(item);
            items.delete(guard.item_uid);
            const status = approvalMatch ? "approved" : "resolved";
            const update = { type: "decision_updated", item_uid: guard.item_uid, state_version: 2,
              status, client_id: staleNext ? "other-device" : clientId, resolution_summary: "已确认" };
            const latest = approvalMatch ? { ...item.approval, status, version: 2, decision_scope: "once" }
              : { ...toTurn(item), decision: { ...item.decision, status, state_version: 2, resolution: {
                mode: body.decision_reply.mode, answers: body.decision_reply.answers, summary: "按原计划" } } };
            if (staleNext) {
              staleNext = false;
              return send({ detail: { ...update, code: "ALREADY_RESOLVED", message: "这项确认已处理", latest } }, 409);
            }
            push(update);
            if (approvalMatch) return send({ approval: latest });
            records.set(item.message_id, latest);
            return send({ turn: { id: 201, content: body.text, reply: "已记录", created_at: stamp,
              resolved_decision_turn: latest } });
          });
          return;
        }
        if (path === "/api/pending-decisions") return send({ items: [...items.values()], count: items.size, proposal_count: 2 });
        if (path.startsWith("/api/messages/") && records.has(Number(path.split("/").at(-1)))) {
          return send(records.get(Number(path.split("/").at(-1))));
        }
        const stats = { model: "测试模型", models: {}, usage: {}, settings: { main_provider: "local" } };
        if (path === "/api/messages") return send({ ...stats, messages: [
          { id: 10, content: "请整理验收记录", reply: "我准备了需要你确认的事项。", created_at: stamp, filed: 0 },
        ] });
        if (path === "/api/chat/stats") return send(stats);
        if (path === "/api/subtasks") return send({ items: [], routes: {} });
        if (path === "/api/briefing") return send({ cards: [] });
        return send([]);
      });
    },
  };
  const server = await preview({ root, plugins: [apiPlugin], preview: { host: "127.0.0.1", port: 0 } });
  const browser = await chromium.launch();
  t.after(async () => {
    await browser.close();
    for (const stream of streams.values()) stream.end();
    await server.close();
  });
  const desktop = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: "block" });
  const mobile = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true,
    serviceWorkers: "block" });
  const errors = [];
  const url = `http://127.0.0.1:${server.httpServer.address().port}/`;
  for (const page of [desktop, mobile]) {
    page.setDefaultTimeout(7000);
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(value => { localStorage.agentToken = "test"; localStorage.theme = value; }, theme);
  }
  await Promise.all([desktop.goto(url), mobile.goto(url)]);
  const trigger = page => page.locator(".decision-inbox-trigger");
  const drawer = page => page.getByRole("dialog", { name: "待我拍板", exact: true });
  await mobile.locator(".composer").waitFor();
  assert.equal(await trigger(mobile).count(), 0);
  assert.equal(await mobile.locator(".pending-decision").count(), 0);
  assert.doesNotMatch(await mobile.locator(".workspace").innerText(), /Knock/);

  add(old);
  add(choice);
  await trigger(mobile).and(mobile.locator(".ordinary")).waitFor();
  assert.match(await trigger(mobile).getAttribute("aria-label"), /2 项/);
  approvals.forEach(add);
  await trigger(mobile).and(mobile.locator(".warning")).waitFor();
  assert.ok((await trigger(mobile).boundingBox()).width <= 48);
  assert.equal(await mobile.locator(".workspace > header").evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await trigger(desktop).click();
  await trigger(mobile).tap();
  const desktopPanel = await drawer(desktop).boundingBox();
  assert.ok(Math.abs(desktopPanel.width - 468) <= 1 && desktopPanel.x > 900);
  await drawer(mobile).evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished)));
  const mobilePanel = await drawer(mobile).boundingBox();
  assert.equal(mobilePanel.width, 390);
  assert.ok(Math.abs(mobilePanel.y + mobilePanel.height - 844) <= 1);
  for (const page of [desktop, mobile]) {
    const night = drawer(page).locator(".decision-inbox-night");
    assert.match(await night.innerText(), /2 条夜间整理建议/);
    assert.ok((await night.boundingBox()).height >= 44);
  }
  const localButtons = drawer(mobile).locator(".ac-actions .ac-btn, .dc-option");
  for (const button of await localButtons.all()) assert.ok((await button.boundingBox()).height >= 44);

  const shots = process.env.NEKO_INBOX_SHOTS;
  if (shots) {
    await mkdir(shots, { recursive: true });
    await desktop.screenshot({ path: join(shots, "desktop-inbox.png"), animations: "disabled" });
    await mobile.screenshot({ path: join(shots, "mobile-inbox.png"), animations: "disabled" });
  }

  const secondRow = page => drawer(page).locator(".decision-inbox-row").filter({ hasText: "删除第二份测试归档" });
  const second = secondRow(mobile);
  const approveSecond = page => secondRow(page).getByRole("button", { name: "批准一次" });
  const mobileBefore = (await approveSecond(mobile).boundingBox()).y;
  const desktopBefore = (await approveSecond(desktop).boundingBox()).y;
  await drawer(desktop).getByRole("button", { name: "批准一次" }).first().click();
  await approveSecond(desktop).hover();
  const receipt = drawer(mobile).getByText(/已在另一设备确认/);
  await receipt.waitFor();
  assert.ok(Math.abs((await approveSecond(mobile).boundingBox()).y - mobileBefore) < 1);
  const settledCard = drawer(mobile).locator(".decision-inbox-row.settled .decision-inbox-card");
  assert.equal(await settledCard.evaluate(el => getComputedStyle(el).filter), "grayscale(1)");
  const overlay = await receipt.boundingBox();
  await mobile.touchscreen.tap(overlay.x + 15, overlay.y + overlay.height / 2);
  assert.equal(posts.length, 1);

  const touch = await mobile.context().newCDPSession(mobile);
  const target = await approveSecond(mobile).boundingBox();
  await touch.send("Input.dispatchTouchEvent", { type: "touchStart",
    touchPoints: [{ x: target.x + target.width / 2, y: target.y + target.height / 2 }] });
  await mobile.waitForTimeout(1700);
  assert.ok(await receipt.isVisible());
  assert.ok(Math.abs((await approveSecond(mobile).boundingBox()).y - mobileBefore) < 1);
  assert.ok(Math.abs((await approveSecond(desktop).boundingBox()).y - desktopBefore) < 1);
  if (shots) await mobile.screenshot({ path: join(shots, "mobile-remote-receipt.png"), animations: "disabled" });
  const locks = Promise.all([desktop, mobile].map(async page => {
    const lockedBody = drawer(page).locator(".decision-inbox-body[inert]");
    await lockedBody.waitFor();
    assert.equal(await approveSecond(page).evaluate(button => {
      const { x, y, width, height } = button.getBoundingClientRect();
      return button.contains(document.elementFromPoint(x + width / 2, y + height / 2));
    }), false);
    await lockedBody.waitFor({ state: "detached" });
  }));
  await touch.send("Input.dispatchTouchEvent", { type: "touchCancel", touchPoints: [] });
  await desktop.mouse.move(10, 10);
  await locks;
  await receipt.waitFor({ state: "hidden" });
  assert.ok((await approveSecond(mobile).boundingBox()).y < mobileBefore);
  assert.ok((await approveSecond(desktop).boundingBox()).y < desktopBefore);
  assert.equal(posts.length, 1);

  for (const page of [desktop, mobile]) {
    assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
    const radio = drawer(page).getByRole("radio", { name: /按原计划/ });
    const confirm = drawer(page).getByRole("button", { name: "确认选择：按原计划" });
    assert.equal(await confirm.count(), 0);
    if (page === mobile) await radio.tap();
    else await radio.click();
    await confirm.waitFor();
    assert.equal(await radio.getAttribute("aria-checked"), "true");
    assert.equal(posts.length, 1);

    const layout = await confirm.evaluate(button => {
      const row = button.closest(".dc-option-row");
      const box = button.getBoundingClientRect();
      const rowBox = row.getBoundingClientRect();
      const style = getComputedStyle(button);
      const swatch = row.appendChild(document.createElement("span"));
      swatch.style.color = "var(--on-accent)";
      const onAccent = getComputedStyle(swatch).color;
      swatch.remove();
      const range = document.createRange();
      const overlapsText = [...row.querySelectorAll(".dc-option-label, .dc-rec-badge, .dc-option-desc")].some(el => {
        range.selectNodeContents(el);
        return [...range.getClientRects()].some(rect =>
          rect.left < box.right && rect.right > box.left && rect.top < box.bottom && rect.bottom > box.top);
      });
      return {
        inside: box.left > rowBox.left && box.right < rowBox.right && box.top >= rowBox.top && box.bottom <= rowBox.bottom,
        overlapsText, width: box.width, height: box.height, noWrap: style.whiteSpace === "nowrap",
        centerOffset: (box.top + box.bottom - rowBox.top - rowBox.bottom) / 2,
        color: style.color, onAccent,
      };
    });
    assert.ok(layout.inside && layout.noWrap && !layout.overlapsText);
    assert.equal(layout.height, page === mobile ? 44 : 34);
    assert.ok(layout.width >= 44);
    if (page === desktop) assert.ok(Math.abs(layout.centerOffset) < 1);
    assert.equal(layout.color, layout.onAccent);
  }

  await desktop.keyboard.press("Escape");
  await drawer(desktop).waitFor({ state: "hidden" });
  staleNext = true;
  await second.getByRole("button", { name: "批准一次" }).tap();
  await drawer(mobile).getByText(/已在另一设备确认/).waitFor();
  assert.equal(await drawer(mobile).getByRole("alert").count(), 0);
  const decisionResponse = mobile.waitForResponse(response => new URL(response.url()).pathname === "/api/chat/send");
  await drawer(mobile).getByRole("button", { name: "确认选择：按原计划" }).tap();
  assert.ok((await decisionResponse).ok());
  assert.equal(posts.length, 3);
  assert.equal(posts.at(-1).body.decision_reply.message_id, 11);
  await drawer(mobile).getByRole("button", { name: /较早未处理/ }).tap();
  const older = drawer(mobile).locator(".decision-inbox-row").filter({ hasText: "旧消息里的计划" });
  await older.getByRole("button", { name: "定位原文" }).tap();
  await drawer(mobile).waitFor({ state: "hidden" });
  await mobile.locator("#turn4").waitFor();
  assert.deepEqual(errors, []);
});
