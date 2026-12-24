export const THEME_MODES = ["light", "dark", "system"] as const;
export const PALETTES = ["tide", "hearth", "ink"] as const;
export type ThemeMode = typeof THEME_MODES[number];
export type Palette = typeof PALETTES[number];
export type ResolvedTheme = Exclude<ThemeMode, "system">;

export type Appearance = { theme: ThemeMode; palette: Palette };
export const DARK_SCHEME_QUERY = "(prefers-color-scheme: dark)";
// Observe the effective mode, not the preference: system changes keep data-theme="system".
export const APPEARANCE_ATTRIBUTES = ["data-resolved-theme", "data-palette"];

export function readAppearance(storage: Pick<Storage, "getItem">): Appearance {
  let theme: string | null = null;
  let palette: string | null = null;
  try { theme = storage.getItem("theme"); } catch { /* storage may be blocked */ }
  try { palette = storage.getItem("palette"); } catch { /* storage may be blocked */ }
  return {
    theme: THEME_MODES.find(mode => mode === theme) ?? "light",
    palette: PALETTES.find(id => id === palette) ?? "tide",
  };
}

export function resolveTheme(theme: ThemeMode, systemDark: boolean): ResolvedTheme {
  return theme === "dark" || (theme === "system" && systemDark) ? "dark" : "light";
}

export function applyAppearance(doc: Document, { theme, palette }: Appearance, systemDark: boolean) {
  const root = doc.documentElement;
  root.dataset.theme = theme;
  root.dataset.resolvedTheme = resolveTheme(theme, systemDark);
  root.dataset.palette = palette;
  const canvas = doc.defaultView?.getComputedStyle(root).getPropertyValue("--bg-canvas").trim();
  if (canvas) doc.querySelector('meta[name="theme-color"]')?.setAttribute("content", canvas);
}

export function persistAppearance<K extends keyof Appearance>(key: K, value: Appearance[K]) {
  try { window.localStorage.setItem(key, value); } catch { /* preview still works in memory */ }
}

export function currentResolvedTheme(): ResolvedTheme {
  return document.documentElement.dataset.resolvedTheme === "dark" ? "dark" : "light";
}
