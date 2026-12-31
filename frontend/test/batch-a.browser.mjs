import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { chromium } from "playwright";
import { preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const host = "127.0.0.1";
let server, browser, base;
before(async () => {
  server = await preview({ root, preview: { host, port: 0 } });
  base = `http://${host}:${server.httpServer.address().port}/`;
  browser = await chromium.launch({ executablePath: process.env.NEKO_CHROMIUM_PATH });
});
after(async () => { await browser?.close(); await server?.close(); });

const date = "2026-12-26T14:20:00+08:00";
const topic = { kind: "topic", id: "42", label: "新房装修预算与工期总表", space_slug: "life", subtitle: "生活 · 进行中" };
const note = { kind: "wiki", id: "18", label: "水电改造避坑备忘", space_slug: "life", subtitle: "装修笔记" };
const skill = { kind: "skill", id: "checklist", label: "验收清单核对助手", subtitle: "按现场检查项逐条对照并标出遗漏" };
const task = { id: 38, status: "done", title: "整理三家全屋定制新房装修报价对比", target_provider: "codex", target_model: "default", created_at: date, attempt: 1, tokens: 0 };
const turn = {
  id: 1, content: "核对新房装修水电阶段的预算余额", reply: "对照预算和备忘，目前水电阶段还剩 4,800 元弹性空间。",
  archived: 1, domain: "life", filed: 0, created_at: date, mentions: [topic, note],
};
const archived = { ...turn, id: 2, content: "新房装修首批瓷砖与地板选购记录", reply: "已经比较了哑光砖的防滑与清洁成本。", filed: 1 };
const defaultResults = {
  messages: [turn, archived].map(t => ({ kind: "message", id: String(t.id), label: t.content, filed: !!t.filed, created_at: date, snippet: t.reply, highlights: [] })),
  topics: [{ ...topic, status: "active", snippet: "当前进入水电验收前核对阶段，总预算使用 38%。", highlights: [] }],
  wiki: [{ ...note, updated_at: date, snippet: "记录新房装修强弱电屏蔽、厨房插座高度等注意事项。", highlights: [[2, 6]] }],
  subtasks: [{ kind: "subtask", id: String(task.id), status: task.status, label: task.title, snippet: "已按板材环保等级、五金配置和增项明细做成清单。", highlights: [] }],
  skills: [{ ...skill, snippet: skill.subtitle, highlights: [] }],
};
const records = [{ ...turn }, { id: 3, content: "好的，那我明天再跟设计师把客厅灯位也确认一下。", reply: "没问题，需要定提醒或者补进清单，随时跟我说。", filed: 0, archived: 1, domain: "life", created_at: date }];
const say = "明天上午十点记得提醒我联系设计师，确认客厅无主灯的点位图。";
const diagnosis = "只读排查信息\nFTS=ok · 地址已隐藏";
const human = [
  { id: "system", status: "ok", title: "本机服务与资料库", message: "本机运行稳定，聊天记录与笔记完好，存储空间充足。" },
  { id: "memory", status: "ok", title: "记忆整理与搜索", message: "全站搜索正常，昨晚的记忆整理已顺利完成。" },
  { id: "models", status: "error", title: "对话账号与模型", message: "当前选用的对话账号登录已失效。重新登录或切换备用账号即可恢复。", action: "去账号设置" },
  { id: "network", status: "warn", title: "手机扫码与访问", message: "手机扫码聊天正常；如果需要在网页直接使用听写，建议使用加密连接。", action: "打开设备与连接" },
  { id: "plugins", status: "ok", title: "已装扩展状态", message: "已开启的扩展均运行正常。" },
];

async function setup(t, width, theme, { proxy = false, paired = false } = {}) {
  const mobile = width === 390;
  const page = await browser.newPage({ viewport: { width, height: mobile ? 844 : 900 }, deviceScaleFactor: 2,
    hasTouch: mobile, isMobile: mobile, reducedMotion: "reduce", serviceWorkers: "block" });
  t.after(() => page.close());
  page.setDefaultTimeout(6500);
  const paths = [], sent = [], doctor = [], voice = [], errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(({ theme, proxy, say }) => {
    localStorage.theme = theme;
    const fetchApi = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(input, location.href).pathname !== "/api/events") return fetchApi(input, init);
      const stream = new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode('data: {"type":"sync","online_count":1}\n\n'));
        init.signal.addEventListener("abort", () => controller.close(), { once: true });
      } });
      return Promise.resolve(new Response(stream, { headers: { "Content-Type": "text/event-stream" } }));
    };
    if (proxy) {
      window.SpeechRecognition = window.webkitSpeechRecognition = undefined;
      Object.defineProperty(navigator.mediaDevices, "getUserMedia", { value: async () => ({ getTracks: () => [{ stop() { window.didReleaseMic = true; } }] }) });
      window.MediaRecorder = class {
        static isTypeSupported(type) { return type === "audio/webm"; }
        mimeType = "audio/webm;codecs=opus";
        state = "inactive";
        start() { this.state = "recording"; }
        stop() {
          this.state = "inactive";
          this.ondataavailable?.({ data: new Blob(["audio fixture"], { type: this.mimeType }) });
          this.onstop?.();
        }
      };
    } else {
      window.SpeechRecognition = class {
        start() { window.speak = () => this.onresult?.({ results: [[{ transcript: say }]] }); }
        stop() { this.onend?.(); }
        abort() {}
      };
    }
    window.showKeyboard = height => {
      Object.defineProperty(visualViewport, "height", { configurable: true, value: height });
      visualViewport.dispatchEvent(new Event("resize"));
    };
  }, { theme, proxy, say });
  const stats = { model: "default", models: { codex: "default" }, settings: { main_provider: "codex", stt_configured: proxy }, usage: {} };
  let posted = [], stored = { ...archived };
  await page.route("**/api/**", route => {
    const req = route.request();
    const path = new URL(req.url());
    const ok = json => route.fulfill({ json });
    paths.push(path);
    if (path.pathname === "/api/search/quick") {
      const scope = path.searchParams.get("scope");
      return ok({ groups: scope === "all" ? defaultResults : { [scope]: defaultResults[scope] } });
    }
    if (path.pathname === "/api/mentions/suggest") {
      const kind = path.searchParams.get("kind");
      return ok({ items: [skill, topic, note].filter(item => kind === "all" || item.kind === kind) });
    }
    if (path.pathname === "/api/system/doctor") {
      doctor.push(req.postDataJSON());
      return ok({ human, assistant_prompt: paired ? undefined : diagnosis });
    }
    if (path.pathname === "/api/settings/event-review") {
      return ok({ revision: "fixture", repos: [{
        repo: "org/widget", two_stage_review: false, stage2_full_access: false, delivery: "silent", path: "", wiki_pages: [],
      }] });
    }
    if (path.pathname === "/api/voice/transcribe") { voice.push(req.postData()); return ok({ enabled: true, text: say }); }
    if (path.pathname === "/api/chat/send") {
      const message = req.postDataJSON();
      sent.push(message);
      const value = { ...turn, id: 100, content: message.text, reply: "已收到。", mentions: [topic, note, skill] };
      posted = [value];
      return ok({ turn: value });
    }
    if (path.pathname === "/api/messages/2") {
      if (req.method() === "PATCH") { assert.deepEqual(req.postDataJSON(), { filed: false }); stored = { ...stored, filed: 0 }; }
      return ok(stored);
    }
    const fixtures = {
      "/api/messages": { ...stats, messages: [...records, ...posted, ...(!stored.filed ? [stored] : [])] },
      "/api/messages/1": turn, "/api/messages/100": posted[0], "/api/chat/stats": stats,
      "/api/subtasks": { items: [], routes: {}, cursor: 0 }, "/api/subtasks/38": task, "/api/subtasks/events": [],
      "/api/tasks": [], "/api/skills/checklist": { slug: skill.id, title: skill.label, trigger: skill.subtitle, content: "按清单逐项检查，最后记录需要修正的地方。" },
      "/api/spaces": [{ slug: "life", name: "生活", page_count: 1, archived: 0 }], "/api/wiki": [],
      "/api/wiki/18": { id: 18, title: note.label, summary: "装修注意事项", space_slug: "life", updated_at: date, conclusions: "核对厨房插座高度。", links: [], backlinks: [], timeline: [], sources: [] },
      "/api/briefing": { cards: [] }, "/api/plugins": { items: [], available: [] }, "/api/instructions": { content: "" },
      "/api/devices": { auth_mode: "token", endpoints: [], active_clients: [], devices: [] },
    };
    return Object.hasOwn(fixtures, path.pathname) && fixtures[path.pathname] !== undefined ? ok(fixtures[path.pathname]) : route.fulfill({ status: 404, json: {} });
  });
  await page.goto(base, { waitUntil: "domcontentloaded" });
  await page.locator("#turn1").waitFor();
  await page.locator(".mp-trigger").waitFor().catch(error => {
    throw new Error(`${error.message}
Page errors: ${errors.join("; ")}`);
  });
  assert.equal(await page.locator("html").getAttribute("data-resolved-theme"), theme);
  return { page, mobile, paths, sent, doctor, voice, errors };
}

