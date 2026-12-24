import { Check, Monitor, Moon, Sun } from "lucide-react";
import { PALETTES, THEME_MODES, type Appearance, type Palette, type ThemeMode } from "../lib/theme";

const modes = {
  light: ["浅色", Sun],
  dark: ["深色", Moon],
  system: ["跟随系统", Monitor],
} as const;

const palettes = {
  tide: ["潮汐青", "Tide", "冷青灰 × 深海青"],
  hearth: ["琥珀暖纸", "Hearth", "暖米纸 × 焦糖陶土"],
  ink: ["墨白极简", "Ink", "黑白杂志风"],
} as const;

export function AppearancePicker({ theme, palette, setTheme, setPalette }: Appearance & {
  setTheme: (mode: ThemeMode) => void;
  setPalette: (palette: Palette) => void;
}) {
  const [label, Icon] = modes[theme];
  const title = `外观主题：${label} · ${palettes[palette][0]}`;
  return (
    <>
      <button type="button" className="sidebar-theme" data-neko-protected="appearance-picker" aria-label={title} title={title}
        popoverTarget="sidebar-theme-picker"><Icon aria-hidden="true" /></button>
      <div popover="auto" id="sidebar-theme-picker" className="theme-picker" data-neko-protected="appearance-picker" role="group" aria-label="切换外观主题"
        onToggle={event => {
          if (event.newState === "open") {
            event.currentTarget.querySelector<HTMLButtonElement>('.theme-modes [aria-pressed="true"]')?.focus();
          }
        }}>
        <div className="theme-modes" role="group" aria-label="明暗模式">
          {THEME_MODES.map(mode => {
            const [name, ModeIcon] = modes[mode];
            return <button type="button" key={mode} aria-pressed={theme === mode} onClick={() => setTheme(mode)}>
              <ModeIcon aria-hidden="true" />{name}
            </button>;
          })}
        </div>
        <div className="theme-palettes" role="group" aria-labelledby="theme-palette-label">
          <div className="theme-palette-heading">
            <span id="theme-palette-label">配色主题</span>
            <span aria-hidden="true">{palettes[palette][0]} · <span className="theme-summary-light">浅色</span>
              <span className="theme-summary-dark">深色</span></span>
          </div>
          {PALETTES.map(id => {
            const [name, english, description] = palettes[id];
            return <button type="button" className="theme-card" key={id} aria-pressed={palette === id} onClick={() => setPalette(id)}>
              <span className="theme-swatches" data-palette={id} aria-hidden="true"><i /><i /><i /></span>
              <span className="theme-card-copy">
                <span className="theme-card-name">{name} <span lang="en">{english}</span></span>
                <span className="theme-card-description">{description}</span>
              </span>
              {palette === id && <Check className="theme-card-check" aria-hidden="true" />}
            </button>;
          })}
        </div>
      </div>
    </>
  );
}
