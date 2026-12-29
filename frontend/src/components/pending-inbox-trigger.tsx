import { tr } from "../i18n/index.ts";
import { ShieldAlert, SquareCheckBig } from "lucide-react";
import { highRiskApproval, inboxTone, type PendingItem } from "../lib/pending-inbox";

export function PendingInboxTrigger({ items, onOpen }: { items: PendingItem[]; onOpen: () => void }) {
  const tone = inboxTone(items);
  if (tone === "hidden") return null;
  const highRisk = items.filter(highRiskApproval).length;
  return (
    <button type="button" className={`approval-top-pill decision-inbox-trigger ${tone}`}
      data-neko-protected="approval-card" aria-haspopup="dialog"
      title={highRisk ? tr("含 {0} 项高危操作待确认", highRisk) : tr("查看待我拍板")}
      aria-label={tr("待拍板，{0} 项", items.length)} onClick={onOpen}>
      {highRisk ? <><span className="approval-pulse-dot" aria-hidden="true" /><ShieldAlert size={14} aria-hidden="true" /></>
        : <SquareCheckBig size={14} aria-hidden="true" />}
      <span className="approval-top-label">{tr("待拍板 ·")}</span>
      <span>{items.length > 999 ? "999+" : items.length}</span>
    </button>
  );
}
