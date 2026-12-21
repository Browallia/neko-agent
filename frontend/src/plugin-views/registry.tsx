import { Suspense, useEffect, useState, type ComponentType } from "react";
import type { Api, Plugin } from "../components/plugins";
import type { PluginNavEvent, SubscribeEvents } from "../hooks/use-events";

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
};

export type WorkbenchProps = {
  api: Api;
  subscribeEvents: SubscribeEvents;
  routeHash: string;
  hash: string;
  writeHash: (hash: string) => void;
};

export type WorkbenchHostSdk = {
  React: typeof import("react");
  jsxRuntime: typeof import("react/jsx-runtime");
  ui: {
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
const resolvedViews = new Map<string, ComponentType<WorkbenchProps>>();
const inflightViews = new Map<string, Promise<ComponentType<WorkbenchProps>>>();
let hostSdkPromise: Promise<WorkbenchHostSdk> | undefined;

function validAssetPath(path: string | undefined, suffix: ".js" | ".css") {
  if (!path || !path.startsWith("ui/") || !path.endsWith(suffix)) return false;
  if (path.length <= 3 + suffix.length || /[\\:?#\u0000-\u001f\u007f-\u009f]|%[0-9a-f]{2}/i.test(path)) return false;
  return path.split("/").every(part => Boolean(part) && !part.startsWith("."));
}

function hasValidWorkbench(slot: WorkspaceNavSlot, pluginId: string) {
  if (validAssetPath(slot.entry, ".js")) {
    return !slot.style || validAssetPath(slot.style, ".css");
  }
  return Boolean(slot.workbench && registry.get(slot.workbench)?.owner === pluginId);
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
  ]).then(([React, jsxRuntime, catThinking, chatBlocks, decisionCard, markdown, modalDialog]) =>
    Object.freeze({
      React,
      jsxRuntime,
      ui: Object.freeze({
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
  const key = `${pluginId}:${navId}`;
  let el = [...document.head.querySelectorAll("style[data-plugin-workbench]")].find(
    node => (node as HTMLStyleElement).dataset.pluginWorkbench === key,
  ) as HTMLStyleElement | undefined;
  if (!el) {
    el = document.createElement("style");
    el.dataset.pluginWorkbench = key;
    document.head.append(el);
  }
  if (el.textContent !== css) el.textContent = css;
}

async function fetchAssetText(api: Api, path: string) {
  const response = await api(path);
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw Error(typeof detail === "string" ? detail : "加载插件工作台失败");
  }
  return response.text();
}

function loadPackagedWorkbench(slot: WorkspaceNavSlot, api: Api): Promise<ComponentType<WorkbenchProps>> {
  const cacheKey = `${slot.plugin_id}:${slot.fingerprint ?? ""}:${slot.entry}:${slot.style ?? ""}`;
  const cached = resolvedViews.get(cacheKey);
  if (cached) return Promise.resolve(cached);
  const pending = inflightViews.get(cacheKey);
  if (pending) return pending;
  const job = (async () => {
    const [sdk, jsSource, cssSource] = await Promise.all([
      getHostSdk(),
      fetchAssetText(api, `plugins/${slot.plugin_id}/ui/${slot.entry}`),
      slot.style ? fetchAssetText(api, `plugins/${slot.plugin_id}/ui/${slot.style}`) : Promise.resolve(""),
    ]);
    if (slot.style) mountStyle(slot.plugin_id, slot.id, cssSource);
    const mod = await importModuleSource(jsSource);
    const factory = typeof mod.createWorkbench === "function" ? mod.createWorkbench : mod.default;
    if (typeof factory !== "function") throw Error("插件工作台入口无效");
    const View = factory(sdk) as ComponentType<WorkbenchProps>;
    if (typeof View !== "function") throw Error("插件工作台组件无效");
    resolvedViews.set(cacheKey, View);
    return View;
  })().finally(() => {
    inflightViews.delete(cacheKey);
  });
  inflightViews.set(cacheKey, job);
  return job;
}

export function workspaceSlots(items: readonly Plugin[]) {
  const routes = new Set(["#plugins"]);
  return items.flatMap(plugin => {
    if (!plugin.enabled || plugin.status !== "active" || plugin.requires_trust) return [];
    return (plugin.workspace_nav ?? []).filter(slot =>
      slot.plugin_id === plugin.manifest.id && slot.route_hash !== "#plugins" &&
      hasValidWorkbench(slot, slot.plugin_id) &&
      /^#[a-z][a-z0-9-]{1,31}$/.test(slot.route_hash));
  }).sort((a, b) => (a.order ?? 0) - (b.order ?? 0)).filter(slot => {
    if (routes.has(slot.route_hash)) return false;
    routes.add(slot.route_hash);
    return true;
  });
}

function PackagedWorkbench({ slot, ...props }: Omit<WorkbenchProps, "routeHash"> & { slot: WorkspaceNavSlot }) {
  const cacheKey = `${slot.plugin_id}:${slot.fingerprint ?? ""}:${slot.entry}:${slot.style ?? ""}`;
  const [state, setState] = useState<{
    key: string;
    View?: ComponentType<WorkbenchProps>;
    error?: string;
  }>(() => ({ key: cacheKey, View: resolvedViews.get(cacheKey) }));
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const ready = resolvedViews.get(cacheKey);
    if (ready) {
      setState({ key: cacheKey, View: ready });
      return;
    }
    let cancelled = false;
    setState({ key: cacheKey });
    loadPackagedWorkbench(slot, props.api).then(
      View => { if (!cancelled) setState({ key: cacheKey, View }); },
      err => { if (!cancelled) setState({ key: cacheKey, error: err instanceof Error ? err.message : "加载插件工作台失败" }); },
    );
    return () => { cancelled = true; };
  }, [attempt, cacheKey, props.api, slot]);

  const View = state.key === cacheKey ? state.View : resolvedViews.get(cacheKey);
  if (View) return <View key={slot.route_hash} routeHash={slot.route_hash} {...props} />;
  if (state.key === cacheKey && state.error) {
    return <div role="alert">
      <p>{state.error}</p>
      <button type="button" onClick={() => setAttempt(n => n + 1)}>重试</button>
    </div>;
  }
  return <p role="status">正在加载{slot.label}…</p>;
}

export function PluginWorkbench({ slot, ...props }: Omit<WorkbenchProps, "routeHash"> & { slot: WorkspaceNavSlot }) {
  if (validAssetPath(slot.entry, ".js") && (!slot.style || validAssetPath(slot.style, ".css"))) {
    return <PackagedWorkbench slot={slot} {...props} />;
  }
  const entry = slot.workbench ? registry.get(slot.workbench) : undefined;
  if (!entry || entry.owner !== slot.plugin_id) return null;
  return <Suspense fallback={<p role="status">正在加载{slot.label}…</p>}>
    <entry.View key={slot.route_hash} routeHash={slot.route_hash} {...props} />
  </Suspense>;
}
