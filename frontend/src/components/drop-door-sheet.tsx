import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ArrowUpRight, Camera, Check, ChevronDown, FileText, Folder, Image, Inbox, Link2, Undo2, X } from "lucide-react";
import type { DropApi } from "../hooks/use-drops";
import { DROP_MAX_IMAGES, DROP_TEXT_LIMIT, dropForm, type DropReceipt, type DropTarget } from "../lib/batch-d";
import { clipboardImages } from "../lib/chat-input";
import { prepareDropImageUpload } from "../lib/image-optimize";
import type { MessageAttachment, Turn } from "../lib/chat-types";
import { DraftAttachment, MessageAttachments, useObjectURL } from "./chat-attachment";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import type { OpenImagePreview } from "./reply-media-gallery";
import "./drop-door.css";

const IMAGE_ACCEPT = "image/png,image/jpeg,image/gif,image/webp";
const targets: Record<DropTarget, string> = { auto: "自动归类", todo: "记成待办", space: "存进笔记", wiki: "收进知识库" };
const titleFor = (receipt: DropReceipt) => receipt.summary || receipt.url_title || receipt.note || "随手存的内容";
const dropStamp = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
function parsedLink(text: string) {
  const raw = /https?:\/\/[^\s<>]+/i.exec(text)?.[0];
  if (raw) {
    try { return new URL(raw); } catch { /* Incomplete link while typing. */ }
  }
}

export type DropSheetMode = { kind: "capture" } | { kind: "edit" | "view"; id: number };

type Actions = { edit: () => void; view: () => void; undo: () => void; busy: boolean };
function DropActions({ edit, view, undo, busy }: Actions) {
  return <div className="drop-actions">
    <button type="button" className="drop-soft" disabled={busy} onClick={edit}><Folder aria-hidden="true" />改去向</button>
    <button type="button" disabled={busy} onClick={view}>查看</button>
    <button type="button" disabled={busy} onClick={undo}><Undo2 aria-hidden="true" />撤销</button>
  </div>;
}

export function DropReceiptCard({ receipt, spaceName, photo, close, ...actions }: Actions & {
  receipt: DropReceipt; spaceName?: string; photo?: File; close: () => void;
}) {
  const { status } = receipt;
  const thumb = useObjectURL(photo);
  if (status === "undone") return null;
  const destination = status === "processing" ? "已收到，正在帮你归类…"
    : status === "failed" ? "原内容已保留，暂未整理好"
    : receipt.resolved_target === "todo" ? "已记成待办"
    : receipt.resolved_target === "wiki" ? "已收进知识库"
    : `已收进「${spaceName || "笔记"}」`;
  return <section className="drop-receipt" aria-label="随手存回执">
    <div role="status">
      <div className="drop-receipt-head">
        <strong className={status === "failed" ? "drop-warn" : ""}><Check aria-hidden="true" />{destination}</strong>
        <button type="button" className="drop-close-receipt" aria-label="收起回执" title="收起回执" onClick={close}><X aria-hidden="true" /></button>
      </div>
      <div className="drop-receipt-body">
        <span className="drop-receipt-thumb">{thumb ? <img src={thumb} alt="" /> : receipt.url ? <Link2 aria-hidden="true" /> : <FileText aria-hidden="true" />}</span>
        <div><strong>{titleFor(receipt)}</strong><p>{receipt.degraded_note || "不会插进当前对话"}</p></div>
      </div>
    </div>
    <DropActions {...actions} />
  </section>;
}

type SheetProps = {
  api: DropApi; mode?: DropSheetMode; receipts: DropReceipt[]; busyUndo?: number;
  spaces: { slug: string; name: string }[]; loaded: boolean; loadError: boolean;
  refresh: () => void; close: () => void; saved: (receipt: DropReceipt, photo?: File) => void;
  select: (mode: DropSheetMode) => void; undo: (receipt: DropReceipt) => Promise<void>;
  openWiki: (id: number) => void;
  openAttachment: (path: string, item: MessageAttachment) => void;
  preview: OpenImagePreview;
};

type DropPhoto = Awaited<ReturnType<typeof prepareDropImageUpload>>;

