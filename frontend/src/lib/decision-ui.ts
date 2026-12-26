import { tr } from "../i18n/index.ts";
import type { DecisionGuard } from "./pending-inbox";
import type { Turn } from "./chat-types";

export function attentionLink(value: unknown) {
  if (typeof value !== "string" || !/^#[a-zA-Z0-9][a-zA-Z0-9/_-]{0,127}$/.test(value)) return;
  return { href: value, label: value.startsWith("#projects/") ? tr("查看项目") : tr("查看详情") };
}

export type DismissMode = "dismiss" | "cancel";
export const CONTINUATION_TAKEOVER_LABEL = "已由自动续跑接管处理";
export const CIRCUIT_BREAK_TAKEOVER_LABEL = "已收束至熔断确认卡";

type Takeover = { messageId: number; summary: string };

export function decisionDismissMode(option: { label: string; action?: string }): DismissMode | undefined {
  if (option.action === "dismiss" || option.action === "cancel") return option.action;
  const label = option.label.trim().replace(/[。！!]$/, "");
  if (/^(取消确认|关闭确认)$/.test(label)) return "cancel";
  if (/^(暂不处理|先收尾|知道了|先保持现状)$/.test(label)) return "dismiss";
}

export function continuationTakeovers(turns: Turn[]) {
  const takeovers = new Map<number, Takeover>();
  for (const turn of turns) {
    const meta = turn.continuation_meta;
    if (!meta?.completed_at) continue;
    const breaker = meta.status === "failed" && Boolean(turn.decision?.circuit_break);
    if (!breaker && (meta.status !== "triggered" || !meta.hop_count)) continue;
    const summary = breaker ? CIRCUIT_BREAK_TAKEOVER_LABEL : CONTINUATION_TAKEOVER_LABEL;
    for (const task of meta.subtasks) {
      if (turn.id > (takeovers.get(task.id)?.messageId ?? 0)) {
        takeovers.set(task.id, { messageId: turn.id, summary });
      }
    }
  }
  return takeovers;
}

export function decisionForTurn(turn: Turn, takeovers: ReadonlyMap<number, Takeover>) {
  const decision = turn.decision;
  const takeover = turn.callback_subtask_id ? takeovers.get(turn.callback_subtask_id) : undefined;
  if (decision?.status === "pending" && takeover && takeover.messageId > turn.id) {
    return {
      ...decision,
      status: "resolved" as const,
      resolution: { mode: "dismiss" as const, answers: [], summary: takeover.summary, reply_message_id: takeover.messageId },
    };
  }
  return decision;
}

export function latestPendingDecision(turns: Turn[], takeovers = continuationTakeovers(turns)) {
  for (let index = turns.length - 1; index >= 0; index--) {
    const turn = turns[index];
    if (!turn.filed && decisionForTurn(turn, takeovers)?.status === "pending") return turn;
  }
}

export function dismissDecision(
  api: (path: string, options?: RequestInit) => Promise<Response>,
  messageId: number,
  mode: DismissMode,
  guard?: DecisionGuard & { revision?: number },
): Promise<Turn> {
  return api(`messages/${messageId}/decision/dismiss`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode, ...guard }),
  }).then((response) => response.json());
}
