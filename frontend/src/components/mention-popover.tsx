import { tr } from "../i18n/index.ts";
import { useId, useRef, useState, type RefObject } from "react";
import { MENTION_LIMIT, matchRanges, mentionAt, mentionKey, type AppApi, type MentionKind, type MentionRef, type MentionSuggestion } from "../lib/batch-a";
import { useTypeahead } from "../hooks/use-typeahead";
import { Highlight, mentionLabels, ReferenceIcon } from "./reference-labels";

type Token = NonNullable<ReturnType<typeof mentionAt>>;

export function useMentionPicker(api: AppApi, draft: string, picked: MentionRef[], field: RefObject<HTMLTextAreaElement | null>,
  onDraft: (draft: string) => void, onPicked: (items: MentionRef[]) => void) {
  const kinds = { all: tr("全部"), ...mentionLabels };
  const id = useId();
  const [token, setToken] = useState<Token | null>(null);
  const [kind, setKind] = useState<"all" | MentionKind>("all");
  const [index, setIndex] = useState(0);
  const composing = useRef(false);
  const dismissed = useRef<string | null>(null);
  const list = useRef<HTMLDivElement>(null);
  const current = token && mentionAt(draft, token.end);
  const open = !!current && token?.start === current.start && token.query === current.query;
  const full = picked.length >= MENTION_LIMIT;
  const { data, error, loading } = useTypeahead<{ items: MentionSuggestion[] }>(api, open && !full
    ? `mentions/suggest?${new URLSearchParams({ q: current!.query.slice(0, 200), kind, limit: "12" })}` : null, current?.query ? 150 : 0);
  const items = data?.items.filter(item => !picked.some(ref => mentionKey(ref) === mentionKey(item))) ?? [];
  const active = Math.min(index, items.length - 1);
  const signature = (value: string, at: number) => `${at}:${value}`;

  function sync(input: HTMLTextAreaElement) {
    if (composing.current) return;
    const { value, selectionStart, selectionEnd } = input;
    if (selectionStart !== selectionEnd || dismissed.current === signature(value, selectionStart)) {
      setToken(null);
      return;
    }
    dismissed.current = null;
    const next = mentionAt(value, selectionStart);
    if (next?.start !== token?.start) setKind("all");
    if (next?.query !== token?.query || next?.start !== token?.start) setIndex(0);
    setToken(next);
  }

  function close() {
    if (field.current) dismissed.current = signature(field.current.value, field.current.selectionStart);
    setToken(null);
  }

  function replace(start: number, end: number, value: string) {
    const next = draft.slice(0, start) + value + draft.slice(end);
    const caret = start + value.length;
    onDraft(next);
    field.current?.focus({ preventScroll: true });
    requestAnimationFrame(() => {
      if (field.current?.value === next) field.current.setSelectionRange(caret, caret);
    });
    return { next, caret };
  }

  function toggle() {
    if (open) { close(); field.current?.focus({ preventScroll: true }); return; }
    const input = field.current;
    const start = input?.selectionEnd ?? draft.length;
    const existing = mentionAt(draft, start);
    setKind("all");
    setIndex(0);
    dismissed.current = null;
    if (existing) { field.current?.focus({ preventScroll: true }); setToken(existing); return; }
    const insertion = start && !/[\s，。！？：；、（]/.test(draft[start - 1]) ? " @" : "@";
    if (draft.length + insertion.length > 1800) return;
    const { next, caret } = replace(start, start, insertion);
    setToken(mentionAt(next, caret));
  }

  function choose(item: MentionSuggestion) {
    if (!open || full || !current || picked.some(ref => mentionKey(ref) === mentionKey(item))) return;
    const { kind, id, label, space_slug } = item;
    onPicked([...picked, { kind, id, label, space_slug }]);
    const { next, caret } = replace(current.start, current.end, "");
    dismissed.current = signature(next, caret);
    setToken(null);
  }

  const popover = open && <div className="batch-mention-popover" id={id} role="group" aria-label={tr("随手引用")}
    onBlur={e => { if (e.relatedTarget !== field.current && !e.currentTarget.contains(e.relatedTarget)) close(); }}
    onKeyDown={e => { if (e.key === "Escape") { e.preventDefault(); close(); field.current?.focus(); } }}>
    <div className="batch-filters" role="group" aria-label={tr("引用分类")}>
      {(Object.keys(kinds) as (keyof typeof kinds)[]).map(key => <button key={key} type="button" aria-pressed={key === kind}
        onMouseDown={e => e.preventDefault()} onClick={() => { setKind(key); setIndex(0); }}>{kinds[key]}</button>)}
    </div>
    <div className="batch-mention-items" ref={list} aria-busy={loading}>
      {items.map((item, i) => <button type="button" className="batch-result" data-active={i === active}
        key={mentionKey(item)} onMouseDown={e => e.preventDefault()} onMouseEnter={() => setIndex(i)} onClick={() => choose(item)}>
        <span className="batch-icon" data-kind={item.kind}><ReferenceIcon kind={item.kind} /></span>
        <span className="batch-result-copy"><strong><Highlight text={item.label} ranges={matchRanges(item.label, current!.query)} /></strong>
          {item.subtitle && <span className="batch-snippet">{item.subtitle}</span>}</span>
        <small>{mentionLabels[item.kind]}</small>
      </button>)}
      {!items.length && <p className="batch-empty" role="status">{full ? tr("最多引用 5 项，请先移除一项。") : loading ? tr("正在找…") : error ? tr("暂时找不到资料，请稍后再试。") : tr("没有可选的资料，试试换个词。")}</p>}
    </div>
  </div>;

  return {
    id, open, popover, toggle, close, sync, composing,
    key(key: string) {
      if (!open) return false;
      if (key === "Escape") { close(); return true; }
      if (key === "Enter") { if (active >= 0) choose(items[active]); return true; }
      if (!items.length || (key !== "ArrowDown" && key !== "ArrowUp")) return false;
      const next = (active + (key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      setIndex(next);
      list.current?.children[next]?.scrollIntoView({ block: "nearest" });
      return true;
    },
  };
}