export function DropDoorSheet({ api, mode, receipts, spaces, loaded, loadError, refresh, close, saved, select,
  undo, busyUndo, openWiki, openAttachment, preview }: SheetProps) {
  const [text, setText] = useState("");
  const [photos, setPhotos] = useState<DropPhoto[]>([]);
  const [target, setTarget] = useState<DropTarget>("auto");
  const [space, setSpace] = useState("");
  const [saving, setSaving] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [original, setOriginal] = useState<Turn>();
  const [originalError, setOriginalError] = useState(false);
  const [originalAttempt, retryOriginal] = useState(0);
  const [editTarget, setEditTarget] = useState<DropTarget>("auto");
  const [editSpace, setEditSpace] = useState("");
  const [note, setNote] = useState("");
  const clientKey = useRef<string | undefined>(undefined);
  const working = useRef(false);
  const camera = useRef<HTMLInputElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const receipt = mode && mode.kind !== "capture" ? receipts.find(item => item.id === mode.id) : undefined;
  const editing = mode?.kind === "edit";
  const viewing = mode?.kind === "view";
  const selectedTarget = editing ? editTarget : target;
  const selectedSpace = editing ? editSpace : space;
  const viewedId = viewing ? receipt?.message_id : null;
  const recent = receipts.filter(item => item.status !== "undone");
  const usable = receipt && receipt.status !== "undone";
  const draftLink = parsedLink(text);
  const originalLink = parsedLink(receipt?.url || "");

  useEffect(() => {
    if (editing && receipt) {
      setEditTarget(receipt.requested_target);
      setEditSpace(receipt.requested_space || "");
      setNote(receipt.note);
    }
    // Live receipt updates should not overwrite unsaved changes in this editor.
  }, [editing, receipt?.id]);
  useEffect(() => {
    if (mode) setError("");
  }, [mode]);
  useEffect(() => {
    setOriginal(undefined);
    setOriginalError(false);
    if (!viewedId) return;
    const request = new AbortController();
    void api(`messages/${viewedId}`, { signal: request.signal }).then(response => response.json()).then(turn => {
      if (!request.signal.aborted) setOriginal(turn);
    }).catch(() => { if (!request.signal.aborted) setOriginalError(true); });
    return () => request.abort();
  }, [api, viewedId, originalAttempt]);

  function changeDraft(next: string) {
    clientKey.current = undefined;
    setText(next);
  }

  async function choose(files: File[]) {
    if (working.current || !files.length) return;
    if (files.length + photos.length > DROP_MAX_IMAGES) {
      setError("一次最多存 5 张图片");
      return;
    }
    working.current = true;
    setPreparing(true);
    setError("");
    try {
      const next: DropPhoto[] = [];
      for (const file of files) next.push(await prepareDropImageUpload(file));
      clientKey.current = undefined;
      setPhotos(previous => [...previous, ...next]);
    } catch (error) {
      setError((error as Error).message || "这张图片没能选上，请换一张");
    } finally {
      working.current = false;
      setPreparing(false);
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (working.current || (editing ? !usable : (!text.trim() && !photos.length))) return;
    working.current = true;
    setSaving(true);
    setError("");
    try {
      const response = editing ? await api(`drops/${receipt!.id}`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target: editTarget, space_slug: editTarget === "space" ? editSpace || null : null, note }),
      }) : await api("drops", { method: "POST", body: dropForm(
        clientKey.current ??= Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""),
        target, space, text, photos.map(photo => photo.file),
      ) });
      const result: { receipt: DropReceipt } = await response.json();
      if (!editing) {
        clientKey.current = undefined;
        setText(""); setPhotos([]); setTarget("auto"); setSpace("");
      }
      saved(result.receipt, editing ? undefined : photos[0]?.file);
    } catch (error) {
      setError(error instanceof TypeError ? "没能确认是否存好，点一下重试" : (error as Error).message || "没能存好，请重试");
    } finally {
      working.current = false;
      setSaving(false);
    }
  }

  return <ModalDialog ref={dialog} id="drop-door" className="drop-door" open={!!mode} sheet sheetQuery="(max-width: 640px)"
    aria-labelledby={titleId} onDismiss={close} onCancel={event => { if (saving) event.preventDefault(); }}>
    <div className="drop-head" data-sheet-header>
      <SheetHandle />
      <div><h2 id={titleId}>{editing ? "改去向" : viewing ? "查看随手存" : "随手存"}</h2>
        {!editing && !viewing && <p>拍照、贴链接或写一句话，我先帮你收好，不打断聊天</p>}</div>
      <DialogClose />
    </div>
    {viewing ? usable ? <div className="drop-original">
      <strong>{titleFor(receipt)}</strong>
      {receipt.degraded_note && <p>{receipt.degraded_note}</p>}
      {receipt.note && <p>备注：{receipt.note}</p>}
      {receipt.wiki_page_id && <button type="button" className="drop-soft" onClick={() => openWiki(receipt.wiki_page_id!)}>打开知识库里的内容 <ArrowUpRight aria-hidden="true" /></button>}
      {originalLink && <a className="drop-link" href={originalLink.href} target="_blank" rel="noreferrer">打开原链接 <ArrowUpRight aria-hidden="true" /></a>}
      {original && original.id === viewedId && <>
        {original.content && <p className="drop-original-text">{original.content}</p>}
        <MessageAttachments turn={original} api={api} open={openAttachment} preview={preview} />
      </>}
      {originalError ? <button type="button" onClick={() => retryOriginal(n => n + 1)}>原内容暂时打不开，重试</button>
        : viewedId && original?.id !== viewedId && <p role="status">正在打开原内容…</p>}
      <button type="button" className="drop-soft" onClick={() => select({ kind: "edit", id: receipt.id })}>改去向</button>
      <button type="button" disabled={busyUndo === receipt.id} onClick={() => { setError(""); void undo(receipt).catch(error => setError(error.message)); }}>撤销</button>
      {error && <p className="drop-error" role="alert">{error}</p>}
    </div> : <p role="status">这条内容已不在最近记录里。</p> : editing && !usable ? <p role="status">这条内容已不在最近记录里。</p> : <form className="drop-form" onSubmit={submit}>
      {!editing && <>
        <div className="drop-capture">
          <input ref={camera} hidden type="file" accept={IMAGE_ACCEPT} capture="environment" onChange={e => {
            void choose(Array.from(e.currentTarget.files ?? [])); e.currentTarget.value = "";
          }} />
          <input ref={picker} hidden type="file" multiple accept={IMAGE_ACCEPT} onChange={e => {
            void choose(Array.from(e.currentTarget.files ?? [])); e.currentTarget.value = "";
          }} />
          <button type="button" disabled={saving || preparing} onClick={() => camera.current?.click()}><Camera aria-hidden="true" />拍一张</button>
          <button type="button" disabled={saving || preparing} onClick={() => picker.current?.click()}><Image aria-hidden="true" />选图片</button>
        </div>
        {photos.length > 0 && <div className="draft-attachments drop-photos">
          {photos.map(({ file, optimized }, index) => <div key={`${index}-${file.name}`}>
            <DraftAttachment file={file} remove={() => {
              if (working.current) return;
              clientKey.current = undefined;
              setPhotos(previous => previous.filter((_, i) => i !== index));
            }} />
            {optimized && <small>已缩小图片</small>}
          </div>)}
        </div>}
      </>}
      <div className="drop-text-box">
        {!editing && draftLink && <div className="drop-link-chip"><Link2 aria-hidden="true" /><span>{draftLink.host}{draftLink.pathname === "/" ? "" : draftLink.pathname}</span></div>}
        <textarea rows={editing ? 2 : 3} aria-label={editing ? "备注" : "链接或想存的内容"}
          maxLength={DROP_TEXT_LIMIT} disabled={saving} value={editing ? note : text}
          placeholder={editing ? "可以补一句备注…" : "贴个链接，或随手写一句…"}
          onChange={e => editing ? setNote(e.currentTarget.value) : changeDraft(e.currentTarget.value)}
          onPaste={e => {
            if (editing) return;
            const images = clipboardImages(e.clipboardData);
            if (!images.length) return;
            if (!e.clipboardData.getData("text/plain")) e.preventDefault();
            void choose(images);
          }} />
      </div>
      <fieldset disabled={saving}>
        <legend>存到哪里</legend>
        <div className="drop-targets">
          {(Object.keys(targets) as DropTarget[]).map(value => <button key={value} type="button"
            aria-pressed={selectedTarget === value} onClick={() => {
              if (!editing && target !== value) clientKey.current = undefined;
              (editing ? setEditTarget : setTarget)(value);
            }}>{targets[value]}</button>)}
        </div>
        {selectedTarget === "space" && spaces.length > 0 && <div className="drop-spaces" role="group" aria-label="选择笔记分类">
          {[{ slug: "", name: "帮我选" }, ...spaces].map(({ slug, name }) => <button type="button" key={slug} aria-pressed={selectedSpace === slug}
            onClick={() => { if (!editing && space !== slug) clientKey.current = undefined; (editing ? setEditSpace : setSpace)(slug); }}>{name}</button>)}
        </div>}
      </fieldset>
      {error && <p className="drop-error" role="alert">{error}</p>}
      <button type="submit" className="drop-submit" disabled={saving || preparing || (!editing && !text.trim() && !photos.length)}>
        {saving ? "正在存…" : preparing ? "正在准备图片…" : editing ? "保存修改" : "存下来"}
      </button>
    </form>}
    {mode?.kind === "capture" && <div className="drop-recent">
      <div><span>最近存过的内容</span>{recent.length > 2 && <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? "收起" : "全部"} <ChevronDown aria-hidden="true" />
      </button>}</div>
      {loadError ? <button type="button" onClick={refresh}>最近记录暂时打不开，重试</button>
        : !loaded && !recent.length ? <p role="status">正在找最近存过的内容…</p>
        : !recent.length ? <p>还没存过内容</p>
        : recent.slice(0, expanded ? 20 : 2).map(item => <button key={item.id} type="button" className="drop-recent-row" disabled={saving}
          onClick={() => select({ kind: "view", id: item.id })}>
          <span className="drop-recent-tag">{item.status === "processing" ? "整理中" : item.resolved_target === "todo" ? "待办"
            : item.resolved_target === "wiki" ? "知识库" : spaces.find(s => s.slug === item.space_slug)?.name || "笔记"}</span>
          <span className="drop-recent-title">{titleFor(item)}</span>
          <time dateTime={item.created_at}>{dropStamp.format(new Date(item.created_at))}</time>
        </button>)}
    </div>}
    {mode?.kind !== "capture" && <button type="button" className="drop-back" disabled={saving} onClick={() => select({ kind: "capture" })}>
      <Inbox aria-hidden="true" />回到随手存
    </button>}
  </ModalDialog>;
}
