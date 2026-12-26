import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const date = "2026-12-26";
const stamp = `${date}T08:00:00+08:00`;
const turn = (id, content, extra = {}) => ({ id, content, reply: "", created_at: stamp, filed: 0, archived: 0, ...extra });
const loose = [
  [1, 11, "把秋季体检时间约好", "这周找时间把体检约一下，尽量选工作日早上"],
  [2, 12, "给家里净水器买替换滤芯", "回头网购一套净水器滤芯，指示灯已经变黄了"],
  [3, 13, "对一下聚餐账单", "晚点把周六吃饭的账单截图发给小周对一下"],
].map(([id, source_message_id, title, quote]) => ({ id, source_message_id, title, quote, reason: "还没放进待办",
  status: "open", space_name: "生活", space_slug: "life", todo_message_id: null, created_at: "2026-12-23T08:00:00+08:00" }));

async function setup(t) {
  const state = { wait: undefined, drops: [], items: structuredClone(loose.slice(0, 3)), writes: [], window: "0", streams: new Set(), running: false };
  const publish = payload => {
    for (const stream of state.streams) stream.write(`data: ${JSON.stringify(payload)}\n\n`);
  };
  const sources = loose.map(item => turn(item.source_message_id, item.quote, { created_at: item.created_at }));
  const brief = () => turn(41, "", { morning_briefing: { date, headline: "有几件小事，今天可以顺手收尾。", sections: [
    { kind: "todos", items: [{ id: 15, content: "下午三点去取衣服", due_at: `${date} 15:00` }] },
    { kind: "topics", items: [{ topic_id: 1, space_slug: "life", space_label: "生活", title: "周末带爸妈出游" }] },
    { kind: "loose_ends", items: state.items },
    { kind: "wiki", items: [{ id: 1, space_slug: "life", space_name: "生活", title: "周末亲子短途出行清单" }] },
  ] } });
  const context = { active_turns: 4, uncompacted_turns: 4, context_tokens: 1000, usage_pct: 14 };
  const stats = () => ({ model: "测试模型", models: { codex: "测试模型" }, usage: {}, context_state: context,
    settings: { main_provider: "codex", effective_effort: "high", chat_coalesce_window_ms: state.window } });
  const fixture = {
    name: "batch-d-fixtures",
    configurePreviewServer(server) {
      server.middlewares.use((req, res, next) => void (async () => {
        const url = new URL(req.url, "http://localhost");
        const path = url.pathname;
        if (!path.startsWith("/api/")) return next();
        const send = (body, status = 200) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(body));
        };
        if (path === "/api/events") {
          res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
          state.streams.add(res);
          res.on("close", () => state.streams.delete(res));
          res.write('data: {"type":"sync"}\n\n');
          return;
        }
        if (req.method !== "GET") {
          const data = [];
          for await (const chunk of req) data.push(chunk);
          const body = Buffer.concat(data).toString();
          state.writes.push({ path, method: req.method, body });
          if (path === "/api/settings") {
            state.window = String(JSON.parse(body).chat_coalesce_window_ms);
            return send(stats().settings);
          }
          if (path === "/api/chat/flush") {
            state.wait = undefined;
            state.running = true;
            publish({ type: "chat_coalescing", ids: [], flush_at_ms: null });
            publish({ type: "chat_started", id: 40, turn: turn(40, "别忘了周日出发", { steer_status: "running" }) });
            return send({ flushed: true });
          }
          if (path === "/api/drops") {
            const receipt = { id: 1, message_id: 51, requested_target: "auto", requested_space: null, status: "processing",
              resolved_target: "space", space_slug: "life", summary: "", degraded_note: "", note: "", url: "https://example.test/trail",
              wiki_page_id: null, todo_message_id: null, created_at: stamp, updated_at: stamp, revision: 1 };
            state.drops = [receipt];
            return send({ receipt }, 202);
          }
          if (path === "/api/drops/1") {
            const { target, note, space_slug } = JSON.parse(body);
            const receipt = { ...state.drops[0], requested_target: target, requested_space: space_slug, resolved_target: target,
              status: "done", revision: 2, note, space_slug };
            state.drops = [receipt];
            publish({ type: "drop_updated", receipt });
            return send({ receipt });
          }
          if (path === "/api/drops/1/undo") {
            const receipt = { ...state.drops[0], status: "undone", revision: 3, message_id: null };
            state.drops = [];
            publish({ type: "drop_updated", receipt });
            return send({ receipt });
          }
          const match = /^\/api\/loose-ends\/(\d+)\/action$/.exec(path);
          if (match) {
            const { action } = JSON.parse(body);
            const item = state.items.find(row => row.id === Number(match[1]));
            item.status = ({ done: "done", reopen: "open", todo: "converted_todo", continue: "continued", dismiss: "dismissed" })[action];
            publish({ type: "briefing" });
            return send(action === "continue" ? { item, quote: { reply_to: item.source_message_id, quoted_role: "user", quoted_text: item.quote },
              draft: `继续聊聊之前提到的这件事：${item.title}` } : { item });
          }
        }
        if (path === "/api/messages") return send({ ...stats(), messages: [...sources, turn(40, "别忘了周日出发", {
          steer_status: state.running ? "running" : state.wait ? "queued" : "done",
        }), brief()], chat_coalescing: state.wait, generating_message_id: state.running ? 40 : null });
        if (path === "/api/messages/41") return send(brief());
        if (path === "/api/messages/51" && state.drops.length) return send(turn(51, "https://example.test/trail\n周末徒步的路线", { filed: 1 }));
        const source = sources.find(item => path === `/api/messages/${item.id}`);
        if (source) return send(source);
        if (path === "/api/chat/stats") return send(stats());
        if (path === "/api/context") return send(context);
        if (path === "/api/drops") return send(state.drops);
        if (path === "/api/subtasks") return send({ items: [{ id: 1, status: "running", title: "整理日程", depends_on: [] }], routes: {} });
        if (path === "/api/pending-decisions") return send({ items: [{ kind: "decision", item_uid: "test", message_id: 11, state_version: 1,
          created_at: stamp, decision: { status: "pending", title: "准备出行", questions: [] } }], count: 1 });
        if (path === "/api/spaces") return send([{ slug: "life", name: "生活", archived: 0, page_count: 1 }, { slug: "daily", name: "日常", archived: 0, page_count: 0 }]);
        if (path === "/api/briefing") return send({ date, cards: [], morning_enabled: true, morning_briefing: { scheduled_at: "08:00", loose_ends: state.items } });
        if (path === "/api/mentions/suggest") return send({ items: [
          { kind: "wiki", id: "7", label: "之前引用的资料" },
        ] });
        if (path === "/api/quotas") return send({});
        return send([]);
      })().catch(error => { res.writeHead(500); res.end(String(error)); }));
    },
  };
  const server = await preview({ root, plugins: [fixture], preview: { host: "127.0.0.1", port: 0 } });
  const browser = await chromium.launch();
  t.after(async () => {
    await browser.close();
    for (const stream of state.streams) stream.end();
    await server.close();
  });
  const base = `http://127.0.0.1:${server.httpServer.address().port}/`;
  const errors = [];
  const open = async (phone, theme, link = "") => {
    const page = await browser.newPage({ viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      isMobile: phone, hasTouch: phone, reducedMotion: "reduce", serviceWorkers: "block", deviceScaleFactor: 2 });
    page.setDefaultTimeout(6000);
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(theme => {
      localStorage.agentToken = "batch-d-test";
      localStorage.theme = theme;
      window.SpeechRecognition = class {
        start() {}
        abort() { window.didAbortSpeech = true; }
      };
    }, theme);
    await page.goto(base + link);
    await page.locator(".morning-loose").waitFor();
    return page;
  };
  return { state, publish, errors, open };
}

