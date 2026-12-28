import type { ReactNode } from "react";
import { tr } from "../i18n/index.ts";
import type { Turn } from "../lib/chat-types";
import "./chat.css";

// Suppress only callbacks covered by a later receipt. A pending user gate or
// attached media must remain accessible even when the chain has moved on.
export function aggregatePlans(turns: Turn[]) {
  const covered = new Map<number, number>();
  for (const turn of turns) {
    if (turn.continuation_meta?.completed_at) {
      for (const node of turn.continuation_meta.subtasks) covered.set(node.id, turn.id);
    }
  }
  const visible = turns.filter(t => !t.callback_subtask_id || t.content || t.decision?.status === "pending" ||
    t.reply_media?.length || t.attachment || t.id >= (covered.get(t.callback_subtask_id) ?? 0));
  return { visible, covered };
}

export function PlanChain({ turn, children }: { turn: Turn; children: ReactNode }) {
  const plan = turn.continuation_meta;
  if (!plan?.subtasks.length) return null;
  const phase = plan.status === "failed" ? tr("未完成") : plan.status === "cancelled" ? tr("已停止")
    : plan.completed_at ? tr("计划已完成") : tr("计划执行中");
  return <details className="plan-chain" data-plan={plan.plan_id}>
    <summary>{tr("计划 #{0} · {1} · 查看 {2} 项执行详情", plan.plan_id, phase, plan.subtasks.length)}</summary>
    <div className="plan-drawer">{children}</div>
  </details>;
}
