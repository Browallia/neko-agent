export const THEME_MODES = ["light", "dark", "system"] as const;
export const PALETTES = ["tide", "hearth", "ink"] as const;
export type ThemeMode = typeof THEME_MODES[number];
export type Palette = typeof PALETTES[number];
export type ResolvedTheme = Exclude<ThemeMode, "system">;

export type Appearance = { theme: ThemeMode; palette: Palette };
export const DARK_SCHEME_QUERY = "(prefers-color-scheme: dark)";
// Observe the effective mode, not the preference: system changes keep data-theme="system".
export const APPEARANCE_ATTRIBUTES = ["data-resolved-theme", "data-palette", "data-theme-revision"];

const SANDBOX_THEME_ALIASES = {
  "--neko-bg": "--bg-canvas",
  "--neko-surface": "--bg-surface",
  "--neko-elevated": "--bg-elevated",
  "--neko-sidebar": "--bg-sidebar",
  "--neko-hover": "--bg-hover",
  "--neko-text": "--text-primary",
  "--neko-text-muted": "--text-secondary",
  "--neko-text-body": "--text-body",
  "--neko-text-tertiary": "--text-tertiary",
  "--neko-border": "--border-default",
  "--neko-accent": "--accent-primary",
  "--neko-accent-soft": "--accent-soft",
  "--neko-on-accent": "--on-accent",
  "--neko-ok": "--status-ok",
  "--neko-warn": "--status-warn",
  "--neko-danger": "--status-danger",
  "--neko-chart-1": "--accent-primary",
  "--neko-chart-2": "--domain-work",
  "--neko-chart-3": "--domain-life",
  "--neko-chart-4": "--domain-stock",
  "--neko-chart-5": "--status-warn",
  "--neko-chart-6": "--status-danger",
  "--neko-font-sans": "--font-sans",
  "--neko-font-serif": "--font-serif",
  "--neko-font-mono": "--font-mono",
  "--neko-font-sandbox": "--font-sandbox",
  "--neko-radius-xs": "--radius-xs",
  "--neko-radius-sm": "--radius-sm",
  "--neko-radius-md": "--radius-md",
  "--neko-radius-lg": "--radius-lg",
  "--neko-radius-xl": "--radius-xl",
  "--neko-radius-pill": "--radius-pill",
  "--neko-radius-sandbox-kpi": "--radius-sandbox-kpi",
  "--neko-radius-sandbox-pill": "--radius-sandbox-pill",
  "--neko-shadow-card": "--shadow-card",
  "--neko-shadow-composer": "--shadow-composer",
  "--neko-shadow-popover": "--shadow-popover",
} as const;

export function readSandboxThemeAliases(style: Pick<CSSStyleDeclaration, "getPropertyValue">): Record<string, string> {
  return Object.fromEntries(Object.entries(SANDBOX_THEME_ALIASES)
    .map(([name, token]) => [name, style.getPropertyValue(token).trim()]));
}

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
  root.dataset.themeRevision = String(Number(root.dataset.themeRevision ?? 0) + 1);
  const canvas = doc.defaultView?.getComputedStyle(root).getPropertyValue("--bg-canvas").trim();
  if (canvas) {
    if (root.style.getPropertyValue("--initial-canvas") !== canvas) root.style.setProperty("--initial-canvas", canvas);
    doc.querySelector('meta[name="theme-color"]')?.setAttribute("content", canvas);
  }
}

export function persistAppearance<K extends keyof Appearance>(key: K, value: Appearance[K]) {
  try { window.localStorage.setItem(key, value); } catch { /* preview still works in memory */ }
}

export function currentResolvedTheme(): ResolvedTheme {
  return document.documentElement.dataset.resolvedTheme === "dark" ? "dark" : "light";
}
