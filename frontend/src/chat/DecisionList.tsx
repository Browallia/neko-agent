import { useRef, useState, type ReactNode } from "react";
import { tr } from "../i18n/index.ts";
import type { DecisionData } from "../components/decision-card";
import type { Turn } from "../lib/chat-types";
import { conflicts, isResourceBusy, submissionFor, type Submission } from "../lib/proposal-ui";

export function useDecisionList() {
  const pending = useRef(new Set<number>());
  const [states, setStates] = useState<Record<number, Submission>>({});
  function start(id: number) {
    if (pending.current.has(id)) return false;
    pending.current.add(id);
    setStates(old => ({ ...old, [id]: { phase: "accepting" } }));
    return true;
  }
  function finish(id: number, error?: unknown) {
    pending.current.delete(id);
    setStates(old => ({ ...old, [id]: error ? { phase: "failed", resourceBusy: isResourceBusy(error) } : { phase: "done" } }));
  }
  return { states, start, finish };
}

export function DecisionList({ card, id, turns, states, children }: {
  card: DecisionData; id: number; turns: Turn[]; states: Record<number, Submission>;
  children: (busy: boolean) => ReactNode;
}) {
  const status = (mid: number, decision: DecisionData) => submissionFor(decision, states[mid],
    turns.find(t => t.id === decision.resolution?.reply_message_id));
  const current = status(id, card);
  const waiting = card.status === "pending" && turns.some(t => t.id !== id && t.decision &&
    conflicts(t.decision, card) && ["accepting", "queued", "running"].includes(status(t.id, t.decision).phase));
  const labels = { accepting: tr("正在提交选择"), queued: tr("选择已排队"), running: tr("正在处理选择"),
    done: "", idle: "", failed: current.resourceBusy ? tr("另一项相关操作正在处理，请稍后重试") : tr("提交失败，请重试") };
  const label = waiting ? tr("等待前置选择完成") : labels[current.phase];
  return <div className="proposal-row" data-phase={current.phase}>
    {label && <small role="status">{label}</small>}
    {children(waiting || current.phase === "accepting")}
  </div>;
}
