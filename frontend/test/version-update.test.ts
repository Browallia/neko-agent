import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import type { SubscribeEvents } from "../src/hooks/use-events.ts";
import { useVersionUpdate } from "../src/hooks/use-version-update.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "./modal-dialog" ? specifier + ".tsx" : specifier, context);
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
const { SidebarVersionButton, VersionDialog, VersionNotice, VersionPanel } =
  await import("../src/components/update-banner.tsx");
loader.deregister();

const dismissedKey = "neko_dismissed_update_version";

function mount(t: TestContext, settings: { latest?: string; canApply?: boolean } = {}) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  let listener: Parameters<SubscribeEvents>[0] | undefined;
  const subscribe: SubscribeEvents = (callback) => {
    assert.equal(listener, undefined, "only one version subscription");
    listener = callback;
    return () => { listener = undefined; };
  };
  const info = {
    current_version: "0.9.0",
    latest_version: settings.latest,
    update_available: Boolean(settings.latest),
    can_check: true,
    can_apply: settings.canApply ?? true,
    deploy_mode: "git",
    pending_update: {} as { status?: string; target_version?: string; error?: string },
    last_error: null,
  };
  const requests: string[] = [];
  const signals: AbortSignal[] = [];
  const manual: boolean[] = [];
  const onManualUpdate = (active: boolean) => manual.push(active);
  let read = async () => Response.json(info);
  let check = async () => Response.json(info);
  let apply: () => Promise<Response> = async () => {
    info.pending_update = { status: "downloading", target_version: info.latest_version };
    return Response.json(info.pending_update);
  };
  const api = async (path: string, options?: RequestInit) => {
    requests.push((options?.method || "GET") + " " + path);
    assert.ok(options?.signal);
    signals.push(options.signal);
    if (path === "system/update/apply") return apply();
    if (path === "system/update/check") return check();
    return read();
  };
  let refreshes = 0;
  function App({ build, settingsOpen, enabled }: { build: string; settingsOpen: boolean; enabled: boolean }) {
    const update = useVersionUpdate(enabled, api, subscribe, onManualUpdate);
    const [open, setOpen] = useState(false);
    const onOpen = () => setOpen(true);
    const onRefresh = () => { refreshes++; };
    return createElement("div", {},
      createElement(SidebarVersionButton, { update, onOpen }),
      !open && createElement(VersionNotice, { build, onRefresh, update, onOpen }),
      createElement(VersionDialog, { open, onDismiss: () => setOpen(false), build, onRefresh, update }),
      settingsOpen && createElement("div", { className: "settings-version" }, createElement(VersionPanel, { update })),
    );
  }
  t.after(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.clear();
  });
  return {
    container, info, requests, signals, manual,
    subscribed: () => Boolean(listener),
    setApply: (handler: typeof apply) => { apply = handler; },
    setRead: (handler: typeof read) => { read = handler; },
    setCheck: (handler: typeof check) => { check = handler; },
    publish: (type: "sync" | "update_status" = "update_status") => act(async () => listener?.({ type })),
    render: (build = "", settingsOpen = false, enabled = true) => act(async () => {
      root.render(createElement(App, { build, settingsOpen, enabled }));
    }),
    click: (label: string, selector = "", times = 1) => act(async () => {
      const surface = selector ? container.querySelector(selector) : container;
      assert.ok(surface, selector);
      const button = [...surface.querySelectorAll("button")].find((item) =>
        item.getAttribute("aria-label") === label || item.textContent === label,
      );
      assert.ok(button, label);
      assert.equal(button.disabled, false, label);
      for (let count = 0; count < times; count++) button.click();
    }),
    refreshes: () => refreshes,
  };
}

test("the sidebar shows the API version and opens a check using shared state", async (t) => {
  const app = mount(t);
  await app.render("", true);
  const version = app.container.querySelector(".sidebar-version")!;
  assert.equal(version.querySelector(".sidebar-version-number")!.textContent, "v0.9.0");
  assert.equal(version.getAttribute("data-update"), "false");
  assert.deepEqual(app.requests, ["GET version"]);
  await app.click("v0.9.0 · 检查更新");
  assert.match(app.container.querySelector("dialog[open]")!.textContent, /已是最新版本/);
  assert.deepEqual(app.requests, ["GET version", "POST system/update/check"]);
});

