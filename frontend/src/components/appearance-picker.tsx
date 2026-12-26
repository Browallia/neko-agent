import { tr } from "../i18n/index.ts";
import { Check, Monitor, Moon, Palette as PaletteIcon, RotateCcw, Sun, TriangleAlert } from "lucide-react";
import type { ThemeChoice } from "../lib/theme-runtime";
import { PALETTES, THEME_MODES, type Appearance, type Palette, type ThemeMode } from "../lib/theme.ts";

const modes = {
  get light() { return [tr("浅色"), Sun] as const; },
  get dark() { return [tr("深色"), Moon] as const; },
  get system() { return [tr("跟随系统"), Monitor] as const; },
} as const;

export const paletteLabels = {
  get tide() { return [tr("潮汐青"), "Tide", tr("冷青灰 × 深海青")] as const; },
  get hearth() { return [tr("琥珀暖纸"), "Hearth", tr("暖米纸 × 焦糖陶土")] as const; },
  get ink() { return [tr("墨白极简"), "Ink", tr("黑白杂志风")] as const; },
} as const;

export function ThemeSwatches({ colors }: { colors: readonly string[] }) {
  return <span className="theme-swatches" aria-hidden="true">{colors.map((color, index) =>
    <i key={index} style={{ background: color }} />)}</span>;
}

export function AppearancePicker({ theme, palette, setTheme, setPalette, choices = [], current, select, manage, market, configure }: Appearance & {
  setTheme: (mode: ThemeMode) => void;
  setPalette: (palette: Palette) => void;
  choices?: ThemeChoice[];
  current?: ThemeChoice;
  select?: (key: string) => void;
  manage?: () => void;
  market?: () => void;
  configure?: (pluginId: string) => void;
}) {
  const [label, Icon] = modes[theme];
  const title = tr("外观主题：{0} · {1}", label, (current?.name ?? paletteLabels[palette][0]));
  return (
    <>
      <button type="button" className="sidebar-theme" data-neko-protected="appearance-picker" aria-label={title} title={title}
        popoverTarget="sidebar-theme-picker"><Icon aria-hidden="true" /></button>
      <div popover="auto" id="sidebar-theme-picker" className={choices.length ? "theme-picker theme-picker-plugins" : "theme-picker"} data-neko-protected="appearance-picker" role="group" aria-label={tr("切换外观主题")}
        onToggle={event => {
          if (event.newState === "open") {
            event.currentTarget.querySelector<HTMLButtonElement>('.theme-modes [aria-pressed="true"]')?.focus();
          }
        }}>
        {choices.length > 0 && <div className="theme-picker-title"><PaletteIcon size={15} aria-hidden="true" /><span>{tr("切换外观主题")}</span><span>{tr("外观与主题")}</span></div>}
        <div className="theme-modes" role="group" aria-label={tr("明暗模式")}>
          {THEME_MODES.map(mode => {
            const [name, ModeIcon] = modes[mode];
            return <button type="button" key={mode} aria-pressed={theme === mode} onClick={() => setTheme(mode)}>
              <ModeIcon aria-hidden="true" />{name}
            </button>;
          })}
        </div>
        <div className="theme-palettes" role="group" aria-labelledby="theme-palette-label">
          <div className="theme-palette-heading">
            <span id="theme-palette-label">{choices.length ? tr("内置色板") : tr("配色主题")}</span>
            <span aria-hidden="true">{(current?.name ?? paletteLabels[palette][0])} · <span className="theme-summary-light">{tr("浅色")}</span>
              <span className="theme-summary-dark">{tr("深色")}</span></span>
          </div>
          {PALETTES.map(id => {
            const [name, english, description] = paletteLabels[id];
            return <button type="button" className="theme-card" key={id} aria-pressed={!current && palette === id} onClick={() => setPalette(id)}>
              <span className="theme-swatches" data-palette={id} aria-hidden="true"><i /><i /><i /></span>
              <span className="theme-card-copy">
                <span className="theme-card-name">{name} <span lang="en">{english}</span>{choices.length > 0 && id === "tide" && <span className="theme-static">{tr("默认")}</span>}</span>
                <span className="theme-card-description">{description}</span>
              </span>
              {!current && palette === id && <Check className="theme-card-check" aria-hidden="true" />}
            </button>;
          })}
        </div>
        {choices.length > 0 && <div className="theme-palettes" role="group" aria-labelledby="installed-theme-label">
          <div className="theme-palette-heading">
            <span id="installed-theme-label">{tr("已安装主题插件 (")}{new Set(choices.map(choice => choice.pluginId)).size})</span>
            <button type="button" className="theme-manage-link" onClick={() => {
              document.getElementById("sidebar-theme-picker")?.hidePopover();
              manage?.();
            }}>{tr("管理主题 →")}</button>
          </div>
          {choices.map(choice => <button type="button" key={choice.key} className="theme-card"
            aria-pressed={current?.key === choice.key} onClick={() => {
              if (choice.enabled) select?.(choice.key);
              else {
                document.getElementById("sidebar-theme-picker")?.hidePopover();
                configure?.(choice.pluginId);
              }
            }}>
            <span className="theme-picker-swatches">
              <span className="theme-summary-light"><ThemeSwatches colors={choice.swatches.light} /></span>
              <span className="theme-summary-dark"><ThemeSwatches colors={choice.swatches.dark} /></span>
            </span>
            <span className="theme-card-copy">
              <span className="theme-card-name">{choice.name} {choice.english_name && <span lang="en">{choice.english_name}</span>}
                {choice.contrast_warnings.length > 0 && <span className="theme-warning"><TriangleAlert size={11} />{tr("文字可能偏淡")}</span>}</span>
              <span className="theme-card-description">{tr("基于")}{paletteLabels[choice.extends][0]}{choice.description && ` · ${choice.description}`}{!choice.enabled && tr(" · 点击前往启用")}</span>
            </span>
            {current?.key === choice.key && <Check className="theme-card-check" aria-hidden="true" />}
          </button>)}
        </div>}
        {choices.length > 0 && <div className="theme-picker-actions">
          {current && <button type="button" className="pill" onClick={() => setPalette("tide")}>
            <RotateCcw size={14} aria-hidden="true" />{tr("恢复默认（潮汐青）")}
          </button>}
          {current ? <button type="button" className="primary" onClick={() => {
            document.getElementById("sidebar-theme-picker")?.hidePopover();
            configure?.(current.pluginId);
          }}>{tr("配置主题")}</button> : <button type="button" className="pill" onClick={() => {
            document.getElementById("sidebar-theme-picker")?.hidePopover();
            market?.();
          }}>{tr("浏览插件市场更多主题 →")}</button>}
        </div>}
      </div>
    </>
  );
}
