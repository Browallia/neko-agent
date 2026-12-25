import { ArrowLeft, RotateCcw } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import builtIns from "../../../backend/plugins/theme_palettes.json" with { type: "json" };
import { PALETTES, type ResolvedTheme } from "../lib/theme.ts";
import { assetDeclarations, compileThemeCss, fetchThemeAsset, themeDeclarations, type ThemePalette, type ThemeOverrides, type Tokens } from "../lib/theme-runtime.ts";
import { resolveBuiltInThemeAsset } from "../lib/theme-assets.ts";
import { texturePreview, type Area } from "../lib/theme-textures.ts";
import { ThemePreview } from "./theme-preview.tsx";
import { TextureEditor, useStylePreview } from "./theme-texture-editor.tsx";
import { paletteLabels } from "./appearance-picker.tsx";
import { PluginSwitch, PluginTabs } from "./plugin-config-page.tsx";
import type { Api, Plugin } from "./plugins";

type Override = ThemeOverrides[string];

const modes = ["light", "dark"] as const;
const colorFields = [
  ["--accent-primary", "主强调色"], ["--bg-canvas", "页面底色"], ["--bg-user-bubble", "我的消息气泡"],
  ["--text-primary", "标题文字"], ["--text-body", "正文文字"], ["--bg-surface", "卡片底色"],
  ["--accent-button", "主要按钮"], ["--on-accent", "按钮文字"],
] as const;
const pairs = [
  ["--text-primary", "--bg-canvas"], ["--text-primary", "--bg-surface"],
  ["--text-body", "--bg-canvas"], ["--text-body", "--bg-surface"], ["--text-body", "--bg-user-bubble"],
  ["--text-secondary", "--bg-canvas"], ["--text-tertiary", "--bg-surface"],
  ["--accent-primary", "--bg-canvas"], ["--on-accent", "--accent-button"],
] as const;
const slots: [string, string][] = [
  ["助手头像", "avatar"], ["侧栏休息猫", "sidebar_rest_light"], ["欢迎页插画", "welcome_morning"],
  ["白天欢迎页", "welcome_day"], ["夜间欢迎页", "welcome_night"], ["夜间休息猫", "sidebar_rest_dark"],
  ["默认空状态", "empty_default"], ["搜索空状态", "empty_search"], ["梦境待机", "dream_idle"], ["梦境进行中", "dream_active"],
  ["早报插画", "briefing_cat"], ["梦境插画", "dream_cat"],
  ["海岸（浅色）", "scene_coast_light"], ["海岸（深色）", "scene_coast_dark"],
  ["梦海（浅色）", "scene_dream_light"], ["梦海（深色）", "scene_dream_dark"],
  ["天空（浅色）", "scene_air_light"], ["天空（深色）", "scene_air_dark"],
];
const validHex = /^#[0-9a-f]{6}$/i;

function contrast(foreground: string, background: string) {
  function luminance(value: string) {
    return [.2126, .7152, .0722].reduce((sum, weight, index) => {
      const channel = parseInt(value.slice(1 + 2 * index, 3 + 2 * index), 16) / 255;
      return sum + weight * (channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4);
    }, .05);
  }
  const a = luminance(foreground), b = luminance(background);
  return Math.max(a, b) / Math.min(a, b);
}

function Group({ title, hint, children }: { title: string; hint: string; children: ReactNode }) {
  return <section className="theme-form-group">
    <div className="theme-group-heading"><h3>{title}</h3><small>{hint}</small></div>
    {children}
  </section>;
}

function ColorField({ label, value, set }: { label: string; value: string; set: (value: string) => void }) {
  return <label className="theme-field">
    <span>{label}</span>
    <span className="theme-color-input">
      <input type="color" value={validHex.test(value) ? value : "#000000"} aria-label={label + "取色器"}
        onChange={event => set(event.target.value)} />
      <input value={value} aria-label={label} maxLength={7} aria-invalid={!validHex.test(value)}
        onChange={event => set(event.target.value)} />
    </span>
  </label>;
}

