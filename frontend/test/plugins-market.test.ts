import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useRef, useState } from "react";
import { setLanguages } from "../src/i18n/index.ts";
import { initialView, useAppHistory } from "../src/hooks/use-plugin-history.ts";
import ts from "typescript";

const window = new Window({ url: "https://neko.example/" });
Object.assign(window, { confirm: () => false });
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(["../plugin-views/registry", "./plugin-status-panel", "./plugin-setup-guide", "./plugin-docs-drawer",
      "./plugin-config-page", "./qr-code", "./plugin-view-card", "./modal-dialog", "./markdown", "./artifact-links"].includes(specifier) ? specifier + ".tsx"
      : ["../lib/markdown-artifacts", "../lib/markdown-links", "../lib/artifacts", "../hooks/use-plugin-history", "../lib/theme"].includes(specifier) ? specifier + ".ts" : specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { PluginNav, PluginsView, usePluginCatalog } = await import("../src/components/plugins.tsx");
const { PluginSetupGuide } = await import("../src/components/plugin-setup-guide.tsx");
loader.deregister();
import type { AppEvent, SubscribeEvents } from "../src/hooks/use-events.ts";

const source = "https://mirror.example/registry.json";
const id = "neko-test-reader";
const fingerprint = "a".repeat(64);
const plugin = {
  manifest: { id, name: "示例插件", version: "1.0.0", description: "示例简介", permissions: ["storage:own"] },
  enabled: false, requires_trust: true, status: "disabled", fingerprint, update_source: "registry",
  config: {}, actions: {}, actions_without_config: [], missing: [],
};
const entry = {
  id, name: plugin.manifest.name, description: plugin.manifest.description,
  latest_version: "1.0.0", min_pa_version: "0.7.0", installed: false,
};

type NavigationGuard = { current: ((hash: string) => boolean) | null };

async function render(t: TestContext, api: (path: string, options?: RequestInit) => Promise<Response>,
  subscribeEvents: SubscribeEvents = () => () => {}, navigationGuard: NavigationGuard = { current: null },
  initialUrl = "/#plugins", initiallyReady = true) {
  function TestView() {
    const [view, setView] = useState(() => initialView(window.location.hash));
    const [ready, setReady] = useState(initiallyReady);
    const directory = usePluginCatalog(ready, api, subscribeEvents);
    const { go, writePluginHash } = useAppHistory(view, navigationGuard, setView, directory.workspaceNav);
    return createElement("div", null,
      !ready && createElement("button", { type: "button", id: "login", onClick: () => setReady(true) }, "进入"),
      ...(["主会话", "历史", "插件"] as const).map((next) => createElement("button", {
        key: next, type: "button", "data-view": next, onClick: () => go(next),
      }, next)),
      createElement("main", null, view === "插件" && ready ? createElement(PluginsView, {
        api, directory, navigationGuard, writeHash: writePluginHash,
      }) : createElement("p", { "data-active-view": view }, view)));
  }
  const { container, root } = mount(t);
  window.history.replaceState(null, "", initialUrl || "/");
  await act(async () => root.render(createElement(TestView)));
  await tick(t);
  return container;
}

function mount(t: TestContext) {
  window.history.replaceState(null, "", "/");
  window.happyDOM.setViewport({ width: 960, height: 800 });
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return { container, root };
}

async function tick(t: TestContext) {
  await act(async () => t.mock.timers.tick(100));
}

test("plugin navigation shares live counts with the page and keeps its counts while refreshing", async (t) => {
  const { useState } = await import("react");
  let listener: ((event: AppEvent) => void) | undefined;
  const subscribeEvents: SubscribeEvents = (fn) => {
    listener = fn;
    return () => { listener = undefined; };
  };
  let reads = 0;
  let response = { ...plugin, enabled: true, status: "needs_config", requires_trust: false };
  let offline = false;
  const api = async (path: string) => {
    if (path === `plugins/${id}/disable`) {
      response = { ...response, enabled: false, status: "disabled" };
      return Response.json(response);
    }
    assert.equal(path, "plugins");
    reads++;
    if (offline) throw Error("网络不可用");
    return Response.json({ items: [response], available: [entry] });
  };
  function TestView() {
    const [active, setActive] = useState(false);
    const directory = usePluginCatalog(true, api, subscribeEvents);
    const navigationGuard = useRef<NavigationGuard["current"]>(null);
    return createElement("nav", null,
      createElement("button", { onClick: () => setActive(false) }, "主会话"),
      createElement(PluginNav, { catalog: directory.catalog, loadError: directory.loadError,
        active, onClick: () => setActive(true) }),
      active && createElement(PluginsView, { api, directory, navigationGuard, writeHash() {} }),
    );
  }
  const { container, root } = mount(t);
  await act(async () => root.render(createElement(TestView)));
  const nav = container.querySelector<HTMLButtonElement>(".plugin-nav");
  assert.ok(nav);
  assert.equal(nav.textContent, "插件中心");
  assert.equal(nav.hasAttribute("aria-current"), false);
  assert.equal(nav.querySelector(".plugin-nav-status"), null);
  assert.equal(nav.querySelectorAll(":scope > svg").length, 1);

  listener?.({ type: "sync" });
  await tick(t);
  assert.equal(reads, 1);
  assert.equal(nav.querySelector(".plugin-nav-status[data-enabled]")?.textContent, "1 启用");
  assert.equal(nav.getAttribute("aria-label"), "插件中心，已安装 1 · 启用 1，有插件待配置或运行异常");
  assert.match(nav.title, /已安装 1 · 启用 1/);
  await act(async () => nav.click());
  assert.equal(nav.getAttribute("aria-current"), "page");
  assert.ok(container.querySelector(".plugin-select"));
  await tick(t);
  assert.equal(reads, 1);

  await act(async () => container.querySelector<HTMLButtonElement>('[role="switch"]')?.click());
  assert.equal(nav.querySelector(".plugin-nav-status:not([data-enabled])")?.textContent, "已装 1");
  assert.match(nav.title, /已安装 1 · 启用 0/);
  await act(async () => container.querySelector("nav > button")?.click());
  assert.equal(nav.hasAttribute("aria-current"), false);
  assert.ok(!container.querySelector(".plugins-view"));

  offline = true;
  listener?.({ type: "plugins" });
  listener?.({ type: "plugins" });
  await tick(t);
  assert.equal(reads, 2);
  assert.equal(nav.querySelector(".plugin-nav-status")?.textContent, "已装 1");
  assert.match(nav.getAttribute("aria-label") ?? "", /已安装 1 · 启用 0，状态更新失败/);
  offline = false;
  await act(async () => nav.click());
  await act(async () => container.querySelector<HTMLButtonElement>('[role="alert"] button')?.click());
  await tick(t);
  assert.equal(reads, 3);
  assert.doesNotMatch(nav.title, /状态更新失败/);
});

test("an empty plugin catalog leaves the navigation title alone and exposes both counts", async (t) => {
  const { container, root } = mount(t);
  await act(async () => root.render(createElement(PluginNav, {
    catalog: { items: [], available: [entry] },
    loadError: "",
    active: false,
    onClick: () => {},
  })));
  const nav = container.querySelector<HTMLButtonElement>(".plugin-nav");
  assert.ok(nav);
  assert.equal(nav.textContent, "插件中心");
  assert.equal(nav.querySelector(".plugin-nav-status"), null);
  assert.equal(nav.getAttribute("aria-label"), "插件中心，已安装 0 · 启用 0");
  assert.equal(nav.title, "插件中心 · 已安装 0 · 启用 0");
});

type Container = ReturnType<typeof window.document.createElement>;

async function click(container: Container, selector: string) {
  const element = container.querySelector<HTMLButtonElement>(selector);
  assert.ok(element, selector);
  await act(async () => element.click());
}

async function tab(container: Container, label: string) {
  const button = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
    .find((option) => option.textContent === label);
  assert.ok(button, label);
  await act(async () => button.click());
}

test("plugin headers size to their contents when the mobile controls wrap", async (t) => {
  const item = { ...plugin, manifest: { ...plugin.manifest, name: "苹果健康与健身记录" },
    enabled: true, status: "active" };
  const container = await render(t, async () => Response.json({
    items: [item], available: [{ ...entry, id: "bundled", version: "1.0.0" }],
  }));
  window.happyDOM.setViewport({ width: 390, height: 420 });

  for (const path of ["../src/styles/style.css", "../src/components/plugins.css", "../src/styles/library.css"]) {
    const style = window.document.createElement("style");
    style.textContent = readFileSync(new URL(path, import.meta.url), "utf8").replace(/^@import .*;\r?\n/gm, "");
    window.document.head.append(style);
    t.after(() => style.remove());
  }

  function computed(selector: string) {
    const element = container.querySelector(selector);
    assert.ok(element, selector);
    return window.getComputedStyle(element);
  }

  function assertNaturalHeight(selector: string) {
    assert.match(computed(selector).height, /^(auto)?$/);
  }

  const header = ".plugin-hub-header";
  assert.equal(computed("main").overflow, "auto");
  assertNaturalHeight(header);
  assert.equal(computed(header).flexDirection, "column");
  assert.equal(computed(".plugin-hub-controls").flexWrap, "wrap");
  assert.ok(parseFloat(computed(header).marginBlockEnd) > 0);
  assert.ok(container.querySelector(`${header} + [role="tabpanel"] .plugin-tile`));

  const search = container.querySelector<HTMLInputElement>('input[aria-label="搜索已安装插件"]')!;
  await inputText(search, "无匹配");
  assert.equal(container.querySelectorAll(".plugin-tile").length, 0);
  await inputText(search, "健身");
  assert.equal(container.querySelectorAll(".plugin-tile").length, 1);
  await click(container, ".plugin-hub-controls button");
  assertNaturalHeight(header);
  assert.ok(container.querySelector(`${header} + [role="tabpanel"] .plugin-market .plugin-tile`));

  await tab(container, "已安装 (1)");
  await click(container, ".plugin-select");
  assertNaturalHeight(".plugin-config-header");
  assertNaturalHeight(".plugins-view");
  assert.equal(computed("main").overflow, "auto");
  assert.match(computed(".plugin-config-body").overflow, /^(visible)?$/);
  assert.equal(computed(".plugin-toolbar").flexWrap, "wrap");
  assert.match(computed(".plugin-heading h2").whiteSpace, /^(normal)?$/);
  assert.ok(container.querySelector(".plugin-config-header + .plugin-workspace .plugin-config-content:not([hidden])"));
  await tab(container, "权限与管理");
  assert.match(computed(".plugin-management").overflow, /^(visible)?$/);
  assert.ok(container.querySelector(".plugin-config-content[hidden]"));
});

async function inputText(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")?.set?.call(input, value);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
}

async function submit(container: ReturnType<typeof window.document.createElement>) {
  const form = container.querySelector("form");
  assert.ok(form);
  await act(async () => form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
}

for (const approve of [true, false]) {
  test(`market installs selected cards and ${approve ? "enables on confirmation" : "keeps them disabled on cancellation"}`, async (t) => {
    let items: unknown[] = [];
    const requests: object[] = [];
    const container = await render(t, async (path, options) => {
      if (path === "plugins") return Response.json({ items, available: [], default_registry_url: source });
      const body = JSON.parse(String(options?.body));
      requests.push({ path, body });
      if (path === "plugins/registry") return Response.json([entry]);
      const item = path.endsWith("/enable") ? { ...plugin, enabled: true, status: "active" } : plugin;
      items = [item];
      return Response.json(item);
    });
    assert.ok(!container.querySelector("form"));
    await tab(container, "插件市场");
    assert.match(container.textContent, /浏览官方插件/);
    await submit(container);
    const card = container.querySelector(".plugin-market-item");
    assert.ok(card);
    assert.match(card.textContent, /示例插件.*示例简介.*v1\.0\.0.*需要 Neko 0\.7\.0 或更新版本/);
    const install = card.querySelector("button");
    assert.ok(install);
    await act(async () => install.click());
    const dialog = container.querySelector<HTMLDialogElement>("dialog.plugin-trust");
    assert.ok(dialog?.open);
    assert.match(dialog.textContent ?? "", /后台程序会在 Neko 中运行/);
    assert.match(dialog.querySelector(".plugin-trust-body ul")?.textContent ?? "", /可读写此插件自己的本地数据/);
    const technical = dialog.querySelector("details:not([open])");
    assert.ok(technical);
    assert.deepEqual(Array.from(technical.querySelectorAll("code"), el => el.textContent), [fingerprint]);
    const choice = [...dialog.querySelectorAll("footer button")].find(button => button.textContent === (approve ? "信任并启用" : "取消"));
    assert.ok(choice);
    await act(async () => choice.click());
    assert.deepEqual(requests, [
      { path: "plugins/registry", body: { location: source } },
      { path: "plugins/install", body: { kind: "registry", location: source, plugin_id: id } },
      ...(approve ? [{ path: `plugins/${id}/enable`, body: { fingerprint } }] : []),
    ]);
    assert.ok(!container.querySelector(".plugin-hub"));
    assert.match(container.querySelector(".plugin-config-page")?.textContent ?? "", approve ? /插件已启用/ : /插件已安装/);
    assert.equal(container.querySelector('[role="switch"]')?.getAttribute("aria-checked"), String(approve));
  });
}

const importHash = `#plugins/import?source=official&id=${id}`;
const officialEntry = { ...entry, author: { name: "Bazaar author" }, permissions: ["storage:own"], sha256: fingerprint };

test("the Bazaar theme URL opens its preview after login even if the installed catalog fails", async (t) => {
  const theme = { ...officialEntry, id: "neko-plugin-custom-theme", name: "自定义主题引擎", runtime_type: "static_theme" };
  const hash = `#plugins/import?source=official&id=${theme.id}`;
  const requests: string[] = [];
  const container = await render(t, async (path, options) => {
    assert.equal(options?.method ?? "GET", "GET");
    requests.push(path);
    if (path === "plugins/registry") return Response.json([theme]);
    assert.equal(path, "plugins");
    throw Error("安装列表加载失败");
  }, undefined, undefined, "https://neko.example/base/" + hash, false);
  assert.deepEqual(requests, []);
  assert.ok(!container.querySelector(".plugin-import"));
  await click(container, "#login");
  const card = container.querySelector<HTMLDialogElement>(".plugin-import");
  assert.ok(card?.open);
  assert.match(card.textContent, /自定义主题引擎/);
  await tick(t);
  assert.match(container.querySelector(".plugin-feedback")?.textContent ?? "", /安装列表加载失败/);
  assert.ok(card.open);
  assert.equal(window.location.hash, hash);
  assert.deepEqual(requests, ["plugins/registry", "plugins"]);
});

test("Bazaar only reads until confirmed, then clears the hash and installs without enabling", async (t) => {
  const requests: { path: string; method: string; body?: unknown }[] = [];
  let items: unknown[] = [];
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items, available: [], default_registry_url: source });
    requests.push({ path, method: options?.method ?? "GET", body: options?.body && JSON.parse(String(options.body)) });
    if (path === "plugins/registry") return Response.json([officialEntry]);
    assert.equal(path, "plugins/install");
    assert.equal(window.location.hash, "#plugins");
    items = [plugin];
    return Response.json(plugin);
  }, undefined, undefined, importHash);
  const card = container.querySelector<HTMLDialogElement>(".plugin-import");
  assert.ok(card?.open);
  assert.match(card.textContent, /插件导入确认.*示例插件.*1\.0\.0.*Bazaar author.*示例简介/);
  assert.match(card.textContent, /声明权限（预览）.*可读写此插件自己的本地数据/);
  assert.match(card.textContent, /HTTPS.*SHA-256.*安装后默认停用/);
  assert.equal(card.querySelector(".plugin-trust-fingerprint code")?.textContent, fingerprint);
  assert.deepEqual(requests, [{ path: "plugins/registry", method: "GET", body: undefined }]);
  await click(container, ".plugin-import .primary");
  assert.deepEqual(requests[1], { path: "plugins/install", method: "POST", body: {
    source: "official", plugin_id: id, sha256: fingerprint,
  } });
  assert.equal(window.location.hash, `#plugins/${id}`);
  assert.ok(!container.querySelector(".plugin-import"));
  assert.ok(container.querySelector('[data-neko-protected="plugin-trust-dialog"]'));
  await click(container, ".plugin-trust footer .pill");
  assert.equal(requests.length, 2);
  assert.equal(container.querySelector('[role="switch"]')?.getAttribute("aria-checked"), "false");
});

