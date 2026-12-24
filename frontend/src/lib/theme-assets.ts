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

export type ThemeAssetSlot = keyof typeof builtInAssets;

export function resolveThemeAsset(slot: ThemeAssetSlot): string {
  return builtInAssets[slot];
}
