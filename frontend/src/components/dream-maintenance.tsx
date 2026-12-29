import { AlertCircle, BookOpen } from "lucide-react";
import { getLocale, tr } from "../i18n/index.ts";
import type { DreamAttention, DreamWikiAudit } from "../lib/dream-types";

function number(value: number) {
  return new Intl.NumberFormat(getLocale()).format(value);
}

export function WikiAuditSummary({ audit, className }: { audit: DreamWikiAudit; className: string }) {
  return <section className={className}>
    <h3><BookOpen aria-hidden="true" />{tr("Wiki 体积审计")}</h3>
    <ul>
      <li>{tr("{0} 篇 · {1} 字节", number(audit.documents), number(audit.bytes))}</li>
      <li>{[tr("超限 {0} 篇", number(audit.oversized)), tr("冷页 {0} 篇", number(audit.cold_candidates)),
        tr("归档 {0} 篇", number(audit.archived))].join(" · ")}</li>
    </ul>
  </section>;
}

function attentionText(item: DreamAttention): string {
  switch (item.code) {
    case "sqlite_integrity":
    case "sqlite_unavailable": {
      const label = tr(item.code === "sqlite_integrity" ? "SQLite 快速检查发现异常" : "SQLite 快速检查未完成");
      return item.bytes == null ? label : `${label} · ${number(item.bytes)} B`;
    }
    case "service_log_errors":
      return tr("近期服务日志 · ERROR {0} · CRITICAL {1}", item.errors, item.critical);
    case "orphan_worktrees":
      return tr("孤儿 Wiki 工作树 · {0}", item.count);
    case "orphan_task_worktrees":
      return tr("孤儿子任务工作树 · {0}", item.count);
    case "large_tmp":
      return tr("临时目录体积过大 · {0} · {1} 字节", item.area === "tmp" ? "tmp" : ".wiki-worktrees", number(item.bytes));
    case "tmp_scan_limit":
      return tr("临时目录扫描达到上限 · {0}", item.area === "tmp" ? "tmp" : ".wiki-worktrees");
  }
}

export function DreamAttentionList({ items, className }: { items: DreamAttention[]; className: string }) {
  if (!items.length) return null;
  return <section className={className}>
    <h3><AlertCircle aria-hidden="true" />{tr("需关注")}</h3>
    <ul>{items.map(item => <li key={item.code + ("area" in item ? item.area : "")}>{attentionText(item)}</li>)}</ul>
  </section>;
}