async function check(page, selector) {
  const nodes = page.locator(selector);
  await nodes.first().waitFor();
  const report = await nodes.evaluateAll(elements => ({
    width: document.documentElement.scrollWidth,
    viewport: innerWidth,
    overflow: elements.filter(el => el.getClientRects().length && el.scrollWidth > el.clientWidth + 1).map(el => el.className),
    text: elements.filter(el => el.getClientRects().length).map(el => el.innerText).join("\n"),
  }));
  assert.ok(report.width <= report.viewport, JSON.stringify(report));
  assert.deepEqual(report.overflow, [], JSON.stringify(report));
  assert.doesNotMatch(report.text, /\b(?:SQLite|FTS\d*|HTTPS?|mentions_json|MCP|401|404|502|API|JSON|CLI|PWA|Ollama|Token|WebSocket|Slug|loopback|provider_id|MediaRecorder|STT|isSecureContext)\b/i);
}
async function shot(page, name) {
  if (!process.env.NEKO_UI_SHOTS) return;
  await mkdir(process.env.NEKO_UI_SHOTS, { recursive: true });
  await page.screenshot({ path: join(process.env.NEKO_UI_SHOTS, `${name}.png`), animations: "disabled" });
}
async function visibleSearch(page, mobile) {
  if (mobile) await page.locator(".batch-header-search").click();
  else await page.keyboard.press("Control+k");
  const dialog = page.getByRole("dialog", { name: "全站快搜" });
  await dialog.waitFor();
  return dialog;
}