function usePreviewMedia(api: Api, plugin: Plugin, palette: ThemePalette, assets: Record<string, string>, textures: string[]) {
  const [media, setMedia] = useState<{ key: string; urls: Record<string, string>; fonts: Map<string, string> }>();
  const previewId = useId().replace(/[^a-z0-9]/gi, "");
  const imagePaths = JSON.stringify([...new Set([...Object.values(assets), ...textures])].sort());
  const key = JSON.stringify([plugin.manifest.id, plugin.fingerprint, palette.id, imagePaths, palette.fonts, plugin.enabled]);
  useLayoutEffect(() => {
    if (!plugin.enabled) return;
    const controller = new AbortController();
    const { signal } = controller;
    const identity = { pluginId: plugin.manifest.id, fingerprint: plugin.fingerprint };
    const urls: Record<string, string> = {};
    const faces = new Set<FontFace>();
    const fonts = new Map<string, string>();
    const paths: string[] = JSON.parse(imagePaths);
    const files = new Map([...new Set([...paths, ...palette.fonts.map(font => font.src)])].map(path => [path,
      fetchThemeAsset(api, identity, path, signal).then(blob => {
        if (signal.aborted) return;
        return urls[path] = URL.createObjectURL(blob);
      })]));
    function render() {
      if (!signal.aborted) setMedia({ key, urls: { ...urls }, fonts: new Map(fonts) });
    }
    for (const request of files.values()) void request.then(render).catch(() => {});
    for (const font of palette.fonts) void files.get(font.src)!.then(async url => {
      if (!url || signal.aborted) return;
      const family = `NekoPreview-${previewId}-${palette.fonts.findIndex(face => face.family === font.family)}`;
      const face = await new FontFace(family, `url("${url}")`, { style: font.style, weight: font.weight }).load();
      if (signal.aborted) return;
      document.fonts.add(face);
      faces.add(face);
      fonts.set(font.family, family);
      render();
    }).catch(() => {});
    return () => {
      controller.abort();
      for (const face of faces) document.fonts.delete(face);
      for (const url of Object.values(urls)) URL.revokeObjectURL(url);
    };
  // The key contains the complete input snapshot for this request.
  }, [api, key, previewId]);
  return media?.key === key ? media : undefined;
}

