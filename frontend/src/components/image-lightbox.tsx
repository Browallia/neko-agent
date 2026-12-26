import { tr } from "../i18n/index.ts";
import { ChevronLeft, ChevronRight, Download, Maximize, Minus, Plus } from "lucide-react";
import { useEffect, useEffectEvent, useRef, useState, type PointerEvent } from "react";
import { useMediaURL, type MediaApi, type PreviewImage } from "../lib/media-cache";
import { DialogClose, ModalDialog } from "./modal-dialog";
import "./image-lightbox.css";

type Point = { x: number; y: number };
type View = Point & { scale: number };
const FIT = { x: 0, y: 0, scale: 1 };
const distance = (a: Point, b: Point) => Math.hypot(a.x - b.x, a.y - b.y);
const center = (a: Point, b: Point) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });

type Props = { images: PreviewImage[]; initialIndex: number; api: MediaApi; close: () => void };

function clampIndex(index: number, length: number) {
  return Number.isFinite(index) ? Math.max(0, Math.min(length - 1, Math.trunc(index))) : 0;
}

export function ImageLightbox(props: Props) {
  return props.images.length ? <LightboxDialog {...props} /> : null;
}

function LightboxDialog({ images, initialIndex, api, close }: Props) {
  const [selection, setSelection] = useState(initialIndex);
  const index = clampIndex(selection, images.length);
  const dialog = useRef<HTMLDialogElement>(null);
  const change = (step: number) => {
    dialog.current?.focus({ preventScroll: true });
    setSelection((index + step + images.length) % images.length);
  };
  return (
    <ModalDialog ref={dialog} className="image-lightbox" aria-label={tr("图片预览")} onDismiss={close} onKeyDown={event => {
      if (images.length < 2 || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      change(event.key === "ArrowLeft" ? -1 : 1);
    }}>
      <ImageSlide key={images[index].path} image={images[index]} index={index} total={images.length}
        api={api} change={change} close={close} />
    </ModalDialog>
  );
}

function ImageSlide({ image, index, total, api, change, close }: {
  image: PreviewImage; index: number; total: number; api: MediaApi;
  change: (step: number) => void; close: () => void;
}) {
  const { url, error, unavailable, retry } = useMediaURL(image.path, api);
  const [decodeFailed, setDecodeFailed] = useState(false);
  const [loadedUrl, setLoadedUrl] = useState<string>();
  const ready = Boolean(url && loadedUrl === url && !decodeFailed);
  const [view, setView] = useState(FIT);
  // Pointer events can arrive before React commits the previous transform.
  const viewRef = useRef<View>(FIT);
  const stage = useRef<HTMLDivElement>(null);
  const bitmap = useRef<HTMLImageElement>(null);
  const points = useRef(new Map<number, Point>());
  const gesture = useRef<{ start: Point; onImage: boolean; multiple: boolean; moved: boolean } | null>(null);
  const lastTap = useRef<{ point: Point; time: number } | null>(null);
  const lastTouch = useRef(-Infinity);
  const blockBackdrop = useRef(false);

  function bound(next: View): View {
    const area = stage.current;
    const img = bitmap.current;
    if (next.scale <= 1 || !area || !img?.complete || !img.naturalWidth ||
        !img.offsetWidth || !img.offsetHeight || !area.clientWidth || !area.clientHeight) return FIT;
    const maxX = Math.max(0, (img.offsetWidth * next.scale - area.clientWidth) / 2);
    const maxY = Math.max(0, (img.offsetHeight * next.scale - area.clientHeight) / 2);
    return { scale: next.scale, x: Math.min(maxX, Math.max(-maxX, next.x)), y: Math.min(maxY, Math.max(-maxY, next.y)) };
  }

  function updateView(next: View) {
    const bounded = bound(next);
    const current = viewRef.current;
    if (bounded.scale === current.scale && bounded.x === current.x && bounded.y === current.y) return;
    viewRef.current = bounded;
    setView(bounded);
  }

  function zoom(factor: number, origin?: Point, destination = origin) {
    if (!Number.isFinite(factor) || factor <= 0) return;
    const current = viewRef.current;
    const scale = Math.min(5, Math.max(1, current.scale * factor));
    const rect = stage.current?.getBoundingClientRect();
    if (!rect || !origin || !destination) {
      updateView({ ...current, scale });
      return;
    }
    const ratio = scale / current.scale;
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    updateView({
      scale,
      x: destination.x - cx - (origin.x - cx - current.x) * ratio,
      y: destination.y - cy - (origin.y - cy - current.y) * ratio,
    });
  }

  function toggleZoom(point: Point) {
    if (viewRef.current.scale > 1) updateView(FIT);
    else zoom(2, point);
  }

  function start(event: PointerEvent<HTMLDivElement>) {
    const target = event.target as Element;
    if (event.button !== 0 || target.closest("button")) return;
    const point = { x: event.clientX, y: event.clientY };
    if (!points.current.size) {
      const onImage = target === bitmap.current;
      gesture.current = { start: point, onImage, multiple: false, moved: false };
      blockBackdrop.current = false;
      if (!onImage || event.pointerType === "mouse") lastTap.current = null;
    } else if (gesture.current) {
      gesture.current.multiple = true;
      blockBackdrop.current = true;
      lastTap.current = null;
    }
    points.current.set(event.pointerId, point);

    // Direct-manipulation pointers already capture implicitly. Capture a mouse on
    // the original target to keep image double-click and backdrop click distinct.
    if (event.pointerType === "mouse") {
      try { target.setPointerCapture?.(event.pointerId); } catch { /* window listeners handle uncaptured pointers */ }
    }
  }

  function move(event: globalThis.PointerEvent) {
    const previous = points.current.get(event.pointerId);
    const current = gesture.current;
    if (!previous || !current) return;
    const point = { x: event.clientX, y: event.clientY };
    points.current.set(event.pointerId, point);
    if (!current.moved && (distance(point, current.start) > 8 || current.multiple)) {
      current.moved = true;
      blockBackdrop.current = true;
      lastTap.current = null;
    }
    if (points.current.size > 1) {
      // Keep a stable pinch pair even if a third finger lands on the stage.
      const [first, second] = points.current.keys();
      const id = event.pointerId;
      if (id !== first && id !== second) return;
      const other = points.current.get(id === first ? second : first)!;
      zoom(distance(point, other) / Math.max(1, distance(previous, other)), center(previous, other), center(point, other));
    } else if (current.moved && viewRef.current.scale > 1) {
      const view = viewRef.current;
      updateView({ ...view, x: view.x + point.x - previous.x, y: view.y + point.y - previous.y });
    }
  }

  function end(event: globalThis.PointerEvent, cancelled: boolean) {
    if (!points.current.delete(event.pointerId)) return;
    if (cancelled) {
      lastTap.current = null;
      blockBackdrop.current = true;
    }
    if (points.current.size) return;
    const current = gesture.current;
    gesture.current = null;
    if (!current || cancelled || current.multiple || event.pointerType === "mouse") return;
    lastTouch.current = event.timeStamp;
    const point = { x: event.clientX, y: event.clientY };
    const x = point.x - current.start.x;
    const y = point.y - current.start.y;
    if (current.moved || distance(point, current.start) > 8) {
      lastTap.current = null;
      blockBackdrop.current = true;
      if (viewRef.current.scale === 1) {
        if (y > 72 && y > Math.abs(x)) close();
        else if (total > 1 && Math.abs(x) > 56 && Math.abs(x) > Math.abs(y)) change(x > 0 ? -1 : 1);
      }
    } else if (current.onImage) {
      const tap = lastTap.current;
      if (tap && event.timeStamp - tap.time < 320 && distance(point, tap.point) < 30) {
        lastTap.current = null;
        toggleZoom(point);
      } else {
        lastTap.current = { point, time: event.timeStamp };
      }
    }
  }

  const handlePointer = useEffectEvent((event: globalThis.PointerEvent) => {
    if (event.type === "pointermove") move(event);
    else end(event, event.type !== "pointerup");
  });
  const handleWheel = useEffectEvent((event: WheelEvent) => {
    event.preventDefault();
    const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 120 : 1);
    zoom(Math.exp(-delta * .002), { x: event.clientX, y: event.clientY });
  });
  const reclampView = useEffectEvent(() => updateView(viewRef.current));

  useEffect(() => {
    const element = stage.current;
    const win = element?.ownerDocument.defaultView;
    if (!element || !win) return;
    const pointerEvents = ["pointermove", "pointerup", "pointercancel", "lostpointercapture"] as const;
    const pointer = (event: globalThis.PointerEvent) => handlePointer(event);
    const wheel = (event: WheelEvent) => handleWheel(event);
    const blur = () => {
      if (points.current.size) blockBackdrop.current = true;
      points.current.clear();
      gesture.current = null;
      lastTap.current = null;
    };
    const observer = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(() => reclampView());
    observer?.observe(element);
    // Track only pointers started on the stage, even if capture is unavailable
    // or a pointer leaves the stage before release.
    for (const type of pointerEvents) win.addEventListener(type, pointer, true);
    win.addEventListener("blur", blur);
    element.addEventListener("wheel", wheel, { passive: false });
    return () => {
      observer?.disconnect();
      for (const type of pointerEvents) win.removeEventListener(type, pointer, true);
      win.removeEventListener("blur", blur);
      element.removeEventListener("wheel", wheel);
    };
  }, []);

  const failed = error || (decodeFailed ? tr("图片无法解码") : "");
  return (
    <>
      <div className="image-lightbox-toolbar">
        <div className="image-lightbox-zoom">
          <button type="button" aria-label={tr("缩小")} disabled={!ready || view.scale <= 1} onClick={() => zoom(1 / 1.25)}><Minus /></button>
          <button type="button" aria-label={tr("重置缩放")} disabled={!ready || view.scale <= 1} onClick={() => updateView(FIT)}>{Math.round(view.scale * 100)}%</button>
          <button type="button" aria-label={tr("放大")} disabled={!ready || view.scale >= 5} onClick={() => zoom(1.25)}><Plus /></button>
          <button type="button" aria-label={tr("适配屏幕")} disabled={!ready || view.scale <= 1} onClick={() => updateView(FIT)}><Maximize /></button>
        </div>
        <div className="image-lightbox-actions">
          {ready && <a href={url} download={image.name} aria-label={tr("下载原图")}><Download /></a>}
          <DialogClose label={tr("关闭预览")} />
        </div>
      </div>
      <div className={`image-lightbox-stage${view.scale > 1 ? " is-zoomed" : ""}`} ref={stage}
        onPointerDown={start}
        onClick={event => {
          if (event.target === event.currentTarget && !blockBackdrop.current) close();
        }}>
        {unavailable ? <span role="status">{failed}</span>
          : failed ? <button type="button" onClick={() => { setDecodeFailed(false); retry(); }}>{failed} {tr("· 重试")}</button>
          : url ? <img ref={bitmap} src={url} alt={image.caption || image.name} draggable={false}
            style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
            onLoad={() => { setLoadedUrl(url); updateView(FIT); }}
            onError={() => { setDecodeFailed(true); updateView(FIT); }}
            onDoubleClick={event => {
              if ((event.nativeEvent as globalThis.PointerEvent).pointerType === "touch" || blockBackdrop.current) return;
              if (event.timeStamp - lastTouch.current < 350) return;
              toggleZoom({ x: event.clientX, y: event.clientY });
            }} /> : <span role="status">{tr("正在加载图片…")}</span>}
      </div>
      <div className="image-lightbox-footer">
        {total > 1 && <button type="button" aria-label={tr("上一张")} onClick={() => change(-1)}><ChevronLeft /></button>}
        <div className="image-lightbox-label" aria-live="polite">
          {total > 1 && <span>{index + 1} / {total}</span>}
          <span>{image.caption || image.name}</span>
        </div>
        {total > 1 && <button type="button" aria-label={tr("下一张")} onClick={() => change(1)}><ChevronRight /></button>}
        {ready && <a className="image-lightbox-open" href={url} target="_blank" rel="noopener noreferrer">{tr("打开原图")}</a>}
      </div>
    </>
  );
}
