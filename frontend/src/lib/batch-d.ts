import type { Quote } from "./chat-types";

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