test("Bazaar links arriving in an open tab show newer-version status without a write action", async (t) => {
  const requests: string[] = [];
  const container = await render(t, async (path, options) => {
    assert.notEqual(options?.method, "POST");
    requests.push(path);
    if (path === "plugins") return Response.json({ items: [plugin], available: [] });
    return Response.json([{ ...officialEntry, installed: true, installed_version: "1.0.0", latest_version: "1.1.0", newer_version_available: true }]);
  });
  assert.ok(container.querySelector(".plugin-hub"));
  await act(async () => {
    window.history.replaceState(null, "", importHash);
    window.dispatchEvent(new window.Event("hashchange"));
  });
  assert.match(container.querySelector(".plugin-import [role=status]")?.textContent ?? "", /已安装版本：1\.0\.0。.*有更新版本/);
  assert.ok(!container.querySelector(".plugin-import .primary"));
  await click(container, '[data-view="插件"]');
  assert.equal(window.location.hash, importHash);
  assert.ok(container.querySelector(".plugin-import[open]"));
  await click(container, ".plugin-import footer .pill");
  assert.equal(window.location.hash, "#plugins");
  assert.ok(!container.querySelector(".plugin-import"));
  const link = container.querySelector<HTMLAnchorElement>(".plugin-bazaar-link");
  assert.equal(link?.textContent?.trim(), "逛喵喵当铺 ↗");
  assert.equal(link?.href, "https://browallia.github.io/plugins/");
  assert.equal(link?.target, "_blank");
  assert.equal(link?.rel, "noopener noreferrer");
    assert.deepEqual(requests, ["plugins", "plugins/registry"]);
});