export function ThemeConfigPage({ plugin, api, assetApi, activePalette, busy, leave, toggle, useTheme, restoreTheme, setDirty,
  save, update, uninstall, reload, feedback, source }: {
  plugin: Plugin;
  api: Api;
  assetApi: Api;
  activePalette?: string;
  busy: boolean;
  leave: () => void;
  toggle: () => void;
  useTheme: (id: string) => void;
  restoreTheme: () => void;
  setDirty: (dirty: boolean) => void;
  save: (overrides: ThemeOverrides, activate?: string) => Promise<void>;
  update: () => void;
  uninstall: () => void;
  reload: () => void;
  feedback: ReactNode;
  source: string;
}) {
  const data = plugin.theme!;
  const saved = data.overrides ?? {};
  const [draft, setDraft] = useState<ThemeOverrides | undefined>();
  const [paletteId, setPaletteId] = useState(activePalette || data.palettes[0].id);
  const [mode, setMode] = useState<ResolvedTheme>("light");
  const [tab, setTab] = useState<"appearance" | "manage">("appearance");
  const [lineInput, setLineInput] = useState<string>();
  const [expanded, setExpanded] = useState(false);
  const [area, setArea] = useState<Area>("bubbles");
  const previewRef = useRef<HTMLDivElement>(null);
  const prefix = useId();
  const current = data.palettes.find(item => item.id === paletteId) ?? data.palettes[0];
  // The package defaults are returned separately so deleting overrides restores inheritance.
  const defaults = data.defaults?.find(item => item.id === current.id) ?? current;
  const changes = draft ?? saved;
  const delta = changes[current.id] ?? {};
  const base = delta.extends ?? defaults.extends;
  const getColors = (mode: ResolvedTheme): Tokens => ({
    ...builtIns[base][mode], ...defaults.tokens[mode], ...delta.tokens?.shared, ...delta.tokens?.[mode],
  });
  const colorSets = { light: getColors("light"), dark: getColors("dark") };
  const assets = Object.fromEntries(Object.entries({ ...defaults.assets, ...delta.assets })
    .filter((entry): entry is [string, string] => entry[1] !== null));
  const hasPackage = !!defaults.has_package_styles;
  const validation = useStylePreview(api, plugin.manifest.id, plugin.fingerprint, current.id, hasPackage, delta);
  const media = usePreviewMedia(assetApi, plugin, current, assets, validation.preview.assets);
  const hasChanges = draft !== undefined && JSON.stringify(saved) !== JSON.stringify(draft);
  useEffect(() => { setDirty(hasChanges); return () => setDirty(false); }, [hasChanges, setDirty]);
  function change(override: Override) {
    setDraft(previous => {
      const next = { ...(previous ?? saved) };
      const patch = { ...next[current.id], ...override };
      if (patch.textures && !Object.keys(patch.textures).length) delete patch.textures;
      if (!patch.custom_css) delete patch.custom_css;
      if (!patch.disable_package_styles) delete patch.disable_package_styles;
      if (Object.keys(patch).length) next[current.id] = patch;
      else delete next[current.id];
      return next;
    });
  }
  function token(name: string, value: string, group: ResolvedTheme | "shared" = mode) {
    const tokens = { ...delta.tokens, [group]: { ...delta.tokens?.[group], [name]: value } };
    if (group === "shared") {
      // Older saves wrote these controls to a preview mode, which takes precedence over shared.
      for (const mode of modes) {
        const values = tokens[mode];
        if (!values || !Object.hasOwn(values, name)) continue;
        const { [name]: _, ...rest } = values;
        if (Object.keys(rest).length) tokens[mode] = rest;
        else delete tokens[mode];
      }
    }
    change({ tokens });
  }
  const paletteValues = colorSets[mode];
  const invalidColor = modes.some(mode => colorFields.some(([name]) => !validHex.test(colorSets[mode][name])));
  const report = modes.flatMap(mode => pairs.map(([fg, bg]) => ({ mode, ratio: contrast(colorSets[mode][fg], colorSets[mode][bg]) })));
  const lowest = Math.min(...report.map(pair => pair.ratio));
  const lines = delta.thinking?.lines ?? defaults.thinking.lines;
  const thinkingPreset = delta.thinking?.preset ?? defaults.thinking.preset;
  const invalidLines = lines.length > 24 || lines.some(line => [...line].length > 40 || /[\x00-\x1f\x7f-\x9f]/.test(line));
  const warnings = invalidColor ? "请输入 6 位颜色代码（如 #1A7F7A）" : lowest < 2 ? "文字太难看清，请加大文字与背景的颜色差别后再保存"
    : lowest < 4.5 ? "文字可能不够清晰，建议加大颜色差别" : "文字清晰易读";
  const canSave = !busy && !validation.pending && !validation.error && !invalidColor && !invalidLines && lowest >= 2;
  const previewId = prefix.replace(/[^a-z0-9]/gi, "");
  const preview = compileThemeCss({ ...themeDeclarations(paletteValues, media?.fonts),
    ...assetDeclarations(validation.preview, current.fonts, new Map(Object.entries(media?.urls ?? {})), media?.fonts ?? new Map()),
  }, "default", previewId) + validation.preview.package_preview + texturePreview(delta.textures ?? {}, previewId) + validation.preview.hand_preview;
  const asset = (slot: string) => media?.urls[assets[slot]] ?? resolveBuiltInThemeAsset(slot);
  const selectedFont = paletteValues["--font-sans"] ?? "system";
  const selectedRadius = paletteValues["--radius-md"] ?? "12px";
  const fontChoices = useMemo(() => [...new Set(current.fonts.map(face => face.family))], [current.fonts]);

  async function apply() {
    await save(changes, plugin.enabled ? current.id : undefined);
    setDraft(undefined);
    setLineInput(undefined);
  }

  return <section className="theme-config">
    <header className="theme-config-toolbar">
      <button type="button" className="pill" onClick={leave}><ArrowLeft size={16} />插件中心</button>
      <div><h2>{plugin.manifest.name} <span className="theme-static">纯外观主题</span>
        {activePalette && <span className="theme-use-status">● 当前使用中</span>}</h2>
        <small>v{plugin.manifest.version} · {source} · 基于{paletteLabels[base][0]}（{paletteLabels[base][1]}） · 仅改变界面外观，不运行后台程序</small>
      </div>
      <div className="theme-config-controls">
        <button type="button" className="pill" onClick={restoreTheme}><RotateCcw size={15} />切回内置默认主题</button>
        <PluginSwitch plugin={plugin} toggle={toggle} disabled={busy} />
      </div>
    </header>
    <PluginTabs label="主题插件设置" prefix={prefix} active={tab} setActive={setTab} tabs={[
      { id: "appearance", label: "外观配置" }, { id: "manage", label: "权限与管理" },
    ]} />
    {feedback}
    <div role="tabpanel" id={prefix + tab + "-panel"} aria-labelledby={prefix + tab}>
    {tab === "manage" ? <div className="theme-form-group" data-neko-protected="plugin-controls">
      <h3>仅改变界面外观</h3>
      <details><summary>技术信息</summary>
        <p>SHA-256 指纹</p><code className="theme-fingerprint">{plugin.fingerprint}</code>
      </details>
      <div className="theme-config-controls">
        {plugin.update_source && <button type="button" className="pill" disabled={busy} onClick={update}>检查更新</button>}
        <button type="button" className="pill" disabled={busy} onClick={reload}>重新加载</button>
        <button type="button" className="pill" disabled={busy} onClick={uninstall}>卸载插件</button>
      </div>
    </div> : <>
      {data.palettes.length > 1 && <label className="theme-field theme-palette-select">插件色板
        <select value={current.id} disabled={busy} onChange={event => { setPaletteId(event.target.value); setLineInput(undefined); setArea("bubbles"); }}>
          {data.palettes.map(palette => <option key={palette.id} value={palette.id}>{palette.name}</option>)}
        </select>
      </label>}
      <div className="theme-config-workspace" data-textures-open={expanded || undefined}>
        <fieldset className="theme-form-column" disabled={busy}>
          <Group title="基础风格与配色" hint={`当前编辑：${mode === "light" ? "浅色" : "深色"}模式颜色 · 未调整的颜色会沿用所选基础风格`}>
            <div className="theme-segment">
              {PALETTES.map(id => <button key={id} type="button" aria-pressed={id === base} onClick={() => change({ extends: id })}>
                {paletteLabels[id][0]} <span className="theme-base-english">{paletteLabels[id][1]}{id === "tide" && "（默认）"}</span>
              </button>)}
            </div>
            <div className="theme-color-grid theme-main-colors">{colorFields.slice(0, 3).map(([name, label]) =>
              <ColorField key={name} label={label} value={paletteValues[name]} set={value => token(name, value)} />)}</div>
            <details className="theme-advanced"><summary>更多配色</summary>
              <div className="theme-color-grid">{colorFields.slice(3).map(([name, label]) =>
                <ColorField key={name} label={label} value={paletteValues[name]} set={value => token(name, value)} />)}</div>
            </details>
          </Group>
          <Group title="字体与圆角风格" hint="可使用系统字体或主题自带字体">
            <div className="theme-two-columns">
              <label className="theme-field">正文字体
                <select value={selectedFont} onChange={event => token("--font-sans", event.target.value, "shared")}>
                  <option value="system">系统无衬线 + 衬线标题（默认）</option>
                  <option value="serif">系统衬线</option><option value="mono">系统等宽</option>
                  {fontChoices.map(family => {
                    const value = `"${family}", var(--neko-base-font-sans)`;
                    return <option key={family} value={value}>{family}（主题自带）</option>;
                  })}
                  {!["system", "serif", "mono", ...fontChoices.map(family => `"${family}", var(--neko-base-font-sans)`)].includes(selectedFont)
                    && <option value={selectedFont}>主题自带字体</option>}
                </select>
              </label>
              <div className="theme-field"><span>卡片和输入框的圆角</span>
                <div className="theme-segment">{[["8px", "紧凑"], ["12px", "标准"], ["16px", "柔和"]].map(([value, label]) =>
                  <button type="button" key={value} aria-pressed={selectedRadius === value} onClick={() => token("--radius-md", value, "shared")}>
                    {label}</button>)}</div>
              </div>
            </div>
          </Group>
          <Group title="头像与插画" hint="支持 PNG、JPEG 或 WebP 图片（单张不超过 1 MB）">
            <div className="theme-slot-grid">{slots.slice(0, 3).map(([label, slot]) => <label className="theme-slot" key={slot}>
              <img src={asset(slot)} alt="" />
              <span><strong>{label}</strong><select aria-label={label} value={assets[slot] ?? ""} onChange={event =>
                change({ assets: { ...delta.assets, [slot]: event.target.value || null } })}>
                <option value="">使用默认图</option>
                {data.images.map(path => <option key={path} value={path}>{path === defaults.assets[slot] ? "插件包内置" : path}</option>)}
              </select></span>
            </label>)}</div>
            {data.images.length > 0 && <details className="theme-advanced"><summary>更多插画</summary>
              <div className="theme-slot-grid">{slots.slice(3).map(([label, slot]) => <label className="theme-field" key={slot}>
                {label}<select value={assets[slot] ?? ""} onChange={event => change({ assets: { ...delta.assets, [slot]: event.target.value || null } })}>
                  <option value="">使用默认图</option>{data.images.map(path => <option key={path} value={path}>{path}</option>)}
                </select>
              </label>)}</div>
            </details>}
          </Group>
          <Group title="思考时的提示语" hint={`每行写一句，最多 24 句，每句不超过 40 字（已填 ${lines.length} 句）`}>
            <textarea aria-label="思考时的提示语" placeholder={"每行写一句，例如：\n正在翻找相关记录…\n理一下思路，马上回复你…"} rows={3} aria-invalid={invalidLines} value={lineInput ?? lines.join("\n")}
              onChange={event => {
                setLineInput(event.target.value);
                change({ thinking: { ...delta.thinking, lines: event.target.value.split("\n").map(line => line.trim()).filter(Boolean) } });
              }} />
            <label className="theme-thinking-preset">思考样式
              <select value={thinkingPreset} onChange={event =>
                change({ thinking: { ...delta.thinking, preset: event.target.value as "cat" | "minimal" } })}>
                <option value="cat">猫咪</option><option value="minimal">极简</option>
              </select>
            </label>
          </Group>
        </fieldset>
        <ThemePreview previewRef={previewRef} mode={mode} setMode={setMode} area={area} expanded={expanded}
          textures={delta.textures ?? {}} previewId={previewId} styles={preview} asset={asset} name={current.name}
          cat={thinkingPreset === "cat"} line={lines[0]} warning={invalidColor || lowest < 4.5} message={warnings} />
        <TextureEditor key={current.id} expanded={expanded} setExpanded={setExpanded} area={area} setArea={setArea}
          delta={delta} change={change} validation={validation} hasPackage={hasPackage} busy={busy}
          showPreview={() => previewRef.current?.scrollIntoView({ block: "start" })} />
      </div>
      <footer className="theme-save-bar">
        <span>{invalidLines ? "思考文案须为 24 条以内，每条最多 40 字" : validation.error ? "请先处理质感设置中的提醒" : validation.pending && hasChanges ? "正在检查效果…" : hasChanges ? "● 有未保存更改" : ""}</span>
        <button type="button" className="pill" disabled={busy} onClick={() => {
          const { [current.id]: _, ...rest } = changes;
          setDraft(rest);
          setLineInput(undefined);
        }}><RotateCcw size={15} />重置此主题的自定义设置</button>
        {!activePalette && plugin.enabled && !hasChanges && <button type="button" className="pill" onClick={() => useTheme(current.id)}>使用主题</button>}
        <button type="button" className="primary" disabled={!canSave} onClick={() => void apply().catch(() => {})}>{plugin.enabled ? "保存并应用主题" : "保存配置"}</button>
      </footer>
    </>}
    </div>
  </section>;
}
