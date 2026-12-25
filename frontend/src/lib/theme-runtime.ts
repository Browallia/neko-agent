import { applyAppearance, resolveTheme, type Appearance, type Palette, type ResolvedTheme } from "./theme.ts";
import { setThemeAssets } from "./theme-assets.ts";

export type Tokens = Record<string, string>;
export type ThinkingTheme = { preset: "cat" | "minimal"; lines: string[] };
export type ThemeFont = { family: string; src: string; weight: string; style: "normal" | "italic" };
export type ThemePalette = {
  id: string;
  name: string;
  english_name?: string;
  description?: string;
  extends: Palette;
  tokens: Record<ResolvedTheme, Tokens>;
  swatches: Record<ResolvedTheme, [string, string, string]>;
  assets: Record<string, string>;
  fonts: ThemeFont[];
  motion: "default" | "gentle" | "still";
  thinking: ThinkingTheme;
  contrast_warnings: { mode: ResolvedTheme; foreground: string; background: string; ratio: number }[];
};
export type ThemeOverrides = Record<string, {
  extends?: Palette;
  tokens?: Partial<Record<ResolvedTheme | "shared", Tokens>>;
  assets?: Record<string, string | null>;
  thinking?: Partial<ThinkingTheme>;
}>;
export type PluginTheme = { plugin_id: string; fingerprint: string; palettes: ThemePalette[]; images: string[]; overrides?: ThemeOverrides; defaults?: ThemePalette[] };
export type ThemeChoice = ThemePalette & { key: string; pluginId: string; fingerprint: string; enabled: boolean };
export type AssetApi = (path: string, init?: RequestInit) => Promise<Response>;

export const THEME_CACHE = "neko.theme_cache.v1";
export const MAX_CACHE_BYTES = 8192;
const layerOrder = "@layer neko.tokens, neko.base, neko.theme, neko.guard;";
const hex = /^#[0-9a-f]{6}$/i;
const fontName = /^--font-(?:sans|serif|mono|sandbox)$/;
const fontPreset = /^(?:system|serif|mono)$/;
const radius = /^(?:0|[1-9][0-9]?)px$/;
const sceneFilter = /^(?:none|(?:hue-rotate\(-?\d{1,3}deg\)|(?:saturate|grayscale|contrast)\([012](?:\.\d{1,2})?\))(?: (?:hue-rotate\(-?\d{1,3}deg\)|(?:saturate|grayscale|contrast)\([012](?:\.\d{1,2})?\))){0,2})$/;
const colorNames = new Set((
  "bg-canvas bg-sidebar bg-surface bg-elevated bg-user-bubble bg-hover bg-active bg-code-dark " +
  "text-primary text-body text-secondary text-tertiary text-placeholder accent-primary accent-button on-accent " +
  "accent-hover accent-soft meter track available reserve border-subtle border-default domain-life domain-life-bg " +
  "domain-daily domain-daily-bg domain-work domain-work-bg domain-stock domain-stock-bg dream-accent status-ok " +
  "status-warn status-danger graph-concept graph-space graph-decision graph-review on-code-dark"
).split(" ").map(name => "--" + name));

export function scalarToken(name: string, value: unknown): value is string {
  if (typeof value !== "string" || value.length > 100 || /[;{}\\<>!@\x00-\x1f\x7f-\x9f]/.test(value)) return false;
  if (colorNames.has(name)) return hex.test(value);
  if (/^--radius-(?:xs|sm|md|lg|xl|bubble|sandbox-kpi)$/.test(name)) return radius.test(value);
  return name === "--scene-filter" && sceneFilter.test(value);
}

const motionTokens = {
  default: {},
  gentle: { "--turn": "240ms", "--slide": "260ms", "--expand": "300ms", "--page-enter": "320ms" },
  still: { "--turn": "1ms", "--slide": "1ms", "--expand": "1ms", "--page-enter": "1ms", "--color-time": "1ms" },
};
const assetTokens: Record<string, string> = {
  briefing_cat: "--briefing-cat", dream_cat: "--dream-cat",
  scene_coast_light: "--coast", scene_coast_dark: "--coast",
  scene_dream_light: "--dream-sea", scene_dream_dark: "--dream-sea",
  scene_air_light: "--air", scene_air_dark: "--air",
  sidebar_rest_light: "--companion", sidebar_rest_dark: "--companion",
  welcome_morning: "--morning-cat",
};

