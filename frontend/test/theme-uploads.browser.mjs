import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { chromium } from "playwright";

// Run via npm run test:theme-uploads. Frontend-only runs need neither a Python
// environment nor a built frontend. The real suite always uses an isolated host.
const repo = fileURLToPath(new URL("../..", import.meta.url));
const python = process.env.NEKO_TEST_PYTHON ?? join(repo, ".venv/bin/python");
const ID = "neko-theme-upload-e2e";
const key = `plugin:${ID}:coast`;
const avatar = await readFile(new URL("../src/assets/avatar.png", import.meta.url));
const wallpaper = await readFile(new URL("../src/assets/tide/coast-day.webp", import.meta.url));
const darkWallpaper = await readFile(new URL("../src/assets/tide/coast-night.webp", import.meta.url));

async function host(t) {
  const root = await mkdtemp(join(tmpdir(), "neko-theme-upload-browser-"));
  const home = join(root, "home");
  const source = join(root, ID);
  await mkdir(source);
  await writeFile(join(source, "plugin.json"), JSON.stringify({ schema_version: "2.0", id: ID, name: "海岸手账",
    version: "1.0.0", description: "本地图片的海岸预览", author: { name: "Test" }, license: "MIT",
    min_pa_version: "1.4.0", runtime: { type: "static_theme" }, capabilities: ["theme"], permissions: [],
    theme: { palettes: [{ id: "coast", name: "海岸手账", extends: "tide" }] },
  }));
  const env = { ...process.env, PERSONAL_AGENT_HOME: home, PERSONAL_AGENT_TOKEN: "", AGENT_TOKEN: "", AGENT_LAN: "", NEKO_LOCAL_NO_AUTH: "" };
  const server = spawn(python, ["-m", "uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", "0", "--no-access-log"],
    { cwd: repo, env, stdio: ["ignore", "pipe", "pipe"] });
  let log = "";
  const logChunk = chunk => { log += chunk; };
  server.stdout.on("data", logChunk);
  server.stderr.on("data", logChunk);
  t.after(async () => {
    if (server.exitCode === null && server.signalCode === null) {
      const closed = once(server, "exit");
      server.kill("SIGTERM");
      const kill = setTimeout(() => server.kill("SIGKILL"), 3000);
      await closed;
      clearTimeout(kill);
    }
    await rm(root, { recursive: true, force: true });
  });
  const url = await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(Error(`Host startup timed out:\n${log}`)), 15000);
    server.once("error", e => { clearTimeout(timeout); reject(e); });
    server.once("exit", () => { clearTimeout(timeout); reject(Error(log)); });
    server.stderr.on("data", () => {
      const match = log.match(/Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/);
      if (match) { clearTimeout(timeout); resolve(match[1]); }
    });
  });
  const initialized = await fetch(url + "/api/plugins/install", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: "local", location: source }) });
  assert.equal(initialized.status, 201, await initialized.clone().text());
  const { fingerprint } = await initialized.json();
  const enabled = await fetch(`${url}/api/plugins/${ID}/enable`, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fingerprint }) });
  assert.equal(enabled.status, 200, await enabled.clone().text());
  await promisify(execFile)(python, ["-c", `from datetime import datetime
from backend.core import storage
with storage.database() as db:
    db.execute("INSERT INTO messages(content, reply, created_at, archived) VALUES (?, ?, ?, 0)",
               ("帮我整理下午的会议要点。", "好的，已整理出 3 条结论和待跟进事项。", datetime.now().isoformat(timespec="seconds")))`], { cwd: repo, env });
  return url;
}

async function audit(page, mobile) {
  const result = await page.locator(".theme-config").evaluate(config => ({
    overflow: [document.documentElement, document.querySelector("main"), config,
      ...config.querySelectorAll(".theme-config-workspace, .theme-preview, .theme-upload-slot, .theme-wallpaper-editor")]
      .filter(node => node.getClientRects().length && node.scrollWidth > node.clientWidth + 1).map(node => node.className || node.tagName),
    small: [...config.querySelectorAll("button, input, select, summary, textarea")]
      .filter(el => el.getClientRects().length).filter(el => {
        const target = el.matches('[type="checkbox"]') ? el.closest("label") : el;
        const { width, height } = target.getBoundingClientRect();
        return width < 44 || height < 44;
      }).map(el => el.getAttribute("aria-label") || el.textContent.trim()),
    text: config.innerText,
  }));
  assert.deepEqual(result.overflow, []);
  if (mobile) assert.deepEqual(result.small, []);
  assert.doesNotMatch(result.text, /SHA-256|\bBlob\b|ObjectURL|O_NOFOLLOW|plugin_data|static_theme|\bMIME\b|\btoken\b|\bCSS\b|WCAG|配额/i);
}

