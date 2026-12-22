import type { AppEvent } from "../hooks/use-events";
import type { Turn } from "./chat-types";

export type ChatCursor = { id?: number; seq: number; status: string };
export type ChatPage = {
  messages: Turn[];
  generating_message_id?: number | null;
  generating_reply?: string;
  generating_delta_seq?: number;
  generating_status?: string;
};

export function showsReply(turn: Turn) {
  return turn.steer_status !== "queued" && turn.steer_status !== "merged";
}

export function upsertChatTurn(turns: Turn[], incoming: Turn) {
  const existing = turns.find((turn) => turn.id === incoming.id);
  // The POST acknowledgement can arrive after started, steered, or done.
  if (existing && incoming.steer_status === "queued" && existing.steer_status !== "queued") return turns;
  return [...turns.filter((turn) => turn.id !== incoming.id), incoming].sort((a, b) => a.id - b.id);
}

export function snapshotCursor(page: ChatPage): ChatCursor {
  return {
    id: page.generating_message_id ?? undefined,
    seq: page.generating_delta_seq ?? 0,
    status: page.generating_status ?? "",
  };
}

export function snapshotTurns(turns: Turn[], page: ChatPage) {
  const byId = new Map(turns.map((turn) => [turn.id, turn]));
  for (const turn of page.messages) {
    byId.set(turn.id, turn.id === page.generating_message_id && turn.steer_status !== "done"
      ? { ...turn, reply: page.generating_reply ?? turn.reply }
      : turn);
  }
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export function chatCursorAfter(cursor: ChatCursor, event: AppEvent): ChatCursor {
  const { type, id, seq, status, to_id } = event;
  if (type === "chat_started" || type === "chat_steered") {
    const nextId = to_id ?? id;
    if (typeof nextId === "number" && cursor.id !== nextId) return { id: nextId, seq: 0, status: "" };
  } else if (id === cursor.id) {
    if (type === "chat_done") return { seq: 0, status: "" };
    if (type === "chat_delta" && seq !== undefined && seq > cursor.seq) return { ...cursor, seq };
    if (type === "chat_status" && status !== undefined) return { ...cursor, status };
    if (event.approval_required) return { ...cursor, status: `等待安全确认：${event.approval_required.action_summary}` };
    if (event.approval_resolved) return {
      ...cursor,
      status: event.approval_resolved.status === "approved" ? "已确认，继续执行…" : "已拒绝，调整方案中…",
    };
  }
  return cursor;
}

export function applyChatEvent(turns: Turn[], cursor: ChatCursor, event: AppEvent): Turn[] {
  const { type, id, turn, seq, delta } = event;
  if (type === "chat_user_message" || type === "chat_done") {
    return turn ? upsertChatTurn(turns, turn) : turns;
  }
  if (type === "chat_started" || type === "chat_steered") {
    const target = event.to_id ?? id;
    const merged = event.merged_ids ?? (event.from_id === undefined
      ? [] : [event.from_id, ...event.claimed_ids?.slice(0, -1) ?? []]);
    const updated = turns.map((item): Turn => {
      if (merged.includes(item.id) && typeof target === "number") {
        return { ...item, reply: "", steer_status: "merged", merged_into_id: target, ui_cards: [], subtasks: [] };
      }
      if (item.id === target && item.steer_status === "queued") return { ...item, steer_status: "running" };
      return item;
    });
    return turn && cursor.id !== target ? upsertChatTurn(updated, turn) : updated;
  }
  if (type === "chat_delta" && id === cursor.id && seq !== undefined && seq > cursor.seq) {
    return turns.map((item) => item.id === id && showsReply(item) ? { ...item, reply: item.reply + delta } : item);
  }
  if (type === "chat_meta") {
    const { decision, decision_resolved, ui_card, subtask, tool_call, tool_result } = event;
    const updated = turns.map((item) => {
      if (item.id === decision_resolved?.id) return { ...item, decision: decision_resolved.decision };
      if (item.id !== id) return item;
      const cards = ui_card ? [...(item.ui_cards ?? []).filter(
        (card) => card.plugin_id !== ui_card.plugin_id || card.view_id !== ui_card.view_id,
      ), ui_card].slice(0, 2) : item.ui_cards;
      const subtasks = subtask ? [
        ...(item.subtasks ?? []).filter((task) => task.id !== subtask.id), subtask,
      ] : item.subtasks;
      let tool_calls = item.tool_calls;
      if (tool_call && (!tool_call.id || !tool_calls?.some(call => call.id === tool_call.id))) {
        tool_calls = [...(tool_calls ?? []), { ...tool_call, pending: true }];
      }
      if (tool_result?.id) {
        tool_calls = tool_calls?.map(call => call.id === tool_result.id ? {
          ...call, pending: false, ok: tool_result.ok, summary: tool_result.summary,
          subtask_id: tool_result.subtask_id ?? subtask?.id ?? call.subtask_id,
        } : call);
      }
      return { ...item, decision: decision ?? item.decision, ui_cards: cards, subtasks, tool_calls };
    });
    return updated;
  }
  return turns;
}