test("ignore persists for the target version, while a sidebar check still offers it", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  await app.render();
  const notice = () => app.container.querySelector(".release-notice");
  assert.match(notice()!.textContent, /发现新版本 v0.9.2/);
  await app.click("忽略", ".release-notice");
  assert.equal(notice(), null);
  assert.equal(window.localStorage.getItem(dismissedKey), "0.9.2");
  await app.publish("sync");
  assert.equal(notice(), null);
  await app.click("v0.9.0 · 有新版本");
  assert.match(app.container.querySelector("dialog[open]")!.textContent, /可更新到 v0.9.2.*一键平滑更新/);
  assert.deepEqual(app.requests, ["GET version", "GET version"]);
  await app.click("关闭", "dialog[open]");
  app.info.latest_version = "0.9.3";
  await app.publish();
  assert.match(notice()!.textContent, /发现新版本 v0.9.3/);
});

test("remembered dismissals are loaded when the app mounts again", async (t) => {
  window.localStorage.setItem(dismissedKey, "0.9.2");
  const app = mount(t, { latest: "0.9.2" });
  await app.render();
  assert.equal(app.container.querySelector(".release-notice"), null);
});

test("banner update shows progress and the backend failure after an SSE status change", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  await app.render();
  await app.click("更新", ".release-notice");
  const notice = app.container.querySelector(".release-notice")!;
  assert.ok(app.requests.includes("POST system/update/apply"));
  assert.match(notice.querySelector('[role="status"]')!.textContent, /正在校验更新包和准备依赖/);
  assert.equal(notice.querySelector<HTMLButtonElement>("button.update-primary")!.disabled, true);

  app.info.pending_update = { status: "failed", target_version: "0.9.2", error: "无法创建 Python 虚拟环境" };
  await app.publish();
  assert.match(notice.querySelector('[role="status"]')!.textContent, /更新失败/);
  assert.equal(notice.querySelector('[role="alert"]')!.textContent, "无法创建 Python 虚拟环境");
  assert.deepEqual(app.manual, [true, false]);

  app.setApply(async () => { throw new Error("最近一次版本检查失败，请重新检查"); });
  await app.click("更新", ".release-notice");
  assert.equal(notice.querySelector('[role="alert"]')!.textContent, "最近一次版本检查失败，请重新检查");
});

test("read-only installations show the CLI command without posting an apply request", async (t) => {
  const app = mount(t, { latest: "0.9.2", canApply: false });
  await app.render();
  await app.click("查看详情", ".release-notice");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.equal(dialog.querySelector("code")?.textContent, "python -m backend.ops.updater apply");
  assert.deepEqual(app.requests, ["GET version"]);
});

test("rapid checks post once and coalesce SSE events into a fresh read in finally", async (t) => {
  const app = mount(t);
  const check = Promise.withResolvers<Response>();
  app.setCheck(() => check.promise);
  await app.render("", true);
  await app.click("检查更新", ".settings-version", 2);
  await app.publish();
  await app.publish("sync");
  assert.deepEqual(app.requests, ["GET version", "POST system/update/check"]);

  await act(async () => {
    check.resolve(Response.json(app.info));
    app.info.latest_version = "0.9.2";
    app.info.update_available = true;
  });
  assert.deepEqual(app.requests, ["GET version", "POST system/update/check", "GET version"]);
  assert.match(app.container.querySelector(".release-notice")!.textContent, /v0.9.2/);
});

test("rapid apply clicks post once and pull the latest SSE state after the action", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  const apply = Promise.withResolvers<Response>();
  app.setApply(() => apply.promise);
  await app.render();
  await app.click("更新", ".release-notice", 2);
  await app.publish();
  assert.deepEqual(app.requests, ["GET version", "POST system/update/apply"]);
  await act(async () => {
    app.info.pending_update = { status: "verifying", target_version: "0.9.2" };
    apply.resolve(Response.json({ status: "downloading", target_version: "0.9.2" }));
  });
  assert.deepEqual(app.requests, ["GET version", "POST system/update/apply", "GET version"]);
  assert.match(app.container.querySelector(".release-notice [role=status]")!.textContent, /正在核验新版/);
});

test("an initial read failure shows a fallback version entry and a check recovers", async (t) => {
  const app = mount(t);
  app.setRead(async () => { throw new Error("网络连接中断"); });
  await app.render();
  await app.click("版本 · 查看详情");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.equal(dialog.querySelector("[role=alert]")?.textContent, "网络连接中断");
  await app.click("检查更新", "dialog[open]");
  assert.equal(dialog.querySelector("[role=alert]"), null);
  assert.match(dialog.querySelector("[role=status]")!.textContent, /已是最新版本/);
  assert.equal(app.container.querySelector(".sidebar-version-number")!.textContent, "v0.9.0");
  assert.deepEqual(app.requests, ["GET version", "POST system/update/check"]);
});