const drop = page => page.getByRole("button", { name: "随手存", exact: true });
const sheet = page => page.locator("dialog.drop-door[open]");
const input = page => page.getByRole("textbox", { name: "消息", exact: true });
const item = (page, index) => page.locator(".morning-loose-item").nth(index);
const shot = async (page, name) => {
  const out = process.env.BATCH_D_SCREENSHOTS;
  if (out) { await mkdir(out, { recursive: true }); await page.screenshot({ path: join(out, `${name}.png`) }); }
};

async function fits(locator) {
  const width = await locator.evaluate(el => ({ scroll: el.scrollWidth, client: el.clientWidth,
    overflow: [...el.querySelectorAll("*")].filter(child => child.getBoundingClientRect().right > el.getBoundingClientRect().right + 1)
      .map(child => `${child.tagName}.${child.className}:${child.getBoundingClientRect().right}`).slice(0, 10) }));
  assert.ok(width.scroll <= width.client + 1, `${await locator.getAttribute("class")} overflow: ${JSON.stringify(width)}`);
}
async function touches(locator) {
  const sizes = await locator.evaluateAll(els => els.map(el => [el.getBoundingClientRect().height, el.textContent]));
  assert.ok(sizes.length);
  for (const [height, text] of sizes) assert.ok(height >= 44, `${text}: ${height}px`);
}

