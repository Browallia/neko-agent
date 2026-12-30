import { tr } from "../i18n/index.ts";
import { Suspense, useEffect, useLayoutEffect, useRef, useState, type ComponentType } from "react";
import type { Api, Plugin } from "../components/plugins";
import type { PluginNavEvent, SubscribeEvents } from "../hooks/use-events";
import { createHostBridge, createScopedPluginApi, type HostBridge, type WorkbenchActions, type WorkbenchIsolation } from "./host-bridge.ts";
import { SandboxWorkbench } from "./sandbox-workbench.tsx";

export type WorkspaceNavSlot = Pick<PluginNavEvent, "plugin_id" | "badge_count" | "badge_label" | "badge_tone"> & {
  id: string;
  label: string;
  icon?: string;
  order?: number;
  route_hash: string;
  workbench?: string;
  entry?: string;
  style?: string;
  fingerprint?: string;
  isolation?: WorkbenchIsolation;
};

export type WorkbenchProps = {
  api: HostBridge["api"]["fetch"];
  subscribeEvents: HostBridge["events"]["subscribe"];
  bridge: HostBridge;
  routeHash: string;
  hash: string;
  writeHash: (hash: string) => void;
};

export type WorkbenchHostSdk = {
  React: typeof import("react");
  jsxRuntime: typeof import("react/jsx-runtime");
  ui: {
    ChatInput: typeof import("../components/chat-entry").ChatInput;
    SendButton: typeof import("../components/chat-entry").SendButton;
    CatThinking: typeof import("../components/cat-thinking").CatThinking;
    QuoteBlock: typeof import("../components/chat-blocks").QuoteBlock;
    QuoteButton: typeof import("../components/chat-blocks").QuoteButton;
    ToolChips: typeof import("../components/chat-blocks").ToolChips;
    DecisionCard: typeof import("../components/decision-card").DecisionCard;
    cleanStreamingDecisionText: typeof import("../components/decision-card").cleanStreamingDecisionText;
    Markdown: typeof import("../components/markdown").Markdown;
    ModalDialog: typeof import("../components/modal-dialog").ModalDialog;
    DialogClose: typeof import("../components/modal-dialog").DialogClose;
    SheetHandle: typeof import("../components/modal-dialog").SheetHandle;
    dismissDialog: typeof import("../components/modal-dialog").dismissDialog;
  };
};

const registry = new Map<string, { owner: string; View: ComponentType<WorkbenchProps> }>();
type LoadedWorkbench = { View: ComponentType<WorkbenchProps>; css: string };
const resolvedViews = new Map<string, LoadedWorkbench>();
let hostSdkPromise: Promise<WorkbenchHostSdk> | undefined;

