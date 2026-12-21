import { useCallback, useEffectEvent, useLayoutEffect, useRef } from "react";

export function isPluginHash(hash: string) {
  return hash === "#plugins" || hash.startsWith("#plugins/");
}

type Entry<View> = { index: number; hash: string; view: View; target?: number };

function readEntry<View>(): Entry<View> | undefined {
  const entry = window.history.state?.nekoPluginNavigation;
  if (entry?.hash === window.location.hash && Number.isSafeInteger(entry.index)) return entry;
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

    const next = entry ?? {
      index: previous.index + 1,
      hash,
      view: isPluginHash(hash) ? pluginView : resolveHash?.(hash) ?? fallback,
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