for (const query of [
  null, "", `source=registry&id=${id}`, "source=official&id=../etc", "source=official&id=abc%0A",
  `source=official&id=${id}&kind=local`, `source=official&id=${id}&kind=archive`,
  `?source=official&id=${id}`, `source=official&id=${id}&url=https://example.org`, `source=official&id=${id}&id=another`,
]) {
  test(`Bazaar rejects invalid import query (${query ?? "missing"}) without a registry or install call`, async (t) => {
    const requests: string[] = [];
    const container = await render(t, async (path) => {
      requests.push(path);
      return Response.json({ items: [], available: [] });
    }, undefined, undefined, query === null ? "#plugins/import" : `#plugins/import?${query}`);
    assert.match(container.querySelector('.plugin-import [role="alert"]')?.textContent ?? "", /导入链接无效/);
    assert.ok(!container.querySelector(".plugin-import .primary"));
    assert.deepEqual(requests, ["plugins"]);
  });
}

test("Bazaar reports a missing official entry without offering installation", async (t) => {
  const requests: string[] = [];
  const container = await render(t, async path => {
    requests.push(path);
    return Response.json(path === "plugins" ? { items: [], available: [] } : []);
  }, undefined, undefined, importHash);
  assert.match(container.querySelector('.plugin-import [role="alert"]')?.textContent ?? "", /没有找到此插件/);
  assert.ok(!container.querySelector(".plugin-import .primary"));
  assert.deepEqual(requests, ["plugins/registry", "plugins"]);
});

test("Bazaar copy is localized and installation errors leave the consumed hash clear", async (t) => {
  await setLanguages({ ui_locale: "en", reply_language: "en" }, false);
  t.after(() => setLanguages({ ui_locale: "zh-CN", reply_language: "zh-CN" }, false));
  const requests: string[] = [];
  const { author, permissions, ...legacy } = officialEntry;
  const container = await render(t, async path => {
    if (path === "plugins") return Response.json({ items: [], available: [] });
    requests.push(path);
    if (path === "plugins/registry") return Response.json([legacy]);
    throw Error("internal detail");
  }, undefined, undefined, importHash);
  const card = container.querySelector(".plugin-import");
  assert.match(card?.textContent ?? "", /Confirm plugin import.*Author: Not provided.*No permission information provided by the registry.*Confirm installation/);
  await click(container, ".plugin-import .primary");
  assert.match(card?.querySelector('[role="alert"]')?.textContent ?? "", /Installation did not complete/);
  assert.equal(window.location.hash, "#plugins");
  assert.ok(card?.querySelector(".primary[disabled]"));
  await click(container, ".plugin-import footer .pill");
  assert.equal(container.querySelector(".plugin-bazaar-link")?.textContent?.trim(), "Browse Neko Bazaar ↗");
  assert.deepEqual(requests, ["plugins/registry", "plugins/install"]);
});

test("an unavailable official index keeps installed plugins visible and permits a local index", async (t) => {
  let selectedLocation = "";
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [plugin], available: [], default_registry_url: source });
    assert.equal(path, "plugins/registry");
    selectedLocation = JSON.parse(String(options?.body)).location;
    if (selectedLocation === source) throw Error("插件下载失败（HTTP 404）");
    return Response.json([entry]);
  });
  await tab(container, "插件市场");
  await submit(container);
  assert.match(container.querySelector('[role="alert"]')?.textContent ?? "", /暂时无法读取.*其他插件来源.*本机文件夹/);
  assert.ok(!container.querySelector(".plugin-select"));
  const select = container.querySelector("select");
  assert.ok(select);
  await act(async () => {
    select.value = "registry";
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  const input = container.querySelector("input");
  assert.ok(input);
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set?.call(input, "/tmp/registry.json");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await submit(container);
  assert.equal(selectedLocation, "/tmp/registry.json");
  assert.ok(!container.querySelector('[role="alert"]'));
  assert.match(container.querySelector(".plugin-market-item")?.textContent ?? "", /已安装/);
  await tab(container, "已安装 (1)");
  assert.ok(container.querySelector(".plugin-select"));
  assert.ok(!container.querySelector("form"));
});

