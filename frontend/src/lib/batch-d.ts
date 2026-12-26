import type { Quote } from "./chat-types";

export type DropTarget = "auto" | "todo" | "space" | "wiki";
export type DropReceipt = {
  id: number;
  message_id: number | null;
  requested_target: DropTarget;
  requested_space: string | null;
  status: "processing" | "done" | "failed" | "undone";
  resolved_target: Exclude<DropTarget, "auto">;
  space_slug: string | null;
  todo_message_id: number | null;
  wiki_page_id: number | null;
  url: string | null;
  url_title: string | null;
  summary: string;
  degraded_note: string;
  note: string;
  revision: number;
  created_at: string;
  updated_at: string;
};

export function mergeDropReceipt(receipts: DropReceipt[], incoming: DropReceipt) {
  const current = receipts.find(receipt => receipt.id === incoming.id);
  // The HTTP acknowledgement may arrive after the corresponding SSE update.
  if (current && (current.revision > incoming.revision || (current.revision === incoming.revision &&
    (current.status === "undone" || (current.status !== "processing" && incoming.status === "processing"))))) return receipts;
  return [incoming, ...receipts.filter(receipt => receipt.id !== incoming.id)].sort((a, b) => b.id - a.id);
}

export const DROP_LIMIT = 20;
export const DROP_MAX_IMAGES = 5;
export const DROP_TEXT_LIMIT = 1800;

export function dropForm(clientKey: string, target: DropTarget, space: string, text: string, files: File[]) {
  const form = new FormData();
  form.set("client_key", clientKey);
  form.set("target", target);
  if (target === "space" && space) form.set("space_slug", space);
  form.set("text", text.trim());
  for (const file of files) form.append("files", file);
  return form;
}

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