for (const width of [390, 1440]) for (const theme of ["light", "dark"]) {
  test(`batch A ${width}px ${theme}: search, archived turns, task location, @, doctor and screenshot checks`, async t => {
    const { page, mobile, paths, doctor, sent, errors } = await setup(t, width, theme);
    const suffix = `${width}-${theme}`;
    await check(page, ".workspace > header, .composer");
    if (!mobile) {
      const launcher = page.locator(".batch-search-launch");
      await launcher.click();
      await page.getByRole("dialog", { name: "全站快搜" }).waitFor();
      await page.keyboard.press("Escape");
      await page.getByRole("dialog", { name: "全站快搜" }).waitFor({ state: "hidden" });
      assert.ok(await launcher.evaluate(el => document.activeElement === el));
    }
    let search = await visibleSearch(page, mobile);
    const searchInput = search.getByRole("textbox");
    assert.ok(await searchInput.evaluate(el => document.activeElement === el));
    await searchInput.fill("新房装修");
    await search.locator("mark").first().waitFor();
    assert.ok(paths.some(path => path.pathname === "/api/search/quick" && path.searchParams.get("semantic") === "0"));
    await check(page, ".batch-quick, .batch-quick-results, .batch-quick-footer");
    await shot(page, `quick-${suffix}`);
    if (mobile) await search.getByRole("button", { name: /^新房装修首批瓷砖/ }).click();
    else { await searchInput.press("ArrowDown"); await searchInput.press("Enter"); }
    const archive = page.getByRole("dialog", { name: "已归档原话" });
    await archive.getByText(archived.reply).waitFor();
    await archive.getByRole("button", { name: "引用到聊天" }).click();
    await page.locator(".quote-preview").getByText(archived.content).waitFor();
    await page.getByRole("button", { name: "取消引用", exact: true }).click();
    search = await visibleSearch(page, mobile);
    await search.getByRole("textbox").fill("新房装修");
    await search.getByRole("button", { name: /^整理三家全屋/ }).click();
    await page.locator('[data-task-located="38"]').waitFor();
    assert.ok(paths.some(path => path.pathname === "/api/subtasks/38"));
    await page.keyboard.press("Control+k");
    assert.equal(await page.locator(".batch-quick").count(), 0, "shortcut gives way to an existing modal");
    await page.keyboard.press("Escape");
    await page.locator(".subtask-board-drawer").waitFor({ state: "hidden" });
    search = await visibleSearch(page, mobile);
    await search.getByRole("button", { name: `引用到聊天：${topic.label}` }).click();
    const composer = page.locator(".composer");
    const textarea = composer.getByRole("textbox", { name: "消息" });
    await composer.getByRole("button", { name: `移除引用：${topic.label}` }).waitFor();
    const mentionTrigger = composer.getByRole("button", { name: "随手引用", exact: true });
    if (mobile) await mentionTrigger.tap(); else await mentionTrigger.click();
    const mentions = page.getByRole("group", { name: "随手引用", exact: true });
    await mentions.getByRole("button", { name: "笔记", exact: true }).click();
    await mentions.getByRole("button", { name: new RegExp(`^${note.label}`) }).click();
    const removeNote = composer.getByRole("button", { name: `移除引用：${note.label}` });
    await removeNote.waitFor();
    if (mobile) {
      const chip = await removeNote.boundingBox();
      const refs = await composer.locator(".batch-draft-refs").boundingBox();
      assert.ok(chip.x + chip.width <= refs.x + refs.width);
    }
    await textarea.fill("结合这两份资料 @验收");
    await page.locator(".batch-mention-popover mark").waitFor();
    if (mobile) {
      await page.evaluate(() => window.showKeyboard(510));
      await page.waitForFunction(() => document.documentElement.classList.contains("is-keyboard-open"));
      const popover = await page.locator(".batch-mention-popover").boundingBox();
      assert.ok(popover.y >= 0 && popover.y + popover.height < 510);
      await page.evaluate(() => window.showKeyboard(844));
      await page.waitForFunction(() => !document.documentElement.classList.contains("is-keyboard-open"));
    }
    await check(page, ".composer, .batch-mention-popover, .batch-mention-items");
    await shot(page, `mentions-${suffix}`);
    await textarea.press("Enter");
    assert.equal(sent.length, 0);
    assert.equal(await textarea.inputValue(), "结合这两份资料 ");
    await composer.getByRole("button", { name: "发送" }).click();
    const ack = page.locator("#turn100");
    await ack.getByRole("button", { name: `技能 · ${skill.label}` }).waitFor();
    assert.deepEqual(sent[0].mentions, [{ kind: "topic", id: "42" }, { kind: "wiki", id: "18" }, { kind: "skill", id: "checklist" }]);
    assert.equal(sent[0].text, "结合这两份资料");
    await ack.getByRole("button", { name: `技能 · ${skill.label}` }).click();
    await page.getByRole("dialog", { name: "技能详情" }).getByText(/逐项检查/).waitFor();
    await page.keyboard.press("Escape");
    if (mobile) await page.locator("header .brand").click();
    await page.locator(".sidebar-settings").click();
    const models = page.getByRole("dialog", { name: "模型与额度" });
    await models.getByRole("button", { name: "系统一键体检" }).click();
    const health = page.getByRole("dialog", { name: "系统一键体检" });
    await health.getByText("1 项需处理").waitFor();
    await check(page, ".batch-doctor, .batch-doctor-head, .batch-doctor-body, .batch-doctor-card, .batch-doctor-footer");
    const privacy = await health.locator(".batch-doctor-footer").boundingBox();
    assert.ok(privacy.y + privacy.height <= (mobile ? 844 : 900) + 1);
    assert.equal(await health.locator("details").getAttribute("open"), null);
    await shot(page, `doctor-${suffix}`);
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await health.getByRole("button", { name: "复制脱敏诊断给编程助手排查" }).click();
    await health.getByText(/已复制/).waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), diagnosis);
    await health.getByRole("button", { name: "重新检查" }).click();
    await health.getByText("1 项需处理").waitFor();
    assert.deepEqual(doctor, [{ force: false }, { force: true }]);
    await page.keyboard.press("Escape");
    await models.waitFor();
    await models.getByText("外部事件评审（安全与隐私）", { exact: true }).click();
    const repo = models.getByRole("group", { name: "org/widget" });
    const permission = repo.getByRole("checkbox", { name: "第二阶段允许完整权限（Full Access）" });
    await repo.waitFor();
    assert.equal(await permission.count(), 0);
    await repo.getByRole("checkbox", { name: "启用两段式评审" }).check();
    await permission.waitFor();
    assert.equal(await permission.isChecked(), false);
    await check(page, ".event-review-repo");
    await permission.scrollIntoViewIfNeeded();
    await shot(page, `event-review-access-${suffix}`);
    await page.keyboard.press("Escape");
    if (mobile) {
      await composer.getByRole("button", { name: "语音速记" }).waitFor();
      await check(page, ".composer");
      await shot(page, `voice-idle-${suffix}`);
      await composer.getByRole("button", { name: "语音速记" }).click();
      await page.evaluate(() => window.speak());
      await composer.getByText(say).waitFor();
      await check(page, ".composer, .batch-voice-bar, .batch-voice-foot");
      await shot(page, `voice-recording-${suffix}`);
      await composer.getByRole("button", { name: "填入" }).click();
      await composer.getByText(/已填入输入框/).waitFor();
      assert.equal(await textarea.inputValue(), say);
      assert.equal(sent.length, 1);
      await check(page, ".composer, .batch-voice-note");
      await shot(page, `voice-filled-${suffix}`);
    }
    assert.deepEqual(errors, []);
  });
}

