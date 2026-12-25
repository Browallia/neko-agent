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

// The browser scripts build dist before this suite. All hosts use freshly
// isolated data and an ephemeral loopback port.
const repo = fileURLToPath(new URL("../..", import.meta.url));
const python = process.env.NEKO_TEST_PYTHON ?? join(repo, ".venv/bin/python");
const MASTER = "theme-upload-browser-test-owner";
const owner = { Authorization: `Bearer ${MASTER}` };
const ID = "neko-theme-upload-e2e";
const key = `plugin:${ID}:coast`;
const avatar = await readFile(new URL("../src/assets/avatar.png", import.meta.url));
const wallpaper = await readFile(new URL("../src/assets/tide/coast-day.webp", import.meta.url));
const darkWallpaper = await readFile(new URL("../src/assets/tide/coast-night.webp", import.meta.url));

async function host(t, token = "") {
  const root = await mkdtemp(join(tmpdir(), "neko-theme-upload-browser-"));
  const home = join(root, "home");
  const source = join(root, ID);
  await mkdir(source);
  await writeFile(join(source, "plugin.json"), JSON.stringify({ schema_version: "2.0", id: ID, name: "海岸手账",
    version: "1.0.0", description: "本地图片的海岸预览", author: { name: "Test" }, license: "MIT",
    min_pa_version: "1.4.0", runtime: { type: "static_theme" }, capabilities: ["theme"], permissions: [],
    theme: { palettes: [{ id: "coast", name: "海岸手账", extends: "tide" }] },
  }));
  const env = { ...process.env, PERSONAL_AGENT_HOME: home, PERSONAL_AGENT_TOKEN: "", AGENT_TOKEN: token, AGENT_LAN: "", NEKO_LOCAL_NO_AUTH: "" };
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
  const headers = { "Content-Type": "application/json", ...(token ? owner : {}) };
  const initialized = await fetch(url + "/api/plugins/install", { method: "POST", headers,
    body: JSON.stringify({ kind: "local", location: source }) });
  assert.equal(initialized.status, 201, await initialized.clone().text());
  const { fingerprint } = await initialized.json();
  const enabled = await fetch(`${url}/api/plugins/${ID}/enable`, { method: "POST", headers,
    body: JSON.stringify({ fingerprint }) });
  assert.equal(enabled.status, 200, await enabled.clone().text());
  await promisify(execFile)(python, ["-c", `from datetime import datetime
import json
from backend.core import storage
card = {"mode": "declarative", "status": "ok", "rendered": True,
        "plugin_id": "meeting", "view_id": "summary", "title": "会议纪要",
        "spec": {"blocks": [{"type": "kpi_grid", "items": [{"label": "待跟进", "value": "3"}]}]}}
with storage.database() as db:
    db.execute("INSERT INTO messages(content, reply, created_at, archived, ui_cards) VALUES (?, ?, ?, 0, ?)",
               ("帮我整理下午的会议要点。", "好的，已整理出 3 条结论和待跟进事项。",
                datetime.now().isoformat(timespec="seconds"), json.dumps([card])))`], { cwd: repo, env });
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
  await page.screenshot({ animations: "disabled", path: join(process.env.NEKO_THEME_SHOTS, name + ".png") });
}

