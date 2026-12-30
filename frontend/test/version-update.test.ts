import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import type { SubscribeEvents } from "../src/hooks/use-events.ts";
import { useVersionUpdate } from "../src/hooks/use-version-update.ts";
import { buildDrift } from "../src/lib/update-client.ts";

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

type Info = NonNullable<ReturnType<typeof useVersionUpdate>["info"]>;

function mount(t: TestContext, settings: { latest?: string; canApply?: boolean; loadedBuild?: string } = {}) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  let listener: Parameters<SubscribeEvents>[0] | undefined;
  const subscribe: SubscribeEvents = (callback) => {
    assert.equal(listener, undefined, "only one version subscription");
    listener = callback;
    return () => { listener = undefined; };
  };
  const info: Info = {
    current_version: "0.9.0",
    latest_version: settings.latest ?? null,
    update_available: Boolean(settings.latest),
    can_check: true,
    can_apply: settings.canApply ?? true,
    can_restart: settings.canApply ?? true,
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
    info.pending_update = { status: "downloading", target_version: info.latest_version ?? undefined };
    return Response.json(info.pending_update);
  };
  let restartBody: unknown;
  let restart: () => Promise<Response> = async () => {
    info.restart_status = { id: "next-restart", status: "scheduled" };
    return Response.json(info.restart_status);
  };
  const api = async (path: string, options?: RequestInit) => {
    requests.push((options?.method || "GET") + " " + path);
    assert.ok(options?.signal);
    signals.push(options.signal);
    if (path === "system/update/apply") return apply();
    if (path === "system/update/check") return check();
    if (path === "system/restart") return restart();
    if (path === "system/restart/cancel") {
      restartBody = JSON.parse(String(options?.body));
      if ((restartBody as {id:string}).id !== info.restart_status?.id) throw Object.assign(new Error("stale"), {status:409});
      info.restart_status = { id: info.restart_status!.id, status: "cancelled" };
      return Response.json(info.restart_status);
    }
    return read();
  };
  let refreshes = 0;
  function App({ observed, settingsOpen, enabled }: { observed: string; settingsOpen: boolean; enabled: boolean }) {
    const update = useVersionUpdate(enabled, api, subscribe, onManualUpdate);
    const build = buildDrift(settings.loadedBuild ?? "0.9.0+loaded", observed, update.info);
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
    setRestart: (handler: typeof restart) => { restart = handler; },
    restartBody: () => restartBody,
    publish: (type: "sync" | "update_status" | "server_restarting" | "restart_suggested" = "update_status") => act(async () => listener?.({ type })),
    render: (build = "", settingsOpen = false, enabled = true) => act(async () => {
      root.render(createElement(App, { observed: build, settingsOpen, enabled }));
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
  assert.equal(app.container.querySelector("dialog[open] .version-target")?.getAttribute("aria-label"), "可更新到 v0.9.2");
  assert.match(app.container.querySelector("dialog[open]")!.textContent, /一键平滑更新/);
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

test("read-only installations give instructions for the administrator without posting an apply request", async (t) => {
  const app = mount(t, { latest: "0.9.2", canApply: false });
  await app.render();
  await app.click("查看详情", ".release-notice");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.querySelector("details:not([open])")?.textContent ?? "", /管理员.*安装新版本/);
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

test("details opens a frameless sheet with matching release notes, safe link and drift guidance", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  app.info.restart_required = true;
  app.info.disk_version = "0.9.2";
  const highlights = ["精简更新弹窗", "<script>alert('plain text')</script>", "第三项", "第四项", "第五项"];
  app.info.latest_release = {
    version: "0.9.2", published_at: "2026-12-24T10:00:00Z",
    highlights: ["", highlights[0], " \t", null as unknown as string, ...highlights.slice(1)],
    notes_url: "https://example.test/notes",
  };
  await app.render();
  assert.equal(app.container.querySelector(".release-preview")?.textContent, "精简更新弹窗");
  await app.click("详情", ".release-notice");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.ok(dialog.matches(".modal-sheet") && dialog.querySelector("[data-sheet-header] .sheet-handle"));
  assert.ok(dialog.querySelector(".version-panel:not(.card)"));
  const date = dialog.querySelector(".version-compare time");
  assert.equal(date?.textContent, "2026-12-24");
  assert.equal(date?.getAttribute("datetime"), "2026-12-24");
  const items = [...dialog.querySelectorAll(".version-highlights li")].map(item => item.textContent);
  assert.deepEqual(items, highlights.slice(0, 4));
  assert.equal(dialog.querySelector("script"), null);
  const link = dialog.querySelector("a")!;
  assert.equal(link.href, "https://example.test/notes");
  assert.equal(link.target, "_blank");
  assert.equal(link.rel, "noopener noreferrer");
  assert.match(dialog.querySelector(".version-drift")!.textContent, /本机已下载 v0.9.2.*自动检查界面和所需组件/);
  assert.deepEqual(app.requests, ["GET version"]);
});

test("legacy release without highlights shows just a link; unsafe or stale notes are omitted", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  const release = {
    version: "0.9.2", highlights: ["", " \t"], notes_url: "https://example.test/legacy", published_at: "",
  };
  app.info.latest_release = release;
  await app.render();
  await app.click("详情", ".release-notice");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.querySelector(".version-notes-link a")!.textContent, /查看 v0.9.2 完整发布说明/);
  assert.equal(dialog.querySelector(".version-highlights"), null);
  for (const invalid of ["", "not a date", "2026-12-24", "2026-12-24Tinvalid", "2026-02-30T00:00:00Z", {}]) {
    release.published_at = invalid as string;
    await app.publish();
    assert.equal(dialog.querySelector("time"), null);
    assert.ok(dialog.querySelector(".version-notes-link a"));
  }
  for (const url of ["javascript:alert(1)", "https://name@example.test/", "https://example.test:8000/"]) {
    release.notes_url = url;
    await app.publish();
    assert.equal(dialog.querySelector(".version-notes-link, .version-highlights, a"), null);
  }
  app.info.latest_release = { ...release, version: "0.9.1", notes_url: "https://example.test/", highlights: ["过期摘要"] };
  await app.publish();
  assert.equal(dialog.querySelector(".version-notes-link, .version-highlights, a"), null);
});

test("Windows manual updates show PowerShell steps without offering web cutover", async (t) => {
  const app = mount(t, { latest: "0.9.2", canApply: false });
  app.info.deploy_mode = "external";
  app.info.update_block_reason = "windows_manual";
  app.info.manual_update_commands = [String.raw`.\current\scripts\install.ps1 -InstallDir .`];
  await app.render();
  await app.click("查看详情", ".release-notice");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.textContent, /Windows 需手动升级/);
  assert.equal(dialog.querySelector("details code")?.textContent, app.info.manual_update_commands[0]);
  assert.doesNotMatch(dialog.textContent, /一键平滑更新/);
  assert.deepEqual(app.requests, ["GET version"]);
});

