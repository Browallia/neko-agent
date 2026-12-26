import { tr, getLocale } from "../../i18n/index.ts";
import { useEffect, useMemo, useState } from "react";
import { History } from "lucide-react";
import { trustDate } from "../../lib/memory-trust";
import { wikiLineDiff } from "../../lib/wiki/wiki-diff";
import type { WikiApi, WikiMissingVersion, WikiPage, WikiPastPage, WikiSnapshot } from "../../lib/wiki/wiki-types";
import { WikiDialog } from "./wiki-dialog";

export function WikiPageHistory({ api, pageId, title, current, onSelect, onDismiss }: {
  api: WikiApi; pageId: number; title?: string; current?: string; onSelect: (value: string) => void; onDismiss: () => void;
}) {
  const [items, setItems] = useState<WikiSnapshot[]>();
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [date, setDate] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    void api(`wiki/${pageId}/history?limit=50`, { signal: controller.signal }).then((response) => response.json())
      .then(({ snapshots }: { snapshots: WikiSnapshot[] }) => { if (!controller.signal.aborted) setItems(snapshots); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [api, pageId, retry]);
  return <WikiDialog title={tr("此页历史")} onDismiss={onDismiss} variant="wiki-page-history-dialog">
    {title && <p className="wiki-history-page-name">{title}</p>}
    <p className="wiki-history-hint">{tr("选择一个日期或历史记录，只回看这一页，不改动现在的 Wiki。")}</p>
    <form className="wiki-history-date" onSubmit={(event) => { event.preventDefault(); if (date) onSelect(date); }}>
      <label>{tr("回看日期")}<input type="date" required value={date} onChange={(event) => setDate(event.target.value)} /></label>
      <button type="submit" className="primary" disabled={!date}>{tr("查看这一天")}</button>
    </form>
    {error ? <p role="alert">{tr("暂时无法读取历史记录。")}<button type="button" onClick={() => setRetry((n) => n + 1)}>{tr("重试")}</button></p>
      : !items ? <p role="status">{tr("正在读取历史记录…")}</p> : !items.length && <p role="status">{tr("这页还没有可回看的记录。")}</p>}
    <ol className="wiki-page-history-list">{items?.map((item, index) => {
      const selected = Boolean(current?.startsWith(item.sha));
      return <li key={item.sha}>
        <button type="button" aria-current={selected ? "true" : undefined} onClick={() => onSelect(item.sha)}>
          <History size={16} aria-hidden="true" /><time dateTime={item.date}>{trustDate(item.date)}</time>
          <small>{selected ? tr("正在查看") : index === 0 ? tr("最近留存") : tr("查看此版本")}</small>
        </button>
      </li>;
    })}</ol>
  </WikiDialog>;
}

export function wikiMissingVersionText(version: WikiMissingVersion) {
  switch (version.reason) {
    case "git_unavailable": return tr("这页的历史记录目前不可用。");
    case "snapshot_not_found": return tr("这条历史记录已不可用。");
    case "no_snapshot_before": return version.earliest_snapshot_date
      ? tr("所选日期还没有历史记录。最早留存于 {0}。", trustDate(version.earliest_snapshot_date)) : tr("所选日期还没有历史记录。");
    case "page_not_in_snapshot": return tr("当时还没有收录这篇专页。");
    default: return tr("没有找到这个历史版本。");
  }
}

const fields = () => [["title", tr("标题")], ["summary", tr("摘要")], ["conclusions", tr("正文")], ["discipline_rule", tr("个人原则")],
  ["conflict_note", tr("待核对")], ["as_of", tr("内容截至")], ["review_after", tr("复核日")]] as const;

export function WikiVersionComparison({ past, current }: { past: WikiPastPage; current: WikiPage }) {
  const differences = useMemo(() => fields().flatMap(([key, label]) => {
    const changes = wikiLineDiff(past[key] ?? "", current[key] ?? "");
    return changes.length ? [{ label, changes }] : [];
  }), [past, current, getLocale()]);
  return <article className="wiki-paper wiki-version-comparison">
    <h1>{tr("与最新版对比")}</h1>
    <p className="wiki-history-hint">{tr("只显示文字差异。删去是旧版有、现在没有的内容；加入是最新版的新内容。")}</p>
    {!differences.length && <p role="status">{tr("两个版本的文字内容一致。")}</p>}
    {differences.map(({ label, changes }) => <section key={label}>
      <h2>{label}</h2>
      {changes.map(({ removed, added }, i) => <div className="trust-diff wiki-change" key={i}>
        {!!removed.length && <section><h4>{tr("删去 · 历史版本")}</h4><p className="trust-removed">{removed.join("\n") || tr("（空行）")}</p></section>}
        {!!added.length && <section><h4>{tr("加入 · 最新版")}</h4><p className="trust-added">{added.join("\n") || tr("（空行）")}</p></section>}
      </div>)}
    </section>)}
  </article>;
}
