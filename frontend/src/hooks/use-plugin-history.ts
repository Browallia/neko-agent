import { useCallback, useEffectEvent, useLayoutEffect, useRef, useState, type RefObject } from "react";

export function isPluginHash(hash: string) {
  return hash === "#plugins" || hash.startsWith("#plugins/");
}

type Routes = readonly { route_hash: string }[];

// Use the route prefix as a stable view key. Display labels can change or
// collide with a built-in page or another plugin.
function workspaceRoute(hash: string, routes?: Routes) {
  const prefix = hash.split(/[/?]/, 1)[0];
  return routes?.find(slot => slot.route_hash === prefix)?.route_hash;
}

export function initialView(hash: string, routes?: Routes) {
  return isPluginHash(hash) ? "插件" : workspaceRoute(hash, routes) ?? "主会话";
}

type Entry<View> = { index: number; hash: string; view: View };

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
  onNavigate: (next: View, hash: string) => boolean, resolveRoute?: (hash: string) => View | undefined) {
  const current = useRef<Entry<View> | undefined>(undefined);
  const restoring = useRef(false);
  const write = useCallback((next: View, hash: string, replace = false) => {
    const previous = current.current;
    if (previous?.hash === hash && previous.view === next) return;
    const entry = { view: next, hash, index: (previous?.index ?? 0) + (replace ? 0 : 1) };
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
      view: isPluginHash(hash) ? pluginView : resolveRoute?.(hash) ??
        (hash || entry?.view.startsWith("#") ? fallback : entry?.view ?? fallback),
    };
    if (onNavigate(next.view, hash)) {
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
  showView: (next: string, id?: number) => void, routes: Routes | undefined) {
  const [workspaceHash, setWorkspaceHash] = useState(() => window.location.hash);
  function allow(hash: string) {
    return view !== "插件" || guard.current?.(hash) !== false;
  }
  const write = usePluginHistory(view, "插件", "主会话", (next, hash) => {
    if (!allow(hash)) return false;
    setWorkspaceHash(hash);
    if (next !== view) showView(next);
    return true;
  }, hash => workspaceRoute(hash, routes));

  // Deep links arrive before the authenticated catalog. Reconcile the current
  // URL (not the launch URL) and retire a disabled workbench without pushing
  // another entry that the browser Back button would immediately revisit.
  useLayoutEffect(() => {
    if (!routes) return;
    const hash = window.location.hash;
    if (isPluginHash(hash)) return;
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
    const route = workspaceRoute(next, routes);
    if (next.startsWith("#") && !route) return;
    const leavingRoute = view === "插件" || view.startsWith("#");
    const hash = next === "插件" ? "#plugins" : route ?? "";
    if (!allow(hash)) return;
    write(next, hash, !leavingRoute && !hash);
    if (route) setWorkspaceHash(hash);
    showView(next, id);
  }

  return { go, writePluginHash, workspaceHash, writeWorkspaceHash };
}