async function checkWallpaperFinishes(page, configUrl, live, mobile) {
  const size = mobile ? "390" : "1440";
  await page.emulateMedia({ reducedMotion: "no-preference" });
  for (const [id, label] of [["glass", "毛玻璃磨砂"], ["paper", "柔和纸感"], ["clean", "清爽默认"], ["relief", "轻盈浮雕"]]) {
    const clean = id === "clean";
    const blur = clean ? "blur(8px)" : id === "glass" ? "blur(14px)" : "none";
    await page.goto(configUrl);
    const config = page.locator(".theme-config");
    const mini = config.getByRole("region", { name: "即时预览" });
    await config.getByRole("button", { name: /进阶质感与微调/ }).click();
    const choices = config.getByRole("group", { name: "选择部位" });
    for (const area of ["侧边栏", "输入框", "背景画布", "卡片浮层", "对话气泡"]) {
      await choices.getByRole("button", { name: new RegExp(area) }).click();
      await config.getByRole("group", { name: "质感预设" }).getByRole("button", { name: new RegExp(label) }).click();
    }
    for (const mode of ["light", "dark"]) {
      await mini.getByRole("button", { name: mode === "light" ? "浅色" : "深色", exact: true }).click();
      await mini.locator("[data-mini-wallpaper] .neko-wallpaper").waitFor();
      const preview = await mini.locator(".theme-mini-assistant").evaluate(el => {
        const style = getComputedStyle(el);
        return { blur: style.backdropFilter, padding: style.padding, radius: style.borderTopLeftRadius };
      });
      assert.equal(preview.blur, blur, `${mode} ${id} mini`);
      assert.equal(preview.padding, clean ? "6px 8px" : mobile ? "14px 12px 12px" : "14px 18px 13px");
      if (clean) assert.ok(parseFloat(preview.radius) > 0);
      else assert.equal(preview.radius, "16px");
    }
    await audit(page, mobile);
    await config.getByRole("button", { name: "保存并应用主题" }).click();
    await page.getByRole("status").filter({ hasText: "配置已保存" }).waitFor();
    await page.goto(new URL("/", configUrl).href);
    await live.waitFor();
    const bubble = page.locator(".reply-body").first();
    await bubble.waitFor();
    await page.waitForFunction(blur => getComputedStyle(document.querySelector(".reply-body")).backdropFilter === blur, blur);
    const pictures = [];
    for (const mode of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: mode });
      await page.waitForFunction(mode => document.documentElement.dataset.resolvedTheme === mode, mode);
      const picture = await live.evaluate(async el => {
        const match = /^url\("(blob:[^"\s]+)"\)$/.exec(getComputedStyle(el, "::before").backgroundImage);
        const image = new Image();
        image.src = match?.[1] ?? "";
        await image.decode();
        return image.src;
      });
      pictures.push(picture);
      const metrics = await bubble.evaluate(el => {
        const css = node => {
          const s = getComputedStyle(node);
          return { blur: s.backdropFilter, padding: s.padding, radius: s.borderTopLeftRadius,
            shadow: s.boxShadow, image: s.backgroundImage, edge: s.borderTopWidth };
        };
        const avatar = el.querySelector(".reply-avatar").getBoundingClientRect();
        const name = el.querySelector(".reply-byline strong").getBoundingClientRect();
        const box = el.getBoundingClientRect();
        // Test the base color composite against both extreme wallpaper pixels.
        // Gradients, shadows and the actual photo are also captured in the matrix.
        const context = Object.assign(document.createElement("canvas"), { width: 1, height: 1 }).getContext("2d");
        function rgba(color) {
          context.clearRect(0, 0, 1, 1);
          context.fillStyle = color;
          context.fillRect(0, 0, 1, 1);
          return [...context.getImageData(0, 0, 1, 1).data].map(n => n / 255);
        }
        function luminance(rgb) {
          return [.2126, .7152, .0722].reduce((sum, weight, i) => {
            const c = rgb[i];
            return sum + weight * (c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
          }, .05);
        }
        const wall = document.querySelector(".neko-wallpaper");
        const canvas = rgba(getComputedStyle(wall).backgroundColor);
        const veil = Number(getComputedStyle(wall, "::after").opacity);
        const base = rgba(getComputedStyle(el).backgroundColor);
        const text = luminance(rgba(getComputedStyle(el.querySelector(".md")).color));
        const contrast = Math.min(...[0, 1].map(pixel => {
          const background = luminance(base.map((value, i) => value * base[3] +
            (canvas[i] * veil + pixel * (1 - veil)) * (1 - base[3])));
          return Math.max(background, text) / Math.min(background, text);
        }));
        const width = document.documentElement.clientWidth;
        return { bubble: css(el), card: css(el.querySelector(".pvc-card")), composer: css(document.querySelector(".composer")),
          mine: css(document.querySelector(".mine")), avatarX: avatar.x - box.x, avatarY: avatar.y - box.y,
          centerDelta: Math.abs((avatar.top + avatar.bottom - name.top - name.bottom) / 2), gap: name.left - avatar.right,
          width, contrast, alpha: base[3], overflow: [document.documentElement, document.querySelector(".chat"), document.querySelector(".thread")]
            .map(node => node.scrollWidth - node.clientWidth),
        };
      });
      assert.equal(metrics.width, Number(size));
      assert.ok(metrics.overflow.every(value => value <= 0), JSON.stringify(metrics.overflow));
      assert.equal(metrics.bubble.blur, blur);
      assert.ok(metrics.contrast >= 4.5, `${mode} ${id}: contrast ${metrics.contrast}`);
      assert.ok(Math.abs(metrics.alpha - (clean ? .92 : id === "glass" ? (mode === "light" ? .74 : .70) : 1)) < .005);
      assert.equal(metrics.bubble.padding, clean ? "10px 14px" : mobile ? "14px 12px 12px" : "14px 18px 13px");
      assert.equal(metrics.bubble.edge, "1px");
      assert.equal(metrics.card.blur, id === "glass" ? "blur(12px)" : "none");
      assert.equal(metrics.composer.blur, id === "glass" ? blur : "none");
      assert.equal(metrics.mine.blur, id === "glass" ? blur : "none");
      if (clean) {
        assert.ok(parseFloat(metrics.bubble.radius) > 0);
        assert.equal(metrics.bubble.shadow, "none");
      } else {
        assert.equal(metrics.bubble.radius, "16px");
        for (const surface of [metrics.bubble, metrics.card, metrics.composer, metrics.mine]) {
          assert.match(surface.shadow, /inset/);
          assert.equal(surface.image.startsWith("linear-gradient"), id === "paper");
          assert.equal(surface.edge, "1px");
        }
      }
      if (mobile) {
        assert.ok(Math.abs(metrics.avatarX - (clean ? 15 : 13)) <= .1);
        assert.ok(Math.abs(metrics.avatarY - (clean ? 11 : 15)) <= .1);
        assert.ok(metrics.centerDelta <= .5 && metrics.gap >= 7.9);
      } else assert.ok(metrics.avatarX <= -40);
      await shot(page, `wallpaper-${size}-${mode}-${id}`);
      if (mobile) await page.getByRole("button", { name: "打开侧边栏" }).click();
      const sidebar = page.locator('aside[data-neko-part="sidebar"]');
      const entrance = sidebar.locator('button[data-neko-protected="appearance-picker"]');
      await entrance.click({ trial: true }); // Wait for the host's drawer slide to finish.
      assert.equal(await page.locator("html").getAttribute("data-plugin-palette"), key);
      const panel = await sidebar.evaluate(el => {
        const style = getComputedStyle(el);
        return { blur: style.backdropFilter, border: [style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth],
          shadow: style.boxShadow, visible: style.visibility };
      });
      assert.deepEqual(panel, { blur: id === "glass" ? blur : "none", border: ["0px", "1px", "0px", "0px"], shadow: "none", visible: "visible" });
      const protectedStyle = await entrance.evaluate(el => {
        const s = getComputedStyle(el);
        return { opacity: s.opacity, visibility: s.visibility, pointer: s.pointerEvents, color: s.backgroundColor };
      });
      assert.equal(protectedStyle.opacity, "1");
      assert.equal(protectedStyle.visibility, "visible");
      assert.equal(protectedStyle.pointer, "auto");
      assert.notEqual(protectedStyle.color, "rgba(0, 0, 0, 0)");
      if (mobile) {
        await sidebar.getByRole("button", { name: "历史", exact: true }).click({ trial: true });
        if (id === "glass") await shot(page, `wallpaper-${size}-${mode}-drawer`);
        await sidebar.getByRole("button", { name: "收起侧边栏" }).click();
        await sidebar.waitFor({ state: "hidden" });
      }
    }
    assert.notEqual(pictures[0], pictures[1]);
    if (id === "glass") {
      await page.emulateMedia({ reducedMotion: "reduce" });
      assert.deepEqual(await bubble.evaluate(el => [getComputedStyle(el).backdropFilter, getComputedStyle(el).borderTopLeftRadius,
        getComputedStyle(el.querySelector(".pvc-card")).backdropFilter]), ["none", "16px", "none"]);
      await page.emulateMedia({ reducedMotion: "no-preference" });
    }
  }
}

