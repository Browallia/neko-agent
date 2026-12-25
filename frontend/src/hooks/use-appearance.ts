import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  DARK_SCHEME_QUERY, PALETTES, persistAppearance, readAppearance,
  type ThemeMode, type Palette,
} from "../lib/theme";
import { baselineMode, createThemeRuntime, persistThemeCache, themeBlockKey, THEME_CACHE, type AssetApi, type ThemeChoice } from "../lib/theme-runtime.ts";
import type { Plugin } from "../components/plugins";

function readStorage(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}

export function useAppearance() {
  const [appearance, setAppearance] = useState(() => readAppearance({ getItem: readStorage }));
  const [selection, setSelection] = useState(() => readStorage("palette") ?? "tide");
  const [baseline, setBaseline] = useState(() => baselineMode(window.location));

  const select = useCallback((key: string) => {
    setSelection(key);
    const palette = PALETTES.find(id => id === key) ?? "tide";
    setAppearance(previous => ({ ...previous, palette }));
    try {
      if (!key.startsWith("plugin:")) localStorage.removeItem(THEME_CACHE);
      localStorage.setItem("palette", key);
    } catch { /* appearance can still change in memory */ }
  }, []);

  useEffect(() => {
    function synchronize(event: StorageEvent) {
      if (event.key !== null && !["theme", "palette", THEME_CACHE].includes(event.key)) return;
      setAppearance(readAppearance({ getItem: readStorage }));
      setSelection(readStorage("palette") ?? "tide");
    }
    function escape() { setBaseline(baselineMode(window.location)); }
    window.addEventListener("storage", synchronize);
    window.addEventListener("hashchange", escape);
    window.addEventListener("popstate", escape);
    return () => {
      window.removeEventListener("storage", synchronize);
      window.removeEventListener("hashchange", escape);
      window.removeEventListener("popstate", escape);
    };
  }, []);

  return {
    ...appearance, selection, select, baseline,
    setTheme(theme: ThemeMode) {
      setAppearance(previous => ({ ...previous, theme }));
      persistAppearance("theme", theme);
    },
    setPalette(palette: Palette) { select(palette); },
    exitBaseline() {
      const url = new URL(window.location.href);
      url.searchParams.delete("baseline-ui");
      if (url.hash === "#baseline-ui") url.hash = "";
      window.history.replaceState(window.history.state, "", url);
      setBaseline(false);
    },
  };
}

export type AppearanceControls = ReturnType<typeof useAppearance>;

export function usePluginAppearance(controls: AppearanceControls, plugins: Plugin[] | undefined,
  api: AssetApi, locked: boolean, onFallback: (name: string) => void) {
  const { selection, select, baseline, theme, palette } = controls;
  const [blocked, setBlocked] = useState(() => {
    try { return new Set<string>(JSON.parse(readStorage("neko.theme_blocked.v1") ?? "[]")); }
    catch { return new Set<string>(); }
  });
  const choices = useMemo<ThemeChoice[]>(() => (plugins ?? []).flatMap(item => item.theme?.palettes.map(palette => ({
    ...palette,
    key: `plugin:${item.manifest.id}:${palette.id}`, pluginId: item.manifest.id, fingerprint: item.fingerprint,
    enabled: item.enabled && item.status === "active" && !item.requires_trust && !blocked.has(themeBlockKey(item.manifest.id, item.fingerprint, palette.custom_css)) &&
      !(!palette.custom_css && blocked.has(`${item.manifest.id}:${item.fingerprint}`)),
  })) ?? []), [plugins, blocked]);
  const selected = choices.find(choice => choice.key === selection);
  const canDisableSelected = Boolean(selected && plugins?.some(item =>
    item.manifest.id === selected.pluginId && item.enabled));
  // Ignore catalog updates unrelated to the current theme, including workbench badges.
  const choiceJson = selected?.enabled ? JSON.stringify(selected) : "";
  const choice = useMemo<ThemeChoice | undefined>(() => choiceJson ? JSON.parse(choiceJson) : undefined, [choiceJson]);
  const failure = useRef<(theme: ThemeChoice, collapsed: boolean) => void>(() => {});
  const runtime = useMemo(() => createThemeRuntime(document, api, (candidate, collapsed) => failure.current(candidate, collapsed)), [api]);

  failure.current = (candidate, collapsed) => {
    runtime.stop();
    runtime.apply({ theme, palette: "tide" }, matchMedia(DARK_SCHEME_QUERY).matches);
    if (collapsed) {
      const blockedKeys = new Set(blocked).add(themeBlockKey(candidate.pluginId, candidate.fingerprint, candidate.custom_css));
      setBlocked(blockedKeys);
      try { localStorage.setItem("neko.theme_blocked.v1", JSON.stringify([...blockedKeys].slice(-32))); }
      catch { /* the current session still falls back */ }
    }
    select("tide");
    onFallback(candidate.name);
  };
  useLayoutEffect(() => () => runtime.stop(), [runtime]);
  useLayoutEffect(() => {
    const root = document.documentElement;
    if (baseline) root.dataset.baselineUi = "1";
    else delete root.dataset.baselineUi;
    const system = matchMedia(DARK_SCHEME_QUERY);
    const pluginSelected = selection.startsWith("plugin:");
    const apply = () => runtime.apply(
      { theme, palette: baseline || (pluginSelected && (!choice || locked)) ? "tide" : palette },
      system.matches, baseline || locked ? undefined : choice,
      pluginSelected && !plugins && !baseline && !locked && root.dataset.pluginPalette === selection,
    );
    apply();
    if (choice && !baseline && !locked && root.dataset.pluginPalette === choice.key) {
      try { persistThemeCache(localStorage, choice); } catch { /* storage may be blocked */ }
    }
    if (plugins && pluginSelected && !choice && !baseline && !locked) {
      select("tide");
      onFallback(selected?.name ?? selection.split(":")[1]);
    }
    window.addEventListener("pagehide", runtime.stop);
    window.addEventListener("pageshow", apply);
    if (theme === "system") system.addEventListener("change", apply);
    return () => {
      window.removeEventListener("pagehide", runtime.stop);
      window.removeEventListener("pageshow", apply);
      system.removeEventListener("change", apply);
    };
  }, [baseline, choice, locked, palette, !!plugins, runtime, select, selection, selected?.name, theme, onFallback]);

  return { choices, current: baseline || locked ? undefined : choice, selected, canDisableSelected, stop: runtime.stop };
}