test("Tide layout fits 390px and 1440px in both themes", async t => {
  const { open, errors, publish } = await setup(t);
  for (const phone of [true, false]) for (const theme of ["light", "dark"]) {
    const page = await open(phone, theme);
    const name = `${phone ? "390" : "1440"}-${theme}`;
    assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
    await page.locator(".decision-inbox-trigger").waitFor();
    await fits(page.locator(".workspace > header"));
    await fits(page.locator(".morning-loose"));
    assert.equal(await item(page, 0).locator(".morning-loose-actions button").evaluateAll(els => new Set(els.map(el => el.getBoundingClientRect().top)).size), 1);
    if (phone) await touches(page.locator(".drop-entry, .morning-loose-actions button, .morning-loose-quote button"));
    await item(page, 0).scrollIntoViewIfNeeded();
    await shot(page, `briefing-${name}`);
    await drop(page).click();
    await sheet(page).getByRole("button", { name: "收进知识库" }).waitFor();
    await sheet(page).getByRole("textbox").fill("https://example.test/trail\n周末带家人去徒步的路线参考");
    await shot(page, `drop-${name}`);
    await fits(sheet(page));
    const bounds = await sheet(page).boundingBox();
    assert.ok(bounds.y >= 0 && bounds.y + bounds.height <= (phone ? 844 : 900) + 1);
    if (phone) await touches(sheet(page).locator(".drop-capture button, .drop-targets button, .drop-submit"));
    if (phone) {
      await page.setViewportSize({ width: 390, height: 470 });
      await page.waitForFunction(() => document.querySelector("dialog.drop-door").getBoundingClientRect().bottom <= 471);
      await sheet(page).getByRole("button", { name: "存下来" }).scrollIntoViewIfNeeded();
      await page.setViewportSize({ width: 390, height: 844 });
    }
    await page.keyboard.press("Escape");
    await sheet(page).waitFor({ state: "hidden" });
    assert.equal(await drop(page).evaluate(el => el === document.activeElement), true);
    publish({ type: "chat_coalescing", ids: [40], flush_at_ms: Date.now() + 4000 });
    await page.locator(".chat-wait").waitFor();
    await fits(page.locator(".chat-wait"));
    if (phone) await touches(page.locator(".chat-wait button"));
    await shot(page, `wait-${name}`);
    if (phone) {
      await page.getByRole("button", { name: "打开侧边栏" }).click();
      await page.locator(".sidebar-settings").click();
      await page.getByRole("button", { name: "回复节奏", exact: true }).click();
      const settings = page.getByRole("region", { name: "连发短消息合并" });
      await settings.getByRole("button", { name: /2.5 秒/ }).click();
      await page.waitForFunction(() => document.querySelector(".chat-wait-switch")?.getAttribute("aria-checked") === "true");
      await fits(settings);
      await touches(settings.locator("button"));
      await shot(page, `settings-${name}`);
    }
    await page.close();
  }
  assert.deepEqual(errors, []);
});

