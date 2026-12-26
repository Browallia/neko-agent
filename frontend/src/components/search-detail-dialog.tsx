import { tr, getLocale } from "../i18n/index.ts";
import { useEffect, useState, type ReactNode } from "react";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import type { AppApi, QuickItem } from "../lib/batch-a";
import type { Turn } from "../lib/chat-types";
import type { SkillDetail } from "./skills";

type Detail = { kind: "message"; turn: Turn } | { kind: "skill"; skill: SkillDetail };
export type SearchDetail = Pick<QuickItem, "id" | "label"> & { kind: Detail["kind"] };

export function SearchDetailDialog({ item, api, spaceName, onDismiss, onQuote, onRestore }: {
  item: SearchDetail;
  api: AppApi;
  spaceName: (slug: string) => string;
  onDismiss: () => void;
  onQuote: (turn: Turn) => void;
  onRestore: (turn: Turn) => Promise<boolean>;
}) {
  const [detail, setDetail] = useState<Detail>();
  const [error, setError] = useState("");
  const [restoring, setRestoring] = useState(false);
  useEffect(() => {
    const request = new AbortController();
    void (async () => {
      try {
        const response = await api(`${item.kind === "message" ? "messages" : "skills"}/${encodeURIComponent(item.id)}`, { signal: request.signal });
        const value = await response.json();
        if (!request.signal.aborted) setDetail(item.kind === "message" ? { kind: "message", turn: value } : { kind: "skill", skill: value });
      } catch {
        if (!request.signal.aborted) setError(tr("没能打开这条内容，它可能已被移除。"));
      }
    })();
    return () => request.abort();
  }, [api, item.id, item.kind]);
  let body: ReactNode;
  if (detail?.kind === "skill") body = <>
    {detail.skill.trigger && <p>{detail.skill.trigger}</p>}
    <div className="batch-detail-text">{detail.skill.content}</div>
  </>;
  else if (detail?.kind === "message") {
    const { turn } = detail;
    const date = new Date(turn.created_at);
    body = <>
      <p className="batch-detail-meta">{Number.isFinite(date.getTime()) ? date.toLocaleString(getLocale()) : ""}{turn.domain ? ` · ${spaceName(turn.domain)}` : ""}</p>
      <h3>{tr("我的原话")}</h3><div className="batch-detail-text">{turn.content || tr("这条消息没有文字。")}</div>
      {turn.reply && <><h3>{tr("Neko 的回复")}</h3><div className="batch-detail-text">{turn.reply}</div></>}
      <div className="batch-detail-actions">
        <button type="button" className="primary" disabled={restoring} onClick={() => onQuote(turn)}>{tr("引用到聊天")}</button>
        {Boolean(turn.filed) && <button type="button" className="pill" disabled={restoring} onClick={async () => {
          setRestoring(true);
          try {
            if (!await onRestore(turn)) setError(tr("没能移回主会话，请稍后再试。"));
          } catch { setError(tr("没能移回主会话，请稍后再试。")); }
          finally { setRestoring(false); }
        }}>{restoring ? tr("正在移回…") : tr("取消归档回主聊")}</button>}
      </div>
    </>;
  }
  return <ModalDialog sheet className="batch-detail" aria-label={item.kind === "message" ? tr("已归档原话") : tr("技能详情")} onDismiss={onDismiss}>
    <header data-sheet-header><SheetHandle /><h2>{item.kind === "message" ? tr("已归档原话") : detail?.kind === "skill" ? detail.skill.title : item.label}</h2><DialogClose /></header>
    <div className="batch-detail-body">
      {error && <p role="alert">{error}</p>}
      {body ?? (!error && <p role="status">{tr("正在打开…")}</p>)}
    </div>
  </ModalDialog>;
}