test("plugin settings prefer manifest labels and keep unlabeled legacy values selectable", async (t) => {
  const item = {
    ...plugin,
    manifest: {
      ...plugin.manifest,
      id: "neko-plugin-bark",
      config_schema: {
        required: ["device_key"],
        properties: {
          device_key: { type: "string", title: "Device Key", description: "在 Bark 首页复制设备密钥。", "x-secret": true },
          default_level: { type: "string", title: "提醒级别", description: "active=亮屏提示", enum: ["active", "passive"],
            "x-enum-labels": { active: "即时提醒", passive: "  " }, "x-group": "通知样式", "x-collapsed": true },
          sound: { type: "string", enum: ["", "minuet"], "x-group": "通知样式" },
          subscribed_events: { type: "array", "x-group": "免打扰与触发规则", "x-collapsed": true,
            items: { enum: ["subtask.completed", "subtask.failed"],
              "x-enum-labels": { "subtask.completed": "任务完成时通知" } } },
          restart_count: { type: "integer", title: "重试次数", "x-group": "Advanced", default: 0 },
          notes: { type: "string", "x-group": "历史记录" },
          extra: { type: "string", "x-group": "进阶选项" },
        },
      },
    },
    config: { sound: "minuet", device_key_configured: true },
  };
  const patches: object[] = [];
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    assert.equal(path, "plugins/neko-plugin-bark/config");
    patches.push(JSON.parse(String(options?.body)));
    return Response.json(item);
  });
  await act(async () => container.querySelector<HTMLButtonElement>(".plugin-select")?.click());
  const form = container.querySelector(".plugin-config-page form");
  assert.ok(form);

  const secret = form.querySelector('input[type="password"]');
  assert.ok(secret);
  const secretField = secret.closest(".plugin-field");
  assert.match(secretField?.textContent ?? "", /Device Key必填.*在 Bark 首页复制设备密钥/);
  assert.equal(secretField?.querySelector("label + small + .plugin-secret-input input"), secret);
  assert.equal(secret.getAttribute("autocomplete"), "new-password");
  assert.ok(secret.hasAttribute("data-1p-ignore"));

  const groups = Array.from(form.querySelectorAll("details"));
  assert.deepEqual(groups.map((group) => group.querySelector("summary")?.textContent),
    ["通知样式", "免打扰与触发规则", "高级", "历史记录", "进阶选项"]);
  assert.ok(groups.every((group) => !group.open));
  await act(async () => groups[0].querySelector("summary")?.click());
  assert.equal(groups[0].open, true);
  const [level, sound] = groups[0].querySelectorAll("select");
  assert.deepEqual(Array.from(level.options, (option) => option.textContent), ["请选择", "即时提醒", "passive"]);
  assert.equal(level.selectedOptions[0].textContent, "请选择");
  assert.equal(groups[0].querySelector(".plugin-field-description")?.textContent, "active=亮屏提示");
  assert.equal(sound.selectedOptions[0].textContent, "minuet");
  assert.equal(sound.options[0].textContent, "关闭");
  assert.equal(sound.options[1].textContent, "minuet");
  await act(async () => {
    level.value = level.options[2].value;
    level.dispatchEvent(new window.Event("change", { bubbles: true }));
    sound.value = sound.options[0].value;
    sound.dispatchEvent(new window.Event("change", { bubbles: true }));
    groups[1].querySelector("summary")?.click();
  });
  assert.equal(groups[0].open, true);
  assert.equal(groups[1].open, true);
  const labels = groups[1].querySelectorAll("label");
  assert.deepEqual(Array.from(labels, (label) => label.textContent), ["任务完成时通知", "后台子任务失败"]);
  await act(async () => labels[0].querySelector("input")?.click());
  await act(async () => form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  assert.deepEqual(patches, [{ config: { default_level: "passive", sound: "", subscribed_events: ["subtask.completed"] }, clear_secrets: [] }]);
});

test("plugin details explain manifest capabilities and permission scopes in Chinese", async (t) => {
  const descriptions = {
    "network:outbound:*": "可向任意域名发起网络请求",
    "network:outbound:api.day.app": "可向 api.day.app 发起网络请求",
    "secrets:own": "可读取和管理此插件自己的密钥与令牌",
    "attention:publish": "可向主会话发布提醒和待确认事项",
    "runtime:invoke": "可使用已配置的 AI 模型执行任务",
    "runtime:repository": "可查看本机 Git 仓库的分支、提交和修改状态",
    "runtime:codex_history": "可查阅本机 Codex 会话历史和工作目录",
    "runtime:owner": "可在独立会话中派发任务、查看进度并接收结果",
    "storage:own": "可读写此插件自己的本地数据",
    "host:info": "可查看 Neko 的运行信息",
    "http:webhook": "可通过专用回调地址接收外部请求",
    "webhooks:ingress": "可通过专用回调地址接收外部请求",
    "events:subscribe:subtask.*": "可订阅事件「所有子任务事件」",
    "events:subscribe:echo.due": "可订阅事件「复盘(Echo)到期」",
    "events:publish:notes.*": "可向其他插件发送联动通知（范围：notes 的全部类型）",
    "events:publish:notes.batch_ready": "可向其他插件发送联动通知「笔记更新」",
    "events:subscribe:inbox.requested": "可订阅事件「收件请求」",
    "continuation:signal": "当关注的条件满足时，可通知 Neko 继续你事先安排的操作",
    "process:spawn:cloudflared": "可启动 cloudflared 程序",
  };
  const item = {
    ...plugin,
    manifest: {
      ...plugin.manifest,
      permissions: Object.keys(descriptions),
      event_labels: { "notes.batch_ready": "笔记更新", "inbox.requested": "收件请求" },
      capabilities: ["api", "attention", "channel", "hooks", "tools", "ui_slots", "webhooks", "service", "skills"],
    },
    status_panel: { badge: { label: "" }, phase: "reconnecting", checklist: [{ label: "连通性", status: "pending" }] },
  };
  const container = await render(t, async () => Response.json({ items: [item], available: [] }));
  await act(async () => container.querySelector<HTMLButtonElement>(".plugin-select")?.click());
  assert.ok(!container.querySelector(".plugin-status-panel"));
  assert.ok(!container.querySelector(".plugin-permissions"));
  await tab(container, "运行与诊断");
  assert.match(container.querySelector(".plugin-status-panel")?.textContent ?? "", /重连中.*待检查/);
  assert.equal(container.querySelector(".plugin-config-content")?.hasAttribute("hidden"), true);
  assert.ok(!container.querySelector(".plugin-permissions"));
  await tab(container, "权限与管理");
  const details = container.querySelector(".plugin-management");
  assert.ok(details);
  assert.match(details.textContent, /文件校验指纹/);
  assert.ok(!container.querySelector(".plugin-status-panel"));
  assert.deepEqual(Array.from(details.querySelectorAll(".plugin-capabilities li"), (li) => li.textContent),
    ["插件接口", "主会话提醒", "消息通道", "事件响应", "助手工具", "界面扩展", "接收外部回调", "后台服务", "内置 Skill"]);
  assert.deepEqual(Array.from(details.querySelectorAll(".plugin-permissions li"), li => li.textContent), Object.values(descriptions));
  for (const key of Object.keys(descriptions)) assert.equal(details.textContent.includes(key), false);
});

test("setup guide renders safe links, copies values and calls declared actions", async (t) => {
  const seen: string[] = [];
  const copied: string[] = [];
  const original = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { clipboard: { async writeText(value: string) {
      if (value === "manual copy") throw Error("denied");
      copied.push(value);
    } } },
  });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "navigator", original);
    else Reflect.deleteProperty(globalThis, "navigator");
  });
  const api = async (path: string, options?: RequestInit) => {
    if (options?.method === "POST") {
      seen.push(path);
      return Response.json({ ok: true, message: "连接正常", data: {
        copy_items: [{ label: "临时配置", value: "one-time" }],
      } });
    }
    return Response.json({ items: [{
      ...plugin, enabled: true, actions: { verify: "常规连接测试" },
      status_panel: { setup_guide: { title: "通用向导", collapsed_when_ready: true, steps: [{
        id: "verify", title: "验证连接", status: "done",
        actions: [{ id: "verify", label: "向导连接测试" }, { id: "undeclared", label: "未知动作" }],
        links: [
          { label: "文档", url: "https://example.org/docs" },
          { label: "非法协议", url: "javascript:alert(1)" },
          { label: "含凭证", url: "https://user:pass@example.org" },
          { label: "不加密", url: "http://example.org" },
        ],
        copy_items: [
          { label: "地址", value: "https://example.org" },
          { label: "代码", value: "manual copy", multiline: true, collapsed: true },
        ],
      }] } },
    }], available: [] });
  };
  const container = await render(t, api);
  await act(async () => container.querySelector<HTMLButtonElement>(".plugin-select")?.click());
  const guide = container.querySelector<HTMLDetailsElement>("details.plugin-guide");
  assert.ok(guide);
  assert.equal(guide.open, false);
  guide.open = true;
  assert.equal(guide.querySelectorAll("a").length, 1);
  assert.equal(guide.querySelector("a")?.href, "https://example.org/docs");
  const findButton = (label: string) =>
    [...guide.querySelectorAll("button")].find((button) => button.textContent === label);
  assert.equal(findButton("未知动作")?.disabled, true);
  await act(async () => guide.querySelector<HTMLButtonElement>('[aria-label="复制 地址"]')?.click());
  assert.deepEqual(copied, ["https://example.org"]);
  assert.match(guide.textContent ?? "", /已复制/);
  await act(async () => guide.querySelector<HTMLButtonElement>('[aria-label="复制 代码"]')?.click());
  assert.equal(guide.querySelector("details")?.open, true);
  assert.match(guide.textContent ?? "", /请手动复制/);
  await act(async () => findButton("向导连接测试")?.click());
  assert.deepEqual(seen, [`plugins/${id}/actions/verify`]);
  assert.ok(container.querySelector('[aria-label="复制 临时配置"]'));
});