test("drop, reply timing and follow-ups reconcile across two tabs without sending a draft", async t => {
  const { state, publish, errors, open } = await setup(t);
  state.window = "2500";
  state.wait = { ids: [40], flush_at_ms: Date.now() + 8000 };
  const a = await open(true, "light", "?drop=1");
  const b = await open(false, "dark");
  await b.getByRole("button", { name: "现在就回" }).waitFor(); // Initial state came from GET /messages.
  state.wait = undefined;
  publish({ type: "chat_coalescing", ids: [], flush_at_ms: null });
  await sheet(a).waitFor();
  assert.equal(new URL(a.url()).searchParams.has("drop"), false);
  await sheet(a).getByRole("textbox").fill("https://example.test/trail\n周末徒步的路线");
  const photo = await readFile(new URL("../src/assets/tide/coast-day.webp", import.meta.url));
  await sheet(a).locator("input[multiple]").setInputFiles({ name: "路线.webp", mimeType: "image/webp", buffer: photo });
  await sheet(a).getByRole("button", { name: "移除附件 路线.webp" }).waitFor();
  await sheet(a).getByRole("button", { name: "存下来" }).click();
  const receipt = a.getByRole("region", { name: "随手存回执" });
  await receipt.getByText(/已收到，正在帮你归类/).waitFor();
  assert.match(state.writes[0].body, /name="client_key"\r\n\r\n[a-f0-9]{32}/);
  assert.match(state.writes[0].body, /name="files"; filename=/);
  state.drops[0] = { ...state.drops[0], status: "done", summary: "周末徒步的路线", degraded_note: "网页暂时打不开，已保留原链接。" };
  publish({ type: "drop_updated", receipt: state.drops[0] });
  await receipt.getByText("网页暂时打不开，已保留原链接。", { exact: true }).waitFor();
  assert.equal(await a.locator("#turn51").count(), 0);
  await shot(a, "receipt-390-light");
  await drop(b).click();
  await sheet(b).getByText("周末徒步的路线", { exact: true }).click();
  await sheet(b).getByText(/https:\/\/example\.test\/trail\s+周末徒步的路线/).waitFor();
  await receipt.getByRole("button", { name: "改去向" }).click();
  await sheet(a).getByRole("button", { name: "存进笔记" }).click();
  await sheet(a).getByRole("button", { name: "日常", exact: true }).click();
  await sheet(a).getByRole("button", { name: "保存修改" }).click();
  await receipt.getByText("已收进「日常」").waitFor();
  assert.deepEqual(JSON.parse(state.writes.find(write => write.method === "PATCH").body), { target: "space", space_slug: "daily", note: "" });
  await receipt.getByRole("button", { name: "撤销", exact: true }).click();
  await sheet(b).getByText("这条内容已不在最近记录里。").waitFor();
  await sheet(b).getByRole("button", { name: "关闭", exact: true }).click();
  await receipt.waitFor({ state: "hidden" });
  const wait = a.getByRole("button", { name: "现在就回" });
  state.wait = { ids: [40], flush_at_ms: Date.now() + 3800 };
  publish({ type: "chat_coalescing", ...state.wait });
  await a.locator(".chat-wait strong").getByText("4 秒后").waitFor();
  await shot(a, "wait-390-light");
  await wait.click();
  await b.getByText("正在回答，这时发的话也会一起看").waitFor();
  assert.equal(state.writes.filter(write => write.path === "/api/chat/flush").length, 1);
  await b.locator(".sidebar-settings").click();
  await b.getByRole("button", { name: "回复节奏", exact: true }).click();
  const settings = b.getByRole("region", { name: "连发短消息合并" });
  await settings.getByRole("button", { name: /4 秒/ }).click();
  await settings.locator('button[aria-pressed="true"]').getByText("4 秒").waitFor();
  assert.deepEqual(JSON.parse(state.writes.find(write => write.path === "/api/settings").body), { chat_coalesce_window_ms: 4000 });
  await shot(b, "settings-1440-dark");
  await b.keyboard.press("Escape");
  await item(a, 0).getByRole("button", { name: "看原话" }).click();
  await a.locator("#turn11.flash").waitFor();
  const located = await a.locator("#turn11").boundingBox();
  assert.ok(located.y >= 0 && located.y < 844);
  await item(a, 0).getByRole("button", { name: "已处理", exact: true }).click();
  await item(b, 0).locator(".morning-loose-resolved").getByText("已处理", { exact: true }).waitFor();
  assert.equal(await item(b, 0).locator(".morning-loose-actions").count(), 0);
  await a.locator(".app-toast").getByRole("button", { name: "撤销" }).click();
  await item(b, 0).getByRole("button", { name: "建待办" }).waitFor();
  await item(a, 0).getByRole("button", { name: "继续聊" }).click();
  await a.waitForFunction(() => document.querySelector(".composer textarea").value.startsWith("继续聊聊之前提到的这件事"));
  assert.match(await a.locator(".composer .quote-preview").textContent(), /体检约一下/);
  await a.waitForFunction(() => document.activeElement === document.querySelector(".composer textarea"));
  await input(a).fill("留着没有发出的内容");
  await item(a, 1).getByRole("button", { name: "继续聊" }).click();
  await a.getByRole("button", { name: "保留原草稿" }).waitFor();
  assert.equal(await input(a).inputValue(), "留着没有发出的内容");
  await a.getByRole("button", { name: "保留原草稿" }).click();
  await item(a, 2).getByRole("button", { name: "建待办" }).click();
  await item(b, 2).getByText("已建为待办").waitFor();
  assert.ok(state.writes.every(write => !["/api/chat/send", "/api/chat/upload"].includes(write.path)));
  assert.deepEqual(errors, []);
});

