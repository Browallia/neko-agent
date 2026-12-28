import type { DecisionData } from "../components/decision-card";
import type { DecisionGuard } from "./pending-inbox";
import type { Turn } from "./chat-types";

type Identity = { item_uid: string; state_version: number };
export type ProposalPhase = "idle" | "accepting" | "queued" | "running" | "done" | "failed";
export type Submission = { phase: ProposalPhase; node?: string };

export function guardKey(item: Identity, payload: unknown) {
  return JSON.stringify([item.item_uid, item.state_version, payload]);
}
export function guardFor(item: Identity, id: string): DecisionGuard {
  return { item_uid: item.item_uid, expected_version: item.state_version, idempotency_key: id };
}
export function busyNode(error: unknown) {
  const detail = (error as { detail?: { code?: string; node?: string } } | null)?.detail;
  return detail?.code === "RESOURCE_BUSY" ? detail.node : undefined;
}
export function conflicts(a: DecisionData, b: DecisionData) {
  return Boolean((a.resource_key && a.resource_key === b.resource_key) ||
    (a.plan_id && String(a.plan_id) === String(b.plan_id)));
}
export function submissionFor(card: DecisionData, own: Submission | undefined, reply?: Turn): Submission {
  if (card.status === "pending") return own ?? { phase: "idle" };
  const status = reply?.steer_status;
  if (status === "running" || status === "queued") return { phase: status };
  return { phase: reply?.turn_outcome === "blocked" ? "failed" : "done" };
}
