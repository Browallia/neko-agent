import { tr } from "../i18n/index.ts";
import { Check } from "lucide-react";
import type { ProposalResolution } from "../lib/dream-types";

export function ProposalActions({ id, resolving, onResolve, skill = false }: {
  id: string;
  resolving?: ProposalResolution | null;
  onResolve: (action: ProposalResolution["action"]) => void;
  skill?: boolean;
}) {
  const action = resolving?.id === id ? resolving.action : undefined;
  return (
    <div className={"row proposal-actions" + (skill ? " skill-briefing-actions" : "")}>
      <button type="button" className={skill ? "pill skill-adopt-btn" : "pill"}
        disabled={Boolean(resolving)} onClick={() => onResolve("accept")}>
        {skill && <Check aria-hidden="true" />} {action === "accept" ? tr("采纳中…") : tr("采纳")}
      </button>
      <button type="button" className={skill ? "pill skill-dismiss-btn" : "pill"}
        disabled={Boolean(resolving)} onClick={() => onResolve(skill ? "dismiss" : "ignore")}>
        {action === "dismiss" || action === "ignore" ? tr("处理中…") : tr("先不用")}
      </button>
    </div>
  );
}
