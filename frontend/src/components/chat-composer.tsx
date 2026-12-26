import { tr } from "../i18n/index.ts";
import { useLayoutEffect, useRef, type ReactNode, type RefObject } from "react";
import { ArrowUp, ArrowUpRight, AtSign, CircleAlert, Mic, Paperclip, Puzzle, ShieldCheck, X } from "lucide-react";
import { clipboardImages } from "../lib/chat-input";
import { DraftAttachment } from "./chat-attachment";
import type { ChatSubmission, Quote } from "../lib/chat-types";
import type { ComposeChoice, PluginDraft } from "../plugin-views/workbench-context";
import { useMentionPicker } from "./mention-popover";
import { MentionLabels } from "./reference-labels";
import { useVoiceInput } from "../hooks/use-voice-input";
import { VoiceRecorderBar } from "./voice-recorder-bar";
import type { AppApi, MentionRef } from "../lib/batch-a";
import "./workbench-chat.css";

type Props = {
  api: AppApi;
  mentions: MentionRef[];
  onMentions: (items: MentionRef[]) => void;
  voiceConfigured: boolean;
  voiceDraftBusy?: RefObject<boolean>;
  onVoiceConnection: () => void;
  quote?: Quote;
  quotePreview: ReactNode;
  files: File[];
  draft: string;
  disabled: boolean;
  input: RefObject<HTMLTextAreaElement | null>;
  failedChat: ChatSubmission[];
  followupDraft?: { apply: () => void; dismiss: () => void };
  onQuote: (quote?: Quote) => void;
  onFiles: (files: File[]) => void;
  onDraft: (text: string) => void;
  chooseAttachments: (files: File[]) => void;
  removeFailed: (index: number) => void;
  send: () => void;
  pluginDraft?: PluginDraft;
  pluginTextTooLong?: boolean;
  onPluginChoice?: (choice: ComposeChoice) => void;
  onClearPluginQuote?: () => void;
  onReturnWorkbench?: () => void;
};

function fitInput(input: HTMLTextAreaElement, measure: HTMLTextAreaElement) {
  const height = `${Math.max(44, measure.scrollHeight + measure.offsetHeight - measure.clientHeight)}px`;
  if (input.style.height !== height) input.style.height = height;
}