test("locking resets version state, aborts reads and actions, and removes the SSE subscription", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  const read = Promise.withResolvers<Response>();
  const apply = Promise.withResolvers<Response>();
  await app.render();
  app.setRead(() => read.promise);
  app.setApply(() => apply.promise);
  await app.publish();
  const readSignal = app.signals.at(-1)!;
  await app.click("更新", ".release-notice");
  const applySignal = app.signals.at(-1)!;
  assert.equal(readSignal.aborted, true);
  assert.equal(applySignal.aborted, false);
  assert.equal(app.subscribed(), true);
  await app.render("", false, false);
  assert.equal(applySignal.aborted, true);
  assert.equal(app.subscribed(), false);
  assert.deepEqual(app.manual, [true, false]);
  await act(async () => {
    read.resolve(Response.json(app.info));
    apply.reject(new Error("请求已中止"));
  });
  await app.publish();
  assert.deepEqual(app.requests, ["GET version", "GET version", "POST system/update/apply"]);
  assert.equal(app.container.querySelector(".sidebar-version-number")!.textContent, "版本");
  assert.equal(app.container.querySelector(".release-notice"), null);
  assert.equal(app.container.querySelector("dialog [role=alert]"), null);
});

test("locking aborts an active status read even without an update action", async (t) => {
  const app = mount(t);
  const read = Promise.withResolvers<Response>();
  app.setRead(() => read.promise);
  await app.render();
  await app.render("", false, false);
  assert.equal(app.signals[0].aborted, true);
  assert.equal(app.subscribed(), false);
  assert.deepEqual(app.manual, [false]);
  await act(async () => read.resolve(Response.json(app.info)));
  assert.equal(app.container.querySelector(".sidebar-version-number")!.textContent, "版本");
});

test("dismissed releases still show apply activity, pending progress, and results", async (t) => {
  window.localStorage.setItem(dismissedKey, "0.9.2");
  const app = mount(t, { latest: "0.9.2" });
  const apply = Promise.withResolvers<Response>();
  app.setApply(() => apply.promise);
  await app.render("", true);
  const notice = () => app.container.querySelector(".release-notice");
  const ignore = () => [...notice()!.querySelectorAll("button")].find(button => button.textContent === "忽略")!;
  assert.equal(notice(), null);
  await app.click("一键平滑更新", ".settings-version");
  assert.match(notice()!.textContent, /正在发起更新/);
  assert.equal(ignore().disabled, true);
  await act(async () => apply.reject(new Error("无法开始更新")));
  assert.equal(notice()!.querySelector("[role=alert]")?.textContent, "无法开始更新");
  assert.equal(ignore().disabled, false);
  await app.click("忽略", ".release-notice");
  assert.equal(notice(), null);

  app.info.pending_update = { status: "downloading", target_version: "0.9.2" };
  await app.publish();
  assert.match(notice()!.textContent, /正在校验更新包/);
  assert.equal(ignore().disabled, true);
  app.info.pending_update = { status: "verified", target_version: "0.9.2" };
  app.info.current_version = "0.9.2";
  app.info.update_available = false;
  await app.publish();
  assert.match(notice()!.textContent, /v0.9.2 · 更新完成/);
  assert.equal(ignore().disabled, false);
  await app.click("忽略", ".release-notice");
  await app.publish();
  assert.equal(notice(), null);
});

test("the app wires the mobile sidebar version entry to close navigation and open the dialog", () => {
  const app = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  assert.match(app, /<SidebarVersionButton update=\{versionUpdate\} onOpen=\{openVersion\}/);
  assert.match(app, /function openVersion\(\) \{\s*setMobile\(false\);\s*setVersionOpen\(true\);\s*\}/);
});

test("build refresh takes precedence over the release banner, including inside the version dialog", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  await app.render("0.9.2+new-build");
  assert.equal(app.container.querySelector(".release-notice"), null);
  assert.equal(app.container.querySelectorAll(".update-banner").length, 1);
  await app.click("刷新界面");
  assert.equal(app.refreshes(), 1);
  await app.click("v0.9.0 · 有新版本");
  assert.equal(app.container.querySelectorAll(".update-banner").length, 1);
  assert.ok(app.container.querySelector("dialog[open] .update-banner[aria-label='界面更新']"));
});
