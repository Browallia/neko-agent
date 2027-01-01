import { tr, getLocale, subscribeLanguage, type Locale } from "../i18n/index.ts";
import type { Api } from "../components/plugins";
import type { SubscribeEvents } from "../hooks/use-events";
import { APPEARANCE_ATTRIBUTES, currentResolvedTheme, readSandboxThemeAliases } from "../lib/theme.ts";
import { ownWorkbenchHash, type ComposeRequest, type PluginCompose } from "./workbench-context.ts";

import type { HostBridge, HostRoute, PluginRequest, ScopedEvent, ThemeSnapshot, ToastTone } from "../../../docs/workbench-bridge";
export type { HostBridge, PluginRequest, WorkbenchIsolation } from "../../../docs/workbench-bridge";

type Subscribe<T> = (listener: (value: T) => void) => () => void;

const encoder = new TextEncoder();
const PLUGIN_ID = /^[a-z0-9][a-z0-9-]{2,47}$/;
const MAX_REQUESTS = 16;
const MAX_REQUEST_BYTES = 4 * 1024 * 1024;
const REQUEST_HEADERS = ["accept", "content-type"];
const RESPONSE_HEADERS = ["content-type", "content-language", "cache-control"];
const METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"];

export function randomBridgeToken() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

function pickHeaders(headers: HeadersInit | undefined, allowed: string[]) {
  const input = new Headers(headers);
  const result = new Headers();
  for (const key of allowed) {
    const value = input.get(key);
    if (value !== null) result.set(key, value);
  }
  return result;
}

