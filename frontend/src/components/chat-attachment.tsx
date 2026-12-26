import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";
import { Paperclip, X } from "lucide-react";
import { useMediaURL } from "../lib/media-cache";
import type { OpenImagePreview } from "./reply-media-gallery";
import type { MessageAttachment, Turn } from "../lib/chat-types";
import "./chat-attachment.css";

export function useObjectURL(blob?: Blob) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!blob) {
      setUrl("");
      return;
    }
    const next = URL.createObjectURL(blob);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [blob]);
  return url;
}

export function DraftAttachment({ file, remove }: { file: File; remove: () => void }) {
  const url = useObjectURL(file.type.startsWith("image/") ? file : undefined);
  return (
    <div className="chat-attachment">
      {url && <img src={url} alt={file.name} />}
      <button type="button" className="file" aria-label={tr("移除附件 {0}", file.name)} title={tr("移除附件 {0}", file.name)} onClick={remove}>
        <Paperclip />
        <span title={file.name}>{file.name}</span>
        <X />
      </button>
    </div>
  );
}

type AttachmentApi = (path: string, options?: RequestInit) => Promise<Response>;

export function MessageAttachments({
  turn, api, open, preview,
}: {
  turn: Pick<Turn, "id" | "attachments" | "attachment" | "mime">;
  api: AttachmentApi;
  open: (path: string, item: MessageAttachment) => void;
  preview: OpenImagePreview;
}) {
  const items = turn.attachments ?? (turn.attachment ? [{ name: turn.attachment, mime: turn.mime }] : []);
  if (!items.length) return null;
  const attachments = items.map(item => ({
    ...item,
    path: item.id === undefined ? `messages/${turn.id}/attachment` : `messages/${turn.id}/attachments/${item.id}`,
  }));
  const images = attachments.filter(item => item.mime?.startsWith("image/"));
  return (
    <div className="message-attachments">
      {attachments.map(item => {
        const { path } = item;
        return item.mime?.startsWith("image/") ? (
          <AttachmentImage key={path} name={item.name} api={api} path={path}
            open={() => preview(images, images.indexOf(item))} />
        ) : (
          <button key={path} className="file" onClick={() => open(path, item)}>
            <Paperclip />
            <span title={item.name}>{item.name}</span>
          </button>
        );
      })}
    </div>
  );
}

function AttachmentImage({
  name, api, path, open,
}: {
  name: string;
  api: AttachmentApi;
  path: string;
  open: () => void;
}) {
  const { url, error } = useMediaURL(path, api);
  return (
    <button className="file chat-attachment" aria-label={tr("查看图片 {0}", name)} onClick={open}>
      {url ? <img src={url} alt={name} loading="lazy" /> : <Paperclip />}
      <span title={name}>{error ? tr("打开 {0}", name) : name}</span>
    </button>
  );
}
