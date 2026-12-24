import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { after, type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useRef, useState } from "react";
import ts from "typescript";
import type { AppEvent, SubscribeEvents } from "../src/hooks/use-events.ts";
import { initialView, useAppHistory } from "../src/hooks/use-plugin-history.ts";
import { parseWikiHash } from "../src/lib/wiki/wiki-route.ts";

const window = new Window({ url: "https://neko.example/" });
Object.assign(window, { confirm: () => false });
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && context.parentURL) {
      for (const suffix of [".tsx", ".ts"]) {
        if (existsSync(new URL(specifier + suffix, context.parentURL))) return nextResolve(specifier + suffix, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
    };
  },
});
const { PluginsView, usePluginCatalog, WorkspaceNav } = await import("../src/components/plugins.tsx");
const { PluginWorkbench, workspaceSlots } = await import("../src/plugin-views/registry.tsx");
after(() => loader.deregister());

const routes = [{ route_hash: "#workbench" }, { route_hash: "#reader" }];

test("only registered workbench prefixes resolve and disabled links fall back to chat", () => {
  for (const hash of ["#workbench", "#workbench?tab=inbox", "#workbench/item", "#workbench/item?pane=detail"]) {
    assert.equal(initialView(hash, routes), "#workbench");
    assert.equal(initialView(hash, []), "主会话");
    assert.equal(initialView(hash), "主会话");
  }
  for (const hash of ["", "#workbenc", "#workbench-other", "#workbench2", "#other"]) {
    assert.equal(initialView(hash, routes), "主会话");
  }
  assert.equal(initialView("#reader/article-1", routes), "#reader");
  assert.equal(initialView("#plugins"), "插件");
  assert.equal(initialView("#plugins/reader"), "插件");
});

async function mount(t: TestContext, hash: string) {
  window.history.replaceState({ retained: true }, "", "/neko/" + hash);
  const host = window.document.createElement("div");
  window.document.body.append(host);
  const root = createRoot(host);
  t.after(() => {
    act(() => root.unmount());
    host.remove();
  });
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const api = async () => Response.json({ items: [{
    manifest: {
      id: "reader", name: "示例插件", version: "1", permissions: [], description: "读取",
      config_schema: { properties: { address: { type: "string" } } },
    },
    config: { address: "saved" }, fingerprint: "a".repeat(64), enabled: false, status: "disabled",
    actions: {}, actions_without_config: [], missing: [],
  }], available: [] });
  const subscribe = () => () => {};
  let navigation: ReturnType<typeof useAppHistory>;
  const auth = new AbortController();
  function Shell() {
    const [view, setView] = useState<string>(() => initialView(window.location.hash, routes));
    const guard = useRef<((hash: string) => boolean) | null>(null);
    const directory = usePluginCatalog(true, api, subscribe);
    navigation = useAppHistory(view, guard, setView, routes, {
      matches: hash => !!parseWikiHash(hash),
      guard: useRef(() => window.confirm("Leave Wiki?")),
      restore: () => {},
      open: () => {
        navigation.write("Wiki", "#wiki");
        setView("Wiki");
        return true;
      },
    });
    if (view === "插件") return createElement(PluginsView, {
      api, directory, navigationGuard: guard, writeHash: navigation.writePluginHash,
    });
    return view.startsWith("#") ? navigation.workspaceHash : view;
  }
  await act(async () => { root.render(createElement(Shell)); });
  await act(async () => { t.mock.timers.tick(100); });
  return {
    host,
    go: (next: string, expected = true) => act(async () => { assert.equal(navigation.go(next), expected); }),
    subhash: (next: string) => act(async () => { navigation.writeWorkspaceHash(next); }),
    traverse: (delta: number) => act(async () => {
      window.history.go(delta);
      await window.happyDOM.whenAsyncComplete();
    }),
    edit: (next: string) => act(async () => {
      window.location.hash = next;
      await window.happyDOM.whenAsyncComplete();
    }),
  };
}

test("workspace navigation preserves history entries across ordinary views, plugin pages and subroutes", async t => {
  const ui = await mount(t, "");
  await ui.go("历史");
  await ui.go("#workbench");
  assert.equal(window.location.hash, "#workbench");
  await ui.subhash("#workbench/a?pane=detail");
  const size = window.history.length;
  await ui.subhash("#workbench/a?pane=detail");
  assert.equal(window.history.length, size);
  await ui.go("#workbench");
  assert.equal(ui.host.textContent, "#workbench");
  await ui.go("插件");
  assert.equal(window.location.hash, "#plugins");
  await ui.traverse(-1);
  assert.equal(ui.host.textContent, "#workbench");
  await ui.traverse(-1);
  assert.equal(ui.host.textContent, "#workbench/a?pane=detail");
  await ui.traverse(-2);
  assert.equal(ui.host.textContent, "历史");
  await ui.traverse(2);
  assert.equal(ui.host.textContent, "#workbench/a?pane=detail");
  await ui.go("主会话");
  assert.equal(window.location.hash, "");
  await ui.traverse(-1);
  assert.equal(ui.host.textContent, "#workbench/a?pane=detail");
  assert.equal(window.location.pathname, "/neko/");
  assert.equal(window.history.state.retained, true);
  await ui.edit("#plugins/reader");
  assert.ok(ui.host.querySelector(".plugin-config"));
  await ui.edit("#workbench/b?pane=core");
  assert.equal(ui.host.textContent, "#workbench/b?pane=core");
  await ui.edit("#unrelated");
  assert.equal(ui.host.textContent, "主会话");
});

