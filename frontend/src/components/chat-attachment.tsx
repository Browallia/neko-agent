import { useEffect, useState } from "react";
import { Paperclip, X } from "lucide-react";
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
      <button className="file" aria-label={`移除附件 ${file.name}`} onClick={remove}>
        <Paperclip />
        <span title={file.name}>{file.name}</span>
        <X />
      </button>
    </div>
  );
}

type AttachmentApi = (path: string, options?: RequestInit) => Promise<Response>;

export function MessageAttachments({
  turn, api, open,
}: {
  turn: Pick<Turn, "id" | "attachments" | "attachment" | "mime">;
  api: AttachmentApi;
  open: (path: string, item: MessageAttachment) => void;
}) {
  const items = turn.attachments ?? (turn.attachment ? [{ name: turn.attachment, mime: turn.mime }] : []);
  if (!items.length) return null;
  return (
    <div className="message-attachments">
      {items.map((item) => {
        const path = item.id === undefined
          ? `messages/${turn.id}/attachment`
          : `messages/${turn.id}/attachments/${item.id}`;
        return item.mime?.startsWith("image/") ? (
          <AttachmentImage key={path} name={item.name} api={api} path={path} open={() => open(path, item)} />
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
  const [blob, setBlob] = useState<Blob>();
  const [failed, setFailed] = useState(false);
  const url = useObjectURL(blob);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setFailed(false);
    api(path, { signal: controller.signal })
      .then((response) => response.blob())
      .then(
        (result) => {
          if (active) setBlob(result);
        },
        () => {
          if (active && !controller.signal.aborted) setFailed(true);
        },
      );
    return () => {
      active = false;
      controller.abort();
    };
  }, [api, path]);
  return (
    <button className="file chat-attachment" aria-label={`查看图片 ${name}`} onClick={open}>
      {url ? <img src={url} alt={name} loading="lazy" /> : <Paperclip />}
      <span title={name}>{failed ? `打开 ${name}` : name}</span>
    </button>
  );
}
