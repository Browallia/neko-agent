import { tr } from "../i18n/index.ts";
import { wallpaperDeclarations, wallpaperView, type Wallpaper } from "./theme-wallpaper.ts";
import type { Textures } from "./theme-textures.ts";
import { applyAppearance, resolveTheme, type Appearance, type Palette, type ResolvedTheme } from "./theme.ts";
import { setThemeAssets } from "./theme-assets.ts";

export type Tokens = Record<string, string>;
export type ThinkingTheme = { preset: "cat" | "minimal"; lines: string[] };
export type ThemeFont = { family: string; src: string; weight: string; style: "normal" | "italic" };
export type PackageThemeCss = { css: string; assets: string[]; rule_count: number; bytes: number; config_hash: string };
export type ThemePalette = {
  id: string;
  name: string;
  english_name?: string;
  description?: string;
  extends: Palette;
  tokens: Record<ResolvedTheme, Tokens>;
  swatches: Record<ResolvedTheme, [string, string, string]>;
  assets: Record<string, string>;
  wallpaper?: Wallpaper | null;
  fonts: ThemeFont[];
  motion: "default" | "gentle" | "still";
  thinking: ThinkingTheme;
  has_package_styles?: boolean;
  custom_css?: PackageThemeCss;
  preview_css?: string;
  package_style_paths?: string[];
  contrast_warnings: { mode: ResolvedTheme; foreground: string; background: string; ratio: number }[];
};
export type ThemeOverrides = Record<string, {
  extends?: Palette;
  tokens?: Partial<Record<ResolvedTheme | "shared", Tokens>>;
  assets?: Record<string, string | null>;
  wallpaper?: Wallpaper | null;
  thinking?: Partial<ThinkingTheme>;
  disable_package_styles?: boolean;
  textures?: Textures;
  custom_css?: string;
}>;
export type ThemeUpload = { id: string; ref: string; name: string; size_bytes: number };
export type UploadUsage = { count: number; max_count: number; used_bytes: number; max_bytes: number };
export const isUploadRef = (path: string) => /^user\/usr_[a-f0-9]{24}\.(?:png|jpg|webp)$/.test(path);
export type PluginTheme = { plugin_id: string; fingerprint: string; palettes: ThemePalette[]; images: string[]; uploads?: ThemeUpload[]; upload_usage?: UploadUsage; overrides?: ThemeOverrides; defaults?: ThemePalette[]; has_custom_css?: boolean; package_styles?: Record<string, string> };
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

