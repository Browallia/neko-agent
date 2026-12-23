import { useLayoutEffect, useRef, type ReactNode, type RefObject } from "react";
import { ArrowUp, Loader2, Paperclip, Square, X } from "lucide-react";
import { clipboardImages } from "../lib/chat-input";
import { DraftAttachment } from "./chat-attachment";
import type { ChatSubmission, Quote } from "../lib/chat-types";

type Props = {
  quote?: Quote;
  quotePreview: ReactNode;
  files: File[];
  draft: string;
  disabled: boolean;
  input: RefObject<HTMLTextAreaElement | null>;
  failedChat: ChatSubmission[];
  onQuote: (quote?: Quote) => void;
  onFiles: (files: File[]) => void;
  onDraft: (text: string) => void;
  chooseAttachments: (files: File[]) => void;
  removeFailed: (index: number) => void;
  send: () => void;
  stop?: () => void;
  stopping?: boolean;
};

function fitInput(input: HTMLTextAreaElement, measure: HTMLTextAreaElement) {
  const height = `${Math.max(44, measure.scrollHeight + measure.offsetHeight - measure.clientHeight)}px`;
  if (input.style.height !== height) input.style.height = height;
}

export function ChatComposer({
  quote, quotePreview, files, draft, disabled, input, failedChat,
  onQuote, onFiles, onDraft, chooseAttachments, removeFailed, send, stop, stopping,
}: Props) {
  const hasPayload = !!draft.trim() || files.length > 0;
  const stopLabel = stopping ? "正在停止…" : "停止回复";
  const picker = useRef<HTMLInputElement>(null);
  const measure = useRef<HTMLTextAreaElement>(null);

  // Measure wrapping off-flow so typing never collapses the focused input.
  useLayoutEffect(() => {
    if (input.current && measure.current) fitInput(input.current, measure.current);
  }, [draft, input]);

  useLayoutEffect(() => {
    const field = input.current;
    const mirror = measure.current;
    const Observer = field?.ownerDocument.defaultView?.ResizeObserver;
    if (!field || !mirror || !Observer) return;
    const observer = new Observer(() => fitInput(field, mirror));
    observer.observe(mirror);
    return () => observer.disconnect();
  }, [input]);

  return (
    <div className="composer">
      {quote && (
        <div className="quote-preview">
          {quotePreview}
          <button
            aria-label="取消引用" title="取消引用"
            onClick={() => {
              onQuote(undefined);
              input.current?.focus();
            }}
          >
            <X />
          </button>
        </div>
      )}
      {failedChat.length > 0 && (
        <ul className="chat-failed" aria-live="polite">
          {failedChat.map((value, index) => (
            <li key={index}>
              <span>发送未确认 · {value.text || value.attachments.map((file) => file.name).join("、")}</span>
              <button disabled={!!draft || files.length > 0 || !!quote} onClick={() => {
                onDraft(value.text);
                onFiles(value.attachments);
                onQuote(value.reference);
                removeFailed(index);
              }}>恢复到输入框</button>
            </li>
          ))}
        </ul>
      )}
      {files.length > 0 && (
        <div className="draft-attachments">
          {files.map((file, index) => (
            <DraftAttachment
              key={index}
              file={file}
              remove={() => onFiles(files.filter((_, i) => i !== index))}
            />
          ))}
        </div>
      )}
      <div className="composer-input">
        <textarea
          ref={input}
          rows={1}
          aria-label="消息"
          maxLength={1800}
          value={draft}
          placeholder="说点什么，或随手记一笔…"
          onChange={(e) => onDraft(e.target.value)}
          onPaste={(e) => {
            const images = clipboardImages(e.clipboardData);
            if (!images.length) return;
            if (!e.clipboardData.getData("text/plain")) e.preventDefault();
            chooseAttachments(images);
          }}
          onKeyDown={(e) => {
            if (
              e.key === "Enter" &&
              !e.shiftKey &&
              !e.nativeEvent.isComposing
            ) {
              e.preventDefault();
              send();
            }
          }}
        />
        <textarea
          ref={measure}
          className="composer-measure"
          aria-hidden="true"
          tabIndex={-1}
          rows={1}
          readOnly
          value={draft}
        />
      </div>
      <div className="tools">
        <input
          hidden
          type="file"
          multiple
          ref={picker}
          onChange={(e) => {
            const chosen = Array.from(e.target.files ?? []);
            e.target.value = "";
            if (chosen.length) chooseAttachments(chosen);
          }}
        />
        <button
          aria-label="上传图片或文件" title="上传图片或文件"
          onClick={() => picker.current?.click()}
        >
          <Paperclip size={20} />
        </button>
        <div className="spacer" />
        {(!stop || hasPayload) && (
          <button type="button" className="send" aria-label="发送" title="发送"
            disabled={disabled || !hasPayload} onClick={() => send()}>
            <ArrowUp aria-hidden="true" />
          </button>
        )}
        {stop && (
          <button type="button" className={hasPayload ? "stop-reply-btn secondary" : "stop-reply-btn send"}
            aria-label={stopLabel} title={stopLabel} disabled={stopping} onClick={stop}>
            {stopping ? <Loader2 className="spin" /> : <Square fill="currentColor" />}
          </button>
        )}
      </div>
    </div>
  );
}
