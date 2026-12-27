import { tr } from "../i18n/index.ts";
import { ArrowUpRight, Check, ChevronDown, CircleAlert, Eye } from "lucide-react";
import type { BriefingAction, BriefingOvernight, BriefingTarget, WatchNotice } from "../lib/chat-types";
import { briefingSummary, briefingTitle } from "../lib/briefing-text";
import { safeWebLink } from "../lib/watch-schedules";
import "./watch-delivery.css";

function noticeSource(kind: string) {
  return kind === "custom_watch" ? tr("定时盯梢") : kind === "local_trigger" ? tr("本机事件") : tr("延后提醒");
}

export function WatchEventCard({ event }: { event: WatchNotice }) {
  const url = safeWebLink(event.url);
  return <div className="card watch-event">
    <small className="watch-heading"><Eye aria-hidden="true" />{noticeSource(event.source_kind)}</small>
    <strong>{event.title}</strong>
    {event.summary && <p>{event.summary}</p>}
    {url && <a className="watch-source" href={url} target="_blank" rel="noreferrer">{tr("打开原网页")} <ArrowUpRight aria-hidden="true" /></a>}
  </div>;
}

const actionLabel = {
  decision: () => tr("待确认"),
  approval: () => tr("待审批"),
  subtask_failed: () => tr("未完成"),
  todo: () => tr("待办"),
  echo: () => tr("待复盘"),
};

export function BriefingActions({ items, count, open, ask }: {
  items: BriefingAction[]; count: number;
  open?: (target: BriefingTarget) => void; ask?: (prompt: string) => void;
}) {
  if (!count) return <div className="morning-all-clear" role="status">
    <span><Check aria-hidden="true" /></span>{tr("今早暂无需要立刻处理的事")}
  </div>;

  function rows(actions: BriefingAction[]) {
    return <ul className="morning-action-list">{actions.map((item, index) => {
      const title = briefingTitle(item.title) || tr("查看详情");
      const reason = briefingSummary(item.summary ?? "");
      const impacted = item.affected_count ? tr("已暂停 {0} 项后续步骤", item.affected_count) : "";
      const summary = [reason, impacted].filter(Boolean).join(" · ");
      const confirm = item.item_kind === "decision" || item.item_kind === "approval";
      const target = item.target;
      const canOpen = target && (target.kind === "approval" ? !!target.approval_id
        : (target.kind === "message" ? target.message_id : target.kind === "subtask" ? target.subtask_id : target.id) > 0);
      const activate = canOpen && open ? () => open(target)
        : ask ? () => ask(tr("聊聊早报里的「{0}」这条变化。", title)) : undefined;
      const copy = <span className="morning-action-copy">
        <span className="morning-action-title">
          <small className={"morning-badge is-" + item.item_kind}>{actionLabel[item.item_kind]?.()}</small>
          <strong>{title}</strong>
        </span>
        {summary && <span className="morning-action-summary" title={summary}>{summary}</span>}
      </span>;
      return <li key={item.id ?? index}>
        {activate ? <button type="button" className="morning-action-row" onClick={activate}>
          {copy}<span className={"morning-action-pill" + (confirm ? " is-primary" : "")}>
            {confirm ? tr("去确认") : tr("去看看")}
          </span>
        </button> : <div className="morning-action-row">{copy}</div>}
      </li>;
    })}</ul>;
  }

  return items.length > 0 ? <section className="morning-section morning-actions">
    <h3><CircleAlert aria-hidden="true" />{tr("需要你处理")}<small className="morning-count">{tr("{0} 项", items.length)}</small></h3>
    {rows(items.slice(0, 3))}
    {items.length > 3 && <details className="morning-more">
      <summary>{tr("展开其余 {0} 项", items.length - 3)} <ChevronDown aria-hidden="true" /></summary>
      {rows(items.slice(3))}
    </details>}
  </section> : null;
}

type WatchDigestProps = {
  watches: WatchNotice[]; overnight: BriefingOvernight; resolved: BriefingAction[];
  overflowCount: number; ask?: (prompt: string) => void;
};

