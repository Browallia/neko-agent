/** Neko HostBridge v1 — can be copied into standalone plugin packages. */
export type ComposeRequest = {
  text?: string;
  mode?: "preserve";
  quote?: { label: string; summary?: string; entity_ref?: string; deep_link?: string };
};

export type WorkbenchIsolation = "sandbox_iframe" | "trusted_esm";
export type ScopedEvent = { type: "plugin_event"; plugin_id: string; event: string; payload: Record<string, unknown>; droppable: boolean } |
  { type: "sync" | "offline" | "server_restarting" };
export type ThemeSnapshot = {
  theme: "light" | "dark";
  palette: string;
  viewport: "desktop" | "mobile";
  width: number;
  height: number;
  tokens: Record<string, string>;
};
export type HostRoute = { kind: "main_chat"; message_id?: number } |
  { kind: "wiki"; page_id?: number } | { kind: "plugin_settings" };
export type ToastTone = "neutral" | "ok" | "warn" | "danger" | "info";
type Unsubscribe = () => void;
type Subscribe<T> = (listener: (value: T) => void) => Unsubscribe;
export type PluginRequest = Pick<RequestInit, "method" | "signal"> & {
  /** Trusted ESM only. Send during the native submit, click or Enter event. */
  userInput?: { event: Event; editor: HTMLTextAreaElement | HTMLInputElement };
  headers?: HeadersInit;
  body?: string | Blob | ArrayBuffer | ArrayBufferView | null;
};

export interface HostBridge {
  /** Trusted workbenches only. Mount host task cards and release them when the view changes. */
  renderSubtasks?(element: HTMLElement, tasks: unknown[]): () => void;
  readonly bridgeVersion: "1.0";
  api: {
    fetch(path: string, init?: PluginRequest): Promise<Response>;
    stream(path: string, init: PluginRequest | undefined, onChunk: (chunk: Uint8Array) => void | Promise<void>): Promise<Response>;
  };
  events: { subscribe: Subscribe<ScopedEvent> };
  /** Stages a draft on explicit user interaction. Never sends chat. */
  chat: { compose(payload: ComposeRequest): Promise<void> };
  nav: {
    getHash(): string;
    setHash(hash: string): Promise<void>;
    openHostRoute(target: HostRoute): Promise<void>;
    subscribe: Subscribe<string>;
  };
  /** Resolved interface language; never the preference “auto”. */
  locale: { get(): "zh-CN" | "en"; subscribe: Subscribe<"zh-CN" | "en"> };
  theme: { get(): ThemeSnapshot; subscribe: Subscribe<ThemeSnapshot> };
  storage: { get(key: string): Promise<string | null>; set(key: string, value: string): Promise<void>; remove(key: string): Promise<void> };
  ui: {
    toast(message: string, tone?: ToastTone): Promise<void>;
    openView(viewId: string, params?: Record<string, unknown>): Promise<void>;
    copyText(text: string, label?: string): Promise<void>;
  };
}

/** Sandbox packages export this function as createWorkbench or the default export. */
export type MountSandboxWorkbench = (bridge: HostBridge, root: HTMLElement, routeHash: string) => void | Promise<void>;

declare global {
  interface Window { readonly nekoBridge?: HostBridge }
}