for (const flag of ["breaking", "requires_manual_upgrade"] as const) {
  test(`${flag} shows a single manual upgrade warning and no apply action`, async (t) => {
    const app = mount(t, { latest: "0.9.2", canApply: false });
    app.info.latest_release = { version: "0.9.2", highlights: [], [flag]: true };
    await app.render();
    await app.click("查看详情", ".release-notice");
    const dialog = app.container.querySelector("dialog[open]")!;
    assert.equal(dialog.querySelectorAll(".version-warning").length, 1);
    assert.match(dialog.querySelector(".version-warning")!.textContent, /需要手动升级/);
    assert.doesNotMatch(dialog.textContent, /一键平滑更新|当前无法从网页更新/);

    // If older or inconsistent API data still allows apply, both entry points stay safe.
    app.info.can_apply = true;
    await app.publish();
    assert.equal(dialog.querySelector(".version-apply"), null);
    await app.click("关闭", "dialog[open]");
    const notice = app.container.querySelector(".release-notice")!;
    assert.equal(notice.querySelector(".update-primary")?.textContent, "查看详情");
    assert.ok(app.requests.every(request => request === "GET version"));
  });
}

test("a newer disk version without a release shows source restart guidance", async (t) => {
  const app = mount(t);
  app.info.can_restart = false;
  app.info.restart_required = true;
  app.info.disk_version = "0.9.3";
  app.info.restart_block_reason = "readonly";
  await app.render();
  await app.click("v0.9.0 · 检查更新");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.querySelector(".version-drift")!.textContent, /本机已下载 v0.9.3，当前运行 v0.9.0/);
  assert.match(dialog.textContent, /请让管理员在网页之外重启 Neko/);
  assert.doesNotMatch(dialog.textContent, /已是最新版本|一键平滑更新/);
});