export function hasWatchUpdates({ watches, overnight, resolved, overflowCount }: WatchDigestProps) {
  return Boolean(watches.length || resolved.length || overflowCount || overnight.items.length
    || overnight.completed_count || overnight.recovered_count || overnight.dismissed_stale_count || overnight.overflow_count);
}

export function WatchDigest({ watches, overnight, resolved, overflowCount, ask }: WatchDigestProps) {
  function watchRows(items: WatchNotice[]) {
    return <ul className="morning-watch-list">{items.map((item, index) => {
      const url = safeWebLink(item.url);
      const title = briefingTitle(item.title) || tr("定时盯梢");
      const summary = briefingSummary(item.summary ?? "");
      return <li key={item.id ?? index}>
        <div className="morning-watch-title">
          <strong>{title}</strong>
          {url && <a href={url} target="_blank" rel="noreferrer" aria-label={tr("打开原网页")}><ArrowUpRight aria-hidden="true" /></a>}
        </div>
        {summary && <p>{summary}</p>}
        {((item.occurrence_count ?? 0) > 1 || ask) && <div className="morning-watch-meta">
          {(item.occurrence_count ?? 0) > 1 && <span>{tr("合并 {0} 次变化", item.occurrence_count!)}</span>}
          {ask && <button type="button" onClick={() => ask(tr("聊聊早报里的「{0}」这条变化。", title))}>{tr("问 Neko")}</button>}
        </div>}
      </li>;
    })}</ul>;
  }

  const settled = (overnight.recovered_count || 0) + (overnight.dismissed_stale_count || 0);
  const summary = [
    overnight.completed_count > 0 && tr("昨夜后台完成 {0} 项", overnight.completed_count),
    settled > 0 && tr("自动收尾 {0} 条", settled),
    resolved.length > 0 && tr("已处理 {0} 项", resolved.length),
  ].filter(Boolean).join(tr("、"));
  const hasOvernight = !!(summary || overnight.items.length || overnight.overflow_count);
  const foldSummary = summary || tr("昨夜动态");

  return <section className="morning-section morning-watch" data-has-watches={watches.length > 0}>
    <h3><Eye aria-hidden="true" />{tr("盯梢与昨夜动态")}
      {!!watches.length && <small className="morning-count">{watches.length === 1 ? tr("1 条新动态") : tr("{0} 条新动态", watches.length)}</small>}
    </h3>
    {!!watches.length && watchRows(watches.slice(0, 3))}
    {watches.length > 3 && <details className="morning-more">
      <summary>{tr("展开其余 {0} 条", watches.length - 3)} <ChevronDown aria-hidden="true" /></summary>
      {watchRows(watches.slice(3))}
    </details>}
    {hasOvernight && <details className="morning-overnight">
      <summary><ChevronDown aria-hidden="true" /><span title={foldSummary}>{foldSummary}</span>
        <span className="morning-fold-open">{tr("展开")}</span><span className="morning-fold-close">{tr("收起")}</span>
      </summary>
      {(overnight.items.length > 0 || resolved.length > 0) && <ul>
        {[...overnight.items, ...resolved].map((item, index) => {
          const url = safeWebLink(item.url);
          return <li key={item.id ?? index}>
            <strong>{briefingTitle(item.title)}</strong>
            {"live_status" in item && item.live_status === "resolved" && <small> · {tr("已处理")}</small>}
            {url && <a href={url} target="_blank" rel="noreferrer" aria-label={tr("打开原网页")}><ArrowUpRight aria-hidden="true" /></a>}
            {item.summary && <p>{briefingSummary(item.summary)}</p>}
          </li>;
        })}
      </ul>}
      {overnight.overflow_count > 0 && <p>{tr("另有 {0} 条未列出", overnight.overflow_count)}</p>}
    </details>}
    {overflowCount > 0 && <p className="morning-digest-overflow">{tr("另有 {0} 条未列出", overflowCount)}</p>}
  </section>;
}
