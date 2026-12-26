import { tr } from "../i18n/index.ts";
import { ArrowLeft, RotateCcw } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import builtIns from "../../../backend/plugins/theme_palettes.json" with { type: "json" };
import { PALETTES, type ResolvedTheme } from "../lib/theme.ts";
import { assetDeclarations, compileThemeCss, fetchThemeAsset, isUploadRef, themeDeclarations, type ThemePalette, type ThemeOverrides, type ThemeUpload, type Tokens } from "../lib/theme-runtime.ts";
import { resolveBuiltInThemeAsset } from "../lib/theme-assets.ts";
import { assistantTextureOpacity, texturePreview, type Area } from "../lib/theme-textures.ts";
import { prepareThemeImageUpload } from "../lib/image-optimize.ts";
import { defaultWallpaper, wallpaperDeclarations, wallpaperReadingBackgrounds, wallpaperView } from "../lib/theme-wallpaper.ts";
import { ThemeAssetSlots, imagePlace, useThemeUploadPreviews } from "./theme-asset-slots.tsx";
import { ThemeWallpaperEditor } from "./theme-wallpaper-editor.tsx";
import { ThemePreview } from "./theme-preview.tsx";
import { TextureEditor, useStylePreview } from "./theme-texture-editor.tsx";
import { paletteLabels } from "./appearance-picker.tsx";
import { PluginSwitch, PluginTabs } from "./plugin-config-page.tsx";
import type { Api, Plugin } from "./plugins";

type Override = ThemeOverrides[string];

const modes = ["light", "dark"] as const;

function withoutEmptyImageOverrides(override: Override): Override {
  const next = { ...override };
  if (next.assets && !Object.keys(next.assets).length) delete next.assets;
  const wallpaper = next.wallpaper;
  const defaults = defaultWallpaper();
  if (wallpaper && wallpaper.mode === defaults.mode && wallpaper.scope === defaults.scope &&
      wallpaper.surface_opacity === defaults.surface_opacity && modes.every(mode => {
        const view = wallpaper[mode], initial = defaults[mode];
        return !view.image && view.veil === initial.veil && view.blur === initial.blur &&
          view.fit === initial.fit && view.position === initial.position;
      })) delete next.wallpaper;
  return next;
}

function comparableOverrides(overrides: ThemeOverrides) {
  return JSON.stringify(Object.fromEntries(Object.entries(overrides).flatMap(([id, override]) => {
    const next = withoutEmptyImageOverrides(override);
    return Object.keys(next).length ? [[id, next]] : [];
  })));
}

function removeDraftImage(draft: ThemeOverrides, saved: ThemeOverrides, ref: string): ThemeOverrides {
  return Object.fromEntries(Object.entries(draft).flatMap(([id, override]) => {
    const next = { ...override };
    if (next.assets) {
      next.assets = { ...next.assets };
      for (const [slot, image] of Object.entries(next.assets)) if (image === ref) {
        const previous = saved[id]?.assets?.[slot];
        if (previous === undefined || previous === ref) delete next.assets[slot];
        else next.assets[slot] = previous;
      }
    }
    if (next.wallpaper) {
      const value = next.wallpaper;
      const restore = (mode: ResolvedTheme) => {
        const view = value[mode];
        if (view.image !== ref) return view;
        const previous = wallpaperView(saved[id]?.wallpaper, value.mode === "shared" ? "light" : mode)?.image;
        return { ...view, image: previous === ref ? null : previous ?? null };
      };
      next.wallpaper = { ...value, light: restore("light"), dark: restore("dark") };
    }
    const cleaned = withoutEmptyImageOverrides(next);
    return Object.keys(cleaned).length ? [[id, cleaned]] : [];
  }));
}

const colorFields = () => [
  ["--accent-primary", tr("主强调色")], ["--bg-canvas", tr("页面底色")], ["--bg-user-bubble", tr("我的消息气泡")],
  ["--text-primary", tr("标题文字")], ["--text-body", tr("正文文字")], ["--bg-surface", tr("卡片底色")],
  ["--accent-button", tr("主要按钮")], ["--on-accent", tr("按钮文字")],
] as const;
const pairs = [
  ["--text-primary", "--bg-canvas"], ["--text-primary", "--bg-surface"],
  ["--text-body", "--bg-canvas"], ["--text-body", "--bg-surface"], ["--text-body", "--bg-user-bubble"],
  ["--text-secondary", "--bg-canvas"], ["--text-tertiary", "--bg-surface"],
  ["--accent-primary", "--bg-canvas"], ["--on-accent", "--accent-button"],
] as const;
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
      <input type="color" value={validHex.test(value) ? value : "#000000"} aria-label={label + tr("取色器")}
        onChange={event => set(event.target.value)} />
      <input value={value} aria-label={label} maxLength={7} aria-invalid={!validHex.test(value)}
        onChange={event => set(event.target.value)} />
    </span>
  </label>;
}