function scopedPath(pluginId: string, path: string) {
  if (!PLUGIN_ID.test(pluginId) || typeof path !== "string" || path.length > 8192 || /[\s\\#\u0000-\u001f\u007f-\u009f]/u.test(path)) {
    throw Error(tr("无效的插件 API 路径"));
  }
  const prefix = `plugins/${pluginId}/api/`;
  const full = path.startsWith("/api/" + prefix) ? path.slice(5) : path;
  const relative = full.startsWith(prefix) ? full.slice(prefix.length) : full;
  const pathname = relative.split("?", 1)[0];
  // Match the browser, proxy and ASGI decoding boundaries: no encoded or
  // double-encoded path delimiters, dot segments, scheme or route aliases.
  if (!pathname || /^[/.]/.test(pathname) ||
    pathname.includes("..") || pathname.includes("//") || /(?:^|\/)\.(?:\/|$)/.test(pathname) ||
    /[:;]|%(?:2e|2f|5c|25|3f|23|3a|3b|0[0-9a-f]|1[0-9a-f]|7f)/i.test(pathname)) {
    throw Error(tr("插件 API 路径超出作用域"));
  }
  const decoded = decodeURIComponent(pathname);
  if (/[\s\u0000-\u001f\u007f-\u009f]/u.test(decoded) || /^(?:plugins|api)(?:\/|$)/i.test(decoded)) {
    throw Error(tr("插件 API 路径超出作用域"));
  }
  return prefix + relative;
}

function pluginRequest(path: string, pluginId: string, init: PluginRequest = {}): [string, RequestInit] {
  const url = scopedPath(pluginId, path);
  const method = (init.method ?? "GET").toUpperCase();
  const body = init.body;
  const bytes = body == null ? 0 : typeof body === "string" ? encoder.encode(body).byteLength :
    body instanceof Blob ? body.size : body instanceof ArrayBuffer || ArrayBuffer.isView(body) ? body.byteLength : Infinity;
  if (!METHODS.includes(method) || bytes > MAX_REQUEST_BYTES || (method === "GET" && body != null)) {
    throw Error(tr("不支持的插件请求方法或请求体"));
  }
  return [url, { method, headers: pickHeaders(init.headers, REQUEST_HEADERS), body: body as BodyInit, redirect: "error", credentials: "omit" }];
}

export function createScopedPluginApi(pluginId: string, fetchHost: Api, options: {
  signal?: AbortSignal; trustedInput?: boolean; allowed?: boolean; onUnauthorized?: () => void;
} = {}): HostBridge["api"]["fetch"] {
  let active = 0;
  const sent = new WeakSet<Event>();
  return async (path, init) => {
    if (options.allowed === false) throw Error(tr("插件未声明 API 能力"));
    const [url, sanitized] = pluginRequest(path, pluginId, init);
    let target = url;
    if (init?.userInput || init?.userAction) {
      const event = init.userInput?.event ?? init.userAction;
      const editor = init.userInput?.editor;
      if (!(options.trustedInput && event instanceof Event && event.isTrusted && event.eventPhase !== Event.NONE && !sent.has(event)
        && navigator.userActivation?.isActive === true
        && (event.type === "submit" || event.type === "click"
          || (event instanceof KeyboardEvent && event.key === "Enter" && event.target === editor && !event.isComposing))
        && sanitized.method === "POST" && typeof sanitized.body === "string"
        && (!init.userInput || ((editor instanceof HTMLTextAreaElement || editor instanceof HTMLInputElement)
          && editor.isConnected && editor.value.trim() && JSON.parse(sanitized.body)?.text === editor.value.trim())))) {
        throw Error(tr("不支持的插件请求方法或请求体"));
      }
      sent.add(event);
      target = "session-input/" + pluginId + "/" + url.slice(("plugins/" + pluginId + "/api/").length);
      const headers = new Headers(sanitized.headers);
      headers.set("X-Neko-Interaction", init.userInput ? "editor" : "picker");
      sanitized.headers = headers;
      sanitized.credentials = "same-origin";
    }
    const signal = options.signal && init?.signal ? AbortSignal.any([options.signal, init.signal]) : options.signal ?? init?.signal;
    signal?.throwIfAborted();
    if (active >= MAX_REQUESTS) throw Error(tr("插件 API 在途请求过多"));
    active++;
    let released = false;
    function release() {
      if (released) return;
      released = true;
      active--;
      signal?.removeEventListener("abort", release);
    }
    signal?.addEventListener("abort", release, { once: true });
    try {
      const response = await fetchHost(target, { ...sanitized, signal });
      if (response.status === 401) {
        options.onUnauthorized?.();
        throw Error(tr("工作台的访问令牌已失效"));
      }
      signal?.throwIfAborted();
      const headers = pickHeaders(response.headers, RESPONSE_HEADERS);
      if (!response.body) {
        release();
        return new Response(null, { status: response.status, statusText: response.statusText, headers });
      }
      const reader = response.body.getReader();
      const cancel = () => { void reader.cancel().catch(() => {}); };
      signal?.addEventListener("abort", cancel, { once: true });
      const finish = () => {
        signal?.removeEventListener("abort", cancel);
        release();
      };
      const stream = new ReadableStream<Uint8Array>({
        async pull(controller) {
          try {
            signal?.throwIfAborted();
            const { done, value } = await reader.read();
            signal?.throwIfAborted();
            if (done) { controller.close(); finish(); }
            else controller.enqueue(value);
          } catch (error) { controller.error(error); finish(); }
        },
        cancel() { cancel(); finish(); },
      }, { highWaterMark: 0 });
      return new Response(stream, { status: response.status, statusText: response.statusText, headers });
    } catch (error) {
      release();
      throw error;
    }
  };
}

async function consumeResponse(response: Response,
  onChunk: Parameters<HostBridge["api"]["stream"]>[2]) {
  const reader = response.body?.getReader();
  if (reader) {
    try {
      for (;;) {
        const chunk = await reader.read();
        if (chunk.done) break;
        await onChunk(chunk.value);
      }
    } finally {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }
  return response;
}

export function createScopedPluginEvents(pluginId: string, subscribe: SubscribeEvents, signal?: AbortSignal): Subscribe<ScopedEvent> {
  return listener => {
    if (signal?.aborted) return () => {};
    const unsubscribe = subscribe(event => {
      if (signal?.aborted) return;
      if (event.type === "plugin_event" && event.plugin_id === pluginId) {
        const { type, plugin_id, event: name, payload, droppable } = event;
        listener({ type, plugin_id, event: name, payload: structuredClone(payload), droppable });
      } else if (event.type === "sync" || event.type === "offline" || event.type === "server_restarting") {
        listener({ type: event.type });
      }
    });
    const cleanup = () => {
      unsubscribe();
      signal?.removeEventListener("abort", cleanup);
    };
    signal?.addEventListener("abort", cleanup, { once: true });
    return cleanup;
  };
}

const UI_STORAGE_PREFIX = "neko.plugin_ui.";
const storageKey = (pluginId: string) => UI_STORAGE_PREFIX + pluginId;

export function prunePluginUiStorage(installed: ReadonlySet<string>) {
  try {
    const storage = window.localStorage;
    for (let i = storage.length - 1; i >= 0; i--) {
      const key = storage.key(i);
      if (key?.startsWith(UI_STORAGE_PREFIX) && !installed.has(key.slice(UI_STORAGE_PREFIX.length))) storage.removeItem(key);
    }
  } catch { /* storage unavailable */ }
}

export function clearPluginUiStorage(pluginId: string) {
  try { window.localStorage.removeItem(storageKey(pluginId)); } catch { /* unavailable */ }
}

export function createPluginStorage(pluginId: string, storage: Pick<Storage, "getItem" | "setItem">, signal?: AbortSignal): HostBridge["storage"] {
  if (!PLUGIN_ID.test(pluginId)) throw Error(tr("无效的插件 ID"));
  const namespace = storageKey(pluginId);
  function values(key: string) {
    signal?.throwIfAborted();
    if (typeof key !== "string" || !/^[a-z0-9_.:-]{1,120}$/i.test(key)) throw Error(tr("无效的工作台存储键"));
    const raw = JSON.parse(storage.getItem(namespace) ?? "[]") as [string, string][];
    return new Map(raw);
  }
  function save(items: Map<string, string>) {
    let bytes = 0;
    for (const [k, v] of items) bytes += encoder.encode(k).byteLength + encoder.encode(v).byteLength;
    if (items.size > 32 || bytes > 64 * 1024) throw Error(tr("工作台存储配额为 64 KiB、最多 32 个键"));
    storage.setItem(namespace, JSON.stringify([...items]));
  }
  return {
    async get(key) { return values(key).get(key) ?? null; },
    async set(key, value) {
      if (typeof value !== "string" || value.length > 64 * 1024) throw Error(tr("无效的工作台存储值"));
      save(values(key).set(key, value));
    },
    async remove(key) {
      const items = values(key);
      if (items.delete(key)) save(items);
    },
  };
}

function readTheme(): ThemeSnapshot {
  const root = document.documentElement;
  const computed = window.getComputedStyle(root);
  const tokens: Record<string, string> = {};
  for (let index = 0; index < computed.length; index++) {
    const key = computed.item(index);
    if (key.startsWith("--")) tokens[key] = computed.getPropertyValue(key).trim();
  }
  for (const [name, value] of Object.entries(readSandboxThemeAliases(computed))) tokens[name] ??= value;
  return {
    theme: currentResolvedTheme(), palette: root.dataset.palette ?? "tide",
    viewport: window.innerWidth <= 640 ? "mobile" : "desktop",
    width: window.visualViewport?.width ?? window.innerWidth, height: window.visualViewport?.height ?? window.innerHeight, tokens,
  };
}

function observeTheme(listener: (theme: ThemeSnapshot) => void) {
  let frame = 0;
  const update = () => {
    window.cancelAnimationFrame(frame);
    frame = window.requestAnimationFrame(() => listener(readTheme()));
  };
  const observer = new window.MutationObserver(update);
  observer.observe(document.documentElement, { attributes: true, attributeFilter: [...APPEARANCE_ATTRIBUTES, "style"] });
  window.addEventListener("resize", update);
  window.visualViewport?.addEventListener("resize", update);
  return () => {
    window.cancelAnimationFrame(frame);
    observer.disconnect();
    window.removeEventListener("resize", update);
    window.visualViewport?.removeEventListener("resize", update);
  };
}

export type WorkbenchActions = {
  renderSubtasks?: HostBridge["renderSubtasks"];
  compose(value: PluginCompose): void;
  writeHash(hash: string): void;
  openHostRoute(target: HostRoute): void;
  openView(id: string, params: Record<string, unknown>, signal: AbortSignal): void | Promise<void>;
  toast(message: string, tone: ToastTone): void;
};

function text(value: unknown, length: number, multiline = false) {
  return typeof value === "string" ? value.slice(0, length)
    .replace(multiline ? /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/g : /[\s\u0000-\u001f\u007f-\u009f]+/g, multiline ? "" : " ")
    .trim() : "";
}

export function createHostBridge(options: {
  pluginId: string; pluginName: string; routeHash: string; hash: string; api: HostBridge["api"]["fetch"];
  subscribeEvents: SubscribeEvents; viewIds: readonly string[]; signal: AbortSignal; actions: WorkbenchActions;
}) {
  const { pluginId, pluginName, routeHash, signal, actions } = options;
  const scopedEvents = createScopedPluginEvents(pluginId, options.subscribeEvents, signal);
  const routeListeners = new Set<(hash: string) => void>();
  const themeListeners = new Set<(theme: ThemeSnapshot) => void>();
  const localeListeners = new Set<(locale: Locale) => void>();
  let locale = getLocale();
  let theme = readTheme();
  let hash = ownWorkbenchHash(routeHash, options.hash) ? options.hash : routeHash;
  let lastCompose = -Infinity;
  let lastToast = -Infinity;
  if (!signal.aborted) {
    const stopLocale = subscribeLanguage(() => {
      if (locale === getLocale()) return;
      locale = getLocale();
      for (const listener of localeListeners) listener(locale);
    });
    const stopTheme = observeTheme(next => {
      theme = next;
      for (const listener of themeListeners) listener(next);
    });
    signal.addEventListener("abort", () => {
      stopTheme();
      stopLocale();
      localeListeners.clear();
      routeListeners.clear();
      themeListeners.clear();
    }, { once: true });
  }
  const notify = (message: string, tone: ToastTone) => {
    signal.throwIfAborted();
    if (message && performance.now() - lastToast >= 1000) {
      lastToast = performance.now();
      actions.toast(message, tone);
    }
  };
  function subscribe<T>(listeners: Set<(value: T) => void>, listener: (value: T) => void) {
    if (!signal.aborted) listeners.add(listener);
    return () => { listeners.delete(listener); };
  }
  const bridge: HostBridge = {
    bridgeVersion: "1.0",
    ...(actions.renderSubtasks && { renderSubtasks(element: HTMLElement, tasks: unknown[]) {
      signal.throwIfAborted();
      const unmount = actions.renderSubtasks!(element, tasks);
      const release = () => {
        signal.removeEventListener("abort", release);
        unmount();
      };
      signal.addEventListener("abort", release, { once: true });
      return release;
    } }),
    api: { fetch: options.api, stream: async (path, init, cb) => consumeResponse(await options.api(path, init), cb) },
    events: { subscribe: scopedEvents },
    chat: { async compose(payload) {
      signal.throwIfAborted();
      if (window.navigator.userActivation?.isActive === false) throw Error(tr("请从工作台交互发起草稿"));
      if (!payload || (payload.mode !== undefined && payload.mode !== "preserve")) throw Error(tr("无效的插件草稿请求"));
      const label = text(payload.quote?.label, 80);
      const link = payload.quote?.deep_link;
      const quote = label ? { label, summary: text(payload.quote?.summary, 400), entity_ref: text(payload.quote?.entity_ref, 120),
        deep_link: ownWorkbenchHash(routeHash, link) ? link : undefined } : undefined;
      const draft = text(payload.text, 1800, true);
      if (!draft && !quote) throw Error(tr("插件草稿为空"));
      if (performance.now() - lastCompose < 500) throw Error(tr("插件草稿请求过于频繁"));
      lastCompose = performance.now();
      actions.compose({ pluginId, pluginName, returnHash: quote?.deep_link ?? hash, text: draft, quote });
    } },
    nav: {
      getHash: () => hash,
      async setHash(value) {
        signal.throwIfAborted();
        if (!ownWorkbenchHash(routeHash, value)) throw Error(tr("路由超出当前工作台作用域"));
        actions.writeHash(value);
      },
      async openHostRoute(target) {
        signal.throwIfAborted();
        if (target?.kind === "main_chat" && (target.message_id === undefined ||
          (Number.isSafeInteger(target.message_id) && target.message_id > 0))) {
          actions.openHostRoute({ kind: "main_chat", message_id: target.message_id });
        } else if (target?.kind === "wiki" && (target.page_id === undefined ||
          (Number.isSafeInteger(target.page_id) && target.page_id > 0))) {
          actions.openHostRoute({ kind: "wiki", page_id: target.page_id });
        } else if (target?.kind === "plugin_settings") {
          actions.openHostRoute({ kind: "plugin_settings" });
        } else throw Error(tr("无效的宿主路由"));
      },
      subscribe: listener => subscribe(routeListeners, listener),
    },
    locale: { get: () => locale, subscribe: listener => subscribe(localeListeners, listener) },
    theme: { get: () => theme, subscribe: listener => subscribe(themeListeners, listener) },
    storage: createPluginStorage(pluginId, {
      getItem: key => window.localStorage.getItem(key), setItem: (key, value) => window.localStorage.setItem(key, value),
    }, signal),
    ui: {
      async toast(message, tone = "neutral") {
        notify(text(message, 120), ["ok", "warn", "danger", "info"].includes(tone) ? tone : "neutral");
      },
      async openView(id, params = {}) {
        signal.throwIfAborted();
        if (!options.viewIds.includes(id) || !params || typeof params !== "object" || Array.isArray(params) ||
          JSON.stringify(params).length > 8192) throw Error(tr("无效的插件看板或参数"));
        await actions.openView(id, params, signal);
      },
      async copyText(value, label) {
        signal.throwIfAborted();
        if (typeof value !== "string" || value.length > 8192 || encoder.encode(value).byteLength > 8192) throw Error(tr("剪贴板文本超出 8 KiB"));
        if (!navigator.clipboard) throw Error(tr("当前浏览器环境不可访问剪贴板"));
        await navigator.clipboard.writeText(value);
        if (!signal.aborted) notify(text(label, 100) || tr("已复制到剪贴板"), "ok");
      },
    },
  };
  return { bridge, setHash(next: string) {
    if (!signal.aborted && ownWorkbenchHash(routeHash, next) && hash !== next) {
      hash = next;
      for (const listener of routeListeners) listener(next);
    }
  } };
}

export function isWorkbenchHello(event: Pick<MessageEvent, "origin" | "source" | "data">, source: Window | null, token: string) {
  return source !== null && event.source === source && event.origin === "null" &&
    /^[0-9a-f]{32}$/.test(token) && event.data?.type === "neko:ready" && event.data.token === token;
}

// Send only the current messages over the private port. The serialized iframe
// has no host imports and can stay mounted across language changes.
function sandboxMessages() {
  return {
    unavailable: tr("工作台请求不可用"), compose: tr("请从工作台交互发起草稿"),
    invalidEntry: tr("工作台入口无效"), closed: tr("工作台已关闭"),
  };
}

type Boot = { js: string; css: string; routeHash: string };
type RpcFetch = { controller: AbortController; reader?: ReadableStreamDefaultReader<Uint8Array>; reading?: boolean };

export function connectWorkbenchPort(port: MessagePort, bridge: HostBridge, boot: Boot, signal: AbortSignal,
  onBoot: (ok: boolean) => void) {
  const requests = new Map<number, RpcFetch>();
  const pending = new Set<number>();
  const post = (message: object) => { if (!signal.aborted) port.postMessage(message); };
  const subscribe = [bridge.events.subscribe(value => post({ type: "event", value })),
    bridge.locale.subscribe(value => post({ type: "locale", value, messages: sandboxMessages() })),
    bridge.theme.subscribe(value => post({ type: "theme", value })),
    bridge.nav.subscribe(value => post({ type: "hash", value }))];
  const cancel = (id: number) => {
    const request = requests.get(id);
    requests.delete(id);
    request?.controller.abort();
    void request?.reader?.cancel().catch(() => {});
  };
  function close() {
    port.onmessage = null;
    port.close();
    for (const id of requests.keys()) cancel(id);
    subscribe.forEach(stop => stop());
    signal.removeEventListener("abort", close);
  }
  if (signal.aborted) return close();
  signal.addEventListener("abort", close, { once: true });
  let booted = false;
  async function dispatch(method: string, args: unknown[], id: number) {
    switch (method) {
      case "api.open": {
        if (requests.size >= MAX_REQUESTS || requests.has(id)) throw Error(tr("插件 API 在途请求过多"));
        const request: RpcFetch = { controller: new AbortController() };
        requests.set(id, request);
        try {
          const init = args[1] as PluginRequest | undefined;
          const response = await bridge.api.fetch(args[0] as string, {
            method: init?.method, headers: init?.headers, body: init?.body, signal: request.controller.signal,
          });
          request.controller.signal.throwIfAborted();
          request.reader = response.body?.getReader();
          if (!request.reader) requests.delete(id);
          return { status: response.status, statusText: response.statusText,
            headers: [...response.headers], body: Boolean(request.reader) };
        } catch (error) {
          requests.delete(id);
          throw error;
        }
      }
      case "api.read": {
        const key = args[0] as number;
        const request = requests.get(key);
        if (!request?.reader || request.reading) throw Error(tr("请求流不可用"));
        request.reading = true;
        try {
          const result = await request.reader.read();
          if (result.done) requests.delete(key);
          return result;
        } catch (error) {
          cancel(key);
          throw error;
        } finally { request.reading = false; }
      }
      case "api.cancel": return cancel(args[0] as number);
      case "chat.compose": return bridge.chat.compose(args[0] as ComposeRequest);
      case "nav.setHash": return bridge.nav.setHash(args[0] as string);
      case "nav.openHostRoute": return bridge.nav.openHostRoute(args[0] as HostRoute);
      case "storage.get": return bridge.storage.get(args[0] as string);
      case "storage.set": return bridge.storage.set(args[0] as string, args[1] as string);
      case "storage.remove": return bridge.storage.remove(args[0] as string);
      case "ui.toast": return bridge.ui.toast(args[0] as string, args[1] as ToastTone);
      case "ui.openView": return bridge.ui.openView(args[0] as string, args[1] as Record<string, unknown>);
      case "ui.copyText": return bridge.ui.copyText(args[0] as string, args[1] as string);
      default: throw Error(tr("不支持的工作台操作"));
    }
  }
  port.onmessage = async ({ data }) => {
    if (signal.aborted || !data) return;
    if (data.type === "closing") {
      onBoot(false);
      return;
    }
    if (data.type === "booted" && !booted) {
      booted = true;
      onBoot(data.ok === true);
      return;
    }
    const { id, method, args } = data;
    if (data.type !== "rpc" || !Number.isSafeInteger(id) || id < 1 || pending.has(id) || !Array.isArray(args) || args.length > 2) return;
    if (pending.size >= 64 && method !== "api.cancel") {
      post({ type: "result", id, error: tr("工作台请求过多") });
      return;
    }
    pending.add(id);
    try {
      post({ type: "result", id, value: await dispatch(method, args, id) });
    } catch {
      // Never relay raw host errors, which may contain request paths or secrets.
      post({ type: "result", id, error: tr("工作台操作未完成：请求无效、超出配额或已取消") });
    } finally { pending.delete(id); }
  };
  post({ type: "boot", ...boot, hash: bridge.nav.getHash(), theme: bridge.theme.get(), locale: bridge.locale.get(), messages: sandboxMessages() });
  return close;
}

// Serialized into the nonce-protected document. Keep self-contained: no host
// imports, secrets, or plugin-controlled HTML may enter this script.
function sandboxBootstrap(token: string, parentOrigin: string, consume: typeof consumeResponse,
  importModule: (url: string) => Promise<Record<string, unknown>>) {
  const script = document.currentScript as HTMLScriptElement | null;
  const root = document.getElementById("workbench")!;
  script?.remove();
  window.addEventListener("message", function accept(event) {
    if (event.source !== window.parent || event.origin !== parentOrigin || event.data?.type !== "neko:connect" ||
      event.data.token !== token || event.ports.length !== 1) return;
    window.removeEventListener("message", accept);
    const port = event.ports[0];
    let id = 0;
    let hash = "";
    let locale: Locale = "zh-CN";
    const localeListeners = new Set<(value: Locale) => void>();
    let messages: ReturnType<typeof sandboxMessages>;
    function applyLocale(value: Locale, next: typeof messages) {
      messages = next;
      locale = value;
      document.documentElement.lang = value;
      emit(localeListeners, value);
    }
    let theme: ThemeSnapshot;
    let booted = false;
    let closed = false;
    let applied = new Set<string>();
    const pending = new Map<number, { resolve(value: any): void; reject(reason: Error): void }>();
    const eventListeners = new Set<(event: ScopedEvent) => void>();
    const themeListeners = new Set<(theme: ThemeSnapshot) => void>();
    const hashListeners = new Set<(hash: string) => void>();
    function emit<T>(listeners: Set<(value: T) => void>, value: T) {
      for (const listener of listeners) listener(value);
    }
    function subscribe<T>(listeners: Set<(value: T) => void>, listener: (value: T) => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    }
    function rpc<T>(method: string, args: unknown[], key = ++id): Promise<T> {
      return new Promise((resolve, reject) => {
        if (closed || (pending.size >= 64 && method !== "api.cancel")) { reject(Error(messages.unavailable)); return; }
        pending.set(key, { resolve, reject });
        try { port.postMessage({ type: "rpc", id: key, method, args }); }
        catch (error) { pending.delete(key); reject(error); }
      });
    }
    async function fetchPlugin(path: string, init?: PluginRequest) {
      init?.signal?.throwIfAborted();
      const requestId = ++id;
      const signal = init?.signal;
      const cancel = () => rpc("api.cancel", [requestId]).catch(() => {});
      const abort = () => { void cancel(); };
      const finish = () => signal?.removeEventListener("abort", abort);
      signal?.addEventListener("abort", abort, { once: true });
      try {
        const { body, ...headers } = await rpc<{ status: number; statusText: string; headers: [string, string][]; body: boolean }>(
          "api.open", [path, { method: init?.method, headers: [...new Headers(init?.headers)], body: init?.body }], requestId);
        signal?.throwIfAborted();
        if (!body) { finish(); return new Response(null, headers); }
        const stream = new ReadableStream<Uint8Array>({
          async pull(controller) {
            try {
              signal?.throwIfAborted();
              const result = await rpc<ReadableStreamReadResult<Uint8Array>>("api.read", [requestId]);
              signal?.throwIfAborted();
              if (result.done) { finish(); controller.close(); }
              else controller.enqueue(result.value);
            } catch (error) { finish(); void cancel(); controller.error(error); }
          },
          async cancel() { finish(); await cancel(); },
        }, { highWaterMark: 0 });
        return new Response(stream, headers);
      } catch (error) { finish(); signal?.throwIfAborted(); throw error; }
    }
    function applyTheme(next: ThemeSnapshot) {
      theme = next;
      const documentRoot = document.documentElement;
      documentRoot.dataset.theme = documentRoot.dataset.resolvedTheme = next.theme;
      documentRoot.dataset.palette = next.palette;
      documentRoot.style.colorScheme = next.theme;
      const keys = new Set(Object.keys(next.tokens));
      for (const key of applied) if (!keys.has(key)) documentRoot.style.removeProperty(key);
      for (const key of keys) documentRoot.style.setProperty(key, next.tokens[key]);
      applied = keys;
      emit(themeListeners, next);
    }
    const bridge: HostBridge = {
      bridgeVersion: "1.0",
      api: { fetch: fetchPlugin, stream: async (path, init, onChunk) => consume(await fetchPlugin(path, init), onChunk) },
      events: { subscribe: listener => subscribe(eventListeners, listener) },
      chat: { compose: value => navigator.userActivation?.isActive === false ?
        Promise.reject(Error(messages.compose)) : rpc("chat.compose", [value]) },
      nav: { getHash: () => hash, subscribe: listener => subscribe(hashListeners, listener),
        setHash: value => rpc("nav.setHash", [value]), openHostRoute: value => rpc("nav.openHostRoute", [value]) },
      locale: { get: () => locale, subscribe: listener => subscribe(localeListeners, listener) },
      theme: { get: () => theme, subscribe: listener => subscribe(themeListeners, listener) },
      storage: { get: key => rpc("storage.get", [key]), set: (key, value) => rpc("storage.set", [key, value]),
        remove: key => rpc("storage.remove", [key]) },
      ui: { toast: (message, tone) => rpc("ui.toast", [message, tone]),
        openView: (viewId, params) => rpc("ui.openView", [viewId, params]),
        copyText: (value, label) => rpc("ui.copyText", [value, label]) },
    };
    port.onmessage = async ({ data }) => {
      if (data.type === "boot" && !booted) {
        booted = true;
        hash = data.hash;
        applyLocale(data.locale, data.messages);
        applyTheme(data.theme);
        const style = document.createElement("style");
        style.textContent = data.css;
        document.head.append(style);
        Object.defineProperty(window, "nekoBridge", { value: bridge });
        const url = URL.createObjectURL(new Blob([data.js], { type: "text/javascript" }));
        try {
          const mod = await importModule(url);
          const mount = mod.createWorkbench ?? mod.default;
          if (typeof mount !== "function") throw Error(messages.invalidEntry);
          await mount(bridge, root, data.routeHash);
          port.postMessage({ type: "booted", ok: true });
        } catch {
          port.postMessage({ type: "booted", ok: false });
        } finally { URL.revokeObjectURL(url); }
      } else if (data.type === "result") {
        const request = pending.get(data.id);
        if (!request) return;
        pending.delete(data.id);
        if (data.error) request.reject(Error(data.error));
        else request.resolve(data.value);
      } else if (data.type === "event") emit(eventListeners, data.value);
      else if (data.type === "locale") applyLocale(data.value, data.messages);
      else if (data.type === "theme") applyTheme(data.value);
      else if (data.type === "hash") { hash = data.value; emit(hashListeners, hash); }
    };
    window.addEventListener("pagehide", () => {
      closed = true;
      port.postMessage({ type: "closing" });
      port.close();
      for (const request of pending.values()) request.reject(Error(messages.closed));
      pending.clear();
    }, { once: true });
  });
  window.parent.postMessage({ type: "neko:ready", token }, parentOrigin);
}

export const WORKBENCH_SANDBOX = "allow-scripts allow-forms allow-downloads";

export function sandboxWorkbenchDocument(token: string, nonce: string, parentOrigin: string) {
  if (!/^[0-9a-f]{32}$/.test(token) || !/^[0-9a-f]{32}$/.test(nonce)) throw Error(tr("无效的工作台握手参数"));
  const csp = `default-src 'none'; script-src 'nonce-${nonce}' blob:; style-src 'unsafe-inline'; img-src data: blob:; ` +
    "font-src data:; connect-src 'none'; worker-src 'none'; frame-src 'none'; object-src 'none'; media-src 'none'; base-uri 'none'; form-action 'none'";
  // A literal loader avoids bundler helpers leaking into the serialized closure.
  return `<!DOCTYPE html><html lang="${getLocale()}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="${csp}"><style>html,body{margin:0;background:var(--bg-canvas);color:var(--text-primary);font-family:var(--font-sans,system-ui)}*,*::before,*::after{box-sizing:border-box}</style></head><body><main id="workbench"></main><script nonce="${nonce}">(${sandboxBootstrap.toString()})(${JSON.stringify(token)},${JSON.stringify(parentOrigin).replace(/</g, "\\u003c")},(${consumeResponse.toString()}),url=>import(url));</script></body></html>`;
}