// Defense in depth only: the server's AST compiler owns the CSS policy.
export function safeCompiledCss(css: unknown): css is string {
  const wrapper = "@layer neko.theme {\n";
  if (typeof css !== "string" || !css.startsWith(wrapper) || !css.endsWith("\n}")) return false;
  const body = css.slice(wrapper.length, -1);
  if (/[<\\!\x00-\x08\x0b-\x1f\x7f-\x9f]|-->|\burl\s*\(|\/\*|@(?!(?:media|supports|keyframes) )/i.test(body)) return false;
  // The canonical grammar emits braces only for blocks, never in literals.
  let depth = 0;
  for (const brace of body.matchAll(/[{}]/g)) {
    if (brace[0] === "{") depth++;
    else if (--depth < 0) return false;
  }
  return depth === 0;
}

export function themeBlockKey(pluginId: string, fingerprint: string, css?: PackageThemeCss) {
  return `${pluginId}:${fingerprint}:${css?.config_hash ?? ""}`;
}

export function assetDeclarations(css: Pick<PackageThemeCss, "assets"> | undefined, fonts: ThemeFont[],
  urls: ReadonlyMap<string, string>, fontNames: ReadonlyMap<string, string>) {
  const tokens: Tokens = {};
  css?.assets.forEach((path, index) => {
    const url = urls.get(path);
    if (url) tokens[`--neko-theme-css-asset-${index}`] = `url("${url}")`;
  });
  fonts.forEach((font, index) => {
    const name = fontNames.get(font.family);
    if (name) tokens[`--neko-theme-font-${index}`] = `"${name}", var(--neko-base-font-sans)`;
  });
  return tokens;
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

export async function fetchThemeAsset(api: AssetApi, theme: Pick<ThemeChoice, "pluginId" | "fingerprint">, path: string, signal: AbortSignal, wallpaper = false) {
  const suffix = path.split(".").pop()?.toLowerCase() ?? "";
  const parts = path.split("/");
  const uploaded = isUploadRef(path);
  if (!/^[a-z0-9][a-z0-9-]{2,47}$/.test(theme.pluginId) || !Object.hasOwn(types, suffix) ||
    path.length > 512 || parts.length < 2 || (!uploaded && parts[0] !== "assets") ||
    /[\\:?#\x00-\x1f\x7f-\x9f]|%[0-9a-f]{2}/i.test(path) || parts.some(part => !part || part.startsWith("."))) {
    throw Error(tr("主题资源路径无效"));
  }
  signal.throwIfAborted();
  const relative = parts.map(encodeURIComponent).join("/");
  const target = uploaded ? `uploads/${parts[1]}` : `assets/${relative}?fingerprint=${encodeURIComponent(theme.fingerprint)}`;
  const response = await api(`plugins/${encodeURIComponent(theme.pluginId)}/theme/${target}`,
    { signal, redirect: "error" });
  if (!response.ok) throw Object.assign(new Error(tr("无法加载主题资源")), { status: response.status });
  const blob = await response.blob();
  if (!blob.size || blob.size > (uploaded && wallpaper ? 4 : 1) * 1024 * 1024 || blob.type !== types[suffix]) {
    throw Error(tr("主题资源格式无效"));
  }
  return blob;
}

const protectedRegion = "[data-neko-protected]";
const popover = "[popover]:popover-open";
const openSurface = `dialog[open], ${popover}`;
const criticalEntry = 'button[data-neko-protected="appearance-picker"], [data-neko-protected="baseline-banner"]';

function isExpectedProtectedRegion(element: Element) {
  if (element.closest('[inert], [hidden], [popover]:not(:popover-open), dialog:not([open]), details:not([open])')) return false;
  if (!element.ownerDocument.defaultView?.matchMedia("(max-width: 1023px)").matches) return true;
  // The host intentionally hides these surfaces on narrow screens.
  return !element.closest('.shell:not(.mobile) > aside[data-neko-part="sidebar"]') &&
    !element.matches('.mobile .workspace [data-neko-protected][role="alert"]');
}

function regionVisible(element: Element, requireViewport: boolean) {
  const doc = element.ownerDocument;
  const view = doc.defaultView;
  const box = element.getBoundingClientRect();
  if (!view || box.width <= 0 || box.height <= 0) return false;
  const viewport = box.right > 0 && box.bottom > 0 && box.left < view.innerWidth && box.top < view.innerHeight;
  if (requireViewport && !viewport) return false;
  for (let ancestor: Element | null = element; ancestor; ancestor = ancestor.parentElement) {
    const style = view.getComputedStyle(ancestor);
    if (style.display === "none" || style.visibility !== "visible" || style.pointerEvents === "none" || Number(style.opacity) < .2) return false;
    if (ancestor.matches(openSurface)) break;
  }
  if (element.matches(criticalEntry) && !doc.querySelector(openSurface)) {
    const target = doc.elementsFromPoint(box.x + box.width / 2, box.y + box.height / 2)[0];
    return Boolean(target && element.contains(target));
  }
  return true;
}

// Only host entry motion may defer a probe; package keyframes are
// namespaced and cannot move or fade anything that contains a protected region.
const hostEntryAnimations = new Set(["enter", "tide-drawer", "tide-sheet", "tide-page"]);
function hostIsEntering(element: Element) {
  for (let parent: Element | null = element; parent; parent = parent.parentElement) {
    const sidebar = parent.matches('.shell.mobile > aside[data-neko-part="sidebar"]');
    if (parent.getAnimations?.().some(animation => {
      if (animation.playState !== "running") return false;
      if (hostEntryAnimations.has((animation as CSSAnimation).animationName)) return true;
      // The mobile sidebar becomes expected before its slide reaches the viewport.
      // The sanitizer never allows themes to transition transform on this surface.
      return sidebar && (animation as CSSTransition).transitionProperty === "transform";
    })) return true;
    if (parent.matches(openSurface)) break;
  }
  return false;
}

export function protectedRegionHealthy(previouslyVisible: Iterable<Element>, newlyVisible: Iterable<Element> = []) {
  const healthy = (element: Element, viewport: boolean) =>
    !element.isConnected || !isExpectedProtectedRegion(element) || regionVisible(element, viewport);
  return [...previouslyVisible].every(element => healthy(element, true)) &&
    [...newlyVisible].every(element => healthy(element, element.matches(criticalEntry + ", " + openSurface)));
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
  const pending = new Set<Element>();
  let disconnect: (() => void) | undefined;

  function probe() {
    if (frame) return;
    frame = doc.defaultView?.requestAnimationFrame(() => {
      frame = 0;
      const ready = (targets: Set<Element>) => {
        const result = [];
        for (const element of targets) {
          if (element.isConnected && isExpectedProtectedRegion(element) && hostIsEntering(element)) continue;
          targets.delete(element);
          result.push(element);
        }
        return result;
      };
      if (input && !protectedRegionHealthy(ready(visibleBeforeRefresh), ready(pending))) {
        const { choice } = input;
        stop();
        fail(choice, true);
      } else if (input && (visibleBeforeRefresh.size || pending.size)) probe();
    }) ?? 0;
  }

  function watch() {
    const collect = (element: Element) => {
      if (element.matches(protectedRegion)) pending.add(element);
      for (const node of element.querySelectorAll(protectedRegion)) pending.add(node);
    };
    const toggle = (event: Event) => {
      const node = event.target as Element;
      if (!node.matches?.("[popover]")) return;
      // The toggle event runs after the browser has moved the element into or
      // out of the top layer; popovers don't mutate an `open` attribute.
      collect(node);
      probe();
    };
    const Observer = doc.defaultView?.MutationObserver;
    if (!Observer) return;
    const observer = new Observer(records => {
      let checkEntrances = false;
      for (const record of records) {
        if (record.type === "attributes") {
          collect(record.target as Element);
          checkEntrances = true;
        } else for (const node of record.addedNodes) {
          if (node.nodeType !== 1) continue;
          collect(node as Element);
          checkEntrances = true;
        }
      }
      if (checkEntrances) for (const node of doc.querySelectorAll(criticalEntry)) pending.add(node);
      if (pending.size) probe();
    });
    observer.observe(doc.body, { subtree: true, childList: true, attributes: true, attributeFilter: ["open", "hidden", "inert", "data-neko-protected"] });
    doc.addEventListener("toggle", toggle, true);
    disconnect = () => { observer.disconnect(); doc.removeEventListener("toggle", toggle, true); };
  }

  function stop() {
    request?.abort();
    request = undefined;
    if (frame) doc.defaultView?.cancelAnimationFrame(frame);
    frame = 0;
    visibleBeforeRefresh.clear();
    pending.clear();
    disconnect?.();
    disconnect = undefined;
    if (input) {
      doc.getElementById("neko-plugin-theme")?.remove();
      delete doc.documentElement.dataset.pluginPalette;
      delete doc.documentElement.dataset.nekoPackageStyles;
      delete doc.documentElement.dataset.nekoWallpaper;
    }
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
      delete root.dataset.nekoPackageStyles;
      delete root.dataset.nekoWallpaper;
      applyAppearance(doc, appearance, systemDark);
      return;
    }
    const css = choice.custom_css;
    if (css && !safeCompiledCss(css.css)) {
      stop();
      fail(choice, true);
      return;
    }
    if (!style) {
      style = doc.createElement("style");
      style.id = "neko-plugin-theme";
      doc.head.append(style);
    }
    const assets = Object.fromEntries(Object.entries(choice.assets).flatMap(([slot, path]) =>
      urls.has(path) ? [[slot, urls.get(path)!]] : []));
    const wallpaperImage = wallpaperView(choice.wallpaper, mode)?.image;
    const wallpaper = wallpaperDeclarations(choice.wallpaper, mode, wallpaperImage ? urls.get(wallpaperImage) : undefined);
    if (wallpaper) root.dataset.nekoWallpaper = "1";
    else delete root.dataset.nekoWallpaper;
    const declarations: Tokens = { ...themeDeclarations(choice.tokens[mode], fontNames), ...wallpaper,
      ...assetDeclarations(css, choice.fonts, urls, fontNames) };
    for (const [slot, url] of Object.entries(assets)) {
      const token = assetTokens[slot];
      if (token && (!/_(?:light|dark)$/.test(slot) || slot.endsWith("_" + mode))) declarations[token] = `url("${url}")`;
    }
    // Keep all pre-apply visible samples until the next frame. Off-screen chat
    // history is normal; do not require it to move into the viewport.
    for (const element of doc.querySelectorAll(protectedRegion)) {
      if (isExpectedProtectedRegion(element) && regionVisible(element, true)) visibleBeforeRefresh.add(element);
      if (element.matches(criticalEntry + ", " + openSurface)) pending.add(element);
    }
    if (bootstrap) bootstrap.textContent = layerOrder;
    style.textContent = layerOrder + compileThemeCss(declarations, choice.motion) + (css?.css ?? "");
    root.dataset.pluginPalette = choice.key;
    if (css) root.dataset.nekoPackageStyles = "1";
    else delete root.dataset.nekoPackageStyles;
    applyAppearance(doc, { ...appearance, palette: choice.extends }, systemDark);
    setThemeAssets(assets);
    probe();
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
      if (!input || request) return;
      watch();
      const controller = request = new AbortController();
      const { signal } = controller;
      const generation = ++sequence;
      const slotImages = [...Object.values(choice.assets), ...(choice.custom_css?.assets ?? [])];
      const wallpapers = (["light", "dark"] as const).flatMap(mode => {
        const image = wallpaperView(choice.wallpaper, mode)?.image;
        return image ? [image] : [];
      });
      const images = [...new Set([...slotImages, ...wallpapers])];
      const files = new Map([...new Set([...images, ...choice.fonts.map(font => font.src)])]
        .map(path => [path, fetchThemeAsset(api, choice, path, signal, !slotImages.includes(path))]));
      const update = () => {
        if (input && !signal.aborted) refresh(input.appearance, input.systemDark, input.choice);
      };
      const unavailable = (path: string, error: unknown) => {
        const status = (error as { status?: number } | null)?.status;
        if (!signal.aborted && !isUploadRef(path) && !wallpapers.includes(path) && (status === 404 || status === 409)) {
          stop();
          fail(choice, false);
        }
      };
      for (const path of images) {
        void files.get(path)!.then(blob => {
          if (signal.aborted) return;
          urls.set(path, URL.createObjectURL(blob));
          update();
        }).catch(error => unavailable(path, error));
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
        }).catch(error => unavailable(font.src, error));
      }
    },
  };
}
