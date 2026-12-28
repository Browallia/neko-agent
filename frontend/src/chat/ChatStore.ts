import { mergeTurn } from "../lib/message-update.ts";
import { tr } from "../i18n/index.ts";
import type { AppEvent } from "../hooks/use-events";
import type { ReplyMedia, Turn } from "../lib/chat-types";

export type ChatCursor = { id?: number; seq: number; status: string };
export type ChatPage = {
  messages: Turn[];
  generating_message_id?: number | null;
  generating_reply?: string;
  generating_delta_seq?: number;
  generating_status?: string;
};

export function showsReply(turn: Turn) {
  return turn.steer_status !== "queued" && turn.steer_status !== "merged"
    && (!turn.attention_cards?.length || Boolean(turn.reply || turn.decision || turn.reply_media?.length));
}

export function upsertChatTurn(turns: Turn[], incoming: Turn) {
  const existing = turns.find((turn) => turn.id === incoming.id);
  // The POST acknowledgement can arrive after started, steered, or done.
  if (existing && incoming.steer_status === "queued" && existing.steer_status !== "queued") return turns;
  return [...turns.filter((turn) => turn.id !== incoming.id), mergeTurn(existing, incoming)].sort((a, b) => a.id - b.id);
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
    byId.set(turn.id, mergeTurn(byId.get(turn.id), turn.id === page.generating_message_id && turn.steer_status !== "done"
      ? { ...turn, reply: page.generating_reply ?? turn.reply }
      : turn));
  }
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export function mergeHistoryTurns(current: Turn[], earlier: Turn[]) {
  // Keep live updates when an earlier page also contains the same message.
  return snapshotTurns(earlier, { messages: current });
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
    if (event.approval_required) return { ...cursor, status: tr("等待安全确认：{0}", event.approval_required.action_summary) };
    if (event.approval_resolved) return {
      ...cursor,
      status: event.approval_resolved.status === "approved" ? tr("已确认，继续执行…") : tr("已拒绝，调整方案中…"),
    };
  }
  return cursor;
}

function mergeReplyMedia(items?: ReplyMedia[], incoming?: ReplyMedia[]) {
  if (!incoming?.length) return items;
  const byId = new Map((items ?? []).map(item => [item.id, item]));
  for (const item of incoming) byId.set(item.id, item);
  return [...byId.values()].slice(0, 4);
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
    const migrated = type === "chat_steered"
      ? turns.filter(item => merged.includes(item.id)).flatMap(item => item.reply_media ?? [])
      : [];
    const destination = turns.find(item => item.id === target);
    const replyMedia = type === "chat_steered" ? mergeReplyMedia(
      mergeReplyMedia(turn?.reply_media, destination?.reply_media), migrated,
    ) : turn?.reply_media;
    const updated = turns.map((item): Turn => {
      if (merged.includes(item.id) && typeof target === "number") {
        return { ...item, reply: "", steer_status: "merged", merged_into_id: target, ui_cards: [], reply_media: undefined, subtasks: [] };
      }
      if (item.id === target && (item.steer_status === "queued" || type === "chat_steered")) {
        return {
          ...item,
          steer_status: item.steer_status === "queued" ? "running" : item.steer_status,
          reply_media: type === "chat_steered" ? replyMedia : item.reply_media,
        };
      }
      return item;
    });
    return turn && cursor.id !== target ? upsertChatTurn(updated,
      type === "chat_steered" ? { ...turn, reply_media: replyMedia } : turn) : updated;
  }
  if (type === "chat_delta" && id === cursor.id && seq !== undefined && seq > cursor.seq) {
    return turns.map((item) => item.id === id && showsReply(item) ? { ...item, reply: (event.replace ? "" : item.reply) + (delta ?? "") } : item);
  }
  if (type === "chat_meta") {
    const { decision, decision_resolved, ui_card, reply_media, subtask, tool_call, tool_result } = event;
    const mediaTarget = reply_media ? turns.find(item => item.id === id)?.merged_into_id ?? id : id;
    const updated = turns.map((item) => {
      if (item.id === decision_resolved?.id) return mergeTurn(item, { ...item, decision: decision_resolved.decision });
      if (item.id !== id) {
        return reply_media && item.id === mediaTarget
          ? { ...item, reply_media: mergeReplyMedia(item.reply_media, [reply_media]) } : item;
      }
      if (item.steer_status === "merged") return item;
      let cards = item.ui_cards;
      if (ui_card) {
        cards = [...(cards ?? [])];
        const index = cards.findIndex(card => card.plugin_id === ui_card.plugin_id &&
          card.view_id === ui_card.view_id && card.deep_link === ui_card.deep_link);
        if (index >= 0) cards[index] = ui_card;
        else if (cards.length < 2) cards.push(ui_card);
      }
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
          ...(tool_result.wiki_page && { wiki_page: tool_result.wiki_page }),
        } : call);
      }
      return {
        ...item, decision: decision ? mergeTurn(item, { ...item, decision }).decision : item.decision,
        ui_cards: cards, subtasks, tool_calls,
        reply_media: reply_media ? mergeReplyMedia(item.reply_media, [reply_media]) : item.reply_media,
      };
    });
    return updated;
  }
  return turns;
}

export function reconcile(page: ChatPage, journal: AppEvent[]) {
  const saved = new Map(page.messages.map(turn => [turn.id, turn]));
  let cursor = snapshotCursor(page);
  const replay: { event: AppEvent; before: ChatCursor }[] = [];
  for (const event of journal) {
    const id = event.to_id ?? event.id;
    const status = typeof id === "number" ? saved.get(id)?.steer_status : undefined;
    if ((event.type === "chat_started" || event.type === "chat_steered") &&
        (status === "done" || status === "merged" || (cursor.id !== undefined && typeof id === "number" && cursor.id > id))) continue;
    if (event.type === "chat_meta" && status === "done" && !event.decision_resolved) continue;
    replay.push({ event, before: cursor });
    cursor = chatCursorAfter(cursor, event);
  }
  return { cursor, apply: (current: Turn[]) => replay.reduce(
    (turns, { event, before }) => applyChatEvent(turns, before, event), snapshotTurns(current, page),
  ) };
}