test("copy cards keep identity across reordering and clear feedback when their value or mode changes", async (t) => {
  const { container, root } = mount(t);
  const original = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  let finishCopy: () => void;
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { clipboard: { async writeText(value: string) {
      if (value === "pending") await new Promise<void>((resolve) => { finishCopy = resolve; });
      if (value === "manual") throw Error("denied");
    } } },
  });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "navigator", original);
    else Reflect.deleteProperty(globalThis, "navigator");
  });
  const item = { id: "command", label: "命令", value: "manual", multiline: true, collapsed: true };
  const url = { label: "地址", value: "https://example.org" };
  async function mode(title: string, copy_items: Array<typeof item | typeof url>) {
    await act(async () => root.render(createElement(PluginSetupGuide, {
      guide: { title, steps: [{ id: "shared", title: "配置", copy_items }] },
    })));
  }
  async function click(label: string) {
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="复制 ' + label + '"]')?.click());
  }

  await mode("relay", [item, url]);
  await click("命令");
  const details = container.querySelector("details");
  assert.ok(details?.open);
  assert.match(container.textContent, /请手动复制/);
  await mode("relay", [url, item]);
  assert.equal(container.querySelector("details"), details);
  assert.match(details.closest(".plugin-copy-card")?.textContent ?? "", /请手动复制/);

  await mode("relay", [url, { ...item, value: "pending" }]);
  assert.equal(details.open, false);
  assert.ok(!container.querySelector('[role="status"]'));
  await click("命令");
  await mode("webdav", [url, { ...item, value: "pending" }]);
  await act(async () => finishCopy());
  assert.ok(!container.querySelector('[role="status"]'));
  await click("地址");
  assert.equal(container.querySelector('[role="status"]')?.textContent, "已复制");
  await act(async () => t.mock.timers.tick(1800));
  assert.ok(!container.querySelector('[role="status"]'));
});

test("draft mode switches fields, actions and the tutorial together before save", async (t) => {
  const requested: string[] = [];
  const item = {
    ...plugin,
    enabled: true, missing: ["send_url"],
    manifest: {
      ...plugin.manifest,
      config_schema: {
        properties: {
          mode: { type: "string", enum: ["send", "pull"], default: "send", "x-widget": "segmented" },
          send_url: { type: "string", title: "推送地址", "x-visible-when": { mode: ["send"] } },
          pull_url: { type: "string", title: "拉取地址",
            "x-visible-when": { mode: ["pull"] }, "x-required-when": { mode: ["pull"] } },
          interval: { type: "integer", title: "间隔", "x-tier": "advanced" },
        },
      },
      ui_slots: [{ actions: [
        { id: "send", "x-visible-when": { mode: ["send"] } },
        { id: "pull", "x-visible-when": { mode: ["pull"] } },
        { id: "inspect", tier: "secondary" },
      ] }],
    },
    config: {},
    actions: { send: "发送", pull: "拉取", inspect: "检查" },
    has_docs: true,
    docs_meta: {
      title: "使用教程", entry: "docs/index.md",
      topics: [{ id: "pull", title: "拉取教程", path: "docs/pull.md", match_config: { mode: ["pull"] } }],
    },
  };

  const container = await render(t, async (path) => {
    requested.push(path);
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    return Response.json({
      path: "docs/pull.md", title: "拉取教程", base_dir: "docs", quick_links: [], content: "# 拉取说明",
    });
  });
  const matchMedia = window.matchMedia.bind(window);
  const companionMedia = new window.EventTarget();
  const width = { value: 1160 };
  Object.defineProperty(companionMedia, "matches", { get: () => width.value >= 1160 });
  t.mock.method(window, "matchMedia", (query: string) =>
    query === "(min-width: 1160px)" ? companionMedia : matchMedia(query));
  await click(container, ".plugin-hub-tutorial");
  const companion = container.querySelector("dialog.plugin-docs-companion");
  assert.ok(companion?.open);
  assert.equal(companion.getAttribute("role"), "complementary");
  assert.ok(!container.querySelector(".plugin-hub"));
  assert.match(container.querySelector(".plugin-config")?.textContent ?? "", /推送地址/);
  assert.deepEqual([...container.querySelectorAll('[role="tab"]')].map((item) => item.textContent), ["配置", "权限与管理"]);
  assert.equal(container.querySelector(".plugin-advanced")?.hasAttribute("open"), false);
  const [_, pull] = container.querySelectorAll(".plugin-segmented input");
  await act(async () => pull.click());
  assert.match(container.querySelector(".plugin-config")?.textContent ?? "", /拉取地址必填/);
  assert.doesNotMatch(container.querySelector(".plugin-config")?.textContent ?? "", /推送地址/);
  const buttons = () => [...container.querySelectorAll<HTMLButtonElement>(".plugin-save-bar .plugin-actions button, .plugin-advanced .plugin-actions button")];
  assert.deepEqual(buttons().map((button) => button.textContent?.trim()), ["检查", "拉取", "保存配置"]);
  await act(async () => buttons()[1].click());
  assert.match(container.querySelector('[role="alert"]')?.textContent ?? "", /请先保存配置/);
  assert.equal(container.querySelector(".plugin-docs-companion [aria-current=page]")?.textContent, "拉取教程");
  const address = container.querySelector<HTMLInputElement>('.plugin-config input[type="text"]');
  assert.ok(address);
  await inputText(address, "https://example.org/draft");
  await click(container, ".plugin-doc-topics button:first-child");
  const article = container.querySelector(".subtask-report-content");
  assert.ok(article);
  article.scrollTop = 42;
  await act(async () => {
    width.value = 390;
    window.happyDOM.setViewport({ width: 390 });
    companionMedia.dispatchEvent(new window.Event("change"));
  });
  assert.ok(!container.querySelector(".plugin-docs-companion"));
  const dialog = container.querySelector("dialog.modal-sheet.plugin-docs-drawer");
  assert.ok(dialog?.open);
  assert.equal(dialog, companion);
  assert.equal(dialog.querySelector(".subtask-report-content"), article);
  assert.equal(article.scrollTop, 42);
  assert.equal(dialog.querySelector("[aria-current=page]")?.textContent, "概览");
  assert.match(dialog.querySelector(".plugin-doc-topics button:last-child")?.textContent ?? "", /返回上一篇/);
  await act(async () => {
    width.value = 1160;
    window.happyDOM.setViewport({ width: 1160 });
    companionMedia.dispatchEvent(new window.Event("change"));
  });
  assert.equal(container.querySelector(".plugin-docs-companion .subtask-report-content"), article);
  assert.equal(article.scrollTop, 42);
  await click(container, ".plugin-doc-topics button:last-child");
  assert.equal(dialog.querySelector("h1")?.textContent, "拉取说明");
  await click(container, 'dialog [aria-label="关闭图文配置教程"]');
  assert.ok(!container.querySelector("dialog"));
  assert.equal(window.document.activeElement, container.querySelector(".plugin-tutorial"));
  const body = container.querySelector(".plugin-config-body");
  const save = container.querySelector<HTMLButtonElement>(".plugin-save-bar button[type=submit]");
  assert.ok(body?.contains(address));
  assert.ok(save && body.nextElementSibling?.contains(save));
  assert.equal(save.form, address.form);
  assert.equal(address.value, "https://example.org/draft");
  assert.deepEqual(requested, ["plugins", `plugins/${id}/docs?path=docs%2Findex.md`,
    `plugins/${id}/docs?path=docs%2Fpull.md`, `plugins/${id}/docs?path=docs%2Findex.md`,
    `plugins/${id}/docs?path=docs%2Fpull.md`]);
});

