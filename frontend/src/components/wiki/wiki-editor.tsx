import { useEffect, useEffectEvent, useId, useRef, useState, type ReactNode } from "react";
import { Compartment, EditorState } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import { defaultKeymap, history, historyKeymap, redo, undo } from "@codemirror/commands";
import { defaultHighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { markdownKeymap, markdownLanguage, pasteURLAsLink } from "@codemirror/lang-markdown";
import { autocompletion, completionKeymap, startCompletion, type CompletionContext } from "@codemirror/autocomplete";
import { matchesWiki, type WikiIndex } from "../../lib/wiki/wiki-index";
import { readDraft, type WikiDraft, type WikiPage } from "../../lib/wiki/wiki-types";

const theme = EditorView.theme({
  "&": { color: "var(--text-primary)", backgroundColor: "var(--bg-canvas)" },
  ".cm-content": { caretColor: "var(--accent-primary)", fontFamily: "var(--font-mono)", fontSize: "16px", lineHeight: "1.8", paddingBlock: "14px" },
  ".cm-line": { paddingInline: "12px" },
  ".cm-line span": { color: "var(--text-body)" },
  "&.cm-focused": { outline: "2px solid var(--accent-ring)" },
  ".cm-cursor": { borderLeftColor: "var(--accent-primary)" },
  "&.cm-focused .cm-selectionBackground, .cm-selectionBackground, ::selection": { backgroundColor: "var(--accent-soft)" },
  ".cm-tooltip": { color: "var(--text-primary)", background: "var(--bg-surface)", borderColor: "var(--border-subtle)" },
  ".cm-tooltip-autocomplete ul li[aria-selected]": { background: "var(--accent-soft)", color: "var(--text-primary)" },
});

export default function WikiEditor({ page, index, saving, onDirty, save, cancel, preview }: {
  page: WikiPage; index: WikiIndex; saving: boolean;
  onDirty: (dirty: boolean) => void; save: (draft: WikiDraft, baseline: WikiDraft) => void; cancel: () => void;
  preview: (draft: WikiDraft) => ReactNode;
}) {
  const host = useRef<HTMLDivElement>(null);
  const editor = useRef<EditorView | null>(null);
  const [editability] = useState(() => new Compartment());
  const [baseline] = useState(() => readDraft(page));
  const [draft, setDraft] = useState(baseline);
  const latest = useRef(draft);
  const [mode, setMode] = useState<"edit" | "preview" | "split">("edit");
  const title = useId();
  const readIndex = useEffectEvent(() => index);
  const edited = useEffectEvent((patch: Partial<WikiDraft>) => update(patch));
  const submit = useEffectEvent(() => submitDraft());

  function update(patch: Partial<WikiDraft>) {
    const next = { ...latest.current, ...patch };
    latest.current = next;
    setDraft(next);
    onDirty((Object.keys(baseline) as (keyof WikiDraft)[]).some((key) => baseline[key] !== next[key]));
  }
  function submitDraft() {
    const current = latest.current;
    if (!saving && current.title.trim()) save({ ...current, title: current.title.trim() }, baseline);
  }
  useEffect(() => {
    function complete(context: CompletionContext) {
      const match = context.matchBefore(/\[\[[^\[\]\n|]*/);
      if (!match) return null;
      const query = match.text.slice(2);
      return { from: match.from, filter: false, options: [...readIndex().byId.values()]
        .filter((node) => matchesWiki(node, query) || `${node.space_slug}/${node.slug}`.toLowerCase().includes(query.toLowerCase()))
        .slice(0, 24)
        .map((node) => ({
          label: node.title, detail: node.space_name,
          apply: `[[${node.space_slug}/${node.slug}|${node.title.replace(/[\[\]\n]/g, "")}]]`,
        })) };
    }
    const view = new EditorView({
      parent: host.current!,
      state: EditorState.create({ doc: baseline.conclusions, extensions: [
        theme, editability.of(EditorState.readOnly.of(false)), markdownLanguage, pasteURLAsLink,
        syntaxHighlighting(defaultHighlightStyle, { fallback: true }), history(), EditorView.lineWrapping,
        autocompletion({ override: [complete], activateOnTyping: true }),
        keymap.of([...completionKeymap, ...markdownKeymap, ...defaultKeymap, ...historyKeymap]),
        EditorView.contentAttributes.of({ "aria-label": "Markdown 正文" }),
        EditorView.updateListener.of((event) => { if (event.docChanged) edited({ conclusions: event.state.doc.toString() }); }),
      ] }),
    });
    editor.current = view;
    function saveShortcut(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        submit();
      }
    }
    window.addEventListener("keydown", saveShortcut);
    return () => { window.removeEventListener("keydown", saveShortcut); view.destroy(); editor.current = null; };
  }, [baseline, editability]);
  useEffect(() => {
    editor.current?.dispatch({ effects: editability.reconfigure([EditorState.readOnly.of(saving), EditorView.editable.of(!saving)]) });
  }, [editability, saving]);

  function insert(before: string, after = "", complete = false) {
    const view = editor.current;
    if (!view || saving) return;
    const range = view.state.selection.main;
    const text = view.state.sliceDoc(range.from, range.to);
    view.dispatch({
      changes: { from: range.from, to: range.to, insert: before + text + after },
      selection: { anchor: range.from + before.length, head: range.from + before.length + text.length },
    });
    view.focus();
    if (complete) startCompletion(view);
  }

  return <form className={`wiki-edit is-${mode}`} onSubmit={(event) => { event.preventDefault(); submitDraft(); }}>
    <div className="wiki-edit-top">
      <label className="wiki-sr-only" htmlFor={title}>专页标题</label>
      <input id={title} className="wiki-edit-title" name="title" value={draft.title} readOnly={saving} required maxLength={160}
        onChange={(event) => update({ title: event.target.value })} />
      <div className="wiki-action-row">
        <button type="button" disabled={saving} onClick={cancel}>取消</button>
        <button className="primary" type="submit" disabled={saving || !draft.title.trim()}>{saving ? "保存中…" : "保存"}</button>
      </div>
    </div>
    <p className="wiki-edit-hint">手工修订会保护正文，自动沉淀将追加到演进日志。保存时 H1/H2 会降为 H3/H4。</p>
    <details className="wiki-edit-properties">
      <summary>页面属性与摘要</summary>
      <div>
        {([["summary", "摘要"], ["discipline_rule", "个人原则"], ["conflict_note", "待核对"]] as const).map(([key, label]) =>
          <label key={key}>{label}<textarea name={key} readOnly={saving} value={draft[key]} onChange={(event) => update({ [key]: event.target.value })} /></label>)}
        <label>事实基准<input name="as_of" readOnly={saving} maxLength={40} value={draft.as_of} onChange={(event) => update({ as_of: event.target.value })} /></label>
        <label>复核日<input name="review_after" readOnly={saving} type="date" value={draft.review_after} onChange={(event) => update({ review_after: event.target.value })} /></label>
        <label><input type="checkbox" disabled={saving} checked={draft.pinned} onChange={(event) => update({ pinned: event.target.checked })} />置顶</label>
      </div>
    </details>
    <div className="wiki-action-row wiki-editor-modes">
      <button type="button" aria-pressed={mode === "edit"} onClick={() => setMode("edit")}>编辑</button>
      <button type="button" aria-pressed={mode === "preview"} onClick={() => setMode("preview")}>预览 Markdown</button>
      <button className="wiki-split-toggle" type="button" aria-pressed={mode === "split"} onClick={() => setMode("split")}>分屏</button>
    </div>
    <div className="wiki-edit-panes">
      <div className="wiki-cm" hidden={mode === "preview"} ref={host} />
      {mode !== "edit" && <div className="wiki-edit-preview">{preview(draft)}</div>}
    </div>
    {mode !== "preview" && <div className="wiki-edit-tools" aria-label="Markdown 快捷工具">
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("[[", "", true)}>[[ 双链</button>
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("\n### ")}>H3</button>
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("**", "**")}>粗体</button>
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("\n- ")}>列表</button>
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("\n> [!note]\n> ")}>提示块</button>
      <button type="button" onPointerDown={(event) => event.preventDefault()} onClick={() => insert("\n```\n", "\n```\n")}>代码块</button>
      <button type="button" onClick={() => { if (!saving && editor.current) undo(editor.current); }}>撤销</button>
      <button type="button" onClick={() => { if (!saving && editor.current) redo(editor.current); }}>重做</button>
      <button className="wiki-keyboard-action" type="button" onClick={() => (document.activeElement as HTMLElement | null)?.blur()}
        onPointerDown={(event) => event.preventDefault()}>收起键盘</button>
      <button className="wiki-keyboard-action primary" type="submit" disabled={saving || !draft.title.trim()}>保存</button>
    </div>}
  </form>;
}