test("a paired phone on the updated interface can retry from the notice and the version panel", async (t) => {
  const app = mount(t, { canApply: false, loadedBuild: "0.9.3+new" });
  Object.assign(app.info, {
    can_check: false, can_restart: true, build_drift: true, restart_required: true,
    disk_build_id: "0.9.3+new", disk_version: "0.9.3", restart_status: { id: "earlier", status: "deferred_busy" },
  });
  await app.render("0.9.0+old");
  assert.equal(app.container.querySelector(".restart-notice .update-primary")?.textContent, "重新平滑重启");
  assert.doesNotMatch(app.container.textContent, /刷新界面/);
  await app.click("v0.9.0 · 查看详情");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.querySelector(".version-drift")!.textContent, /本机已下载 v0.9.3，当前运行 v0.9.0。重启后生效/);
  assert.doesNotMatch(dialog.textContent, /管理员|刷新界面/);
  await app.click("重新平滑重启", ".version-panel");
  assert.ok(app.requests.includes("POST system/restart"));
});

test("an administrator with a downloaded release keeps the prepared update path", async (t) => {
  const app = mount(t, { latest: "0.9.2", canApply: true });
  Object.assign(app.info, { restart_required: true, disk_version: "0.9.2", can_restart: true });
  await app.render("", true);
  assert.equal(app.container.querySelector(".restart-notice"), null);
  assert.match(app.container.querySelector(".version-drift")!.textContent, /自动检查界面和所需组件/);
  assert.equal(app.container.querySelector(".version-panel .version-apply")?.textContent, "一键平滑更新");
  await app.click("一键平滑更新", ".version-panel");
  assert.ok(app.requests.includes("POST system/update/apply"));
  assert.ok(!app.requests.includes("POST system/restart"));
  app.info.pending_update = {};
  app.info.restart_status = { id: "cancelled", status: "cancelled" };
  await app.publish();
  assert.equal(app.container.querySelector(".version-panel .version-apply")?.textContent, "一键平滑更新");
});

test("build or schema drift and failed restarts keep the restart path", async (t) => {
  const app = mount(t, { latest: "0.9.2" });
  Object.assign(app.info, { restart_required: true, disk_version: "0.9.2" });
  await app.render("", true);
  for (const change of [
    { build_drift: true }, { schema_drift: true },
    { restart_status: { id: "failed", status: "failed" } },
    { restart_status: { id: "timed-out", status: "deferred_busy" } },
  ]) {
    Object.assign(app.info, { build_drift: false, schema_drift: false, restart_status: null }, change);
    await app.publish();
    assert.match(app.container.querySelector(".restart-notice")!.textContent, /重启|未成功|等了太久/);
    assert.doesNotMatch(app.container.querySelector(".version-drift")!.textContent, /自动检查界面和所需组件/);
  }
});

test("restart rate limit shows its specific hint", async (t) => {
  const app = mount(t, { canApply: false });
  app.info.can_restart = true;
  app.info.schema_drift = true;
  app.setRestart(async () => { throw Object.assign(new Error("rate limited"), { status: 429 }); });
  await app.render();
  assert.match(app.container.querySelector(".restart-notice")!.textContent, /更新已就绪，重启后生效/);
  await app.click("平滑重启", ".restart-notice");
  assert.match(app.container.querySelector(".restart-notice [role=alert]")!.textContent, /刚刚已安排过重启，请等一分钟再试/);
});

