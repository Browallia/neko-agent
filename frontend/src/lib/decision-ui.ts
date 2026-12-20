import type { Turn } from "./chat-types";

export type DismissMode = "dismiss" | "cancel";

export function decisionDismissMode(option: { label: string; action?: string }): DismissMode | undefined {
  if (option.action === "dismiss" || option.action === "cancel") return option.action;
  const label = option.label.trim().replace(/[。！!]$/, "");
  if (/^(取消确认|关闭确认)$/.test(label)) return "cancel";
  if (/^(暂不处理|先收尾|知道了|先保持现状)$/.test(label)) return "dismiss";
}

export function latestPendingDecision(turns: Turn[]) {
  for (let index = turns.length - 1; index >= 0; index--) {
    const turn = turns[index];
    if (!turn.filed && turn.decision?.status === "pending") return turn;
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