test("closing the tutorial restores focus without scrolling the configuration", async (t) => {
  const item = { ...plugin, has_docs: true, docs_meta: { title: "使用教程", entry: "README.md" } };
  const container = await render(t, async (path) => Response.json(path === "plugins"
    ? { items: [item], available: [] }
    : { path: "README.md", title: "使用教程", content: "# 使用教程", base_dir: "", quick_links: [] }));
  await click(container, ".plugin-select");
  const tutorial = container.querySelector<HTMLButtonElement>(".plugin-tutorial");
  assert.ok(tutorial);
  const focus = t.mock.method(tutorial, "focus");

  for (let i = 0; i < 2; i++) {
    await click(container, ".plugin-tutorial");
    assert.equal(tutorial.getAttribute("aria-expanded"), "true");
    assert.equal(container.querySelector("dialog.plugin-docs-drawer")?.hasAttribute("open"), true);
    focus.mock.resetCalls();
    await click(container, 'dialog [aria-label="关闭图文配置教程"]');
    assert.equal(tutorial.getAttribute("aria-expanded"), "false");
    assert.equal(window.document.activeElement, tutorial);
    assert.deepEqual(focus.mock.calls.map(({ arguments: args }) => args), [[{ preventScroll: true }]]);
  }
});

test("pointer dismissal does not force tutorial focus, while keyboard dismissal restores it", async (t) => {
  const item = { ...plugin, has_docs: true, docs_meta: { title: "使用教程", entry: "README.md" } };
  const container = await render(t, async (path) => Response.json(path === "plugins"
    ? { items: [item], available: [] }
    : { path: "README.md", title: "使用教程", content: "# 使用教程", base_dir: "", quick_links: [] }));
  await click(container, ".plugin-select");
  const tutorial = container.querySelector<HTMLButtonElement>(".plugin-tutorial");
  assert.ok(tutorial);
  const focus = t.mock.method(tutorial, "focus");
  const pointerOpen = async () => act(async () => {
    tutorial.dispatchEvent(new window.MouseEvent("click", { bubbles: true, detail: 1 }));
  });

  await pointerOpen();
  assert.equal(focus.mock.callCount(), 0);
  let close = container.querySelector<HTMLButtonElement>('dialog [aria-label="关闭图文配置教程"]');
  assert.ok(close);
  await act(async () => {
    close.dispatchEvent(new window.PointerEvent("pointerdown", { bubbles: true, isPrimary: true, button: 0 }));
    close.dispatchEvent(new window.MouseEvent("click", { bubbles: true, detail: 1 }));
  });
  assert.equal(container.querySelector("dialog"), null);
  assert.equal(focus.mock.callCount(), 0);

  await pointerOpen();
  close = container.querySelector<HTMLButtonElement>('dialog [aria-label="关闭图文配置教程"]');
  assert.ok(close);
  await act(async () => {
    close.dispatchEvent(new window.KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    close.click();
  });
  assert.equal(container.querySelector("dialog"), null);
  assert.deepEqual(focus.mock.calls.map(({ arguments: args }) => args), [[{ preventScroll: true }]]);
});

test("tutorial responds to native cancel, companion Escape and a drawer backdrop click", async (t) => {
  const matchMedia = window.matchMedia.bind(window);
  const companionMedia = new window.EventTarget();
  let wide = false;
  Object.defineProperty(companionMedia, "matches", { get: () => wide });
  t.mock.method(window, "matchMedia", (query: string) =>
    query === "(min-width: 1160px)" ? companionMedia : matchMedia(query));
  const item = { ...plugin, has_docs: true, docs_meta: { title: "使用教程", entry: "README.md" } };
  const container = await render(t, async (path) => Response.json(path === "plugins"
    ? { items: [item], available: [] }
    : { path: "README.md", title: "使用教程", content: "# 使用教程", base_dir: "", quick_links: [] }));
  await click(container, ".plugin-select");

  const open = async () => {
    await click(container, ".plugin-tutorial");
    const dialog = container.querySelector("dialog");
    assert.ok(dialog?.open);
    return dialog;
  };
  let dialog = await open();
  await act(async () => dialog.dispatchEvent(new window.Event("cancel", { cancelable: true })));
  assert.equal(container.querySelector("dialog"), null);

  dialog = await open();
  await act(async () => {
    for (const type of ["pointerdown", "pointerup"]) {
      dialog.dispatchEvent(new window.PointerEvent(type, { bubbles: true, isPrimary: true, clientX: -1 }));
    }
    dialog.click();
  });
  assert.equal(container.querySelector("dialog"), null);

  await act(async () => {
    wide = true;
    companionMedia.dispatchEvent(new window.Event("change"));
  });
  dialog = await open();
  assert.equal(dialog.getAttribute("role"), "complementary");
  const close = dialog.querySelector(".dialog-close");
  assert.ok(close);
  await act(async () => close.dispatchEvent(new window.KeyboardEvent("keydown", {
    key: "Escape", bubbles: true, cancelable: true,
  })));
  assert.equal(container.querySelector("dialog"), null);
});

test("dirty navigation protects hash, top return, sidebar and draft across SSE reloads", async (t) => {
  let listener: ((event: AppEvent) => void) | undefined;
  const guard: NavigationGuard = { current: null };
  let item = {
    ...plugin,
    status: "needs_config",
    manifest: { ...plugin.manifest, config_schema: { properties: { address: { type: "string" } } } },
    config: { address: "saved" },
  };
  const confirmations: string[] = [];
  let approve = false;
  t.mock.method(window, "confirm", (message: string) => { confirmations.push(message); return approve; });
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    assert.equal(path, `plugins/${id}/config`);
    const { config } = JSON.parse(String(options?.body));
    item = { ...item, config };
    return Response.json(item);
  }, (fn) => { listener = fn; return () => { listener = undefined; }; }, guard);
  assert.equal(window.location.hash, "#plugins");
  await click(container, ".plugin-select");
  assert.equal(window.location.hash, `#plugins/${id}`);
  const input = container.querySelector<HTMLInputElement>(".plugin-config input");
  assert.ok(input);
  await inputText(input, "typing");
  item = { ...item, config: { address: "updated remotely" } };
  listener?.({ type: "plugins" });
  await tick(t);
  assert.equal(input.value, "typing");
  assert.match(container.querySelector(".plugin-save-bar")?.textContent ?? "", /有未保存的更改/);
  await tab(container, "权限与管理");
  await tab(container, "配置");
  assert.equal(input.value, "typing");
  await click(container, ".plugin-back");
  await click(container, '[data-view="主会话"]');
  await click(container, '[data-view="插件"]');
  function simulateHashChange(hash: string) {
    window.history.replaceState(null, "", hash);
    window.dispatchEvent(new window.Event("hashchange"));
  }
  await act(async () => simulateHashChange("#plugins"));
  assert.equal(window.location.hash, `#plugins/${id}`);
  assert.equal(input.value, "typing");
  assert.equal(confirmations.length, 4);

  await click(container, ".plugin-save-bar .primary");
  assert.equal(item.config.address, "typing");
  assert.ok(!container.querySelector(".plugin-unsaved"));
  await click(container, '[data-view="插件"]');
  assert.equal(window.location.hash, "#plugins");
  assert.ok(container.querySelector(".plugin-hub"));

  await act(async () => simulateHashChange(`#plugins/${id}`));
  const reopened = container.querySelector<HTMLInputElement>(".plugin-config input");
  assert.ok(reopened);
  await inputText(reopened, "discard");
  approve = true;
  await click(container, ".plugin-back");
  assert.ok(container.querySelector(".plugin-hub"));

  await click(container, ".plugin-select");
  const current = container.querySelector<HTMLInputElement>(".plugin-config input");
  assert.ok(current);
  await inputText(current, "reset me");
  await click(container, ".plugin-save-state button");
  assert.equal(container.querySelector<HTMLInputElement>(".plugin-config input")?.value, "typing");
  assert.ok(!container.querySelector(".plugin-unsaved"));
  await click(container, '[data-view="主会话"]');
  assert.equal(window.location.hash, "");
});