export function themeDeclarations(tokens: Tokens, fonts: ReadonlyMap<string, string> = new Map()): Tokens {
  const result: Tokens = {};
  for (const [name, value] of Object.entries(tokens)) {
    if (scalarToken(name, value)) result[name] = value;
    else if (fontName.test(name)) {
      if (fontPreset.test(value) && !/[\r\n]/.test(value)) {
        const family = value === "system" ? name.slice("--font-".length) : value;
        result[name] = `var(--neko-base-font-${family})`;
      } else {
        const match = /^"([A-Za-z][A-Za-z0-9 -]{0,39})", var\(--neko-base-font-(sans|serif|mono|sandbox)\)$/.exec(value);
        if (match) {
          const family = fonts.get(match[1]);
          result[name] = family ? `"${family}", var(--neko-base-font-${match[2]})` : `var(--neko-base-font-${match[2]})`;
        }
      }
    }
  }
  return result;
}

export function compileThemeCss(tokens: Tokens, motion: ThemePalette["motion"] = "default", previewId?: string) {
  const selector = previewId && /^[A-Za-z0-9_-]+$/.test(previewId) ? `[data-theme-preview="${previewId}"]` : ":root";
  return `@layer neko.theme { ${selector} { ${Object.entries({ ...tokens, ...motionTokens[motion] })
    .map(([name, value]) => `${name}: ${value};`).join(" ")} } }`;
}

export function baselineMode(location: Pick<Location, "search" | "hash">) {
  return new URLSearchParams(location.search).get("baseline-ui") === "1" || location.hash === "#baseline-ui";
}

export function persistThemeCache(storage: Pick<Storage, "setItem" | "removeItem">, choice: ThemeChoice) {
  const tokens = Object.fromEntries(Object.entries(choice.tokens).map(([mode, values]) =>
    [mode, Object.fromEntries(Object.entries(values).filter(([name, value]) => scalarToken(name, value)))]));
  const value = JSON.stringify({ key: choice.key, name: choice.name, fingerprint: choice.fingerprint,
    base: choice.extends, motion: choice.motion, tokens });
  if (new TextEncoder().encode(value).length <= MAX_CACHE_BYTES) storage.setItem(THEME_CACHE, value);
  else storage.removeItem(THEME_CACHE);
}

const types: Record<string, string> = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp", woff2: "font/woff2" };

export async function fetchThemeAsset(api: AssetApi, theme: Pick<ThemeChoice, "pluginId" | "fingerprint">, path: string, signal: AbortSignal) {
  const relative = path.split("/").map(encodeURIComponent).join("/");
  const response = await api(`plugins/${encodeURIComponent(theme.pluginId)}/theme/assets/${relative}?fingerprint=${encodeURIComponent(theme.fingerprint)}`,
    { signal, redirect: "error" });
  const blob = await response.blob();
  if (!blob.size || blob.size > 1024 * 1024 || blob.type !== types[path.split(".").pop()?.toLowerCase() ?? ""]) {
    throw Error("主题资源格式无效");
  }
  return blob;
}

function isExpectedProtectedRegion(element: Element) {
  if (element.closest('[inert], [hidden], [popover]:not(:popover-open), dialog:not([open]), details:not([open])')) return false;
  // The host hides a closed narrow-screen sidebar via CSS, including during resize.
  return !(element.closest('.shell:not(.mobile) > aside[data-neko-part="sidebar"]') &&
    element.ownerDocument.defaultView?.matchMedia("(max-width: 1023px)").matches);
}

function regionVisible(element: Element) {
  const view = element.ownerDocument.defaultView;
  const box = element.getBoundingClientRect();
  if (!view || box.width <= 0 || box.height <= 0) return false;
  for (let ancestor: Element | null = element; ancestor; ancestor = ancestor.parentElement) {
    const style = view.getComputedStyle(ancestor);
    if (style.display === "none" || style.visibility !== "visible" || Number(style.opacity) < .2) return false;
    if (ancestor.matches('dialog[open], [popover]:popover-open')) break;
  }
  return true;
}

export function protectedRegionHealthy(previouslyVisible: Iterable<Element>) {
  return [...previouslyVisible].every(element => !element.isConnected || !isExpectedProtectedRegion(element) || regionVisible(element));
}

