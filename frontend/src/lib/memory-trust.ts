import { tr, getLocale } from "../i18n/index.ts";
export type MemoryNotice = { message: string; undo?: () => void; duration?: number };
export type MemoryApi = (path: string, options?: RequestInit) => Promise<Response>;
export type MemoryKind = "profile" | "behavior" | "instructions";
export type PreferenceKind = Exclude<MemoryKind, "instructions">;
export type MemoryRef =
  | { kind: PreferenceKind; text: string; source_message_id?: number | null }
  | { kind: "wiki"; page_id: number; title: string; as_of?: string };

export type MemoryEntry = {
  text: string;
  line_no: number;
  entry_hash?: string;
  source_type: string;
  source_message_id?: number | null;
  source_excerpt?: string;
  message_available?: boolean;
  updated_at?: string | null;
};
export type MemoryView = {
  kind: MemoryKind;
  content: string;
  entries: MemoryEntry[];
  latest_snapshot_id: number | null;
  can_undo: boolean;
};
export type MemorySnapshot = {
  id: number;
  actor: string;
  created_at: string;
  source_message_id?: number | null;
  added_lines: string[];
  removed_lines: string[];
};
export type MemoryReceipt = { snapshot_id: number | null; undo_snapshot_id: number | null };

export const memoryLabels: Record<MemoryKind, string> = {
  get profile() { return tr("关于我"); }, get behavior() { return tr("回复风格与习惯"); }, get instructions() { return tr("模型分配偏好"); },
};

export function currentMemoryEntry(view: MemoryView | undefined, text: string) {
  const entries = view?.entries.filter((entry) => entry.text === text);
  return entries?.length === 1 ? entries[0] : undefined;
}

// Keep the rest of the text byte-for-byte: undo restores the whole category, not just the deleted line.
export function contentAfterForgetting(view: MemoryView, entry: MemoryEntry): string | undefined {
  const lines = view.content.match(/[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$/g) ?? [];
  const index = entry.line_no - 1;
  if (lines[index]?.trim().replace(/^[-*] +/, "").trim() !== entry.text) return;
  return lines.filter((_, i) => i !== index).join("");
}

export function sameMemoryVersion(a: MemoryView, b: MemoryView) {
  return a.latest_snapshot_id === b.latest_snapshot_id && a.content === b.content;
}

export function canUndoForget(current: MemoryView, receipt: MemoryReceipt, expectedContent: string | undefined) {
  return receipt.undo_snapshot_id != null && receipt.snapshot_id != null && current.can_undo
    && current.latest_snapshot_id === receipt.snapshot_id && current.content === expectedContent;
}

export function memoryRefs(value: unknown): MemoryRef[] {
  if (!Array.isArray(value)) return [];
  return value.slice(0, 8).filter((item): item is MemoryRef => Boolean(item) && (
    ((item.kind === "profile" || item.kind === "behavior") && typeof item.text === "string" && Boolean(item.text.trim())) ||
    (item.kind === "wiki" && Number.isSafeInteger(item.page_id) && item.page_id > 0 &&
      typeof item.title === "string" && Boolean(item.title.trim()) && (item.as_of === undefined || typeof item.as_of === "string"))
  ));
}

export function memoryRefLabel(items: MemoryRef[]) {
  const notes = items.filter((item) => item.kind === "wiki").length;
  const prefs = items.length - notes;
  return [prefs && tr("{0} 条偏好", prefs), notes && tr("{0} 篇笔记", notes)].filter(Boolean).join(" · ");
}

export function isMissingMemoryRoute(error: unknown): error is { status: number; detail: { invalid_routes: { text: string }[] } } {
  const failure = error as { status?: number; detail?: { invalid_routes?: unknown } } | null;
  const routes = failure?.detail?.invalid_routes;
  return failure?.status === 409 && Array.isArray(routes) && routes.length > 0
    && routes.every((route) => typeof route?.text === "string");
}

export async function memoryRequest<T>(api: MemoryApi, path: string, signal: AbortSignal, method = "GET", body?: object): Promise<T> {
  signal.throwIfAborted();
  const response = await api(path, { signal, method, ...(body && {
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }) });
  const result = await response.json();
  signal.throwIfAborted();
  return result;
}

export function trustDate(date?: string | null) {
  if (!date) return "";
  const parsed = new Date(date);
  return Number.isNaN(parsed.getTime()) ? "" : new Intl.DateTimeFormat(getLocale(), {
    year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(parsed);
}

export function compactMemoryDate(date?: string | null) {
  if (!date) return "";
  const parsed = new Date(date);
  return Number.isNaN(parsed.getTime()) ? "" : new Intl.DateTimeFormat(getLocale(), {
    month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(parsed);
}

export function memoryEntryNotice({ api, kind, view, entry, receipt, signal, notify, changed, forgotten }: {
  api: MemoryApi; kind: PreferenceKind; view: MemoryView; entry: MemoryEntry; receipt: MemoryReceipt;
  signal: AbortSignal; notify: (notice: MemoryNotice) => void; changed: () => void; forgotten: boolean;
}): MemoryNotice {
  if (!forgotten) return { message: tr("已更新这条偏好") };
  const expected = contentAfterForgetting(view, entry);
  let undoing = false;
  return {
    message: tr("已忘掉这条偏好"), duration: 8000,
    undo: receipt.undo_snapshot_id != null && expected !== undefined ? () => {
      if (undoing || signal.aborted) return;
      undoing = true;
      void (async () => {
        try {
          const current = await memoryRequest<MemoryView>(api, `memory/${kind}`, signal);
          if (!canUndoForget(current, receipt, expected)) {
            notify({ message: tr("这类偏好后来又有改动，未撤销。可以到历史版本查看。") });
            return;
          }
          await memoryRequest(api, `memory/${kind}/rollback`, signal, "POST", { snapshot_id: receipt.undo_snapshot_id });
          changed();
          notify({ message: tr("已找回这条偏好") });
        } catch { if (!signal.aborted) notify({ message: tr("没能找回这条偏好，请到历史版本查看。") }); }
      })();
    } : undefined,
  };
}
