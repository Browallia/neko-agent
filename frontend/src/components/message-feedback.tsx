import { useState } from "react";
import { MessageSquareMore, ThumbsDown, ThumbsUp } from "lucide-react";
import { tr } from "../i18n/index.ts";

type Action = "like" | "dislike" | "correction";

export function MessageFeedback({ send }: { send: (action: Action, correction?: string) => Promise<unknown> }) {
  const [reaction, setReaction] = useState<"like" | "dislike">();
  const [editing, setEditing] = useState(false);
  const [correction, setCorrection] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");

  async function submit(action: Action) {
    setBusy(true);
    setStatus("");
    try {
      await send(action, action === "correction" ? correction.trim() : undefined);
      if (action === "correction") {
        setEditing(false);
        setCorrection("");
      } else {
        setReaction(action);
      }
      setStatus(tr("已记录反馈"));
    } catch {
      setStatus(tr("反馈未能保存，请重试"));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <button type="button" title={tr("这个回复有帮助")} aria-label={tr("这个回复有帮助")}
      aria-pressed={reaction === "like"} disabled={busy} onClick={() => void submit("like")}><ThumbsUp /></button>
    <button type="button" title={tr("这个回复没有帮助")} aria-label={tr("这个回复没有帮助")}
      aria-pressed={reaction === "dislike"} disabled={busy} onClick={() => void submit("dislike")}><ThumbsDown /></button>
    <button type="button" title={tr("纠正此回复")} aria-label={tr("纠正此回复")}
      aria-expanded={editing} disabled={busy} onClick={() => setEditing(!editing)}><MessageSquareMore /></button>
    {editing && <form className="message-feedback-form" onSubmit={event => {
      event.preventDefault();
      if (!busy && correction.trim()) void submit("correction");
    }}>
      <input aria-label={tr("用自己的话填写纠正")} placeholder={tr("用自己的话填写纠正")}
        value={correction} onChange={event => setCorrection(event.target.value)} maxLength={240} required />
      <button type="submit" disabled={busy || !correction.trim()}>{tr("保存反馈")}</button>
    </form>}
    {status && <small role="status">{status}</small>}
  </>;
}
