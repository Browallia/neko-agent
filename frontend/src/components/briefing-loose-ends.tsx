import { useId, useRef, useState } from "react";
import { ArrowUpRight, Check, Compass, X } from "lucide-react";
import type { ActOnLooseEnd, LooseEnd, LooseEndAction } from "../lib/batch-d";

const resolved = {
  converted_todo: "已建为待办", continued: "已备好草稿", done: "已处理", dismissed: "不再提醒", expired: "不再提醒",
} as const;

function age(created: string, date: string) {
  const days = Math.round((Date.parse(date) - Date.parse(created.slice(0, 10))) / 86_400_000);
  return !Number.isFinite(days) ? "" : days <= 0 ? "今天聊到" : `${days} 天前聊到`;
}

export function BriefingLooseEnds({ items, date, act, locate }: {
  items: LooseEnd[]; date: string; act?: ActOnLooseEnd; locate?: (id: number) => void;
}) {
  const title = useId();
  if (!items.length) return null;
  return <section className="morning-section morning-loose" aria-labelledby={title}>
    <h3 id={title}><Compass aria-hidden="true" /><span>近一周差点漏掉的事</span><small>{items.some(item => item.status === "open") ? "还没放进待办" : "都已收尾"}</small>
      <span className="morning-loose-count">{items.length} 项</span></h3>
    <ul>{items.map(item => <LooseEndRow key={item.id} item={item} date={date} act={act} locate={locate} />)}</ul>
  </section>;
}

function LooseEndRow({ item, date, act, locate }: {
  item: LooseEnd; date: string; act?: ActOnLooseEnd; locate?: (id: number) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const open = item.status === "open";
  const tone = item.space_slug && ["daily", "life", "work", "stock"].includes(item.space_slug) ? item.space_slug : "custom";
  const title = useId();

  async function run(action: LooseEndAction) {
    if (!act || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try { await act(item.id, action); }
    catch (error) { setError((error as Error).message || "刚才没有操作成功，请重试"); }
    finally { pending.current = false; setBusy(false); }
  }

  return <li className={"morning-loose-item" + (open ? "" : " is-resolved")} aria-labelledby={title}>
    <div className="morning-loose-title">
      <strong id={title}>{item.title}</strong>
      {item.space_name && <span className={`morning-wiki-space morning-wiki-space-${tone}`}>{item.space_name}</span>}
      {open && act && <button className="morning-loose-dismiss" type="button" title="不再提醒" aria-label="不再提醒"
        disabled={busy} onClick={() => void run("dismiss")}><X aria-hidden="true" /></button>}
    </div>
    <div className="morning-loose-quote">
      <span>“{item.quote}”</span>
      {locate && <button type="button" onClick={() => locate(item.source_message_id)}>看原话 <ArrowUpRight aria-hidden="true" /></button>}
    </div>
    {open ? <>
      <p className="morning-loose-meta"><time dateTime={item.created_at}>{age(item.created_at, date)}</time>{item.reason && ` · ${item.reason}`}</p>
      {act && <div className="morning-loose-actions">
        <button type="button" disabled={busy} onClick={() => void run("todo")}>建待办</button>
        <button type="button" disabled={busy} onClick={() => void run("continue")}>继续聊</button>
        <button type="button" disabled={busy} onClick={() => void run("done")}>已处理</button>
      </div>}
    </> : <div className="morning-loose-resolved" role="status"><Check aria-hidden="true" />{resolved[item.status as keyof typeof resolved]}</div>}
    {error && <p className="morning-error" role="alert">{error}</p>}
  </li>;
}
