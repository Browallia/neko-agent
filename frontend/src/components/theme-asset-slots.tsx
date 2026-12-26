import { tr } from "../i18n/index.ts";
import { Folder, RotateCcw, Trash2, Upload } from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { fetchThemeAsset, type AssetApi, type ThemeUpload } from "../lib/theme-runtime.ts";

export const slots = () => [
  [tr("助手头像"), "avatar"], [tr("侧栏休息猫"), "sidebar_rest_light"], [tr("欢迎页插画"), "welcome_morning"],
  [tr("白天欢迎页"), "welcome_day"], [tr("夜间欢迎页"), "welcome_night"], [tr("夜间休息猫"), "sidebar_rest_dark"],
  [tr("默认空状态"), "empty_default"], [tr("搜索空状态"), "empty_search"], [tr("梦境待机"), "dream_idle"], [tr("梦境进行中"), "dream_active"],
  [tr("早报插画"), "briefing_cat"], [tr("梦境插画"), "dream_cat"],
  [tr("海岸（浅色）"), "scene_coast_light"], [tr("海岸（深色）"), "scene_coast_dark"],
  [tr("梦海（浅色）"), "scene_dream_light"], [tr("梦海（深色）"), "scene_dream_dark"],
  [tr("天空（浅色）"), "scene_air_light"], [tr("天空（深色）"), "scene_air_dark"],
] as const;

export function imagePlace(key: string) {
  return slots().find(([, id]) => id === key)?.[0] ?? (key === "wallpaper_light" ? tr("浅色壁纸") : key === "wallpaper_dark" ? tr("深色壁纸") : tr("插画"));
}