for (const mobile of [false, true]) test(`real host: local theme uploads at ${mobile ? "390px" : "1440px"}`, { timeout: 90000 }, async t => {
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
  const veil = config.getByRole("slider", { name: "背景遮罩浓度" });
  if (mobile) {
    await config.getByRole("button", { name: "整个窗口" }).click();
    await veil.press("Home");
  }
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
  if (mobile) await veil.press("Home");
  const jpeg = await page.evaluate(async ({ encoded, mobile }) => {
    const image = new Image();
    image.src = "data:image/webp;base64," + encoded;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = mobile ? 4608 : image.naturalWidth;
    canvas.height = Math.round(canvas.width * image.naturalHeight / image.naturalWidth);
    canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL("image/jpeg", .9).split(",")[1];
  }, { encoded: darkWallpaper.toString("base64"), mobile });
  let jpegBytes = Buffer.from(jpeg, "base64");
  if (mobile) {
    // Delay the real SOF past the fast header scan, but keep the source below 4 MiB.
    const app = Buffer.alloc(65537);
    app.set([0xff, 0xef, 0xff, 0xff]);
    jpegBytes = Buffer.concat([jpegBytes.subarray(0, 2), app, app, app, app, app, jpegBytes.subarray(2)]);
    assert.ok(jpegBytes.length > 256 * 1024 && jpegBytes.length < 4 * 1024 ** 2);
  }
  await wallpaperField.locator('input[type="file"]').setInputFiles({ name: "夜色海岸.jpg", mimeType: "image/jpeg", buffer: jpegBytes });
  if (mobile) await config.getByRole("status").filter({ hasText: "图片较大，已缩小后上传" }).waitFor();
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
  assert.equal(layer.opacity, mobile ? "0.35" : "0.8");
  assert.equal(layer.pointer, "none");
  assert.equal(layer.positioning, mobile ? "fixed" : "relative");
  assert.match(await page.locator(".reply-byline > .reply-avatar").first().getAttribute("src"), /^blob:/);
  for (const selector of [".reply-body", ".thread article > time", ".composer"]) {
    const surface = await page.locator(selector).first().evaluate(el => ({ color: getComputedStyle(el).backgroundColor,
      radius: parseFloat(getComputedStyle(el).borderRadius), glass: getComputedStyle(el).backdropFilter }));
    assert.notEqual(surface.color, "rgba(0, 0, 0, 0)");
    assert.ok(surface.radius > 0);
    assert.equal(surface.glass, "none");
  }
  if (mobile) {
    const geometry = await page.locator(".reply").first().evaluate(el => {
      const box = selector => el.querySelector(selector).getBoundingClientRect();
      const avatar = box(".reply-avatar"), bubble = box(".reply-body"), byline = box(".reply-byline");
      const name = document.createRange();
      name.selectNodeContents(el.querySelector(".reply-byline > strong"));
      return { left: avatar.left - bubble.left, top: avatar.top - bubble.top,
        bylineTop: byline.top - avatar.top, roomBelow: byline.bottom >= avatar.bottom,
        gap: name.getBoundingClientRect().left - avatar.right, width: document.documentElement.scrollWidth };
    });
    assert.deepEqual(geometry, { left: 15, top: 11, bylineTop: 0, roomBelow: true, gap: 8, width: 390 });
  }
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(initial => getComputedStyle(document.querySelector(".workspace > .neko-wallpaper, .shell > .neko-wallpaper"), "::before").backgroundImage !== initial, layer.picture);
  await shot(page, mobile ? "390-chat" : "1440-chat");
  if (mobile) {
    await page.getByRole("button", { name: "打开侧边栏" }).click();
    await page.locator("aside").getByRole("button", { name: "历史", exact: true }).click();
    await page.locator(".workspace > header").getByRole("heading", { name: "历史", exact: true }).waitFor();
    for (const mode of ["dark", "light"]) {
      await page.emulateMedia({ colorScheme: mode });
      await page.waitForFunction(mode => document.documentElement.dataset.resolvedTheme === mode, mode);
      assert.equal(await live.evaluate(el => getComputedStyle(el, "::after").opacity), "0.35");
      assert.match(await page.locator(".workspace > main").evaluate(el => getComputedStyle(el).backgroundColor), /0\.94\)$/);
    }
    await page.getByRole("button", { name: /回到主会话/ }).click();
  }
  const cache = await page.evaluate(() => localStorage["neko.theme_cache.v1"]);
  assert.ok(Buffer.byteLength(cache) <= 8192);
  assert.doesNotMatch(cache, /wallpaper|blob:|user\/usr_/);
  assert.equal(await page.evaluate(() => localStorage["neko.theme_blocked.v1"]), undefined);

  await checkWallpaperFinishes(page, configUrl, live, mobile);

  const previousRequests = requests.length;
  await page.evaluate(() => { location.hash = "baseline-ui"; });
  await page.locator(".baseline-banner").waitFor();
  await live.waitFor({ state: "detached" });
  assert.equal(await page.evaluate(() => window.themeObjectUrls.size), 0);
  await page.goto(url + "/?baseline-ui=1");
  await page.locator(".baseline-banner").waitFor();
  assert.equal(await live.count(), 0);
  assert.equal(await page.locator("#neko-plugin-theme").count(), 0);
  assert.equal(await page.locator(".reply-byline > .reply-avatar").first().evaluate(el => el.src.startsWith("blob:")), false);
  assert.equal(requests.length, previousRequests);
  await page.goto(url + "/?baseline-ui=1#plugins/" + ID);
  await config.getByText(/暂停加载自定义图片/).waitFor();
  assert.equal(await config.locator(".theme-wallpaper-compare").count(), 0);
  assert.equal(requests.length, previousRequests);

  await page.goto(url + "/?baseline-ui=1");
  await page.getByRole("button", { name: "退出恢复模式", exact: true }).click();
  await live.waitFor();
  await page.waitForFunction(() => getComputedStyle(document.querySelector(".reply-body")).borderTopLeftRadius === "16px");
  assert.equal(await page.evaluate(() => localStorage.palette), key);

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
  assert.equal(await page.locator(".reply-byline > .reply-avatar").first().evaluate(el => el.src.startsWith("blob:")), false);
  assert.ok(requests.length > 0 && requests.every(request => request.auth?.startsWith("Bearer ")));
  assert.deepEqual(errors, []);
});

