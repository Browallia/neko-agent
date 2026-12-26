import type { Quote } from "./chat-types";

export type CoalesceWindow = 0 | 2500 | 4000;
export type ChatCoalescing = { ids: number[]; flush_at_ms: number | null };

export function coalesceWindow(value: unknown): CoalesceWindow {
  if (value === 2500 || value === "2500") return 2500;
  if (value === 4000 || value === "4000") return 4000;
  return 0;
}

export function remainingChatWait(wait: ChatCoalescing | null | undefined, now: number) {
  return wait?.ids.length && wait.flush_at_ms ? Math.max(0, Math.ceil((wait.flush_at_ms - now) / 1000)) : 0;
}

export type LooseEndAction = "todo" | "continue" | "done" | "dismiss" | "reopen";
export type LooseEnd = {
  id: number;
  source_message_id: number;
  title: string;
  quote: string;
  reason: string;
  status: "open" | "converted_todo" | "continued" | "done" | "dismissed" | "expired";
  space_slug: string | null;
  space_name: string | null;
  created_at: string;
  todo_message_id: number | null;
};
export type LooseEndResult = { item: LooseEnd } & ({ quote: Quote; draft: string } | { quote?: never; draft?: never });
export type ActOnLooseEnd = (id: number, action: LooseEndAction) => Promise<void>;
