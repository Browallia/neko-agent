import { ArrowUpRight, ChevronDown, Eye, MessageCircle, Sunrise } from "lucide-react";
import type { WatchNotice } from "../lib/chat-types";
import { safeWebLink } from "../lib/watch-schedules";
import "./watch-delivery.css";

function noticeSource(kind: string) {
  return kind === "custom_watch" ? "定时盯梢" : kind === "local_trigger" ? "本机事件" : "延后提醒";
}

export function WatchEventCard({ event }: { event: WatchNotice }) {
  const url = safeWebLink(event.url);
  return <div className="card watch-event">
    <small className="watch-heading"><Eye aria-hidden="true" />{noticeSource(event.source_kind)}</small>
    <strong>{event.title}</strong>
    {event.summary && <p>{event.summary}</p>}
    {url && <a className="watch-source" href={url} target="_blank" rel="noreferrer">打开原网页 <ArrowUpRight aria-hidden="true" /></a>}
  </div>;
}

function DigestList({ items, ask }: { items: WatchNotice[]; ask?: (prompt: string) => void }) {
  return <ul className="watch-digest-list">{items.map((item, index) => {
    const url = safeWebLink(item.url);
    return <li key={item.id ?? `${item.source_kind}-${index}`}>
      <small>{noticeSource(item.source_kind)}{(item.occurrence_count ?? 0) > 1 && ` · 合并 ${item.occurrence_count} 次`}</small>
      <div><strong>{item.title}</strong></div>
      {item.summary && <p>{item.summary}</p>}
      {(url || ask) && <div className="watch-digest-actions watch-actions">
        {url && <a className="watch-source" href={url} target="_blank" rel="noreferrer">打开原网页 <ArrowUpRight aria-hidden="true" /></a>}
        {ask && <button type="button" className="morning-reminder" onClick={() => ask(`聊聊早报里的「${item.title}」这条变化。`)}>
          <MessageCircle aria-hidden="true" />去聊聊
        </button>}
      </div>}
    </li>;
  })}</ul>;
}

export function WatchDigest({ items, overflowCount, ask }: {
  items: WatchNotice[]; overflowCount: number; ask?: (prompt: string) => void;
}) {
  if (!items.length) return null;
  return <section className="morning-section watch-digest">
    <h3><Sunrise aria-hidden="true" />昨夜汇总与盯梢变化</h3>
    <DigestList items={items.slice(0, 3)} ask={ask} />
    {items.length > 3 && <details className="watch-disclosure">
      <summary>展开其余 {items.length - 3} 条 <ChevronDown aria-hidden="true" /></summary>
      <DigestList items={items.slice(3)} ask={ask} />
    </details>}
    {overflowCount > 0 && <p>这份早报还有 {overflowCount} 条延后提醒未展开列出。</p>}
  </section>;
}
