import { tr } from "../i18n/index.ts";
import { ShieldCheck, Trash2 } from "lucide-react";
import type { ResolvedTheme } from "../lib/theme.ts";
import { wallpaperView, type Wallpaper, type WallpaperView } from "../lib/theme-wallpaper.ts";
import type { ThemeUpload } from "../lib/theme-runtime.ts";
import { ImageOptions, ImagePicker, imageSize } from "./theme-asset-slots.tsx";

const presets = [
  { get name() { return tr("素雅轻纱"); }, get hint() { return tr("轻柔安静"); }, light: 80, dark: 80, blur: 4, surface: 92 },
  { get name() { return tr("柔和氛围"); }, get hint() { return tr("推荐默认"); }, light: 72, dark: 78, blur: 0, surface: 88 },
  { get name() { return tr("清晰显图"); }, get hint() { return tr("透显原图"); }, light: 48, dark: 48, blur: 0, surface: 90 },
];

function Segment<T extends string>({ title, value, options, set }: { title: string; value: T; options: [T, string][]; set: (value: T) => void }) {
  return <div className="theme-wallpaper-field"><span>{title}</span><div className="theme-segment" role="group" aria-label={title}>
    {options.map(([key, name]) => <button key={key} type="button" aria-pressed={key === value} onClick={() => set(key)}>{name}</button>)}
  </div></div>;
}

function Slider({ label, min, max, value, suffix = "", low, high, set }: {
  label: string; min: number; max: number; value: number; suffix?: string; low: string; high: string; set: (value: number) => void;
}) {
  return <label className="theme-wallpaper-slider"><span><strong>{label}</strong><output>{value}{suffix}</output></span>
    <input type="range" aria-label={label} min={min} max={max} value={value} onChange={event => set(Number(event.target.value))} />
    <small><span>{low}</span><span>{high}</span></small>
  </label>;
}

export function ThemeWallpaperEditor({ value, mode, set, upload, preview, uploads, images, disabled }: {
  value: Wallpaper; mode: ResolvedTheme; set: (value: Wallpaper) => void; upload: (file: File) => void;
  preview: (ref?: string | null) => string | undefined; uploads: ThemeUpload[]; images: string[]; disabled: boolean;
}) {
  const view = wallpaperView(value, mode)!;
  const item = uploads.find(item => item.ref === view.image);
  function change(patch: Partial<WallpaperView>) {
    if (value.mode === "split") set({ ...value, [mode]: { ...value[mode], ...patch } });
    else if ("image" in patch || "fit" in patch || "position" in patch) {
      set({ ...value, light: { ...value.light, ...patch }, dark: { ...value.dark, ...patch } });
    } else set({ ...value, [mode]: { ...value[mode], ...patch } });
  }
  function setMode(strategy: Wallpaper["mode"]) {
    if (strategy === value.mode) return;
    const image = view.image ?? null;
    set({ ...value, mode: strategy, light: { ...value.light, image }, dark: { ...value.dark, image } });
  }
  return <div className="theme-wallpaper-editor">
    <div className="theme-segment" role="group" aria-label={tr("壁纸浅深设置")}>
      <button type="button" aria-pressed={value.mode === "shared"} onClick={() => setMode("shared")}>{tr("浅深共用（推荐）")}</button>
      <button type="button" aria-pressed={value.mode === "split"} onClick={() => setMode("split")}>{tr("浅深分开")}</button>
    </div>
    {value.mode === "split" && <small>{tr("正在设置")}{mode === "light" ? tr("浅色") : tr("深色")}{tr("壁纸，可在即时预览切换。")}</small>}
    <div className="theme-wallpaper-pick" data-has-image={!!view.image || undefined}>
      <ImagePicker label={view.image ? tr("更换壁纸") : tr("点击上传壁纸，或把图片拖到这里")} disabled={disabled} action={upload}>{button => <>
        {view.image && <figure>{preview(view.image) && <img src={preview(view.image)} alt={tr("当前壁纸")} />}
          <figcaption>{item ? `${item.name} · ${imageSize(item.size_bytes)}` : tr("插件自带壁纸")}</figcaption></figure>}
        <div className="theme-wallpaper-choice">
          {view.image ? <strong>{item?.name ?? tr("插件自带壁纸")}</strong> : <small>{tr("建议挑选构图舒展或色调柔和的图片")}</small>}
          <div className="theme-image-actions">{button}
            {view.image && <button type="button" className="pill" onClick={() => change({ image: null })}><Trash2 size={14} />{tr("移除壁纸")}</button>}
          </div>
          {(uploads.length > 0 || images.length > 0) && <select className="theme-image-select" aria-label={tr("从已有图片选壁纸")} value={view.image ?? ""}
            onChange={event => change({ image: event.target.value || null })}>
            <option value="">{tr("从已有图片选")}</option><ImageOptions uploads={uploads} images={images} />
          </select>}
        </div>
      </>}</ImagePicker>
    </div>
    {view.image && <>
      <div className="theme-wallpaper-presets" role="group" aria-label={tr("壁纸观感")}>
        {presets.map(preset => <button type="button" key={preset.name}
          aria-pressed={view.veil === preset[mode] && view.blur === preset.blur && value.surface_opacity === preset.surface}
          onClick={() => set({ ...value, surface_opacity: preset.surface,
            light: value.mode === "shared" || mode === "light" ? { ...value.light, veil: preset.light, blur: preset.blur } : value.light,
            dark: value.mode === "shared" || mode === "dark" ? { ...value.dark, veil: preset.dark, blur: preset.blur } : value.dark,
          })}><strong>{preset.name}</strong><small>{preset.hint}</small></button>)}
      </div>
      <div className="theme-two-columns">
        <Segment title={tr("适配方式")} value={view.fit} options={[["cover", tr("铺满画面")], ["contain", tr("完整居中")], ["tile", tr("平铺纹理")]]} set={fit => change({ fit })} />
        <Segment title={tr("生效范围")} value={value.scope} options={[["chat", tr("仅聊天区")], ["window", tr("整个窗口")]]} set={scope => set({ ...value, scope })} />
      </div>
      {view.fit !== "tile" && <Segment title={tr("画面重心")} value={view.position} options={[["center", tr("居中")], ["top", tr("偏上")], ["bottom", tr("偏下")], ["left", tr("偏左")], ["right", tr("偏右")]]}
        set={position => change({ position })} />}
      <div className="theme-wallpaper-sliders">
        <Slider label={tr("背景遮罩浓度")} min={35} max={92} value={view.veil} suffix="%" low={tr("更显原图")} high={tr("更柔和护眼")} set={veil => change({ veil })} />
        <Slider label={tr("画面柔和度（轻柔虚化）")} min={0} max={20} value={view.blur} low={tr("清晰")} high={tr("柔雾")} set={blur => change({ blur })} />
        <Slider label={tr("文字底板清晰度")} min={70} max={98} value={value.surface_opacity} suffix="%" low={tr("轻盈半透")} high={tr("实心清晰")} set={surface_opacity => set({ ...value, surface_opacity })} />
      </div>
    </>}
    <div className="theme-wallpaper-protection"><ShieldCheck size={17} /><div><strong>{view.image ? tr("已自动开启文字清晰保护") : tr("壁纸不会盖住聊天文字")}</strong>
      <p>{tr("铺上壁纸后，助手回复、欢迎页和时间标签默认会加上底板。选用气泡质感后，气泡会改用该质感的底色。")}</p></div></div>
  </div>;
}