test("Wiki and workbench routes preserve the Wiki navigation guard and history", async t => {
  const ui = await mount(t, "#workbench/a");
  await ui.go("Wiki");
  assert.equal(window.location.hash, "#wiki");
  await ui.go("插件", false);
  assert.equal(ui.host.textContent, "Wiki");
  t.mock.method(window, "confirm", () => true);
  await ui.go("#reader");
  await ui.traverse(-1);
  assert.equal(ui.host.textContent, "Wiki");
  await ui.traverse(-1);
  assert.equal(ui.host.textContent, "#workbench/a");
});

test("plugin config draft guards workspace jumps, traversal and hash edits until approved", async t => {
  const ui = await mount(t, "#workbench/a");
  await ui.edit("#plugins/reader");
  const input = ui.host.querySelector(".plugin-config input") as HTMLInputElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")!.set!.call(input, "unsaved");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  let approve = false;
  const confirm = t.mock.method(window, "confirm", () => approve);
  await ui.go("#workbench", false);
  const size = window.history.length;
  await ui.traverse(-1);
  assert.equal(window.history.length, size);
  assert.equal(window.location.hash, "#plugins/reader");
  await ui.edit("#workbench/manual");
  assert.equal(window.location.hash, "#plugins/reader");
  assert.equal(confirm.mock.callCount(), 3);
  assert.equal((ui.host.querySelector(".plugin-config input") as HTMLInputElement | null)?.value, "unsaved");
  approve = true;
  await ui.edit("#workbench/manual");
  assert.equal(ui.host.textContent, "#workbench/manual");
  assert.equal(confirm.mock.callCount(), 4);
});

const slot = {
  plugin_id: "neko-plugin-demo", id: "demo", label: "工作台", route_hash: "#demo",
  entry: "ui/workbench.js", style: "ui/workbench.css", fingerprint: "f".repeat(64),
  icon: "folder-git-2", order: 10, badge_count: 1, badge_label: "", badge_tone: "attention" as const,
};

function catalog(enabled: boolean) {
  return Response.json({ items: [{
    manifest: { id: slot.plugin_id, name: "Demo", capabilities: ["api"] }, enabled, status: enabled ? "active" : "disabled",
    workspace_nav: enabled ? [slot] : [],
  }], available: [] });
}

const packagedJs = `
export default function createWorkbench(sdk) {
  return function DemoWorkbench({ hash, writeHash, api }) {
    const [items, setItems] = sdk.React.useState(null);
    sdk.React.useEffect(() => {
      api("plugins/neko-plugin-demo/api/items").then(r => r.json()).then(d => setItems(d.items));
    }, [api]);
    return sdk.React.createElement("section", { className: "demo-workbench" },
      sdk.React.createElement("h2", null, hash),
      sdk.React.createElement("span", { className: "demo-count" }, items ? String(items.length) : "loading"),
      sdk.React.createElement("button", { type: "button", onClick: () => writeHash("#demo/next") }, "跳转"),
    );
  };
}
`;

