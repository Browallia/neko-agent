import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import type { ReplyMedia } from "../lib/chat-types";
import { useMediaURL, type MediaApi, type PreviewImage } from "../lib/media-cache";
import "./reply-media-gallery.css";

export type OpenImagePreview = (images: PreviewImage[], index: number) => void;

function Tile({ item, api, open, solo }: {
  item: ReplyMedia;
  api: MediaApi;
  open: () => void;
  solo: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  const [decodeFailed, setDecodeFailed] = useState(false);
  const { url, error, unavailable, retry } = useMediaURL(`media/${item.id}`, api, visible);

  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    if (!("IntersectionObserver" in window)) {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) {
        setVisible(true);
        observer.disconnect();
      }
    }, { rootMargin: "300px" });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const label = item.caption || item.name;
  const ratio = solo && item.width > 0 && item.height > 0
    ? Math.min(16 / 9, Math.max(3 / 4, item.width / item.height)) : 4 / 3;
  const failure = error || (decodeFailed ? tr("图片无法解码") : "");
  return (
    <div ref={ref} className="reply-media-tile">
      {unavailable ? <div className="reply-media-frame" role="status" style={{ aspectRatio: ratio }}>
        <span className="reply-media-error">{failure}</span>
      </div> : <button type="button"
        className={`reply-media-frame${url || failure ? "" : " is-loading"}`}
        style={{ aspectRatio: ratio }}
        aria-label={failure ? tr("重试加载 {0}", item.name) : tr("查看图片 {0}", label)}
        onClick={failure ? () => { setDecodeFailed(false); retry(); } : open}>
        {failure ? <span className="reply-media-error">{failure} {tr("· 重试")}</span>
          : url && <img src={url} alt={label} decoding="async" onError={() => setDecodeFailed(true)} />}
      </button>}
      <div className="reply-media-caption">
        <span title={label}>{label}</span>
        <span>{item.width}×{item.height}</span>
      </div>
    </div>
  );
}

export function ReplyMediaGallery({ items, api, open }: {
  items?: ReplyMedia[];
  api: MediaApi;
  open: OpenImagePreview;
}) {
  if (!items?.length) return null;
  const gallery = items.slice(0, 4);
  const images = gallery.map(item => ({ path: `media/${item.id}`, name: item.name, caption: item.caption }));
  return (
    <div className="reply-media-gallery" data-count={gallery.length}>
      {gallery.map((item, index) => <Tile key={item.id} item={item} api={api}
        solo={gallery.length === 1} open={() => open(images, index)} />)}
    </div>
  );
}