test("notes-page shortcut, archive restore, device doctor entry and configured voice upload", async t => {
  const { page, mobile, paths, voice, sent, errors } = await setup(t, 390, "light", { proxy: true, paired: true });
  await page.locator("#turn1").getByRole("button", { name: `笔记 · ${note.label}` }).click();
  await page.waitForURL(/#wiki\/page\/18/);
  await page.keyboard.press("Meta+k");
  let search = page.getByRole("dialog", { name: "全站快搜" });
  await search.waitFor();
  assert.equal(await search.getByRole("button", { name: "笔记", exact: true }).getAttribute("aria-pressed"), "true");
  await search.getByRole("button", { name: "历史对话", exact: true }).click();
  await search.getByRole("textbox").fill("装修");
  await search.getByRole("button", { name: /^新房装修首批瓷砖/ }).click();
  await page.getByRole("button", { name: "取消归档回主聊" }).click();
  await page.locator("#turn2").waitFor();
  search = await visibleSearch(page, mobile);
  await search.getByRole("button", { name: new RegExp(`^${turn.content}`) }).click();
  await page.locator("#turn1.flash").waitFor();
  await page.locator("header .brand").click();
  await page.locator(".sidebar-devices").click();
  await page.getByRole("dialog", { name: "设备与连接" }).getByRole("button", { name: "系统一键体检" }).click();
  const doctor = page.getByRole("dialog", { name: "系统一键体检" });
  await doctor.getByText("1 项需处理").waitFor();
  assert.equal(await doctor.locator(".batch-diagnostic-copy, .batch-diagnostic-details").count(), 0);
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");
  const sidebarClose = page.getByRole("button", { name: "收起侧边栏" });
  if (await sidebarClose.isVisible()) await sidebarClose.click();
  await page.getByRole("button", { name: "语音速记", exact: true }).click();
  await page.getByRole("button", { name: "填入" }).click();
  await page.getByText(/已填入输入框/).waitFor();
  assert.equal(await page.getByRole("textbox", { name: "消息", exact: true }).inputValue(), say);
  assert.equal(voice.length, 1);
  assert.match(voice[0], /name="audio"; filename="recording.webm"/);
  assert.match(voice[0], /Content-Type: audio\/webm/);
  assert.equal(await page.evaluate(() => window.didReleaseMic), true);
  assert.equal(sent.length, 0);
  assert.ok(paths.some(path => path.pathname === "/api/search/quick" && path.searchParams.get("scope") === "wiki"));
  assert.deepEqual(errors, []);
});