for (const paired of [false, true]) test(`real host: ${paired ? "paired device" : "explicit owner token"} uploads and releases previews on lock`, { timeout: 90000 }, async t => {
  const url = await host(t, MASTER);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ serviceWorkers: "block" });
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("dialog", dialog => dialog.accept());
  await page.addInitScript(token => {
    if (token) localStorage.agentToken = token;
    window.themeObjectUrls = new Set();
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = blob => { const url = create(blob); window.themeObjectUrls.add(url); return url; };
    URL.revokeObjectURL = url => { window.themeObjectUrls.delete(url); revoke(url); };
    const fetcher = window.fetch.bind(window);
    window.themeWrites = [];
    window.fetch = (input, init) => {
      if (String(input).includes("/theme/uploads") && ["POST", "DELETE"].includes(init?.method)) {
        window.themeWrites.push({ method: init.method, redirect: init.redirect, auth: new Headers(init.headers).get("Authorization") });
      }
      return fetcher(input, init);
    };
  }, paired ? null : MASTER);
  let query = "", pairResponse;
  if (paired) {
    const response = await fetch(url + "/api/devices/pair-code", { method: "POST", headers: owner });
    assert.equal(response.status, 200, await response.clone().text());
    query = "?pair=" + (await response.json()).code;
    pairResponse = page.waitForResponse(response => response.url().endsWith("/api/devices/pair") && response.ok());
  }
  const localMints = [];
  page.on("request", request => {
    if (request.url().endsWith("/plugins/themes/local-token")) localMints.push(request.url());
  });
  await page.goto(url + `/${query}#plugins/${ID}`);
  const pairedDevice = paired ? await (await pairResponse).json() : null;
  const token = pairedDevice?.token ?? MASTER;
  assert.equal(await page.evaluate(() => localStorage.agentToken), token);
  const config = page.locator(".theme-config");
  const card = config.locator(".theme-upload-slot").filter({ hasText: "助手头像" });
  const file = { name: "测试头像.png", mimeType: "image/png", buffer: avatar };
  const upload = async () => {
    const made = page.waitForResponse(response => response.url().includes("/theme/uploads") && response.request().method() === "POST");
    await card.locator('input[type="file"]').setInputFiles(file);
    assert.equal((await made).status(), 201);
    await card.locator("img[src^='blob:']").waitFor();
  };
  const remove = config.getByRole("button", { name: "删除 测试头像.png" });
  await upload();
  const removed = page.waitForResponse(response => response.url().includes("/theme/uploads") && response.request().method() === "DELETE");
  await remove.click();
  assert.equal((await removed).status(), 200);
  await remove.waitFor({ state: "detached" });
  await upload();
  await config.getByRole("button", { name: "保存并应用主题" }).click();
  await page.getByRole("status").filter({ hasText: "配置已保存" }).waitFor();
  // The settings thumbnail and the active theme each own a separate URL.
  await page.waitForFunction(() => window.themeObjectUrls.size >= 2);
  assert.deepEqual(await page.evaluate(() => window.themeWrites), ["POST", "DELETE", "POST"].map(method => ({
    method, redirect: "error", auth: `Bearer ${token}`,
  })));
  await page.evaluate(token => { sessionStorage.agentToken = token; }, token);
  if (pairedDevice) {
    const response = await fetch(`${url}/api/devices/${pairedDevice.id}`, { method: "DELETE", headers: owner });
    assert.equal(response.status, 204);
  } else {
    await page.evaluate(() => { localStorage.agentToken = "theme-upload-invalid-test-token"; });
    const denied = page.waitForResponse(response => response.url().includes("/theme/uploads") && response.status() === 401);
    await remove.click();
    assert.equal((await denied).headers()["x-neko-auth"], "invalid_token");
  }
  await page.locator('[data-neko-protected="login-gate"]').waitFor();
  assert.deepEqual(await page.evaluate(() => ({
    urls: window.themeObjectUrls.size, token: localStorage.getItem("agentToken"), legacy: sessionStorage.getItem("agentToken"),
    theme: document.documentElement.hasAttribute("data-plugin-palette"),
  })), { urls: 0, token: null, legacy: null, theme: false });
  assert.deepEqual(localMints, []);
  assert.deepEqual(errors, []);
});