async function workbenchShell(t: TestContext, hash: string) {
  window.history.replaceState({ retained: true }, "", "/neko/" + hash);
  const host = window.document.createElement("div");
  window.document.body.append(host);
  const root = createRoot(host);
  const calls: string[] = [];
  const listeners = new Set<(event: AppEvent) => void>();
  const subscribeEvents: SubscribeEvents = listener => {
    listeners.add(listener);
    return () => listeners.delete(listener);
  };
  t.after(() => {
    act(() => root.unmount());
    host.remove();
    assert.equal(listeners.size, 0);
  });
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const snapshots: ReturnType<typeof Promise.withResolvers<Response>>[] = [];
  async function api(path: string) {
    calls.push(path);
    const resource = path.split("?", 1)[0];
    if (path === "plugins") {
      const pending = Promise.withResolvers<Response>();
      snapshots.push(pending);
      return pending.promise;
    }
    if (resource === "plugins/neko-plugin-demo/ui/ui/workbench.js") {
      return new Response(packagedJs, { headers: { "content-type": "text/javascript" } });
    }
    if (resource === "plugins/neko-plugin-demo/ui/ui/workbench.css") {
      return new Response(".demo-workbench { color: inherit; }", { headers: { "content-type": "text/css" } });
    }
    if (path === "plugins/neko-plugin-demo/api/items") {
      return Response.json({ items: ["one", "two"] });
    }
    throw Error("Unexpected call " + path);
  }
  const auth = new AbortController();
  function Shell() {
    const [view, show] = useState(() => initialView(window.location.hash));
    const { workspaceNav, catalog } = usePluginCatalog(true, api, subscribeEvents);
    const navigation = useAppHistory(view, useRef(null), show, workspaceNav);
    const current = workspaceNav?.find(item => item.route_hash === view);
    return createElement("div", null,
      createElement(WorkspaceNav, { slots: workspaceNav, active: view, go: navigation.go }),
      view === "主会话" && createElement(WorkspaceNav, { slots: workspaceNav, go: navigation.go, mobile: true }),
      current ? createElement(PluginWorkbench, {
        slot: current, plugin: catalog!.items[0], api, subscribeEvents, hash: navigation.workspaceHash,
        authSignal: auth.signal, revision: 0, actions: { writeHash: navigation.writeWorkspaceHash,
          compose() {}, openView() {}, toast() {}, openHostRoute() {} },
      }) : view);
  }
  await act(async () => { root.render(createElement(Shell)); });
  await act(async () => { t.mock.timers.tick(100); });
  return {
    host, calls,
    snapshot: (enabled: boolean) => act(async () => { snapshots.shift()!.resolve(catalog(enabled)); }),
    publish: (event: AppEvent) => act(async () => {
      for (const listener of listeners) listener(event);
      t.mock.timers.tick(100);
    }),
  };
}

test("packaged workbench assets stay unrequested until opened and mount CSS + host SDK on demand", async t => {
  const ui = await workbenchShell(t, "#demo/alpha");
  assert.equal(window.location.hash, "#demo/alpha");
  await ui.snapshot(false);
  assert.equal(ui.host.textContent, "主会话");
  assert.equal(window.location.hash, "");
  assert.deepEqual(ui.calls, ["plugins"]);

  await ui.publish({ type: "plugins" });
  const badge = {
    type: "plugin_nav", id: slot.plugin_id, plugin_id: slot.plugin_id, nav_id: slot.id,
    badge_count: 5, badge_label: "待处理", badge_tone: "active",
  } as const;
  await ui.publish(badge);
  await ui.snapshot(true);
  const counts = () => [...ui.host.querySelectorAll(".workspace-badge")].map(el => el.textContent);
  assert.deepEqual(counts(), ["5", "5"]);
  assert.deepEqual(ui.calls, ["plugins", "plugins"]);

  await act(async () => { (ui.host.querySelector(".workspace-mobile-nav") as HTMLElement).click(); });
  await act(async () => { await t.waitFor(() => ui.host.querySelector(".demo-count")?.textContent === "2"); });
  assert.equal(ui.host.querySelector(".demo-workbench h2")?.textContent, "#demo");
  assert.ok(window.document.head.querySelector('style[data-plugin-workbench="neko-plugin-demo:demo"]'));

  await ui.publish({ type: "plugins" });
  await ui.snapshot(false);
  assert.equal(ui.host.textContent, "主会话");
  assert.equal(window.location.hash, "");
  const styles = () => window.document.head.querySelectorAll('style[data-plugin-workbench="neko-plugin-demo:demo"]');
  assert.equal(styles().length, 0);
  await ui.publish({ type: "plugins" });
  await ui.snapshot(true);
  await act(async () => { (ui.host.querySelector(".workspace-mobile-nav") as HTMLElement).click(); });
  assert.equal(styles().length, 1);
  assert.match(styles()[0].textContent ?? "", /demo-workbench/);
  assert.equal(ui.calls.filter(path => path.includes(".css?fingerprint=")).length, 1);
});

test("workspace slots respect owner, active status, trust, asset path rules and order", () => {
  const active = { manifest: { id: slot.plugin_id }, enabled: true, status: "active", workspace_nav: [slot] };
  const slots = workspaceSlots([
    { ...active, enabled: false },
    { ...active, status: "degraded" },
    { ...active, requires_trust: true },
    { ...active, manifest: { id: "other" } },
    { ...active, workspace_nav: [
      { ...slot, route_hash: "#plugins" },
      { ...slot, route_hash: "#wiki" },
      { ...slot, route_hash: "#bad/path" },
      { ...slot, entry: "../escape.js" },
      { ...slot, entry: undefined, workbench: "unknown" },
      slot,
      { ...slot, id: "second", route_hash: "#second", order: 1 },
    ] },
  ] as Parameters<typeof workspaceSlots>[0]);
  assert.deepEqual(slots.map(item => item.route_hash), ["#second", "#demo"]);
});
