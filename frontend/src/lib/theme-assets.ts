// JSX slots use Vite-resolved URLs. CSS artwork slots live in tokens.css and
// reference the same files, so each bitmap is emitted only once in production.
const avatar = new URL("../assets/avatar.png", import.meta.url).href;
const dream = new URL("../assets/01-dream.png", import.meta.url).href;
const curled = new URL("../assets/02-curled.png", import.meta.url).href;
const listen = new URL("../assets/03-listen.png", import.meta.url).href;
const lamp = new URL("../assets/04-lamp.png", import.meta.url).href;

const builtInAssets = {
  avatar,
  welcome_morning: listen,
  welcome_day: curled,
  welcome_night: lamp,
  sidebar_rest_light: curled,
  sidebar_rest_dark: lamp,
  empty_default: new URL("../assets/empty.png", import.meta.url).href,
  empty_search: new URL("../assets/search-empty.png", import.meta.url).href,
  dream_idle: curled,
  dream_active: dream,
};

const cssAssets: Record<string, string> = {
  briefing_cat: dream,
  dream_cat: dream,
  scene_coast_light: new URL("../assets/tide/coast-day.webp", import.meta.url).href,
  scene_coast_dark: new URL("../assets/tide/coast-night.webp", import.meta.url).href,
  scene_dream_light: new URL("../assets/tide/dream-day.webp", import.meta.url).href,
  scene_dream_dark: new URL("../assets/tide/dream-night.webp", import.meta.url).href,
  scene_air_light: new URL("../assets/tide/air-day.webp", import.meta.url).href,
  scene_air_dark: new URL("../assets/tide/air-night.webp", import.meta.url).href,
};

export type ThemeAssetSlot = keyof typeof builtInAssets;

export function resolveThemeAsset(slot: ThemeAssetSlot): string {
  return activeAssets[slot] ?? builtInAssets[slot];
}

let activeAssets: Record<string, string> = {};
let assetRevision = 0;
const listeners = new Set<() => void>();

export function subscribeThemeAssets(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function themeAssetRevision() {
  return assetRevision;
}

export function setThemeAssets(assets: Record<string, string>) {
  const entries = Object.entries(assets);
  if (entries.length === Object.keys(activeAssets).length && entries.every(([key, value]) => activeAssets[key] === value)) return;
  activeAssets = assets;
  assetRevision++;
  for (const listener of listeners) listener();
}

export function resolveBuiltInThemeAsset(slot: string): string | undefined {
  return builtInAssets[slot as ThemeAssetSlot] ?? cssAssets[slot];
}