function usePreviewMedia(api: Api, plugin: Plugin, palette: ThemePalette, images: string[], textures: string[], enabled: boolean) {
  const [media, setMedia] = useState<{ key: string; urls: Record<string, string>; fonts: Map<string, string> }>();
  const previewId = useId().replace(/[^a-z0-9]/gi, "");
  const imagePaths = JSON.stringify([...new Set([...images, ...textures])].sort());
  const key = JSON.stringify([plugin.manifest.id, plugin.fingerprint, palette.id, imagePaths, palette.fonts, enabled]);
  useLayoutEffect(() => {
    if (!enabled) return;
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

export function ThemeConfigPage({ plugin, api, assetApi, uploadsApi, baseline, refresh, activePalette, busy, leave, toggle, useTheme, restoreTheme, setDirty,
  save, update, uninstall, reload, feedback, source }: {
  plugin: Plugin;
  api: Api;
  assetApi: Api;
  uploadsApi: Api;
  baseline: boolean;
  refresh: () => void;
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
  const [libraryOpen, setLibraryOpen] = useState(true);
  const [added, setAdded] = useState<ThemeUpload[]>([]);
  const [removed, setRemoved] = useState<string[]>([]);
  const [imageBusy, setImageBusy] = useState(false);
  const [imageStatus, setImageStatus] = useState<{ text: string; error?: boolean }>();
  const imageRequest = useRef<AbortController>(null);
  useLayoutEffect(() => () => { imageRequest.current?.abort(); imageRequest.current = null; }, [baseline]);
  useEffect(() => {
    if (baseline) setImageBusy(false);
  }, [baseline]);
  useEffect(() => {
    if (!data.uploads) return;
    const ids = new Set(data.uploads.map(item => item.id));
    setAdded(previous => previous.some(item => ids.has(item.id)) ? previous.filter(item => !ids.has(item.id)) : previous);
    setRemoved(previous => previous.some(id => !ids.has(id)) ? previous.filter(id => ids.has(id)) : previous);
  }, [data.uploads]);
  const uploads = [...added, ...(data.uploads ?? []).filter(item => !added.some(local => local.id === item.id))]
    .filter(item => !removed.includes(item.id));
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
  const wallpaper = delta.wallpaper ?? defaultWallpaper();
  const wallpaperRefs = modes.flatMap(mode => wallpaperView(wallpaper, mode)?.image ?? []);
  const imageRefs = [...Object.values(assets), ...wallpaperRefs];
  const media = usePreviewMedia(assetApi, plugin, current, imageRefs.filter(ref => !isUploadRef(ref)), validation.preview.assets, plugin.enabled && !baseline && tab === "appearance");
  const userPreview = useThemeUploadPreviews(assetApi, plugin.manifest.id, plugin.fingerprint,
    imageRefs.filter(isUploadRef), uploads, !baseline && tab === "appearance", libraryOpen);
  const previewImage = (ref?: string | null) => ref ? userPreview(ref) ?? media?.urls[ref] : undefined;
  const hasChanges = draft !== undefined && comparableOverrides(saved) !== comparableOverrides(draft);
  useEffect(() => { setDirty(hasChanges || imageBusy); return () => setDirty(false); }, [hasChanges, imageBusy, setDirty]);
  function change(override: Override | ((previous: Override) => Override)) {
    setDraft(previous => {
      const next = { ...(previous ?? saved) };
      const prior = next[current.id] ?? {};
      const patch = { ...prior, ...(typeof override === "function" ? override(prior) : override) };
      if (patch.textures && !Object.keys(patch.textures).length) delete patch.textures;
      if (!patch.custom_css) delete patch.custom_css;
      if (!patch.disable_package_styles) delete patch.disable_package_styles;
      if (Object.keys(patch).length) next[current.id] = patch;
      else delete next[current.id];
      return next;
    });
  }
  function choose(slot: string, ref: string | null) {
    change(prior => ({ assets: { ...prior.assets, [slot]: ref } }));
  }
  const uploadPath = `plugins/${encodeURIComponent(plugin.manifest.id)}/theme/uploads`;
  async function imageAction(run: (signal: AbortSignal) => Promise<void>) {
    if (baseline || imageRequest.current || busy) return;
    const controller = imageRequest.current = new AbortController();
    const { signal } = controller;
    setImageBusy(true);
    setImageStatus(undefined);
    try { await run(signal); }
    catch (error) {
      if (!signal.aborted) setImageStatus({ text: error instanceof Error ? error.message : tr("操作没有完成，请重试"), error: true });
    } finally {
      if (!signal.aborted) {
        imageRequest.current = null;
        setImageBusy(false);
      }
    }
  }
  async function upload(file: File, slot?: string) {
    await imageAction(async signal => {
      const purpose = slot ? "slot" : "wallpaper";
      const prepared = await prepareThemeImageUpload(file, purpose);
      signal.throwIfAborted();
      const body = new FormData();
      body.append("file", prepared.file);
      body.append("purpose", purpose);
      const response = await uploadsApi(uploadPath, { method: "POST", body, signal });
      const result = await response.json().catch(() => ({}));
      signal.throwIfAborted();
      if (!response.ok || !result.item) throw Error([400, 413, 422].includes(response.status) && typeof result.detail === "string" ? result.detail : tr("图片没有上传成功，请重试"));
      const item: ThemeUpload = result.item;
      setAdded(previous => [item, ...previous.filter(other => other.id !== item.id)]);
      setRemoved(previous => previous.filter(id => id !== item.id));
      if (slot) choose(slot, item.ref);
      else change(prior => {
        const value = prior.wallpaper ?? defaultWallpaper();
        const withImage = (key: ResolvedTheme) => ({ ...value[key], image: item.ref });
        return { wallpaper: value.mode === "shared" ? { ...value, light: withImage("light"), dark: withImage("dark") }
          : { ...value, [mode]: withImage(mode) } };
      });
      setImageStatus({ text: prepared.optimized ? tr("图片较大，已缩小后上传。保存后生效。") : tr("图片已上传，保存后生效。") });
      refresh();
    });
  }
  function places(ref: string, override: Override) {
    const labels = Object.entries(override.assets ?? {}).flatMap(([slot, image]) => image === ref ? [imagePlace(slot)] : []);
    for (const mode of modes) if (override.wallpaper?.[mode].image === ref) labels.push(imagePlace(`wallpaper_${mode}`));
    return labels;
  }
  async function remove(item: ThemeUpload) {
    await imageAction(async signal => {
      const draftPlaces = Object.values(changes).flatMap(override => places(item.ref, override));
      const savedPlaces = Object.values(saved).flatMap(override => places(item.ref, override));
      const confirm = (labels: string[]) => window.confirm(labels.length
        ? tr("这张图片正用于{0}。删除后这些位置会改用原来的图片或恢复默认，确定删除吗？", [...new Set(labels)].join(tr("、")))
        : tr("删除「{0}」？", item.name));
      const knownPlaces = [...draftPlaces, ...savedPlaces];
      if (!confirm(knownPlaces)) return;
      const path = `${uploadPath}/${encodeURIComponent(item.id)}`;
      let response = await uploadsApi(path, { method: "DELETE", signal });
      if (response.status === 409) {
        const result = await response.json();
        signal.throwIfAborted();
        const labels: string[] = (result.references ?? []).flatMap((reference: { places: string[] }) => reference.places.map(imagePlace));
        if ((!labels.length || labels.some(label => !knownPlaces.includes(label))) &&
            !confirm([...knownPlaces, ...labels])) return;
        response = await uploadsApi(path + "?force=1", { method: "DELETE", signal });
      }
      signal.throwIfAborted();
      if (!response.ok && response.status !== 404) throw Error(tr("图片暂时无法删除，请重试"));
      setAdded(previous => previous.filter(other => other.id !== item.id));
      setRemoved(previous => [...previous, item.id]);
      setDraft(previous => {
        if (!previous || comparableOverrides(previous) === comparableOverrides(saved)) return undefined;
        const next = removeDraftImage(previous, saved, item.ref);
        return comparableOverrides(next) === comparableOverrides(removeDraftImage(saved, saved, item.ref)) ? undefined : next;
      });
      setImageStatus({ text: tr("图片已删除") });
      refresh();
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
  const invalidColor = modes.some(mode => colorFields().some(([name]) => !validHex.test(colorSets[mode][name])));
  const report = modes.flatMap(mode => pairs.map(([fg, bg]) => ({ mode, ratio: contrast(colorSets[mode][fg], colorSets[mode][bg]) })));
  const lowest = Math.min(...report.map(pair => pair.ratio));
  const lines = delta.thinking?.lines ?? defaults.thinking.lines;
  const thinkingPreset = delta.thinking?.preset ?? defaults.thinking.preset;
  const invalidLines = lines.length > 24 || lines.some(line => [...line].length > 40 || /[\x00-\x1f\x7f-\x9f]/.test(line));
  function readingContrast(mode: ResolvedTheme, opacity?: number) {
    const colors = colorSets[mode];
    return wallpaperReadingBackgrounds(colors["--bg-canvas"], colors["--bg-surface"], wallpaper, mode, opacity)
      .map(background => contrast(colors["--text-body"], background));
  }
  // The welcome surface still uses the wallpaper slider; an active bubble
  // texture has its own opacity. Check each against a worst-case image pixel.
  const wallpaperLowest = Math.min(...modes.flatMap(mode => readingContrast(mode)));
  const textureLowest = Math.min(...modes.flatMap(mode => {
    const opacity = assistantTextureOpacity(delta.textures?.bubbles, mode);
    return opacity === undefined ? [] : readingContrast(mode, opacity);
  }));
  const warnings = invalidColor ? tr("请输入 6 位颜色代码（如 #1A7F7A）") : lowest < 2 ? tr("文字太难看清，请加大文字与背景的颜色差别后再保存")
    : lowest < 4.5 ? tr("文字可能不够清晰，建议加大颜色差别") : textureLowest < 4.5 ? tr("壁纸较醒目，建议调高遮罩或降低气泡透亮度")
      : wallpaperLowest < 4.5 ? tr("壁纸较醒目，建议调高遮罩或文字底板") : tr("✓ 文字清晰易读");
  const canSave = !busy && !imageBusy && !validation.pending && !validation.error && !invalidColor && !invalidLines && lowest >= 2;
  const previewId = prefix.replace(/[^a-z0-9]/gi, "");
  const otherMode = mode === "light" ? "dark" : "light";
  const wallpaperStyle = (mode: ResolvedTheme) => wallpaperDeclarations(wallpaper, mode, previewImage(wallpaperView(wallpaper, mode)?.image));
  const compilePreview = (mode: ResolvedTheme, id: string) => compileThemeCss({
    ...themeDeclarations(colorSets[mode], media?.fonts), ...wallpaperStyle(mode),
    ...assetDeclarations(validation.preview, current.fonts, new Map(Object.entries(media?.urls ?? {})), media?.fonts ?? new Map()),
  }, "default", id);
  const compareId = previewId + "compare";
  const textures = delta.textures ?? {};
  const preview = compilePreview(mode, previewId) + (wallpaperRefs.length ? compilePreview(otherMode, compareId) : "")
    // Match compile_customization: package → textures → handwritten styles.
    + validation.preview.package_preview
    + texturePreview(textures, previewId) + (wallpaperRefs.length ? texturePreview(textures, compareId) : "")
    + validation.preview.hand_preview;
  const asset = (slot: string) => previewImage(assets[slot]) ?? resolveBuiltInThemeAsset(slot);
  const [paletteName, originalName] = paletteLabels[base];
  const baseName = paletteName === originalName ? paletteName : tr("{0}（{1}）", paletteName, originalName);
  const selectedFont = paletteValues["--font-sans"] ?? "system";
  const selectedRadius = paletteValues["--radius-md"] ?? "12px";
  const fontChoices = useMemo(() => [...new Set(current.fonts.map(face => face.family))], [current.fonts]);

  async function apply() {
    await save(changes, plugin.enabled ? current.id : undefined);
    setImageStatus(undefined);
    setDraft(undefined);
    setLineInput(undefined);
  }

  return <section className="theme-config">
    <header className="theme-config-toolbar">
      <button type="button" className="pill" onClick={leave}><ArrowLeft size={16} />{tr("插件中心")}</button>
      <div><h2>{plugin.manifest.name} <span className="theme-static">{tr("纯外观主题")}</span>
        {activePalette && <span className="theme-use-status">{tr("● 当前使用中")}</span>}</h2>
        <small>v{plugin.manifest.version} · {source} {tr("· 基于{0} · 仅改变界面外观，不运行后台程序", baseName)}</small>
      </div>
      <div className="theme-config-controls">
        <button type="button" className="pill" onClick={restoreTheme}><RotateCcw size={15} />{tr("切回内置默认主题")}</button>
        <PluginSwitch plugin={plugin} toggle={toggle} disabled={busy || imageBusy} />
      </div>
    </header>
    <PluginTabs label={tr("主题插件设置")} prefix={prefix} active={tab} setActive={setTab} tabs={[
      { id: "appearance", label: tr("外观配置") }, { id: "manage", label: tr("权限与管理") },
    ]} />
    {feedback}
    <div role="tabpanel" id={prefix + tab + "-panel"} aria-labelledby={prefix + tab}>
    {tab === "manage" ? <div className="theme-form-group" data-neko-protected="plugin-controls">
      <h3>{tr("仅改变界面外观")}</h3>
      <div className="theme-config-controls">
        {plugin.update_source && <button type="button" className="pill" disabled={busy || imageBusy} onClick={update}>{tr("检查更新")}</button>}
        <button type="button" className="pill" disabled={busy || imageBusy} onClick={reload}>{tr("重新加载")}</button>
        <button type="button" className="pill" disabled={busy || imageBusy} onClick={uninstall}>{tr("卸载插件")}</button>
      </div>
    </div> : <>
      {data.palettes.length > 1 && <label className="theme-field theme-palette-select">{tr("插件色板")}
        <select value={current.id} disabled={busy || imageBusy} onChange={event => { setPaletteId(event.target.value); setLineInput(undefined); setArea("bubbles"); }}>
          {data.palettes.map(palette => <option key={palette.id} value={palette.id}>{palette.name}</option>)}
        </select>
      </label>}
      <div className="theme-config-workspace" data-textures-open={expanded || undefined}>
        <fieldset className="theme-form-column" disabled={busy || imageBusy}>
          <Group title={tr("头像与插画")} hint={tr("支持 PNG、JPEG 或 WebP，单张不超过 1 MB")}>
            {baseline ? <p>{tr("当前使用默认外观，已暂停加载自定义图片。")}</p> : <ThemeAssetSlots assets={assets} asset={asset}
              uploads={uploads} images={data.images} choose={choose} upload={(slot, file) => void upload(file, slot)} remove={item => void remove(item)}
              preview={previewImage} usage={ref => {
                const labels = Object.values(changes).flatMap(override => places(ref, override));
                return labels.length ? tr("用于：{0}", [...new Set(labels)].join(tr("、"))) : tr("未使用");
              }} open={libraryOpen} setOpen={setLibraryOpen} maxCount={data.upload_usage?.max_count ?? 32} disabled={imageBusy} />}
          </Group>
          {!baseline && <Group title={tr("自定义背景壁纸")} hint={tr("为聊天添加背景图 · 单张不超过 4 MB")}>
            <ThemeWallpaperEditor value={wallpaper} mode={mode} set={wallpaper => change({ wallpaper })} upload={file => void upload(file)}
              preview={previewImage} uploads={uploads} images={data.images} disabled={imageBusy} />
          </Group>}
          <Group title={tr("基础风格与配色")} hint={tr("当前编辑：{0}模式颜色 · 未调整的颜色会沿用所选基础风格", mode === "light" ? tr("浅色") : tr("深色"))}>
            <div className="theme-segment">
              {PALETTES.map(id => <button key={id} type="button" aria-pressed={id === base} onClick={() => change({ extends: id })}>
                {paletteLabels[id][0]} <span className="theme-base-english">{paletteLabels[id][1]}{id === "tide" && tr("（默认）")}</span>
              </button>)}
            </div>
            <div className="theme-color-grid theme-main-colors">{colorFields().slice(0, 3).map(([name, label]) =>
              <ColorField key={name} label={label} value={paletteValues[name]} set={value => token(name, value)} />)}</div>
            <details className="theme-advanced"><summary>{tr("更多配色")}</summary>
              <div className="theme-color-grid">{colorFields().slice(3).map(([name, label]) =>
                <ColorField key={name} label={label} value={paletteValues[name]} set={value => token(name, value)} />)}</div>
            </details>
          </Group>
          <Group title={tr("字体与圆角风格")} hint={tr("可使用系统字体或主题自带字体")}>
            <div className="theme-two-columns">
              <label className="theme-field">{tr("正文字体")}
                <select value={selectedFont} onChange={event => token("--font-sans", event.target.value, "shared")}>
                  <option value="system">{tr("系统无衬线 + 衬线标题（默认）")}</option>
                  <option value="serif">{tr("系统衬线")}</option><option value="mono">{tr("系统等宽")}</option>
                  {fontChoices.map(family => {
                    const value = `"${family}", var(--neko-base-font-sans)`;
                    return <option key={family} value={value}>{family}{tr("（主题自带）")}</option>;
                  })}
                  {!["system", "serif", "mono", ...fontChoices.map(family => `"${family}", var(--neko-base-font-sans)`)].includes(selectedFont)
                    && <option value={selectedFont}>{tr("主题自带字体")}</option>}
                </select>
              </label>
              <div className="theme-field"><span>{tr("卡片和输入框的圆角")}</span>
                <div className="theme-segment">{[["8px", tr("紧凑")], ["12px", tr("标准")], ["16px", tr("柔和")]].map(([value, label]) =>
                  <button type="button" key={value} aria-pressed={selectedRadius === value} onClick={() => token("--radius-md", value, "shared")}>
                    {label}</button>)}</div>
              </div>
            </div>
          </Group>
          <Group title={tr("思考时的提示语")} hint={tr("每行写一句，最多 24 句，每句不超过 40 字（已填 {0} 句）", lines.length)}>
            <textarea aria-label={tr("思考时的提示语")} placeholder={tr("每行写一句，例如：\n正在翻找相关记录…\n理一下思路，马上回复你…")} rows={3} aria-invalid={invalidLines} value={lineInput ?? lines.join("\n")}
              onChange={event => {
                setLineInput(event.target.value);
                change({ thinking: { ...delta.thinking, lines: event.target.value.split("\n").map(line => line.trim()).filter(Boolean) } });
              }} />
            <label className="theme-thinking-preset">{tr("思考样式")}
              <select value={thinkingPreset} onChange={event =>
                change({ thinking: { ...delta.thinking, preset: event.target.value as "cat" | "minimal" } })}>
                <option value="cat">{tr("猫咪")}</option><option value="minimal">{tr("极简")}</option>
              </select>
            </label>
          </Group>
        </fieldset>
        <ThemePreview previewRef={previewRef} mode={mode} setMode={setMode} area={area} expanded={expanded}
          textures={textures} previewId={previewId} styles={preview} asset={asset} name={current.name}
          cat={thinkingPreset === "cat"} line={lines[0]} wallpaper={!!wallpaperStyle(mode)} scope={wallpaper.scope}
          compare={!baseline && wallpaperRefs.length ? { mode: otherMode, wallpaper: !!wallpaperStyle(otherMode), veil: wallpaperView(wallpaper, otherMode)?.veil } : undefined}
          warning={invalidColor || lowest < 4.5 || wallpaperLowest < 4.5 || textureLowest < 4.5} message={warnings} />
        <TextureEditor key={current.id} expanded={expanded} setExpanded={setExpanded} area={area} setArea={setArea}
          delta={delta} change={change} validation={validation} hasPackage={hasPackage} busy={busy}
          showPreview={() => previewRef.current?.scrollIntoView({ block: "start" })} />
      </div>
      <footer className="theme-save-bar">
        <span role={imageStatus?.error ? "alert" : "status"}>{invalidLines ? tr("思考文案须为 24 条以内，每条最多 40 字") : validation.error ? tr("请先处理质感设置中的提醒") : validation.pending && hasChanges ? tr("正在检查效果…") : imageBusy ? tr("正在处理图片…") : imageStatus?.text ?? (hasChanges ? tr("● 有未保存更改") : "")}</span>
        <button type="button" className="pill" disabled={busy || imageBusy} onClick={() => {
          const { [current.id]: _, ...rest } = changes;
          setDraft(rest);
          setLineInput(undefined);
        }}><RotateCcw size={15} />{tr("重置此主题的自定义设置")}</button>
        {!activePalette && plugin.enabled && !hasChanges && <button type="button" className="pill" onClick={() => useTheme(current.id)}>{tr("使用主题")}</button>}
        <button type="button" className="primary" disabled={!canSave} onClick={() => void apply().catch(() => {})}>{plugin.enabled ? tr("保存并应用主题") : tr("保存配置")}</button>
      </footer>
    </>}
    </div>
  </section>;
}
