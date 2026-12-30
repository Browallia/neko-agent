import { tr } from "../i18n/index.ts";
import type { ApprovalItem } from "./approval-types";
import type { DecisionData } from "../components/decision-card";
import type { Turn } from "./chat-types";

type ItemBase = {
  item_uid: string;
  state_version: number;
  message_id?: number | null;
  subtask_id?: number | null;
  created_at: string;
};

export type PendingItem =
  | (ItemBase & { kind: "approval"; approval: ApprovalItem })
  | (ItemBase & { kind: "decision"; decision: DecisionData; message_id: number });

export type PendingSnapshot = {
  items: PendingItem[];
  proposal_count: number;
};

export type DecisionUpdate = {
  item_uid: string;
  state_version: number;
  status: string;
  resolution_summary?: string | null;
  client_id?: string | null;
  inbox_item?: PendingItem | null;
};

export type DecisionConflict = DecisionUpdate & {
  code: "ALREADY_RESOLVED" | "DECISION_CHANGED";
  latest: Turn | ApprovalItem;
  message: string;
};

export type DecisionGuard = {
  item_uid: string;
  expected_version: number;
  idempotency_key: string;
};

export const RECEIPT_MS = 1500;
export const COLLAPSE_MS = 200;

export function canCollapseReceipt(elapsed: boolean, pressed: boolean, hovered: boolean) {
  return elapsed && !pressed && !hovered;
}

export function highRiskApproval(item: PendingItem) {
  return item.kind === "approval" && (item.approval.risk_level === "L2" || item.approval.risk_level === "L3");
}

export function inboxTone(items: readonly PendingItem[]) {
  return items.some(highRiskApproval) ? "warning" : items.length ? "ordinary" : "hidden";
}

export function sortInbox(items: PendingItem[]) {
  function priority(item: PendingItem) {
    if (item.kind === "approval") return 0;
    return item.decision.preference_confirm || item.decision.preference_conflict || item.decision.circuit_break ? 1 : 2;
  }

  return [...items].sort((left, right) =>
    priority(left) - priority(right) ||
    (left.kind === "approval" && right.kind === "approval"
      ? Date.parse(left.approval.expires_at) - Date.parse(right.approval.expires_at)
      : (right.message_id ?? 0) - (left.message_id ?? 0)),
  );
}

export function isOlder(item: PendingItem, now = Date.now()) {
  return item.kind === "decision" && Date.parse(item.created_at) < now - 7 * 86_400_000;
}

export function receiptText(update: DecisionUpdate | undefined, clientId: string) {
  if (update?.status === "expired") return tr("已超时");
  if (update?.status === "cancelled") return tr("已取消");
  return update?.client_id
    ? update.client_id === clientId ? tr("已确认") : tr("已在另一设备确认")
    : tr("已处理");
}

export function conflictReceipt(error: unknown): DecisionConflict | undefined {
  const detail = (error as { detail?: DecisionConflict } | undefined)?.detail;
  return detail?.code === "ALREADY_RESOLVED" || detail?.code === "DECISION_CHANGED"
    ? detail : undefined;
}

export function decisionIdentity(mid: number, decision: DecisionData) {
  return {
    item_uid: `decision:${mid}:${decision.card_id ?? `legacy_${mid}`}`,
    state_version: decision.state_version ?? 1,
  };
}
