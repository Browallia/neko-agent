import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { ArrowUpRight } from "lucide-react";
import { compactMemoryDate, memoryRequest, type MemoryApi } from "../lib/memory-trust";
import { MemoryInlineText } from "./memory-inline-text";

export function MemorySource({ id, excerpt, date, api, open, unavailable = false, disabled = false, variant = "inline", actions }: {
  id?: number | null; excerpt?: string; date?: string | null; api: MemoryApi; open: (id: number) => void;
  unavailable?: boolean; disabled?: boolean; variant?: "inline" | "card"; actions?: ReactNode;
}) {
  const pending = useRef<AbortController | null>(null);
  const [status, setStatus] = useState<"" | "checking" | "missing" | "archived" | "error">("");
  useEffect(() => () => pending.current?.abort(), []);
  const messageId = typeof id === "number" && Number.isSafeInteger(id) && id > 0 ? id : undefined;
  async function locate() {
    if (!messageId || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setStatus("checking");
    try {
      const turn = await memoryRequest<{ filed?: boolean | number }>(api, `messages/${messageId}`, controller.signal);
      if (turn.filed) setStatus("archived");
      else { setStatus(""); open(messageId); }
    } catch (error) {
      if (!controller.signal.aborted) setStatus((error as { status?: number }).status === 404 ? "missing" : "error");
    } finally { pending.current = null; }
  }
  const missing = unavailable || status === "missing";
  const archived = !missing && status === "archived";
  const link = messageId !== undefined && !missing && <button type="button" className="memory-action is-source" disabled={disabled || status === "checking"}
    onClick={() => archived ? open(messageId) : void locate()}>
    {archived ? tr("打开已归档原话") : status === "checking" ? tr("正在找原话…") : tr("看原话")}<ArrowUpRight aria-hidden="true" />
  </button>;
  const note = missing ? <small role="status">{excerpt ? tr("原对话已不可用，以上是当时的摘录。") : tr("原对话已不可用。")}</small>
    : status === "error" && <small role="alert">{tr("暂时找不到原话，请重试。")}</small>;
  const timestamp = compactMemoryDate(date);
  const card = (excerpt || variant === "card" && (link || note)) && <div className="memory-source-card">
    <div className="memory-source-head"><span>{tr("记忆来源")}{timestamp && ` · ${timestamp}`}</span>{variant === "card" && link}</div>
    {excerpt && <blockquote className="memory-excerpt">“<MemoryInlineText text={excerpt} links={false} />”</blockquote>}
    {note}
  </div>;
  return <>
    {card}
    {variant === "inline" && !card && note}
    {actions ? <div className="memory-actions memory-entry-actions">{link}<div className="memory-actions memory-write-actions">{actions}</div></div>
      : variant === "inline" && link}
  </>;
}