export function createThemeRuntime(doc: Document, api: AssetApi, fail: (choice: ThemeChoice, collapsed: boolean) => void) {
  let request: AbortController | undefined;
  const urls = new Map<string, string>();
  const faces = new Set<FontFace>();
  const fontNames = new Map<string, string>();
  let input: { appearance: Appearance; choice: ThemeChoice; systemDark: boolean } | undefined;
  let sequence = 0;
  let frame = 0;
  const visibleBeforeRefresh = new Set<Element>();

  function stop() {
    request?.abort();
    request = undefined;
    if (frame) doc.defaultView?.cancelAnimationFrame(frame);
    frame = 0;
    visibleBeforeRefresh.clear();
    input = undefined;
    for (const url of urls.values()) URL.revokeObjectURL(url);
    for (const face of faces) doc.fonts.delete(face);
    urls.clear();
    faces.clear();
    fontNames.clear();
    setThemeAssets({});
  }

  function refresh(appearance: Appearance, systemDark: boolean, choice?: ThemeChoice, preserveBootstrap = false) {
    const bootstrap = doc.getElementById("neko-theme-bootstrap");
    if (!choice && preserveBootstrap && doc.documentElement.dataset.pluginPalette) return;
    const root = doc.documentElement;
    const mode = resolveTheme(appearance.theme, systemDark);
    let style = doc.getElementById("neko-plugin-theme");
    if (!choice) {
      style?.remove();
      if (bootstrap) bootstrap.textContent = layerOrder;
      delete root.dataset.pluginPalette;
      applyAppearance(doc, appearance, systemDark);
      return;
    }
    if (!style) {
      style = doc.createElement("style");
      style.id = "neko-plugin-theme";
      doc.head.append(style);
    }
    const assets = Object.fromEntries(Object.entries(choice.assets).flatMap(([slot, path]) =>
      urls.has(path) ? [[slot, urls.get(path)!]] : []));
    const declarations = themeDeclarations(choice.tokens[mode], fontNames);
    for (const [slot, url] of Object.entries(assets)) {
      const token = assetTokens[slot];
      if (token && (!/_(?:light|dark)$/.test(slot) || slot.endsWith("_" + mode))) declarations[token] = `url("${url}")`;
    }
    // Sample the live UI just before applying styles. Keep earlier samples only
    // until this frame's check so fast assets can't mask an initial collapse.
    for (const element of doc.querySelectorAll("[data-neko-protected]")) {
      if (isExpectedProtectedRegion(element) && regionVisible(element)) visibleBeforeRefresh.add(element);
    }
    if (bootstrap) bootstrap.textContent = layerOrder;
    style.textContent = layerOrder + compileThemeCss(declarations, choice.motion);
    root.dataset.pluginPalette = choice.key;
    applyAppearance(doc, { ...appearance, palette: choice.extends }, systemDark);
    setThemeAssets(assets);
    if (!frame) frame = doc.defaultView?.requestAnimationFrame(() => {
      frame = 0;
      const healthy = protectedRegionHealthy(visibleBeforeRefresh);
      visibleBeforeRefresh.clear();
      if (input?.choice === choice && !healthy) fail(choice, true);
    }) ?? 0;
  }

  return {
    stop,
    apply(appearance: Appearance, systemDark: boolean, choice?: ThemeChoice, preserveBootstrap = false) {
      if (input?.choice !== choice) stop();
      if (!choice) {
        refresh(appearance, systemDark, undefined, preserveBootstrap);
        return;
      }
      input = { appearance, choice, systemDark };
      refresh(appearance, systemDark, choice);
      if (request) return;
      const controller = request = new AbortController();
      const { signal } = controller;
      const generation = ++sequence;
      const images = [...new Set(Object.values(choice.assets))];
      const files = new Map([...new Set([...images, ...choice.fonts.map(font => font.src)])]
        .map(path => [path, fetchThemeAsset(api, choice, path, signal)]));
      const update = () => {
        if (input && !signal.aborted) refresh(input.appearance, input.systemDark, input.choice);
      };
      const unavailable = (error: unknown) => {
        const status = (error as { status?: number } | null)?.status;
        if (!signal.aborted && (status === 404 || status === 409)) fail(choice, false);
      };
      for (const path of images) {
        void files.get(path)!.then(blob => {
          if (signal.aborted) return;
          urls.set(path, URL.createObjectURL(blob));
          update();
        }).catch(unavailable);
      }
      for (const font of choice.fonts) {
        void files.get(font.src)!.then(async blob => {
          if (signal.aborted) return;
          const family = `NekoTheme-${generation}-${choice.fonts.findIndex(face => face.family === font.family)}`;
          let url = urls.get(font.src);
          if (!url) {
            url = URL.createObjectURL(blob);
            urls.set(font.src, url);
          }
          const face = new FontFace(family, `url("${url}")`, { style: font.style, weight: font.weight });
          await face.load();
          if (signal.aborted) return;
          doc.fonts.add(face);
          faces.add(face);
          fontNames.set(font.family, family);
          update();
        }).catch(unavailable);
      }
    },
  };
}
