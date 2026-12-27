import { parseTopicHash } from "../lib/topic-navigation.ts";
import { useCallback, useEffectEvent, useLayoutEffect, useRef, useState, type RefObject } from "react";

export function isPluginHash(hash: string) {
  return hash === "#plugins" || hash.startsWith("#plugins/");
}

export const pluginImportRoute = "#plugins/import";

export function isPluginImportHash(hash: string) {
  return hash === pluginImportRoute || hash.startsWith(pluginImportRoute + "?");
}

type Routes = readonly { route_hash: string }[];

// Use the route prefix as a stable view key. Display labels can change or
// collide with a built-in page or another plugin.
function workspaceRoute(hash: string, routes?: Routes) {
  const prefix = hash.split(/[/?]/, 1)[0];
  return routes?.find(slot => slot.route_hash === prefix)?.route_hash;
}

export function initialView(hash: string, routes?: Routes) {
  return isPluginHash(hash) ? "插件" : parseTopicHash(hash) ? hash : workspaceRoute(hash, routes) ?? "主会话";
}

type Entry<View> = { index: number; hash: string; view: View; target?: number };

function readEntry<View>(): Entry<View> | undefined {
  const entry = window.history.state?.nekoPluginNavigation;
  if (entry?.hash === window.location.hash && Number.isSafeInteger(entry.index) && typeof entry.view === "string") return entry;
}

function writeEntry<View>(entry: Entry<View>, replace: boolean) {
  const url = new URL(window.location.href);
  url.hash = entry.hash;
  const state = { ...window.history.state, nekoPluginNavigation: entry };
  if (replace) window.history.replaceState(state, "", url);
  else window.history.pushState(state, "", url);
}

export function usePluginHistory<View extends string>(view: View, pluginView: View, fallback: View,
  onNavigate: (next: View, hash: string, target?: number) => boolean,
  resolveHash?: (hash: string) => View | undefined) {
  const current = useRef<Entry<View> | undefined>(undefined);
  const restoring = useRef(false);
  const write = useCallback((next: View, hash: string, replace = false, target?: number) => {
    const previous = current.current;
    if (previous?.hash === hash && previous.view === next && previous.target === target) return;
    const entry = { view: next, hash, target, index: (previous?.index ?? 0) + (replace ? 0 : 1) };
    writeEntry(entry, replace);
    current.current = entry;
  }, []);

  const initialize = useEffectEvent(() => {
    if (current.current) return;
    current.current = {
      index: readEntry<View>()?.index ?? 0,
      hash: window.location.hash,
      view,
    };
    writeEntry(current.current, true);
  });

  const traverse = useEffectEvent(() => {
    const previous = current.current!;
    const hash = window.location.hash;
    const entry = readEntry<View>();
    if (entry?.index === previous.index && hash === previous.hash) {
      restoring.current = false;
      return;
    }
    if (restoring.current) return;

    const next = {
      index: entry?.index ?? previous.index + 1,
      hash,
      view: isPluginHash(hash) ? pluginView : resolveHash?.(hash) ??
        (hash || entry?.view.startsWith("#") ? fallback : entry?.view ?? fallback),
    };
    if (onNavigate(next.view, hash, entry?.target)) {
      current.current = next;
      if (!entry) writeEntry(next, true);
    } else if (entry && entry.index !== previous.index) {
      restoring.current = true;
      window.history.go(previous.index - entry.index);
    } else {
      // Hash edits and entries without a stored index cannot be reversed by a known offset.
      current.current = { ...previous, index: next.index };
      writeEntry(current.current, true);
    }
  });

  useLayoutEffect(() => {
    initialize();
    const sync = () => traverse();
    window.addEventListener("popstate", sync);
    window.addEventListener("hashchange", sync);
    return () => {
      window.removeEventListener("popstate", sync);
      window.removeEventListener("hashchange", sync);
    };
  }, []);

  return write;
}

export function useAppHistory(view: string, guard: RefObject<((hash: string) => boolean) | null>,
  showView: (next: string, id?: number) => void, routes: Routes | undefined, wiki?: {
    guard: RefObject<((hash: string) => boolean) | null>;
    matches: (hash: string) => boolean;
    restore: (hash: string) => void;
    open: () => boolean;
  }) {
  const [workspaceHash, setWorkspaceHash] = useState(() => window.location.hash);
  function allow(hash: string) {
    if (view === "Wiki") return wiki?.guard.current?.(hash) !== false;
    return view !== "插件" || guard.current?.(hash) !== false;
  }
  const write = usePluginHistory(view, "插件", "主会话", (next, hash, id) => {
    if (!allow(hash)) return false;
    if (next === "Wiki") wiki?.restore(hash);
    setWorkspaceHash(hash);
    if (next !== view || id !== undefined) showView(next, id);
    return true;
  }, hash => wiki?.matches(hash) ? "Wiki" : parseTopicHash(hash) ? hash : workspaceRoute(hash, routes));

  // Deep links arrive before the authenticated catalog. Reconcile the current
  // URL (not the launch URL) and retire a disabled workbench without pushing
  // another entry that the browser Back button would immediately revisit.
  useLayoutEffect(() => {
    if (!routes) return;
    const hash = window.location.hash;
    if (hash === "#baseline-ui" || isPluginHash(hash) || wiki?.matches(hash) || parseTopicHash(hash)) return;
    const route = workspaceRoute(hash, routes);
    if (route && route !== view) {
      write(route, hash, true);
      setWorkspaceHash(hash);
      showView(route);
    } else if (!route && (view.startsWith("#") || (view === "主会话" && /^#[a-z][a-z0-9-]{1,31}([/?]|$)/.test(hash)))) {
      write("主会话", "", true);
      setWorkspaceHash("");
      if (view !== "主会话") showView("主会话");
    }
  }, [routes, view, workspaceHash, write]);

  const writePluginHash = useCallback((hash: string, replace?: boolean) => {
    write("插件", hash, replace);
  }, [write]);
  const writeWorkspaceHash = useCallback((hash: string) => {
    if (workspaceRoute(hash, routes) !== view) return;
    write(view, hash);
    setWorkspaceHash(hash);
  }, [write, routes, view]);

  function go(next: string, id?: number) {
    if (next === "Wiki" && wiki) return wiki.open();
    const route = parseTopicHash(next) ? next : workspaceRoute(next, routes);
    if (next.startsWith("#") && !route) return false;
    const leavingRoute = view === "插件" || view === "Wiki" || view.startsWith("#");
    const currentHash = window.location.hash;
    const pluginHash = view === "插件" && isPluginImportHash(currentHash) ? currentHash : "#plugins";
    const hash = next === "插件" ? pluginHash : route ? next : "";
    if (!allow(hash)) return false;
    write(route ?? next, hash, !leavingRoute && !hash, id);
    if (route) setWorkspaceHash(hash);
    showView(route ?? next, id);
    return true;
  }

  return { go, writePluginHash, workspaceHash, writeWorkspaceHash, write, allow };
}
