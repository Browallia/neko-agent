import { useEffect, useRef, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import { memoryRequest, type MemoryApi } from "../lib/memory-trust";

export function MemorySource({ id, excerpt, api, open, unavailable = false, disabled = false, excerptOnFailure = false }: {
  id?: number | null; excerpt?: string; api: MemoryApi; open: (id: number) => void;
  unavailable?: boolean; disabled?: boolean; excerptOnFailure?: boolean;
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
  return <>
    {excerpt && (!excerptOnFailure || missing || archived || status === "error") && <blockquote className="memory-excerpt">{excerpt}</blockquote>}
    {messageId !== undefined && !missing && <button type="button" className="memory-action" disabled={disabled || status === "checking"}
      onClick={() => archived ? open(messageId) : void locate()}>
      {archived ? "打开已归档原话" : status === "checking" ? "正在找原话…" : "看原话"}<ArrowUpRight aria-hidden="true" />
    </button>}
    {missing && <small role="status">{excerpt ? "原对话已不可用，以上是当时的摘录。" : "原对话已不可用。"}</small>}
    {status === "error" && <small role="alert">暂时找不到原话，请重试。</small>}
  </>;
}
