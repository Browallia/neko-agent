import type { Turn } from "./chat-types";

export function upsertChatTurn(turns: Turn[], incoming: Turn) {
  return [...turns.filter((turn) => turn.id !== incoming.id), incoming].sort((a, b) => a.id - b.id);
}

export function startChatTurn(turns: Turn[], running: Turn, mergedIds: number[]) {
  return upsertChatTurn(turns.map((turn) => mergedIds.includes(turn.id)
    ? { ...turn, queue_state: "merged", merged_into_id: running.id }
    : turn), running);
}

export function applyChatDelta(turns: Turn[], id: number, offset: number, delta: string) {
  return turns.map((turn) => {
    if (turn.id !== id || turn.queue_state !== "running" || turn.reply.length < offset) return turn;
    const suffix = delta.slice(turn.reply.length - offset);
    return suffix ? { ...turn, reply: turn.reply + suffix } : turn;
  });
}

export function reconcileChatHistory(
  current: Turn[], latest: Turn[], queuedIds: number[], partial?: { id: number; text: string },
) {
  const queued = new Set(queuedIds);
  const byId = new Map(current.filter((turn) =>
    turn.queue_state !== "queued" || queued.has(turn.id)).map((turn) => [turn.id, turn]));
  for (const turn of latest) {
    const previous = byId.get(turn.id);
    if (turn.id === partial?.id && turn.queue_state === "running") {
      const local = previous?.queue_state === "running" ? previous.reply : "";
      const reply = local.length > partial.text.length ? local : partial.text;
      byId.set(turn.id, { ...turn, reply });
    } else if (!turn.callback_subtask_id || (turn.callback_revision ?? 0) >= (previous?.callback_revision ?? 0)) {
      byId.set(turn.id, turn);
    }
  }
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export function showsChatReply(turn: Turn) {
  return turn.queue_state !== "queued" && turn.queue_state !== "merged";
}