test("tutorial images allow only local raster assets and revoke their Blob URLs on navigation", async (t) => {
  const created: string[] = [];
  const revoked: string[] = [];
  const assetRequests: string[] = [];
  t.mock.method(URL, "createObjectURL", (blob: Blob) => {
    assert.equal(blob.type, "image/png");
    const url = "blob:" + created.length;
    created.push(url);
    return url;
  });
  t.mock.method(URL, "revokeObjectURL", (url: string) => { revoked.push(url); });

  const item = { ...plugin, has_docs: true, docs_meta: {
    title: "使用教程", entry: "docs/index.md", topics: [{ id: "settings", title: "设置", path: "docs/settings.md" }],
  } };
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    if (path.includes("/assets/")) {
      assetRequests.push(path);
      assert.equal(options?.redirect, "error");
      return new Response(new Blob(["image"], { type: path.endsWith("fake.png") ? "image/svg+xml" : "image/png" }));
    }
    const overview = path.includes("index.md");
    return Response.json({ title: "教程", base_dir: "docs", quick_links: [],
      content: overview ? [
        "![本地](safe.png)", "![外部](https://example.org/image.png)", "![矢量](local.svg)", "![格式无效](fake.png)",
        "![空格](assets/screen%20one.png)", "![中文](assets/中文.png)",
        "![已编码](assets/%E8%AE%BE%E7%BD%AE.png)", "![百分号](assets/100%25.png)",
        "![分隔符](assets%2Fsafe.png)", "![绝对路径](%2Fdocs/assets/safe.png)",
        "![父目录](assets/%2e%2e/safe.png)", "![重复编码](assets/%252e%252e/safe.png)",
        "![反斜杠](assets%5Csafe.png)",
      ].join("\n\n") : "另一章节" });
  });
  await click(container, ".plugin-hub-tutorial");
  assert.deepEqual(assetRequests.sort(), [
    ...["%E8%AE%BE%E7%BD%AE.png", "%E4%B8%AD%E6%96%87.png", "100%25.png", "screen%20one.png"]
      .sort().map((name) => `plugins/${id}/docs/assets/docs/assets/${name}`),
    `plugins/${id}/docs/assets/docs/fake.png`, `plugins/${id}/docs/assets/docs/safe.png`,
  ]);
  await act(async () => { await t.waitFor(() => created.length === 5); });
  assert.equal(container.querySelectorAll(".plugin-docs-drawer img").length, 5);
  assert.equal(container.querySelector(".plugin-docs-drawer img")?.getAttribute("src"), "blob:0");

  await click(container, ".plugin-doc-topics button:nth-child(2)");
  assert.deepEqual(revoked, created);
  await click(container, ".plugin-doc-topics button:first-child");
  await act(async () => { await t.waitFor(() => created.length === 10); });
  await click(container, 'dialog [aria-label="关闭图文配置教程"]');
  assert.equal(created.length, 10);
  assert.deepEqual(revoked, created);
});

test("an action locks the switch immediately and ignores late results after switching targets", async (t) => {
  const item = { ...plugin, enabled: true, requires_trust: false, actions: { verify: "检查插件" } };
  const other = { ...item, manifest: { ...item.manifest, id: "other", name: "另一个插件" } };
  let items = [item, other];
  let notify: ((event: AppEvent) => void) | undefined;
  const requests: { path: string; signal?: AbortSignal | null; resolve: (response: Response) => void }[] = [];
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items, available: [] });
    return new Promise((resolve) => requests.push({ path, signal: options?.signal, resolve }));
  }, (fn) => { notify = fn; return () => { notify = undefined; }; });

  await click(container, ".plugin-select");
  const action = container.querySelector<HTMLButtonElement>(".plugin-save-bar .plugin-actions button");
  const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]');
  assert.ok(action && toggle);
  await act(async () => {
    action.click();
    toggle.click();
  });
  assert.equal(toggle.disabled, true);
  await act(async () => toggle.click());
  assert.deepEqual(requests.map(({ path }) => path), [`plugins/${id}/actions/verify`]);

  // Simulate a fetch that already returned and whose JSON decoding finishes after the view changes.
  let finishBody: (value: object) => void = () => assert.fail("JSON decoding did not start");
  await act(async () => {
    const response = new Response();
    response.json = () => new Promise((resolve) => { finishBody = resolve; });
    requests[0].resolve(response);
  });
  items = [other];
  notify?.({ type: "plugins" });
  await tick(t);
  assert.equal(requests[0].signal?.aborted, true);
  assert.ok(container.querySelector(".plugin-hub"));
  await click(container, ".plugin-select");
  await click(container, ".plugin-save-bar .plugin-actions button");
  assert.equal(requests[1].path, "plugins/other/actions/verify");
  await act(async () => finishBody({
    message: "过期结果", data: { copy_items: [{ label: "旧结果", value: "old" }] },
  }));
  assert.doesNotMatch(container.textContent, /过期结果|旧结果/);
  assert.equal(container.querySelector<HTMLButtonElement>('[role="switch"]')?.disabled, true);
  await act(async () => requests[1].resolve(Response.json({ message: "当前结果" })));
  assert.match(container.textContent, /当前结果/);
  assert.equal(container.querySelector<HTMLButtonElement>('[role="switch"]')?.disabled, false);
});

test("unmount aborts a plugin mutation before a late response can write the shared catalog", async (t) => {
  let finish: ((response: Response) => void) | undefined;
  let signal: AbortSignal | null | undefined;
  const item = { ...plugin, enabled: true, requires_trust: false };
  const api = async (path: string, options?: RequestInit) => {
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    assert.equal(path, `plugins/${id}/disable`);
    signal = options?.signal;
    return new Promise<Response>((resolve) => { finish = resolve; });
  };
  const subscribeEvents = () => () => {};
  function TestView() {
    const [show, setShow] = useState(true);
    const directory = usePluginCatalog(true, api, subscribeEvents);
    const navigationGuard = useRef<NavigationGuard["current"]>(null);
    return createElement("div", null,
      createElement("button", { id: "unmount-view", onClick: () => setShow(false) }),
      createElement("output", null, String(directory.catalog?.items[0].enabled)),
      show && createElement(PluginsView, { api, directory, navigationGuard, writeHash() {} }));
  }
  const { container, root } = mount(t);
  await act(async () => root.render(createElement(TestView)));
  await tick(t);
  await click(container, '[role="switch"]');
  assert.ok(signal);
  await click(container, "#unmount-view");
  assert.equal(signal.aborted, true);
  await act(async () => finish?.(Response.json({ ...item, enabled: false })));
  assert.equal(container.querySelector("output")?.textContent, "true");
});