export function imageSize(bytes: number) {
  return bytes >= 1024 ** 2 ? `${(bytes / 1024 ** 2).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function useThemeUploadPreviews(api: AssetApi, pluginId: string, fingerprint: string, paths: string[], retention: ThemeUpload[], enabled: boolean, libraryOpen: boolean) {
  const [epoch, restart] = useState(0);
  const [, redraw] = useState(0);
  const cache = useRef(new Map<string, { controller: AbortController; url?: string }>());
  const needed = JSON.stringify([...new Set(paths)].sort());
  const retained = JSON.stringify(retention.map(item => item.ref).sort());
  useLayoutEffect(() => {
    const entries = cache.current;
    function clear() {
      for (const entry of entries.values()) {
        entry.controller.abort();
        if (entry.url) URL.revokeObjectURL(entry.url);
      }
      entries.clear();
    }
    const resume = () => restart(n => n + 1);
    window.addEventListener("pagehide", clear);
    window.addEventListener("pageshow", resume);
    return () => {
      window.removeEventListener("pagehide", clear);
      window.removeEventListener("pageshow", resume);
      clear();
    };
  }, [api, pluginId, fingerprint, enabled]);
  useLayoutEffect(() => {
    const entries = cache.current;
    const keep = new Set<string>(JSON.parse(retained));
    const paths = libraryOpen ? keep : new Set<string>(JSON.parse(needed));
    let removed = false;
    for (const [ref, entry] of entries) if (!enabled || !keep.has(ref)) {
      entry.controller.abort();
      if (entry.url) URL.revokeObjectURL(entry.url);
      entries.delete(ref);
      removed = true;
    }
    if (removed) redraw(n => n + 1);
    if (!enabled) return;
    for (const ref of paths) if (keep.has(ref) && !entries.has(ref)) {
      const controller = new AbortController();
      const entry: { controller: AbortController; url?: string } = { controller };
      entries.set(ref, entry);
      void fetchThemeAsset(api, { pluginId, fingerprint }, ref, controller.signal, true).then(blob => {
        if (controller.signal.aborted) return;
        entry.url = URL.createObjectURL(blob);
        redraw(n => n + 1);
      }).catch(() => {
        // Retry on the next selection or library reopen, not in a tight loop.
        if (!controller.signal.aborted && entries.get(ref) === entry) entries.delete(ref);
      });
    }
  }, [api, pluginId, fingerprint, needed, retained, enabled, epoch, libraryOpen]);
  return (ref?: string | null) => enabled && ref ? cache.current.get(ref)?.url : undefined;
}

export function ImagePicker({ label, action, disabled, children }: {
  label: string; action: (file: File) => void; disabled?: boolean; children?: (button: ReactNode) => ReactNode;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const button = <button type="button" className="pill theme-upload-button" disabled={disabled} onClick={() => input.current?.click()}>
    <Upload size={15} aria-hidden="true" />{label}
  </button>;
  return <div className="theme-image-picker" data-dragging={dragging || undefined} onDragOver={event => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    if (!disabled) setDragging(true);
  }} onDragLeave={event => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false);
  }} onDrop={event => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    setDragging(false);
    const file = event.dataTransfer.files[0];
    if (file && !disabled) action(file);
  }}>
    <input ref={input} type="file" hidden disabled={disabled} accept="image/png,image/jpeg,image/webp" aria-label={label}
      onChange={event => {
        const file = event.target.files?.[0];
        event.target.value = "";
        if (file) action(file);
      }} />
    {children ? children(button) : button}
  </div>;
}

export function ImageOptions({ uploads, images }: { uploads: ThemeUpload[]; images: string[] }) {
  return <>{uploads.length > 0 && <optgroup label={tr("我的上传")}>{uploads.map(item => <option value={item.ref} key={item.id}>{item.name}</option>)}</optgroup>}
    {images.length > 0 && <optgroup label={tr("插件自带")}>{images.map(path => <option value={path} key={path}>{path.split("/").at(-1)}</option>)}</optgroup>}</>;
}

export function ThemeAssetSlots({ assets, asset, uploads, images, choose, upload, remove, preview, usage, open, setOpen, disabled, maxCount }: {
  assets: Record<string, string>; asset: (slot: string) => string | undefined; uploads: ThemeUpload[]; images: string[];
  choose: (slot: string, ref: string | null) => void; upload: (slot: string, file: File) => void;
  remove: (image: ThemeUpload) => void; preview: (ref: string) => string | undefined;
  usage: (ref: string) => string; open: boolean; setOpen: (open: boolean) => void; disabled: boolean; maxCount: number;
}) {
  const slotImages = uploads.filter(item => item.size_bytes <= 1024 ** 2);
  const card = ([label, slot]: ReturnType<typeof slots>[number], index: number) => {
    const ref = assets[slot];
    const item = uploads.find(item => item.ref === ref);
    return <div key={slot} className="theme-upload-slot" data-featured={index === 2 || undefined} data-uploaded={!!item || undefined}>
      <ImagePicker label={tr("上传图片")} disabled={disabled} action={file => upload(slot, file)}>{button => <>
        <div className="theme-slot-thumb" data-avatar={slot === "avatar" || undefined}>{asset(slot) && <img src={asset(slot)} alt="" />}</div>
        <div className="theme-slot-copy"><div><strong>{label}</strong><span className="theme-upload-source" data-package={!!ref && !item || undefined}>{item ? tr("我的上传") : ref ? tr("插件自带") : tr("默认图")}</span></div>
          <small>{item ? `${item.name} · ${imageSize(item.size_bytes)}` : ref ? tr("可上传本地图片覆盖") : tr("当前使用系统默认插画")}</small>
        </div>
        <div className="theme-image-actions">{button}{ref && <button type="button" className="pill" disabled={disabled} onClick={() => choose(slot, null)}>
          <RotateCcw size={14} />{tr("恢复默认")}</button>}</div>
        {(slotImages.length > 0 || images.length > 0) && <select className="theme-image-select" aria-label={label} disabled={disabled}
          value={ref ?? ""} onChange={event => choose(slot, event.target.value || null)}>
          <option value="">{tr("使用默认图")}</option><ImageOptions uploads={slotImages} images={images} />
        </select>}
      </>}</ImagePicker>
    </div>;
  };
  return <>
    <div className="theme-upload-slots">{slots().slice(0, 3).map(card)}</div>
    <details className="theme-upload-details"><summary>{tr("更多插画（15 项）")}</summary><div className="theme-upload-slots">{slots().slice(3).map(card)}</div></details>
    <details className="theme-upload-details theme-upload-library" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary><span><Folder size={15} />{tr("我上传的图片")}</span><small>{tr("已存")} {uploads.length} / {maxCount} {tr("张")}</small></summary>
      {!uploads.length ? <p>{tr("上传的图片会显示在这里，可以再次使用。")}</p> : <ul>{uploads.map(item => <li key={item.id}>
        <span className="theme-library-thumb">{preview(item.ref) && <img src={preview(item.ref)} alt="" />}</span>
        <span className="theme-library-copy"><strong>{item.name}</strong><small>{usage(item.ref)} · {imageSize(item.size_bytes)}</small></span>
        <button type="button" className="pill" disabled={disabled} aria-label={tr("删除 {0}", item.name)} onClick={() => remove(item)}><Trash2 size={14} /></button>
      </li>)}</ul>}
    </details>
  </>;
}
