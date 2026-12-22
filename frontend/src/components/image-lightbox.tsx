import { ChevronLeft, ChevronRight, Download, Maximize, Minus, Plus } from "lucide-react";
import { useEffect, useRef, useState, type PointerEvent } from "react";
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
    <ModalDialog ref={dialog} className="image-lightbox" aria-label="图片预览" onDismiss={close} onKeyDown={event => {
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
  const stage = useRef<HTMLDivElement>(null);
  const bitmap = useRef<HTMLImageElement>(null);
  const points = useRef(new Map<number, Point>());
  const gesture = useRef<{ start: Point; multiple: boolean; moved: boolean } | null>(null);
  const lastTap = useRef<{ point: Point; time: number } | null>(null);
  const lastTouch = useRef(-Infinity);
  const blockBackdrop = useRef(false);

  function bound(next: View): View {
    const area = stage.current;
    const img = bitmap.current;
    if (next.scale === 1 || !area || !img?.complete || !img.naturalWidth ||
        !img.offsetWidth || !img.offsetHeight || !area.clientWidth || !area.clientHeight) return FIT;
    const maxX = Math.max(0, (img.offsetWidth * next.scale - area.clientWidth) / 2);
    const maxY = Math.max(0, (img.offsetHeight * next.scale - area.clientHeight) / 2);
    return { scale: next.scale, x: Math.min(maxX, Math.max(-maxX, next.x)), y: Math.min(maxY, Math.max(-maxY, next.y)) };
  }

  function zoom(factor: number, origin?: Point, destination = origin) {
    if (!Number.isFinite(factor) || factor <= 0) return;
    const rect = stage.current?.getBoundingClientRect();
    setView(current => {
      const scale = Math.min(5, Math.max(1, current.scale * factor));
      const ratio = scale / current.scale;
      if (!rect || !origin || !destination) return bound({ ...current, scale });
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      return bound({
        scale,
        x: destination.x - cx - (origin.x - cx - current.x) * ratio,
        y: destination.y - cy - (origin.y - cy - current.y) * ratio,
      });
    });
  }

  useEffect(() => {
    const element = stage.current;
    if (!element) return;
    function wheel(event: WheelEvent) {
      event.preventDefault();
      const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 120 : 1);
      zoom(Math.exp(-delta * .002), { x: event.clientX, y: event.clientY });
    }
    const observer = typeof ResizeObserver === "undefined" ? undefined
      : new ResizeObserver(() => setView(bound));
    observer?.observe(element);
    element.addEventListener("wheel", wheel, { passive: false });
    return () => {
      observer?.disconnect();
      element.removeEventListener("wheel", wheel);
    };
  }, []);

  function toggleZoom(point: Point) {
    if (view.scale > 1) setView(FIT);
    else zoom(2, point);
  }

  function start(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || (event.target as Element).closest("button")) return;
    const point = { x: event.clientX, y: event.clientY };
    if (!points.current.size) {
      gesture.current = { start: point, multiple: false, moved: false };
      blockBackdrop.current = false;
    } else if (gesture.current) {
      gesture.current.multiple = true;
    }
    points.current.set(event.pointerId, point);
  }

  function move(event: PointerEvent<HTMLDivElement>) {
    const previous = points.current.get(event.pointerId);
    const current = gesture.current;
    if (!previous || !current) return;
    const point = { x: event.clientX, y: event.clientY };
    points.current.set(event.pointerId, point);
    if (distance(point, current.start) > 8 || current.multiple) {
      current.moved = true;
      blockBackdrop.current = true;
      event.currentTarget.setPointerCapture(event.pointerId);
    }
    const other = [...points.current].find(([id]) => id !== event.pointerId)?.[1];
    if (other) {
      zoom(distance(point, other) / Math.max(1, distance(previous, other)), center(previous, other), center(point, other));
    } else if (current.moved) {
      setView(view => bound({ ...view, x: view.x + point.x - previous.x, y: view.y + point.y - previous.y }));
    }
  }

  function end(event: PointerEvent<HTMLDivElement>, cancelled = false) {
    if (!points.current.delete(event.pointerId) || points.current.size) return;
    const current = gesture.current;
    gesture.current = null;
    if (cancelled || !current || current.multiple || event.pointerType === "mouse") return;
    lastTouch.current = event.timeStamp;
    const point = { x: event.clientX, y: event.clientY };
    const x = point.x - current.start.x;
    const y = point.y - current.start.y;
    if (current.moved && view.scale === 1) {
      if (y > 72 && y > Math.abs(x)) close();
      else if (total > 1 && Math.abs(x) > 56 && Math.abs(x) > Math.abs(y)) change(x > 0 ? -1 : 1);
    } else if (!current.moved && event.target === bitmap.current) {
      const tap = lastTap.current;
      if (tap && event.timeStamp - tap.time < 320 && distance(point, tap.point) < 30) {
        lastTap.current = null;
        toggleZoom(point);
      } else {
        lastTap.current = { point, time: event.timeStamp };
      }
    }
  }

  const failed = error || (decodeFailed ? "图片无法解码" : "");
  return (
    <>
      <div className="image-lightbox-toolbar">
        <button type="button" aria-label="缩小" disabled={!ready || view.scale <= 1} onClick={() => zoom(1 / 1.25)}><Minus /></button>
        <button type="button" aria-label="重置缩放" disabled={!ready || view.scale <= 1} onClick={() => setView(FIT)}>{Math.round(view.scale * 100)}%</button>
        <button type="button" aria-label="放大" disabled={!ready || view.scale >= 5} onClick={() => zoom(1.25)}><Plus /></button>
        <button type="button" aria-label="适配屏幕" disabled={!ready || view.scale <= 1} onClick={() => setView(FIT)}><Maximize /></button>
        {ready && <a href={url} download={image.name} aria-label="下载原图"><Download /></a>}
        <DialogClose label="关闭预览" />
      </div>
      <div className={`image-lightbox-stage${view.scale > 1 ? " is-zoomed" : ""}`} ref={stage}
        onPointerDown={start} onPointerMove={move} onPointerUp={endPointer => end(endPointer)}
        onPointerCancel={event => end(event, true)} onLostPointerCapture={event => end(event, true)}
        onClick={event => {
          if (event.target === event.currentTarget && !blockBackdrop.current) close();
        }}>
        {unavailable ? <span role="status">{failed}</span>
          : failed ? <button type="button" onClick={() => { setDecodeFailed(false); retry(); }}>{failed} · 重试</button>
          : url ? <img ref={bitmap} src={url} alt={image.caption || image.name} draggable={false}
            style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
            onLoad={() => { setLoadedUrl(url); setView(FIT); }}
            onError={() => { setDecodeFailed(true); setView(FIT); }}
            onDoubleClick={event => {
              if ((event.nativeEvent as globalThis.PointerEvent).pointerType === "touch") return;
              if (event.timeStamp - lastTouch.current < 350) return;
              toggleZoom({ x: event.clientX, y: event.clientY });
            }} /> : <span role="status">正在加载图片…</span>}
      </div>
      <div className="image-lightbox-footer">
        {total > 1 && <button type="button" aria-label="上一张" onClick={() => change(-1)}><ChevronLeft /></button>}
        <div className="image-lightbox-label" aria-live="polite">
          {total > 1 && <span>{index + 1} / {total}</span>}
          <span>{image.caption || image.name}</span>
        </div>
        {total > 1 && <button type="button" aria-label="下一张" onClick={() => change(1)}><ChevronRight /></button>}
        {ready && <a className="image-lightbox-open" href={url} target="_blank" rel="noopener noreferrer">打开原图</a>}
      </div>
    </>
  );
}
