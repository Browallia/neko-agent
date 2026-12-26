export type AppApi = (path: string, options?: RequestInit) => Promise<Response>;
export type MentionKind = "topic" | "wiki" | "skill";
export type MentionRef = { kind: MentionKind; id: string; label: string; space_slug?: string | null };
export type MentionSuggestion = MentionRef & { subtitle?: string };
export type QuickScope = "all" | "messages" | "topics" | "wiki" | "subtasks" | "skills";
export type QuickItem = {
  kind: MentionKind | "message" | "subtask";
  id: string;
  label: string;
  snippet: string;
  highlights: [number, number][];
  space_slug?: string | null;
  filed?: boolean;
  status?: string;
  created_at?: string;
  updated_at?: string;
};
export type QuickGroups = Partial<Record<Exclude<QuickScope, "all">, QuickItem[]>>;

export const MENTION_LIMIT = 5;
export const mentionKey = (item: Pick<MentionRef, "kind" | "id">) => `${item.kind}:${item.id}`;
export const isMention = (item: QuickItem): item is QuickItem & MentionRef =>
  item.kind === "topic" || item.kind === "wiki" || item.kind === "skill";

export function mentionAt(text: string, caret: number) {
  // Must start a word: ordinary email addresses and mid-word @ signs are not references.
  const match = /(?:^|[\s\p{P}\p{Z}])([@＠]((?:[-_]|[^\s\p{P}\p{Z}@＠])*))$/u.exec(text.slice(0, caret));
  if (!match || (match.index > 0 && /[._%+\-@＠]/u.test(match[0][0]))) return null;
  return { start: caret - match[1].length, end: caret, query: match[2] };
}

export function matchRanges(text: string, query: string): [number, number][] {
  if (!query.trim()) return [];
  const escaped = query.trim().replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return [...text.matchAll(new RegExp(escaped, "giu"))].map(match => {
    const from = Array.from(text.slice(0, match.index)).length;
    return [from, from + Array.from(match[0]).length];
  });
}

// Search offsets refer to Unicode code points, not JS UTF-16 offsets.
export function highlightParts(text: string, ranges: [number, number][]) {
  const points = Array.from(text);
  const parts: { text: string; match: boolean }[] = [];
  let offset = 0;
  for (const [start, end] of ranges) {
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < offset || end <= start || end > points.length) continue;
    if (start > offset) parts.push({ text: points.slice(offset, start).join(""), match: false });
    parts.push({ text: points.slice(start, end).join(""), match: true });
    offset = end;
  }
  if (offset < points.length) parts.push({ text: points.slice(offset).join(""), match: false });
  return parts;
}
