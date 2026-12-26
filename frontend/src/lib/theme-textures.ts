import { tr } from "../i18n/index.ts";
import spec from "../../../backend/plugins/theme_textures.json" with { type: "json" };

// The original labels double as selectors in saved styles. Only translate for display.
export const areas = spec.areas;
export function areaLabel(area: Area) {
  return tr(({ bubbles: "对话气泡", sidebar: "侧边栏", composer: "输入框", canvas: "背景画布", cards: "卡片浮层" } as const)[area]);
}
export type Area = keyof typeof areas;
const edges = ["off", "fine", "tide", "warm"] as const;
export type Texture = { blur: number; light: number; shadow: number; edge: typeof edges[number]; paper: boolean };
export type Textures = Partial<Record<Area, Texture>>;
export const areaKeys = Object.keys(areas) as Area[];
export const clean = spec.presets.clean as Texture;
export const presets = [
  { id: "clean", get label() { return tr("清爽默认"); }, get hint() { return tr("干净通透"); }, value: clean },
  { id: "glass", get label() { return tr("毛玻璃磨砂"); }, get hint() { return tr("清透柔雾"); }, value: spec.presets.glass as Texture },
  { id: "paper", get label() { return tr("柔和纸感"); }, get hint() { return tr("温润书页"); }, value: spec.presets.paper as Texture },
  { id: "relief", get label() { return tr("轻盈浮雕"); }, get hint() { return tr("微抬立体"); }, value: spec.presets.relief as Texture },
] as const;

type Finish = Exclude<keyof typeof spec.presets, "clean">;
type Recipe = {
  background?: Partial<Record<Finish, string>>;
  image?: Partial<Record<Finish, string>>;
  edges?: Partial<Record<Texture["edge"], string>>;
  shadows?: Record<Finish, (string | number)[][]>;
  highlights?: Record<Finish, string>;
  blurOffset?: number;
  solidOffset?: number;
};
const modes: Record<string, Record<string, Recipe>> = spec.modes;

export function fitTexture(area: Area, value: Texture): Texture {
  function bounded(value: number, max: number) {
    return Number.isInteger(value) ? Math.max(0, Math.min(value, max)) : 0;
  }
  return {
    blur: bounded(value.blur, areas[area].blur ? 16 : 0), light: bounded(value.light, 38), shadow: bounded(value.shadow, 20),
    edge: edges.includes(value.edge) ? value.edge : "off", paper: value.paper === true,
  };
}

export function currentPreset(area: Area, value: Texture) {
  const fitted = fitTexture(area, value);
  return presets.find(preset => Object.entries(fitTexture(area, preset.value))
    .every(([key, value]) => fitted[key as keyof Texture] === value));
}

export function editTexture(textures: Textures, area: Area, value: Texture | undefined): Textures {
  const next = { ...textures };
  if (!value || currentPreset(area, value)?.id === "clean") delete next[area];
  else next[area] = fitTexture(area, value);
  return next;
}

function shadowAlpha(alpha: number, shadow: number, anchor: number) {
  if (shadow <= anchor) return Math.round(alpha * shadow / anchor);
  return alpha + Math.round((Math.min(55, 2 * alpha) - alpha) * (shadow - anchor) / (20 - anchor));
}

function textureFinish({ paper, blur, edge, light }: Texture): Finish {
  return paper ? "paper" : blur || edge === "tide" || (light && edge === "off") ? "glass" : "relief";
}

function textureOpacity({ light }: Texture, recipe: Recipe, finish: Finish) {
  const offset = finish === "glass" ? recipe.solidOffset ?? 0 : 0;
  return light ? Math.min(100, Math.max(62, 100 - light + offset)) : 100;
}

export function assistantTextureOpacity(raw: Texture | undefined, mode: "light" | "dark") {
  if (!raw) return;
  const value = fitTexture("bubbles", raw);
  if (currentPreset("bubbles", value)?.id === "clean") return;
  return textureOpacity(value, modes[mode]["bubble-assistant"], textureFinish(value));
}

// Mirror theme_customization.py. The shared recipes are the source of truth for
// both render paths; only known names and bounded values enter the live preview.
function textureDeclarations(area: Area, part: string, color: string, value: Texture, recipe: Recipe) {
  const { blur, light, shadow, edge } = value;
  const { role } = areas[area];
  const finish = textureFinish(value);
  const solid = textureOpacity(value, recipe, finish);
  const background = light && role !== "canvas" ? `color-mix(in srgb, var(${color}) ${solid}%, transparent)` :
    recipe.background?.[finish] ?? `var(${color})`;
  const declarations = [`background-color: ${background};`, `background-image: ${recipe.image?.[finish] ?? "none"};`];
  if (role === "canvas") return declarations;
  declarations.push(`backdrop-filter: ${blur ? `blur(${Math.max(1, blur + (recipe.blurOffset ?? 0))}px)` : "none"};`);
  const stroke = recipe.edges?.[edge] ?? "transparent";
  if (role === "panel") return [...declarations, `border-right: 1px solid ${stroke};`];
  declarations.push(part === "composer" || part === "viz-card" ? `border-color: ${stroke};` :
    edge === "off" ? "border: none;" : `border: 1px solid ${stroke};`);
  if (part === "bubble-assistant") declarations.push(`padding: ${spec.assistant.padding};`, `border-radius: ${spec.assistant.radius};`);
  const layers = shadow ? (recipe.shadows?.[finish] ?? []).map(([offsets, ink, alpha]) =>
    `${offsets} rgb(${ink} / ${shadowAlpha(Number(alpha), shadow, spec.presets[finish].shadow)}%)`) : [];
  if (edge !== "off" && recipe.highlights) layers.push(recipe.highlights[finish]);
  declarations.push(`box-shadow: ${layers.join(", ") || "none"};`);
  return declarations;
}

export function texturePreview(textures: Textures, previewId: string) {
  if (!/^[a-z0-9]+$/i.test(previewId)) return "";
  const rules: string[] = [];
  for (const area of areaKeys) {
    const raw = textures[area];
    if (!raw) continue;
    const value = fitTexture(area, raw);
    if (currentPreset(area, value)?.id === "clean") continue;
    for (const [part, color] of Object.entries(areas[area].parts)) {
      const leaf = !["shell", "sidebar", "bubble-assistant"].includes(part);
      const filter = ':not([data-neko-protected], [data-neko-protected] *)' + (leaf ? ':not(:has([data-neko-protected]))' : '');
      const selectors: string[] = [];
      for (const [mode, recipes] of Object.entries(modes)) {
        const selector = `[data-neko-theme-preview]:where([data-theme-preview="${previewId}"][data-resolved-theme="${mode}"]) [data-neko-part="${part}"]${filter}`;
        selectors.push(selector);
        rules.push(`${selector} { ${textureDeclarations(area, part, color, value, recipes[part]).join(" ")} }`);
      }
      if (part === "bubble-assistant") rules.push(`@media ${spec.assistant.mobileQuery} { ${selectors.join(", ")} { padding: ${spec.assistant.mobilePadding}; } }`);
    }
  }
  return rules.length ? `@layer neko.theme {\n${rules.join("\n")}\n}` : "";
}