function validAssetPath(path: string | undefined, suffix: ".js" | ".css") {
  if (!path || !path.startsWith("ui/") || !path.toLowerCase().endsWith(suffix)) return false;
  if (path.length <= 3 + suffix.length || /[\\:?#\u0000-\u001f\u007f-\u009f]|%[0-9a-f]{2}/i.test(path)) return false;
  return path.split("/").every(part => Boolean(part) && !part.startsWith("."));
}

function hasValidWorkbench(slot: WorkspaceNavSlot, pluginId: string) {
  if (slot.isolation !== undefined && slot.isolation !== "trusted_esm" && slot.isolation !== "sandbox_iframe") return false;
  if (validAssetPath(slot.entry, ".js")) {
    return !slot.style || validAssetPath(slot.style, ".css");
  }
  return Boolean(slot.isolation !== "sandbox_iframe" && slot.workbench && registry.get(slot.workbench)?.owner === pluginId);
}

function getHostSdk(): Promise<WorkbenchHostSdk> {
  hostSdkPromise ??= Promise.all([
    import("react"),
    import("react/jsx-runtime"),
    import("../components/cat-thinking"),
    import("../components/chat-blocks"),
    import("../components/decision-card"),
    import("../components/markdown"),
    import("../components/modal-dialog"),
    import("../components/chat-entry"),
  ]).then(([React, jsxRuntime, catThinking, chatBlocks, decisionCard, markdown, modalDialog, entry]) =>
    Object.freeze({
      React,
      jsxRuntime,
      ui: Object.freeze({
        ChatInput: entry.ChatInput,
        SendButton: entry.SendButton,
        CatThinking: catThinking.CatThinking,
        QuoteBlock: chatBlocks.QuoteBlock,
        QuoteButton: chatBlocks.QuoteButton,
        ToolChips: chatBlocks.ToolChips,
        DecisionCard: decisionCard.DecisionCard,
        cleanStreamingDecisionText: decisionCard.cleanStreamingDecisionText,
        Markdown: markdown.Markdown,
        ModalDialog: modalDialog.ModalDialog,
        DialogClose: modalDialog.DialogClose,
        SheetHandle: modalDialog.SheetHandle,
        dismissDialog: modalDialog.dismissDialog,
      }),
    }),
  );
  return hostSdkPromise;
}

async function importModuleSource(source: string) {
  const maybeNode = (globalThis as { process?: { versions?: { node?: string } } }).process;
  if (maybeNode?.versions?.node) {
    return import(/* @vite-ignore */ "data:text/javascript;charset=utf-8," + encodeURIComponent(source));
  }
  const url = URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
  try {
    return await import(/* @vite-ignore */ url);
  } finally {
    URL.revokeObjectURL(url);
  }
}

function mountStyle(pluginId: string, navId: string, css: string) {
  const el = document.createElement("style");
  el.dataset.pluginWorkbench = `${pluginId}:${navId}`;
  el.textContent = css;
  document.head.append(el);
  return () => el.remove();
}

async function fetchAssetText(slot: WorkspaceNavSlot, api: Api, path: string, signal: AbortSignal) {
  const query = slot.fingerprint ? `?fingerprint=${encodeURIComponent(slot.fingerprint)}` : "";
  const asset = path.split("/").map(encodeURIComponent).join("/");
  const response = await api(`plugins/${slot.plugin_id}/ui/${asset}${query}`, { signal, redirect: "error" });
  if (!response.ok) throw Error(tr("加载插件工作台失败"));
  return response.text();
}

async function readWorkbenchAssets(slot: WorkspaceNavSlot, api: Api, signal: AbortSignal) {
  const [js, css] = await Promise.all([
    fetchAssetText(slot, api, slot.entry!, signal),
    slot.style ? fetchAssetText(slot, api, slot.style, signal) : "",
  ]);
  return { js, css };
}

const keyFor = (slot: WorkspaceNavSlot) => JSON.stringify([slot.plugin_id, slot.id, slot.route_hash,
  slot.fingerprint, slot.isolation, slot.entry, slot.style, slot.workbench]);

async function loadPackagedWorkbench(cacheKey: string, readAssets: WorkbenchHostProps["readAssets"], signal: AbortSignal) {
  const [sdk, { js, css }] = await Promise.all([getHostSdk(), readAssets(signal)]);
  signal.throwIfAborted();
  const mod = await importModuleSource(js);
  signal.throwIfAborted();
  const factory = typeof mod.createWorkbench === "function" ? mod.createWorkbench : mod.default;
  if (typeof factory !== "function") throw Error(tr("插件工作台入口无效"));
  const View = factory(sdk) as ComponentType<WorkbenchProps>;
  if (typeof View !== "function") throw Error(tr("插件工作台组件无效"));
  const loaded = { View, css };
  if (resolvedViews.size >= 16) resolvedViews.delete(resolvedViews.keys().next().value!);
  resolvedViews.set(cacheKey, loaded);
  return loaded;
}

export function workspaceSlots(items: readonly Plugin[]) {
  const routes = new Set(["#plugins", "#wiki", "#topic"]);
  return items.flatMap(plugin => {
    if (!plugin.enabled || plugin.status !== "active" || plugin.requires_trust) return [];
    return (plugin.workspace_nav ?? []).map(slot => slot.isolation === undefined ? {
      ...slot, isolation: plugin.manifest.ui_slots?.find(raw => raw.slot === "workspace.nav" && raw.id === slot.id)?.isolation ??
        (plugin.manifest.schema_version === "2.0" ? "sandbox_iframe" as const : "trusted_esm" as const),
    } : slot).filter(slot =>
      slot.plugin_id === plugin.manifest.id &&
      hasValidWorkbench(slot, slot.plugin_id) &&
      /^#[a-z][a-z0-9-]{1,31}$/.test(slot.route_hash));
  }).sort((a, b) => (a.order ?? 0) - (b.order ?? 0)).filter(slot => {
    if (routes.has(slot.route_hash)) return false;
    routes.add(slot.route_hash);
    return true;
  });
}

type WorkbenchHostProps = { slot: WorkspaceNavSlot; signal: AbortSignal;
  readAssets: (signal: AbortSignal) => Promise<{ js: string; css: string }> };

function PackagedWorkbench({ slot, signal, readAssets, ...props }: WorkbenchHostProps & Omit<WorkbenchProps, "routeHash">) {
  const cacheKey = keyFor(slot);
  const [loaded, setLoaded] = useState(() => resolvedViews.get(cacheKey));
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (loaded || signal.aborted) return;
    const controller = new AbortController();
    const scoped = AbortSignal.any([controller.signal, signal]);
    setError(false);
    void loadPackagedWorkbench(cacheKey, readAssets, scoped).then(
      value => { if (!scoped.aborted) setLoaded(value); },
      () => { if (!scoped.aborted) setError(true); },
    );
    return () => controller.abort();
  }, [attempt, cacheKey, loaded, readAssets, signal]);

  useLayoutEffect(() => {
    if (loaded?.css) return mountStyle(slot.plugin_id, slot.id, loaded.css);
  }, [loaded, slot.plugin_id, slot.id]);
  if (loaded) return <loaded.View routeHash={slot.route_hash} {...props} />;
  if (error) return <div role="alert"><p>{tr("无法加载高信任工作台")}</p>
    <button type="button" onClick={() => setAttempt(n => n + 1)}>{tr("重试")}</button></div>;
  return <p role="status">{tr("正在加载")}{slot.label}…</p>;
}

type PluginWorkbenchProps = {
  slot: WorkspaceNavSlot; plugin: Plugin; api: Api; subscribeEvents: SubscribeEvents;
  authSignal: AbortSignal; hash: string; actions: WorkbenchActions; revision: number;
};

function ScopedWorkbench({ slot, plugin, api, subscribeEvents, authSignal, hash, actions }: PluginWorkbenchProps) {
  const current = useRef({ hash, actions });
  useLayoutEffect(() => { current.current = { hash, actions }; }, [hash, actions]);
  const [scope, setScope] = useState<(ReturnType<typeof createHostBridge> & {
    signal: AbortSignal; readAssets: WorkbenchHostProps["readAssets"];
  })>();
  const assetKey = keyFor(slot);
  // Identity changes remount the scope; badges and rerenders never re-bootstrap it.
  useLayoutEffect(() => {
    if (authSignal.aborted) return;
    const controller = new AbortController();
    const signal = AbortSignal.any([authSignal, controller.signal]);
    const scoped = createHostBridge({
      pluginId: slot.plugin_id, pluginName: plugin.manifest.name, routeHash: slot.route_hash,
      hash: current.current.hash, signal, subscribeEvents,
      api: createScopedPluginApi(slot.plugin_id, api, {
        signal, trustedInput: slot.isolation === "trusted_esm",
        allowed: plugin.manifest.capabilities?.includes("api") === true,
        onUnauthorized: () => controller.abort(),
      }),
      viewIds: (plugin.manifest.views ?? []).map(view => view.id),
      actions: {
        renderSubtasks: slot.isolation === "trusted_esm" && current.current.actions.renderSubtasks
          ? (...args) => current.current.actions.renderSubtasks!(...args) : undefined,
        compose: value => current.current.actions.compose(value),
        writeHash: value => current.current.actions.writeHash(value),
        openHostRoute: value => current.current.actions.openHostRoute(value),
        openView: (...args) => current.current.actions.openView(...args),
        toast: (...args) => current.current.actions.toast(...args),
      },
    });
    const unsubscribe = subscribeEvents(event => {
      if (event.type === "plugins" && event.id === slot.plugin_id) controller.abort();
    });
    const aborted = () => setScope(value => value?.signal === signal ? undefined : value);
    signal.addEventListener("abort", aborted, { once: true });
    setScope({ ...scoped, signal, readAssets: requestSignal => readWorkbenchAssets(slot, api, requestSignal) });
    return () => { unsubscribe(); signal.removeEventListener("abort", aborted); controller.abort(); };
  }, [assetKey, api, authSignal, subscribeEvents]);
  useLayoutEffect(() => scope?.setHash(hash), [scope, hash]);
  if (!scope || scope.signal.aborted) return <p role="status">{tr("正在加载")}{slot.label}…</p>;
  if (slot.isolation === "sandbox_iframe") return <SandboxWorkbench slot={slot} {...scope} />;
  const props = { bridge: scope.bridge, api: scope.bridge.api.fetch, subscribeEvents: scope.bridge.events.subscribe,
    hash, writeHash: (value: string) => { void scope.bridge.nav.setHash(value).catch(() => {}); } };
  if (validAssetPath(slot.entry, ".js") && (!slot.style || validAssetPath(slot.style, ".css"))) {
    return <PackagedWorkbench slot={slot} signal={scope.signal} readAssets={scope.readAssets} {...props} />;
  }
  const entry = slot.workbench ? registry.get(slot.workbench) : undefined;
  return entry?.owner === slot.plugin_id ? <Suspense fallback={<p role="status">{tr("正在加载")}{slot.label}…</p>}>
    <entry.View routeHash={slot.route_hash} {...props} />
  </Suspense> : null;
}

export function PluginWorkbench(props: PluginWorkbenchProps) {
  if (!props.plugin.enabled || props.plugin.status !== "active" || props.plugin.requires_trust ||
    !hasValidWorkbench(props.slot, props.plugin.manifest.id) || props.slot.plugin_id !== props.plugin.manifest.id) return null;
  return <ScopedWorkbench key={`${keyFor(props.slot)}:${props.revision}`} {...props} />;
}