test("empty or restored credentials are clean and saving clears the blocked action hint", async (t) => {
  const item = {
    ...plugin, enabled: true, actions: { verify: "检查插件" },
    config: { token_configured: true, address: "initial" },
    manifest: { ...plugin.manifest, config_schema: { properties: {
      token: { type: "string", "x-secret": true },
      address: { type: "string" },
    } } },
  };
  let saved: unknown;
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [item], available: [] });
    assert.equal(path, `plugins/${id}/config`);
    saved = JSON.parse(String(options?.body));
    return Response.json({ ...item, config: { token_configured: false, address: "updated" } });
  });
  await click(container, ".plugin-select");
  const credential = container.querySelector<HTMLInputElement>('input[type="password"]');
  const address = container.querySelector<HTMLInputElement>('.plugin-config input[type="text"]');
  assert.ok(credential && address);
  const blockAction = async () => {
    await click(container, '.plugin-save-bar .plugin-actions button[type="button"]');
    assert.match(container.textContent, /请先保存配置/);
  };
  const assertClean = () => {
    assert.ok(!container.querySelector(".plugin-unsaved"));
    assert.doesNotMatch(container.textContent, /请先保存配置/);
    assert.equal(container.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled, true);
  };
  await inputText(credential, "draft credential");
  await blockAction();
  await inputText(credential, "");
  assertClean();

  await click(container, ".plugin-secret-input button");
  await blockAction();
  await click(container, ".plugin-secret-input button");
  assertClean();
  assert.equal(saved, undefined);

  await inputText(address, "edited then restored");
  await blockAction();
  await inputText(address, "initial");
  assertClean();

  await inputText(address, "updated");
  await click(container, ".plugin-secret-input button");
  await blockAction();
  await click(container, 'button[type="submit"]');
  assert.deepEqual(saved, { config: { address: "updated" }, clear_secrets: ["token"] });
  assertClean();
  assert.match(container.textContent, /配置已保存/);
});

test("free-text arrays sync clean fields from SSE and keep raw text for edited fields", async (t) => {
  let notify: ((event: AppEvent) => void) | undefined;
  let config = { clean: ["initial"], edited: ["initial"] };
  const item = {
    ...plugin,
    manifest: { ...plugin.manifest, config_schema: { properties: {
      clean: { type: "array" }, edited: { type: "array" },
    } } },
  };
  const container = await render(t, async (path, options) => {
    if (path === "plugins") return Response.json({ items: [{ ...item, config }], available: [] });
    assert.equal(path, `plugins/${id}/config`);
    assert.deepEqual(JSON.parse(String(options?.body)), { config: { edited: ["typed", "second"] }, clear_secrets: [] });
    config = { ...config, edited: ["typed", "second"] };
    return Response.json({ ...item, config });
  }, (fn) => { notify = fn; return () => { notify = undefined; }; });
  await click(container, ".plugin-select");
  const [clean, edited] = container.querySelectorAll<HTMLTextAreaElement>("textarea");
  await inputText(edited, "initial\n");
  assert.equal(edited.value, "initial\n");
  assert.ok(!container.querySelector(".plugin-unsaved"));
  await inputText(edited, "typed\n\nsecond\n");
  config = { clean: ["remote", "second"], edited: ["remote version"] };
  notify?.({ type: "plugins" });
  await tick(t);
  assert.equal(clean.value, "remote\nsecond");
  assert.equal(edited.value, "typed\n\nsecond\n");
  await click(container, 'button[type="submit"]');
  const [, saved] = container.querySelectorAll<HTMLTextAreaElement>("textarea");
  assert.equal(saved.value, "typed\nsecond");
  assert.ok(!container.querySelector(".plugin-unsaved"));
  await inputText(saved, "discard\n");
  await click(container, ".plugin-save-state button");
  assert.equal(container.querySelectorAll("textarea")[1].value, "typed\nsecond");
});

test("repeated cancelled browser traversal preserves history and back and forward restore views", async (t) => {
  const item = { ...plugin, manifest: { ...plugin.manifest, config_schema: {
    properties: { address: { type: "string" } },
  } }, config: { address: "initial" } };
  let approve = false;
  const confirm = t.mock.method(window, "confirm", () => approve);
  const container = await render(t, async () => Response.json({ items: [item], available: [] }),
    undefined, undefined, "");
  await click(container, '[data-view="历史"]');
  await click(container, '[data-view="插件"]');
  await click(container, ".plugin-select");
  const configHash = `#plugins/${id}`;
  const input = container.querySelector<HTMLInputElement>(".plugin-config input");
  assert.ok(input);
  await inputText(input, "unsaved");
  const length = window.history.length;
  async function traverse(delta: number) {
    await act(async () => {
      window.history.go(delta);
      await window.happyDOM.whenAsyncComplete();
    });
  }
  for (let attempt = 0; attempt < 3; attempt++) {
    await traverse(-1);
    assert.equal(window.history.length, length);
    assert.equal(window.location.hash, configHash);
    assert.equal(input.value, "unsaved");
  }
  assert.equal(confirm.mock.callCount(), 3);
  approve = true;
  await traverse(-1);
  assert.equal(window.location.hash, "#plugins");
  assert.ok(container.querySelector(".plugin-hub"));
  await traverse(-1);
  assert.equal(window.location.hash, "");
  assert.ok(container.querySelector('[data-active-view="历史"]'));
  await traverse(1);
  assert.ok(container.querySelector(".plugin-hub"));
  await traverse(1);
  assert.equal(window.location.hash, configHash);
  assert.equal(container.querySelector<HTMLInputElement>(".plugin-config input")?.value, "initial");
  await click(container, '[data-view="主会话"]');
  assert.ok(container.querySelector('[data-active-view="主会话"]'));
  await traverse(-1);
  assert.equal(window.location.hash, configHash);
  assert.ok(container.querySelector(".plugin-config-page"));
  await traverse(1);
  assert.equal(window.location.hash, "");
  assert.ok(container.querySelector('[data-active-view="主会话"]'));
});

test("a theme market entry can show function plugins even with an empty installed catalog", async (t) => {
  const subscribeEvents = () => () => {};
  const api = async (path: string) => Response.json(path === "plugins"
    ? { items: [], available: [], default_registry_url: source }
    : [entry, { ...entry, id: "neko-theme", name: "外观主题示例", runtime_type: "static_theme" }]);
  const hubNavigation = { themeTab: "market" } as const;
  function TestView() {
    const directory = usePluginCatalog(true, api, subscribeEvents);
    const navigationGuard = useRef<NavigationGuard["current"]>(null);
    return createElement(PluginsView, { api, directory, navigationGuard, hubNavigation, writeHash() {} });
  }
  const { container, root } = mount(t);
  await act(async () => root.render(createElement(TestView)));
  await tick(t);
  await submit(container);
  assert.equal(container.querySelectorAll(".plugin-market-item").length, 1);
  assert.match(container.querySelector(".plugin-market-item")?.textContent ?? "", /外观主题示例/);
  await click(container, '[aria-label="插件市场筛选"] button:first-child');
  assert.equal(container.querySelectorAll(".plugin-market-item").length, 2);
  assert.match(container.querySelector('[aria-label="可安装插件"]')?.textContent ?? "", /示例插件/);
  await tab(container, "已安装 (0)");
  assert.match(container.textContent, /还没有安装插件/);
  await tab(container, "插件市场");
  await submit(container);
  assert.equal(container.querySelectorAll(".plugin-market-item").length, 2);
});
