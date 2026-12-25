import type { ResolvedTheme } from "./theme.ts";

export type WallpaperView = {
  image?: string | null;
  veil: number;
  blur: number;
  fit: "cover" | "contain" | "tile";
  position: "center" | "top" | "bottom" | "left" | "right";
};
export type Wallpaper = {
  mode: "shared" | "split";
  scope: "chat" | "window";
  surface_opacity: number;
  light: WallpaperView;
  dark: WallpaperView;
};

export function defaultWallpaper(): Wallpaper {
  const light = { image: null, veil: 72, blur: 0, fit: "cover", position: "center" } as const;
  return { mode: "shared", scope: "chat", surface_opacity: 88, light, dark: { ...light, veil: 78 } };
}

export function wallpaperView(value: Wallpaper | null | undefined, mode: ResolvedTheme) {
  if (!value?.[mode]) return;
  const view = value[mode];
  return value.mode === "shared" ? { ...view, image: value.light?.image } : view;
}

export function wallpaperDeclarations(value: Wallpaper | null | undefined, mode: ResolvedTheme, url?: string) {
  const view = wallpaperView(value, mode);
  if (!view?.image || !url || !/^blob:[^"\\\s;{}]+$/.test(url)) return undefined;
  const bound = (n: number, low: number, high: number, fallback: number) =>
    Number.isFinite(n) ? Math.min(high, Math.max(low, n)) : fallback;
  const blur = bound(view.blur, 0, 20, 0);
  return {
    "--neko-wp-image": `url("${url}")`,
    "--neko-wp-veil": `${bound(view.veil, 35, 92, 78)}%`,
    "--neko-wp-surface": `${bound(value!.surface_opacity, 70, 98, 88)}%`,
    "--neko-wp-blur": `${blur}px`,
    "--neko-wp-bleed": `${blur * -3}px`,
    "--neko-wp-size": view.fit === "tile" ? "auto" : view.fit === "contain" ? "contain" : "cover",
    "--neko-wp-repeat": view.fit === "tile" ? "repeat" : "no-repeat",
    "--neko-wp-position": !["top", "bottom", "left", "right"].includes(view.position) || view.fit === "tile" ? "center" : view.position,
  };
}

export function wallpaperReadingBackgrounds(canvas: string, surface: string, wallpaper: Wallpaper, mode: ResolvedTheme, surfaceOpacity = wallpaper.surface_opacity) {
  const view = wallpaperView(wallpaper, mode);
  if (!view?.image || !/^#[a-f0-9]{6}$/i.test(canvas) || !/^#[a-f0-9]{6}$/i.test(surface)) return [];
  const veil = view.veil / 100, opacity = surfaceOpacity / 100;
  return [0, 255].map(pixel => "#" + [1, 3, 5].map(index => {
    const underlying = parseInt(canvas.slice(index, index + 2), 16) * veil + pixel * (1 - veil);
    const channel = parseInt(surface.slice(index, index + 2), 16) * opacity + underlying * (1 - opacity);
    return Math.round(channel).toString(16).padStart(2, "0");
  }).join(""));
}
