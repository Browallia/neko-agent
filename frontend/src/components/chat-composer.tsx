import { useRef, type ReactNode, type RefObject } from "react";
import { ArrowUp, Paperclip, X } from "lucide-react";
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
  pendingChat: { id: number; value: ChatSubmission }[];
  failedChat: ChatSubmission[];
  queuePaused?: boolean;
  onQuote: (quote?: Quote) => void;
  onFiles: (files: File[]) => void;
  onDraft: (text: string) => void;
  chooseAttachments: (files: File[]) => void;
  removePending: (id: number) => void;
  resumePending?: () => void;
  removeFailed: (index: number) => void;
  send: () => void;
};

export function ChatComposer({
  quote, quotePreview, files, draft, disabled, input, pendingChat, failedChat, queuePaused,
  onQuote, onFiles, onDraft, chooseAttachments, removePending, resumePending, removeFailed, send,
}: Props) {
  const picker = useRef<HTMLInputElement>(null);
  return (
    <div className="composer">
      {quote && (
        <div className="quote-preview">
          {quotePreview}
          <button
            aria-label="取消引用"
            onClick={() => {
              onQuote(undefined);
              input.current?.focus();
            }}
          >
            <X />
          </button>
        </div>
      )}
      {(pendingChat.length > 0 || failedChat.length > 0) && (
        <ul className="chat-pending" aria-live="polite">
          {queuePaused && pendingChat.length > 0 && resumePending && (
            <li>
              <span>队列已暂停（{pendingChat.length} 条待发送）</span>
              <button type="button" onClick={resumePending}>继续发送</button>
            </li>
          )}
          {pendingChat.map(({ id, value }) => (
            <li key={id}>
              <span>待发送 · {value.text || value.attachments.map((file) => file.name).join("、")}</span>
              <button aria-label="移除待发送消息" onClick={() => removePending(id)}><X size={16} /></button>
            </li>
          ))}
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
          aria-label="上传图片或文件"
          onClick={() => picker.current?.click()}
        >
          <Paperclip size={20} />
        </button>
        <div className="spacer" />
        <button className="send" aria-label="发送"
          disabled={disabled || (!draft.trim() && !files.length)} onClick={() => send()}>
          <ArrowUp />
        </button>
      </div>
    </div>
  );
}