test("morning follow-ups do not replace references or active dictation without confirmation", async t => {
  const { state, errors, open } = await setup(t);
  const page = await open(false, "light");
  const replace = page.getByRole("button", { name: "替换草稿", exact: true });
  const chip = page.getByRole("button", { name: "移除引用：之前引用的资料" });
  await page.getByRole("button", { name: "随手引用", exact: true }).click();
  await page.getByRole("button", { name: /之前引用的资料 笔记/ }).click();
  await chip.waitFor();
  assert.equal(await input(page).inputValue(), "");

  await item(page, 0).getByRole("button", { name: "继续聊" }).click();
  await replace.waitFor();
  assert.equal(await input(page).inputValue(), "");
  assert.ok(await chip.isVisible());
  await replace.click();
  await chip.waitFor({ state: "hidden" });
  assert.match(await input(page).inputValue(), /把秋季体检时间约好/);
  await page.getByRole("button", { name: "取消引用", exact: true }).click();
  await input(page).fill("");

  await page.getByRole("button", { name: "语音速记", exact: true }).click();
  const recording = page.locator(".composer[data-voice-active]");
  await recording.waitFor();
  await item(page, 1).getByRole("button", { name: "继续聊" }).click();
  await replace.waitFor();
  assert.equal(await input(page).inputValue(), "");
  assert.ok(await recording.isVisible());
  await replace.click();
  await recording.waitFor({ state: "hidden" });
  assert.ok(await page.evaluate(() => window.didAbortSpeech));
  assert.match(await input(page).inputValue(), /买替换滤芯/);
  assert.ok(state.writes.every(write => !["/api/chat/send", "/api/chat/upload"].includes(write.path)));
  assert.deepEqual(errors, []);
});
