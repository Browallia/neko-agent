import { useLayoutEffect, useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { matchRanges, type AppApi, type QuickGroups, type QuickItem, type QuickScope } from "../lib/batch-a";
import { useTypeahead } from "../hooks/use-typeahead";
import { Highlight, ReferenceIcon } from "./reference-labels";
import { ModalDialog, SheetHandle, dismissDialog } from "./modal-dialog";

const scopes = { all: "全部", messages: "历史对话", topics: "话题", wiki: "笔记", subtasks: "后台任务", skills: "技能" } as const;
const groupEntries = Object.entries(scopes).slice(1) as [Exclude<QuickScope, "all">, string][];
const states: Record<string, string> = {
  active: "进行中", running: "进行中", queued: "等待中", paused: "已暂停", done: "已完成",
  failed: "未完成", cancelled: "已取消", waiting_auth: "等待登录", blocked: "待处理",
};
function detail(item: QuickItem) {
  if (item.filed) return "已归档原话";
  if (item.status && Object.hasOwn(states, item.status)) return states[item.status];
  const date = new Date(item.updated_at || item.created_at || "");
  if (!Number.isFinite(date.getTime())) return "";
  return date.toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
}

export function QuickSearchDialog({ api, initialScope, onDismiss, onOpen, onQuote }: {
  api: AppApi;
  initialScope: QuickScope;
  onDismiss: () => void;
  onOpen: (item: QuickItem) => void;
  onQuote: (item: QuickItem) => void;
}) {
  const [scope, setScope] = useState(initialScope);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const field = useRef<HTMLInputElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const composing = useRef(false);
  const [committed, setCommitted] = useState("");
  const { data, error, loading } = useTypeahead<{ groups: QuickGroups }>(api,
    `search/quick?${new URLSearchParams({ q: committed.trim(), scope, limit: "6", semantic: "0" })}`,
    committed.trim() ? 180 : 0);
  const results = groupEntries.flatMap(([group]) => data?.groups[group] ?? []);
  const active = Math.min(selected, results.length - 1);
  useLayoutEffect(() => { field.current?.focus({ preventScroll: true }); }, []);
  function move(delta: number) {
    const index = (active + delta + results.length) % results.length;
    setSelected(index);
    list.current?.querySelector(`[data-quick-index="${index}"]`)?.scrollIntoView({ block: "nearest" });
  }
  function choose(item: QuickItem, quote = false) {
    if (quote && item.kind === "subtask") return;
    dismissDialog(dialog.current);
    if (quote) onQuote(item);
    else onOpen(item);
  }

  return <ModalDialog ref={dialog} sheet className="batch-quick" aria-label="全站快搜" onDismiss={onDismiss}>
    <div className="batch-quick-input" data-sheet-header>
      <SheetHandle />
      <Search aria-hidden="true" />
      <input ref={field} aria-label="搜索对话、话题、笔记和任务" value={query} maxLength={200}
        placeholder="搜索对话、话题、笔记和任务…" aria-controls="batch-quick-results"
        onCompositionStart={() => { composing.current = true; }}
        onCompositionEnd={(e) => { composing.current = false; setCommitted(e.currentTarget.value); setSelected(0); }}
        onChange={(e) => {
          setQuery(e.target.value);
          if (!composing.current) { setCommitted(e.target.value); setSelected(0); }
        }}
        onKeyDown={(e) => {
          if (composing.current || e.nativeEvent.isComposing || e.keyCode === 229 || !results.length) return;
          if (e.key === "ArrowDown" || e.key === "ArrowUp") {
            e.preventDefault();
            move(e.key === "ArrowDown" ? 1 : -1);
          } else if (e.key === "Enter") {
            e.preventDefault();
            choose(results[active], e.shiftKey);
          }
        }} />
      <button type="button" className="batch-quick-close" aria-label="关闭快搜" onClick={() => dismissDialog(dialog.current, true)}><X /></button>
    </div>
    <div className="batch-filters" role="group" aria-label="搜索分类">
      {(Object.keys(scopes) as QuickScope[]).map(key => <button type="button" key={key} aria-pressed={key === scope}
        onClick={() => { setScope(key); setSelected(0); if (matchMedia("(min-width: 768px)").matches) field.current?.focus(); }}>{scopes[key]}</button>)}
    </div>
    <div className="batch-quick-results" id="batch-quick-results" ref={list} aria-busy={loading}>
      {!results.length && <p className="batch-empty" role="status">{loading ? "正在找…" : error ? "暂时没能搜索，请再试一次。" : committed.trim() ? "没找到，试试换个词。" : "输入关键词，找回聊过或记下的内容。"}</p>}
      {groupEntries.map(([group, title]) => {
        const items = data?.groups[group];
        if (!items?.length) return null;
        return <section key={group} aria-label={title}>
          <h3>{title}<span>{items.length} 条</span></h3>
          {items.map(item => {
            const index = results.indexOf(item);
            const meta = detail(item);
            return <div key={item.id} className="batch-quick-row" data-active={index === active}
              data-quick-index={index} onMouseEnter={() => setSelected(index)} onFocus={() => setSelected(index)}>
              <button type="button" className="batch-result" onClick={() => choose(item)}>
                <span className="batch-icon" data-kind={item.kind}><ReferenceIcon kind={item.kind} archived={item.filed} /></span>
                <span className="batch-result-copy">
                  <span className="batch-result-title"><strong><Highlight text={item.label} ranges={matchRanges(item.label, committed)} /></strong>
                    {meta && <small data-archived={item.filed || undefined}>{meta}</small>}</span>
                  {item.snippet && <span className="batch-snippet"><Highlight text={item.snippet} ranges={item.highlights} /></span>}
                </span>
              </button>
              {item.kind !== "subtask" && <button type="button" className="batch-quote-action" aria-label={`引用到聊天：${item.label}`}
                onClick={() => choose(item, true)}>引用<span>到聊天</span></button>}
            </div>;
          })}
        </section>;
      })}
    </div>
    <footer className="batch-quick-footer">
      <span className="batch-key-hints"><kbd>↑ ↓</kbd> 切换 <kbd>回车</kbd> 直达定位 <kbd>Shift + 回车</kbd> 引用到聊天 <kbd>Esc</kbd> 关闭</span>
      <span className="batch-touch-hints">点条目定位 · 点「引用」带回输入框</span>
      <span role="status" aria-live="polite" className="batch-result-count">{loading ? "" : `共 ${results.length} 条`}</span>
    </footer>
  </ModalDialog>;
}
