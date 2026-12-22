import type { Turn } from "./chat-types";

export function attentionLink(value: unknown) {
  if (typeof value !== "string" || !/^#[a-zA-Z0-9][a-zA-Z0-9/_-]{0,127}$/.test(value)) return;
  return { href: value, label: value.startsWith("#projects/") ? "查看项目" : "查看详情" };
}

export type DismissMode = "dismiss" | "cancel";

export function decisionDismissMode(option: { label: string; action?: string }): DismissMode | undefined {
  if (option.action === "dismiss" || option.action === "cancel") return option.action;
  const label = option.label.trim().replace(/[。！!]$/, "");
  if (/^(取消确认|关闭确认)$/.test(label)) return "cancel";
  if (/^(暂不处理|先收尾|知道了|先保持现状)$/.test(label)) return "dismiss";
}

export function continuationTakeovers(turns: Turn[]) {
  const takeovers = new Map<number, number>();
  for (const turn of turns) {
    const meta = turn.continuation_meta;
    if (meta?.status !== "triggered" || !meta.hop_count || !meta.completed_at) continue;
    for (const task of meta.subtasks) {
      takeovers.set(task.id, Math.max(turn.id, takeovers.get(task.id) ?? 0));
    }
  }
  return takeovers;
}

export function decisionForTurn(turn: Turn, takeovers: ReadonlyMap<number, number>) {
  const decision = turn.decision;
  const takeover = turn.callback_subtask_id ? takeovers.get(turn.callback_subtask_id) : undefined;
  if (decision?.status === "pending" && takeover && takeover > turn.id) {
    return {
      ...decision,
      status: "resolved" as const,
      resolution: { mode: "dismiss" as const, answers: [], summary: "已由自动续跑接管处理", reply_message_id: takeover },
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
): Promise<Turn> {
  return api(`messages/${messageId}/decision/dismiss`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  }).then((response) => response.json());
}