test("refresh and restart can coexist when a different interface is loaded", async (t) => {
  const app = mount(t, { loadedBuild: "0.8.0+older" });
  Object.assign(app.info, { can_restart: true, build_drift: true, disk_build_id: "0.9.3+new" });
  await app.render("0.9.0+old");
  assert.equal(app.container.querySelector(".restart-notice .update-primary")?.textContent, "平滑重启");
  await app.click("v0.9.0 · 检查更新");
  const dialog = app.container.querySelector("dialog[open]")!;
  assert.match(dialog.textContent, /平滑重启/);
  assert.match(dialog.textContent, /刷新界面/);
});


test("restart broadcasts show waiting and reconnecting, then clear on the new instance", async (t) => {
  const app = mount(t);
  const notice = () => app.container.querySelector(".restart-notice");
  await app.render();
  assert.equal(notice(), null);
  app.info.can_restart = true;
  app.info.restart_status = { id: "restart", status: "draining", active_subtasks: 2 };
  await app.publish();
  assert.match(notice()!.textContent, /等待当前工作完成后重启（还有 2 项任务进行中）/);
  assert.match(notice()!.textContent, /取消重启/);
  await app.publish("server_restarting");
  assert.match(notice()!.textContent, /正在重启，连接恢复后会自动继续/);
  assert.equal(notice()!.querySelector("button"), null);
  app.info.restart_status = null;
  await app.publish("sync");
  assert.equal(notice(), null);
  await app.render("0.9.0+fresh");
  assert.match(app.container.querySelector(".update-banner")!.textContent, /界面已更新/);
});

test("dismissal follows restart attempt and build, with retry and cancellation", async (t) => {
  const app = mount(t);
  const notice = () => app.container.querySelector(".restart-notice");
  app.info.can_restart = true;
  app.info.restart_status = { id: "first", status: "deferred_busy" };
  await app.render();
  assert.match(notice()!.textContent, /等了太久，服务暂未重启/);
  await app.click("忽略", ".restart-notice");
  await app.publish();
  assert.equal(notice(), null);
  app.info.restart_status = { id: "second", status: "failed" };
  await app.publish();
  assert.match(notice()!.textContent, /服务重启未成功/);
  await app.click("重试重启", ".restart-notice");
  assert.ok(app.requests.includes("POST system/restart"));
  await app.click("取消重启", ".restart-notice");
  assert.deepEqual(app.restartBody(), { id: "next-restart" });
  assert.equal(notice(), null);
  app.info.build_drift = true;
  app.info.disk_build_id = "fresh";
  await app.publish();
  assert.match(notice()!.textContent, /界面已有新改动，重启后生效/);
  await app.click("忽略", ".restart-notice");
  app.info.disk_build_id = "newer";
  await app.publish();
  assert.match(notice()!.textContent, /平滑重启/);
});

test("non-admin clients see restart progress without write buttons", async (t) => {
  const app = mount(t);
  const notice = () => app.container.querySelector(".restart-notice");
  app.info.can_restart = false;
  app.info.restart_status = { id: "restart", status: "scheduled" };
  await app.render();
  assert.equal(notice()!.querySelector("button"), null);
  app.info.restart_status.status = "deferred_busy";
  await app.publish();
  assert.deepEqual([...notice()!.querySelectorAll("button")].map(button => button.textContent), ["忽略"]);
});

test("pending restart cancellation refreshes a stale id once", async t => {
  const app = mount(t);
  app.info.can_cancel_restart = true;
  app.info.restart_status = { id: "old", status: "restart_pending" };
  await app.render();
  app.info.restart_status = { id: "current", status: "restart_pending" };
  await app.click("取消重启", ".restart-notice");
  assert.deepEqual(app.restartBody(), { id: "current" });
  assert.equal(app.requests.filter(v => v === "POST system/restart/cancel").length, 2);
});


test("worker restart suggestion only offers an authorized user action", async t => {
  const app = mount(t);
  await app.render();
  await app.publish("restart_suggested");
  assert.match(app.container.querySelector(".restart-notice")!.textContent, /子任务建议重启/);
  assert.ok(!app.requests.includes("POST system/restart"));
  await app.click("忽略", ".restart-notice");
  assert.equal(app.container.querySelector(".restart-notice"), null);
});
