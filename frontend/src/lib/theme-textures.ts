import spec from "../../../backend/plugins/theme_textures.json" with { type: "json" };

export const areas = spec.areas;
export type Area = keyof typeof areas;
export type Texture = { blur: number; light: number; shadow: number; edge: keyof typeof spec.edges; paper: boolean };
export type Textures = Partial<Record<Area, Texture>>;
export const areaKeys = Object.keys(areas) as Area[];
export const clean: Texture = { blur: 0, light: 0, shadow: 0, edge: "off", paper: false };
export const presets = [
  { id: "clean", label: "清爽默认", hint: "干净纯色", value: clean },
  { id: "glass", label: "毛玻璃磨砂", hint: "半透柔雾", value: { ...clean, blur: 10, light: 28, shadow: 7, edge: "tide" } },
  { id: "paper", label: "柔和纸感", hint: "温润哑光", value: { ...clean, paper: true, shadow: 4, edge: "warm" } },
  { id: "relief", label: "轻盈浮雕", hint: "柔和立体", value: { ...clean, light: 7, shadow: 16, edge: "fine" } },
] as const;

export function fitTexture(area: Area, value: Texture): Texture {
  function bounded(value: number, max: number) {
    return Number.isInteger(value) ? Math.max(0, Math.min(value, max)) : 0;
  }
  return {
    blur: bounded(value.blur, areas[area].blur ? 16 : 0), light: bounded(value.light, 38), shadow: bounded(value.shadow, 20),
    edge: Object.hasOwn(spec.edges, value.edge) ? value.edge : "off", paper: value.paper === true,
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

// Only known names and bounded numeric values enter this instant preview. Free-form
// styles go to the server first; matching rules are compiled again before saving.
export function texturePreview(textures: Textures, previewId: string) {
  if (!/^[a-z0-9]+$/i.test(previewId)) return "";
  const rules: string[] = [];
  for (const area of areaKeys) {
    const raw = textures[area];
    if (!raw || currentPreset(area, raw)?.id === "clean") continue;
    const value = fitTexture(area, raw);
    const shadow = [value.shadow ? spec.shadow.replace("{shadow}", String(value.shadow)) : "", spec.edges[value.edge]]
      .filter(Boolean).join(", ");
    for (const [part, color] of Object.entries(areas[area].parts)) {
      const leaf = !["shell", "sidebar", "bubble-assistant"].includes(part);
      const filter = ':not([data-neko-protected], [data-neko-protected] *)' + (leaf ? ':not(:has([data-neko-protected]))' : '');
      rules.push(`[data-neko-theme-preview]:where([data-theme-preview="${previewId}"]) [data-neko-part="${part}"]${filter} { ` +
        spec.background.replace("{color}", color).replace("{solid}", String(100 - value.light)) +
        (areas[area].blur ? value.blur ? spec.glass.replace("{blur}", String(value.blur)) : "backdrop-filter: none;" : "") +
        (value.paper ? spec.paper : "background-image: none;") + `box-shadow: ${shadow || "none"}; }`);
    }
  }
  return rules.length ? `@layer neko.theme {\n${rules.join("\n")}\n}` : "";
}