async function shot(page, name) {
  if (!process.env.NEKO_THEME_SHOTS) return;
  await mkdir(process.env.NEKO_THEME_SHOTS, { recursive: true });
  await page.screenshot({ path: join(process.env.NEKO_THEME_SHOTS, name + ".png") });
}

for (const mobile of [false, true]) test(`real host: local theme uploads at ${mobile ? "390px" : "1440px"}`, { timeout: 90000, skip: !process.env.NEKO_REAL_THEME_UPLOADS }, async t => {
  const url = await host(t);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: mobile ? 390 : 1440, height: mobile ? 844 : 1060 },
    deviceScaleFactor: 2, hasTouch: mobile, colorScheme: "light", reducedMotion: "reduce", serviceWorkers: "block" });
  const errors = [], requests = [], dialogs = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    if (request.url().includes("/theme/uploads")) requests.push({ method: request.method(), auth: request.headers().authorization });
  });
  page.on("dialog", async dialog => { dialogs.push(dialog.message()); await dialog.accept(); });
  await page.addInitScript(() => {
    localStorage.theme ||= "system";
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    window.themeObjectUrls = new Set();
    URL.createObjectURL = blob => { const url = create(blob); window.themeObjectUrls.add(url); return url; };
    URL.revokeObjectURL = url => { window.themeObjectUrls.delete(url); revoke(url); };
  });
  page.setDefaultTimeout(12000);
  const configUrl = url + `/#plugins/${ID}`;
  await page.goto(configUrl);
  const config = page.locator(".theme-config");
  await config.getByRole("heading", { name: "头像与插画" }).waitFor();
  assert.equal(await config.locator(".theme-upload-slot select").count(), 0);
  const details = config.getByText("更多插画（15 项）", { exact: true });
  await details.click();
  assert.equal(await config.locator(".theme-upload-slot:visible").count(), 18);
  await audit(page, mobile);
  await details.click();
  const card = config.locator(".theme-upload-slot").filter({ hasText: "助手头像" });
  await card.locator('input[type="file"]').setInputFiles({ name: "小橘猫头像.png", mimeType: "image/png", buffer: avatar });
  await card.getByText("我的上传").waitFor();
  await page.waitForFunction(() => document.querySelector('.theme-slot-thumb[data-avatar] img')?.src.startsWith('blob:'));
  assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), null);
  const wallpaperField = config.locator(".theme-wallpaper-editor");
  await wallpaperField.locator('input[type="file"]').setInputFiles({ name: "海边清晨.webp", mimeType: "image/webp", buffer: wallpaper });
  await wallpaperField.getByRole("button", { name: "更换壁纸" }).waitFor();
  await config.getByRole("button", { name: /素雅轻纱/ }).click();
  await config.getByRole("button", { name: "完整居中" }).click();
  if (mobile) await config.getByRole("button", { name: "整个窗口" }).click();
  await page.waitForFunction(() => document.querySelector('.theme-preview-stage[data-mini-wallpaper] .neko-wallpaper'));
  const mini = config.locator(".theme-preview-column > .theme-preview").first();
  assert.equal(await mini.locator(".neko-wallpaper").evaluate(el => getComputedStyle(el, "::before").backgroundSize), "contain");
  await audit(page, mobile);
  await config.locator(".theme-upload-slots").first().scrollIntoViewIfNeeded();
  await shot(page, mobile ? "390-avatar" : "1440-config");
  if (mobile) {
    await wallpaperField.locator(".theme-wallpaper-pick").scrollIntoViewIfNeeded();
    await shot(page, "390-wallpaper");
  }

  await config.getByRole("button", { name: "浅深分开" }).click();
  await mini.getByRole("button", { name: "深色", exact: true }).click();
  const jpeg = await page.evaluate(async encoded => {
    const image = new Image();
    image.src = "data:image/webp;base64," + encoded;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = image.naturalWidth;
    canvas.height = image.naturalHeight;
    canvas.getContext("2d").drawImage(image, 0, 0);
    return canvas.toDataURL("image/jpeg", .9).split(",")[1];
  }, darkWallpaper.toString("base64"));
  await wallpaperField.locator('input[type="file"]').setInputFiles({ name: "夜色海岸.jpg", mimeType: "image/jpeg", buffer: Buffer.from(jpeg, "base64") });
  await wallpaperField.locator("figcaption").getByText(/夜色海岸/).waitFor();
  await wallpaperField.getByRole("button", { name: "铺满画面" }).click();
  await config.getByRole("button", { name: "保存并应用主题" }).click();
  await page.getByRole("status").filter({ hasText: "配置已保存" }).waitFor();
  await page.reload();
  await card.getByText("我的上传").waitFor();
  assert.match(await wallpaperField.locator("figcaption").textContent(), /海边清晨/);
  await mini.getByRole("button", { name: "深色", exact: true }).click();
  assert.match(await wallpaperField.locator("figcaption").textContent(), /夜色海岸/);

  await page.goto(url + "/");
  const live = page.locator(".shell > .neko-wallpaper, .workspace > .neko-wallpaper");
  await live.waitFor();
  await page.waitForFunction(expected => document.documentElement.dataset.pluginPalette === expected, key);
  const layer = await live.evaluate(el => ({ picture: getComputedStyle(el, "::before").backgroundImage,
    blur: getComputedStyle(el, "::before").filter, pointer: getComputedStyle(el).pointerEvents,
    positioning: getComputedStyle(el.closest(".shell")).position, opacity: getComputedStyle(el, "::after").opacity }));
  assert.match(layer.picture, /blob:/);
  assert.equal(layer.blur, "blur(4px)");
  assert.equal(layer.opacity, "0.8");
  assert.equal(layer.pointer, "none");
  assert.equal(layer.positioning, mobile ? "fixed" : "relative");
  assert.match(await page.locator(".reply > img").first().getAttribute("src"), /^blob:/);
  for (const selector of [".reply-body", ".thread article > time", ".composer"]) {
    const surface = await page.locator(selector).first().evaluate(el => ({ color: getComputedStyle(el).backgroundColor,
      radius: parseFloat(getComputedStyle(el).borderRadius), glass: getComputedStyle(el).backdropFilter }));
    assert.notEqual(surface.color, "rgba(0, 0, 0, 0)");
    assert.ok(surface.radius > 0);
    assert.equal(surface.glass, "none");
  }
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(initial => getComputedStyle(document.querySelector(".workspace > .neko-wallpaper, .shell > .neko-wallpaper"), "::before").backgroundImage !== initial, layer.picture);
  await shot(page, mobile ? "390-chat" : "1440-chat");
  const cache = await page.evaluate(() => localStorage["neko.theme_cache.v1"]);
  assert.ok(Buffer.byteLength(cache) <= 8192);
  assert.doesNotMatch(cache, /wallpaper|blob:|user\/usr_/);
  assert.equal(await page.evaluate(() => localStorage["neko.theme_blocked.v1"]), undefined);

  const previousRequests = requests.length;
  await page.evaluate(() => { location.hash = "baseline-ui"; });
  await page.locator(".baseline-banner").waitFor();
  await live.waitFor({ state: "detached" });
  assert.equal(await page.evaluate(() => window.themeObjectUrls.size), 0);
  await page.goto(url + "/?baseline-ui=1");
  await page.locator(".baseline-banner").waitFor();
  assert.equal(await live.count(), 0);
  assert.equal(await page.locator(".reply > img").first().evaluate(el => el.src.startsWith("blob:")), false);
  assert.equal(requests.length, previousRequests);
  await page.goto(url + "/?baseline-ui=1#plugins/" + ID);
  await config.getByText(/暂停加载自定义图片/).waitFor();
  assert.equal(requests.length, previousRequests);

  await page.goto(configUrl);
  for (const name of ["小橘猫头像.png", "海边清晨.webp", "夜色海岸.jpg"]) {
    const deleted = page.waitForResponse(response => response.request().method() === "DELETE" && response.ok());
    const button = config.getByRole("button", { name: `删除 ${name}` });
    await button.click();
    await deleted;
    await button.waitFor({ state: "detached" });
  }
  assert.equal(dialogs.filter(message => message.includes("恢复默认")).length, 3);
  await config.getByText("已存 0 / 32 张").waitFor();
  await page.goto(url + "/");
  await page.waitForFunction(expected => document.documentElement.dataset.pluginPalette === expected, key);
  assert.equal(await live.count(), 0);
  assert.equal(await page.locator(".reply > img").first().evaluate(el => el.src.startsWith("blob:")), false);
  assert.ok(requests.length > 0 && requests.every(request => request.auth?.startsWith("Bearer ")));
  assert.deepEqual(errors, []);
});
