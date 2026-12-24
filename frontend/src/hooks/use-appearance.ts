import { useLayoutEffect, useState } from "react";
import {
  applyAppearance, DARK_SCHEME_QUERY, persistAppearance, readAppearance,
  type Appearance, type ThemeMode, type Palette,
} from "../lib/theme";

export function useAppearance() {
  const [appearance, setAppearance] = useState<Appearance>(() =>
    readAppearance({ getItem: key => window.localStorage.getItem(key) }));

  useLayoutEffect(() => {
    const system = matchMedia(DARK_SCHEME_QUERY);
    const apply = () => applyAppearance(document, appearance, system.matches);
    apply();
    if (appearance.theme !== "system") return;
    system.addEventListener("change", apply);
    return () => system.removeEventListener("change", apply);
  }, [appearance]);

  function setTheme(theme: ThemeMode) {
    setAppearance(previous => ({ ...previous, theme }));
    persistAppearance("theme", theme);
  }

  function setPalette(palette: Palette) {
    setAppearance(previous => ({ ...previous, palette }));
    persistAppearance("palette", palette);
  }

  return { ...appearance, setTheme, setPalette };
}