export function ChatComposer({
  api, mentions, onMentions, voiceConfigured, voiceDraftBusy, onVoiceConnection, quote, quotePreview, files, draft, disabled, input, failedChat,
  onQuote, onFiles, onDraft, chooseAttachments, removeFailed, send,
  followupDraft, pluginDraft, pluginTextTooLong, onPluginChoice, onClearPluginQuote, onReturnWorkbench,
}: Props) {
  const { reference, pending } = pluginDraft ?? {};
  const hasPayload = !!draft.trim() || files.length > 0 || !!reference;
  const picker = useRef<HTMLInputElement>(null);
  const measure = useRef<HTMLTextAreaElement>(null);

  const mention = useMentionPicker(api, draft, mentions, input, onDraft, onMentions);
  const voiceSelection = useRef<{ draft: string; start: number; end: number }>(null);
  const undoVoice = useRef<{ before: string; after: string }>(null);
  const voice = useVoiceInput(api, voiceConfigured, text => {
    const selection = voiceSelection.current;
    const start = selection?.draft === draft ? selection.start : draft.length;
    const end = selection?.draft === draft ? selection.end : draft.length;
    const left = draft.slice(0, start);
    const right = draft.slice(end);
    const join = left && !/\s$/.test(left) && start === draft.length ? " " : "";
    const free = 1800 - left.length - right.length - join.length;
    if (free <= 0) {
      undoVoice.current = null;
      return { inserted: false, message: tr("输入框已满，刚才的内容没有填入。") };
    }
    const snippet = text.slice(0, free).replace(/[\uD800-\uDBFF]$/, "");
    if (!snippet) return { inserted: false, message: tr("输入框已满，刚才的内容没有填入。") };
    const next = left + join + snippet + right;
    undoVoice.current = { before: draft, after: next };
    onDraft(next);
    requestAnimationFrame(() => {
      if (input.current?.value === next) input.current.setSelectionRange(start + join.length + snippet.length, start + join.length + snippet.length);
    });
    return snippet.length < text.length ? { message: tr("字数已达上限，只填入了前半段。") } : undefined;
  });
  const voiceBusy = ["starting", "recording", "transcribing"].includes(voice.state.phase);
  useLayoutEffect(() => {
    if (!voiceDraftBusy) return;
    voiceDraftBusy.current = voiceBusy;
    return () => { voiceDraftBusy.current = false; };
  }, [voiceBusy, voiceDraftBusy]);
  function submit() {
    if (disabled || voiceBusy || !hasPayload || pluginTextTooLong) return;
    voice.cancel();
    mention.close();
    send();
  }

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
    <div className="composer" data-neko-part="composer" data-voice-active={voiceBusy || undefined}>
      {!voiceBusy && mention.popover}
      <VoiceRecorderBar state={voice.state} onCancel={voice.cancel} onStop={voice.stop} onConnection={onVoiceConnection}
        onUndo={undoVoice.current?.after === draft ? () => {
          onDraft(undoVoice.current!.before);
          undoVoice.current = null;
          voice.cancel();
        } : undefined} />
      <MentionLabels items={mentions} onRemove={item => {
        onMentions(mentions.filter(ref => ref.kind !== item.kind || ref.id !== item.id));
        input.current?.focus({ preventScroll: true });
      }} />
      {followupDraft && <div className="quote-preview workbench-compose-conflict">
        <CircleAlert aria-hidden="true" />
        <div role="status" className="workbench-compose-conflict-copy">
          <strong>{tr("「继续聊」的草稿已准备好")}</strong>
          <span>{voiceBusy ? tr("替换会停止这次语音速记，且不会发送。") : files.length || quote || reference || mentions.length ? tr("替换会清掉现有附件和引用，但不会发送。") : tr("你的原草稿还在，换用新草稿也不会自动发送。")}</span>
        </div>
        <div className="workbench-compose-choices">
          <button type="button" className="pill" onClick={() => {
            voice.cancel();
            undoVoice.current = null;
            mention.close();
            followupDraft.apply();
          }}>{tr("替换草稿")}</button>
          <button type="button" className="workbench-quote-close" aria-label={tr("保留原草稿")} onClick={followupDraft.dismiss}><X aria-hidden="true" /></button>
        </div>
      </div>}
      {quote && (
        <div className="quote-preview">
          {quotePreview}
          <button type="button"
            aria-label={tr("取消引用")} title={tr("取消引用")}
            onClick={() => {
              onQuote(undefined);
              input.current?.focus();
            }}
          >
            <X />
          </button>
        </div>
      )}
      {reference?.quote && <div className="quote-preview workbench-quote" aria-label={tr("插件引用")}>
        <Puzzle aria-hidden="true" className="workbench-quote-icon" />
        <div className="workbench-quote-copy">
          <div className="workbench-quote-title">
            <span className="workbench-quote-source" title={reference.pluginName}>{reference.pluginName}</span>
            <strong title={reference.quote.label}>{reference.quote.label}</strong>
          </div>
          {reference.quote.summary && <span className="workbench-quote-summary" title={reference.quote.summary}>{reference.quote.summary}</span>}
        </div>
        {onReturnWorkbench && <button className="workbench-quote-return" type="button" onClick={onReturnWorkbench}>
          <span>{tr("返回工作台")}</span><ArrowUpRight aria-hidden="true" />
        </button>}
        <button className="workbench-quote-close" type="button" aria-label={tr("取消插件引用")} onClick={() => {
          onClearPluginQuote?.();
          input.current?.focus();
        }}><X aria-hidden="true" /></button>
      </div>}
      {pending && <div className="quote-preview workbench-compose-conflict">
        <CircleAlert aria-hidden="true" />
        <div role="status" className="workbench-compose-conflict-copy">
          <strong>{tr("收到「")}{pending.pluginName}{tr("」的")}{pending.quote ? tr("插件引用") : tr("草稿建议")}</strong>
          <span>{tr("已保留你未发送的内容，不会自动覆盖。")}</span>
        </div>
        <div className="workbench-compose-choices">
          {pending.quote && <button className="primary" type="button" onClick={() => onPluginChoice?.("attach")}>{tr("仅附加引用")}</button>}
          {pending.text && <button className={pending.quote ? "pill" : "primary"} type="button" onClick={() => onPluginChoice?.("replace")}>{tr("替换草稿")}</button>}
          <button className="workbench-quote-close" type="button" aria-label={tr("忽略插件建议")} title={tr("忽略")} onClick={() => onPluginChoice?.("ignore")}><X aria-hidden="true" /></button>
        </div>
      </div>}
      {pluginTextTooLong && <p className="workbench-quote-limit" role="status">{tr("草稿与插件引用合计超过 1800 字，请缩短草稿或取消插件引用。")}</p>}
      {failedChat.length > 0 && (
        <ul className="chat-failed" aria-live="polite">
          {failedChat.map((value, index) => (
            <li key={index}>
              <span>{tr("发送未确认 ·")} {value.text || value.attachments.map((file) => file.name).join(tr("、"))}</span>
              <button type="button" disabled={!!draft || files.length > 0 || !!quote || !!reference || !!pending || mentions.length > 0 || voiceBusy} onClick={() => {
                onDraft(value.text);
                onFiles(value.attachments);
                onQuote(value.reference);
                onMentions(value.mentions ?? []);
                removeFailed(index);
              }}>{tr("恢复到输入框")}</button>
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
          aria-label={tr("消息")}
          maxLength={1800}
          value={draft}
          placeholder={voiceBusy ? tr("识别结果将填入这里…") : tr("说点什么，或随手记一笔…")}
          aria-controls={mention.open && !voiceBusy ? mention.id : undefined}
          onChange={(e) => { onDraft(e.target.value); if (!voiceBusy) mention.sync(e.currentTarget); }}
          onSelect={(e) => { if (!voiceBusy) mention.sync(e.currentTarget); }}
          onBlur={(e) => {
            if (!e.relatedTarget?.closest(`[id="${mention.id}"], .batch-mention-trigger`)) mention.close();
          }}
          onCompositionStart={() => { mention.composing.current = true; mention.close(); }}
          onCompositionEnd={(e) => { mention.composing.current = false; if (!voiceBusy) mention.sync(e.currentTarget); }}
          onPaste={(e) => {
            const images = clipboardImages(e.clipboardData);
            if (!images.length) return;
            if (!e.clipboardData.getData("text/plain")) e.preventDefault();
            chooseAttachments(images);
          }}
          onKeyDown={(e) => {
            if (mention.composing.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Escape" && voiceBusy) { e.preventDefault(); voice.cancel(); return; }
            if (!voiceBusy && !e.shiftKey && !e.ctrlKey && !e.metaKey && mention.key(e.key)) { e.preventDefault(); return; }
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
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
        <button type="button"
          aria-label={tr("上传图片或文件")} title={tr("上传图片或文件")}
          onClick={() => picker.current?.click()}
        >
          <Paperclip size={20} />
        </button>
        <button type="button" className="batch-mention-trigger" aria-label={tr("随手引用")} title={tr("随手引用")}
          aria-expanded={mention.open && !voiceBusy} disabled={voiceBusy} onMouseDown={e => e.preventDefault()} onClick={mention.toggle}>
          <AtSign aria-hidden="true" />
        </button>
        {voice.available && <button type="button" className="batch-mic" aria-label={voiceBusy ? tr("语音速记进行中") : tr("语音速记")}
          title={tr("语音速记")} aria-pressed={voiceBusy} disabled={voiceBusy && voice.state.phase !== "recording"} onClick={() => {
            if (voiceBusy) { voice.stop(); return; }
            mention.close();
            voiceSelection.current = { draft, start: input.current?.selectionStart ?? draft.length, end: input.current?.selectionEnd ?? draft.length };
            undoVoice.current = null;
            input.current?.blur();
            void voice.start();
          }}><Mic aria-hidden="true" /></button>}
        {reference && <span className="workbench-quote-hint"><ShieldCheck aria-hidden="true" />{tr("仅回填草稿 · 永不自动发送")}</span>}
        <div className="spacer" />
        <button type="button" className="send" aria-label={tr("发送")} title={tr("发送")}
          disabled={disabled || voiceBusy || !hasPayload || pluginTextTooLong} onClick={submit}>
          <ArrowUp aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
