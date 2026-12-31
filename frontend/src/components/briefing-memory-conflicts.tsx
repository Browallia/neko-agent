import { ArrowUpRight, ShieldAlert } from "lucide-react";
import { tr } from "../i18n/index.ts";
import type { BriefingMemoryConflict, OpenMemoryConflicts } from "../lib/memory-conflicts";
import "./memory-conflicts.css";

export function BriefingMemoryConflicts({ items, open }: {
  items: BriefingMemoryConflict[]; open: OpenMemoryConflicts;
}) {
  if (!items.length) return null;
  const total = items.reduce((n, item) => n + item.count, 0);
  const title = items.length > 1 ? tr("个人偏好有 {0} 处冲突待核对", total)
    : items[0].kind === "profile" ? tr("「关于我」有 {0} 处记录冲突待核对", total)
      : tr("回复风格与习惯有 {0} 处规则冲突待核对", total);
  return <button type="button" className="morning-action-conflict" onClick={() => open(items[0].day)}>
    <ShieldAlert aria-hidden="true" />
    <span className="morning-action-conflict-copy">
      <span className="morning-action-conflict-head">
        <strong>{title}</strong>
        <span className="morning-action-conflict-cta">{tr("去核对")} <ArrowUpRight aria-hidden="true" /></span>
      </span>
      <span className="morning-action-conflict-summary">{items.length > 1 ? tr("核对相冲突的回复偏好和个人记录") : items[0].summary}</span>
    </span>
  </button>;
}
