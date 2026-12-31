import type { Message } from "../i18n/messages.ts";
import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import { ChevronDown, History, Undo2 } from "lucide-react";
import { compactMemoryDate, currentMemoryEntry, isMissingMemoryRoute, memoryEntryNotice, memoryLabels, memoryRequest, sameMemoryVersion, trustDate, type MemoryApi,
  type MemoryEntry, type MemoryKind, type MemoryNotice, type MemoryReceipt, type MemorySnapshot, type MemoryView } from "../lib/memory-trust";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { MemoryEntryEditor, MemoryForgetConfirm } from "./memory-entry-actions";
import { MemoryInlineText } from "./memory-inline-text";
import { MemorySource } from "./memory-source";
import "./memory-trust.css";

const placeholders = {
  get profile() { return tr("记录你的长期偏好、背景或工作习惯…"); },
  get behavior() { return tr("例如：- 回复尽量简短直接\n- 不需要主动提醒"); },
  get instructions() { return tr("例如：日常问答用 DeepSeek，复杂分析用 AGY，写代码用 Codex。"); },
};
const sourceNames: Record<string, string> = { get user_chat() { return tr("来自对话"); }, get user_edit() { return tr("手动编辑"); }, get dreaming() { return tr("夜间整理"); }, get legacy() { return tr("早期记录"); } };
const actorNames: Record<string, string> = { get assistant() { return tr("对话更新"); }, get user() { return tr("你手动修改"); }, get dreaming() { return tr("夜间整理"); }, get rollback() { return tr("恢复旧版本"); }, get baseline() { return tr("原有版本"); } };

export function MemorySetting({ kind, onConfigured, api, disabled, notify, openConversation, changed, onEntryUndo = changed, sessionSignal, refreshRevision = 0, highlightHashes }: {
  highlightHashes?: readonly string[];
  onConfigured?: (configured: boolean) => void;
  kind: MemoryKind; api: MemoryApi; disabled?: boolean; notify: (notice: MemoryNotice) => void;
  openConversation: (id: number) => void; changed: () => void; onEntryUndo?: () => void; sessionSignal?: AbortSignal; refreshRevision?: number;
}) {
  const label = memoryLabels[kind];
  const path = `memory/${kind}`;
  const [view, setView] = useState<MemoryView>();
  useEffect(() => { if (view) onConfigured?.(!!view.content.trim()); }, [view, onConfigured]);
  const [text, setText] = useState("");
  const [editing, setEditing] = useState(false);
  const [expanded, setExpanded] = useState<string>();
  const [entryMode, setEntryMode] = useState<"edit" | "forget">();
  const [search, setSearch] = useState("");
  const [sourceFilter, setSourceFilter] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Exclude<Message, `${string}{0}${string}`> | "">("");
  const [history, setHistory] = useState(false);
  const [retry, setRetry] = useState(0);
  const [restore, setRestore] = useState<{ id?: number; invalid?: string[] }>();
  const [outdated, setOutdated] = useState(false);
  const work = useRef<AbortController | null>(null);
  const dirty = view !== undefined && text !== view.content;
  const lastRefresh = useRef(refreshRevision);
  useEffect(() => {
    if (busy || history || restore || lastRefresh.current === refreshRevision) return;
    lastRefresh.current = refreshRevision;
    if (!dirty) setRetry((n) => n + 1);
  }, [busy, dirty, history, refreshRevision, restore]);

  function apply(next: MemoryView) {
    setView(next);
    setText(next.content);
    setOutdated(false);
  }

  useEffect(() => {
    const controller = new AbortController();
    work.current = controller;
    setBusy(true);
    setError("");
    void memoryRequest<MemoryView>(api, path, controller.signal).then((next) => {
      if (next.kind !== kind || typeof next.content !== "string" || !Array.isArray(next.entries)) throw new Error();
      apply(next);
    }).catch(() => { if (!controller.signal.aborted) setError("暂时无法读取这类偏好。"); }).finally(() => {
      if (!controller.signal.aborted) { work.current = null; setBusy(false); }
    });
    return () => { controller.abort(); work.current?.abort(); work.current = null; };
  }, [api, kind, path, retry]);

  async function write(action: "save" | "restore", target?: { id?: number; invalid?: string[] }) {
    if (!view || work.current || disabled || outdated || (action === "restore" && dirty)) return;
    const controller = new AbortController();
    const signal = controller.signal;
    work.current = controller;
    setBusy(true);
    setError("");
    try {
      const current = await memoryRequest<MemoryView>(api, path, signal);
      if (!sameMemoryVersion(view, current)) {
        setOutdated(true);
        setRestore(undefined);
        setError("这类偏好已有新改动，本次没有覆盖。请重新读取后再试。");
        return;
      }
      if (action === "save") {
        const key = kind === "instructions" ? "content" : kind;
        const saved = await memoryRequest<Record<string, string>>(api, kind, signal, "PUT", { [key]: text });
        // Do not invite a second save if the write succeeded but the metadata refresh fails.
        setText(saved[key]);
        setView({ ...current, content: saved[key], entries: [], can_undo: false });
        notify({ message: tr("{0}已保存", label) });
        changed();
        try { apply(await memoryRequest<MemoryView>(api, path, signal)); }
        catch {
          if (!signal.aborted) {
            setOutdated(true);
            setError("已保存，暂时无法同步记忆来源和历史。请重新读取。");
          }
        }
      } else {
        const next = await memoryRequest<MemoryView>(api, `${path}/rollback`, signal, "POST", {
          ...(target?.id != null && { snapshot_id: target.id }),
          ...(target?.invalid?.length && { skip_invalid_routes: true }),
        });
        apply(next);
        setRestore(undefined);
        setHistory(false);
        notify({ message: target?.id ? tr("已恢复「{0}」", label) : tr("已撤回「{0}」上次改动", label) });
        changed();
      }
    } catch (failure) {
      if (signal.aborted) return;
      if (kind === "instructions" && action === "restore" && isMissingMemoryRoute(failure)) {
        setRestore({ id: target?.id, invalid: failure.detail.invalid_routes.map(({ text }) => text) });
      } else {
        const status = (failure as { status?: number }).status;
        setError(action === "save" ? "没能保存，请检查内容和所选模型后重试。"
          : status === 404 || status === 409 ? "这个版本已无法恢复，当前内容没有改动。" : "恢复失败，暂时无法完成请求，请重试。");
      }
    } finally {
      if (!signal.aborted) { work.current = null; setBusy(false); }
    }
  }

  async function writeEntry(entry: MemoryEntry, nextText?: string) {
    if (kind === "instructions" || !view || work.current || disabled || dirty || outdated || !currentMemoryEntry(view, entry.text)) return;
    const controller = new AbortController();
    const signal = controller.signal;
    work.current = controller;
    setBusy(true);
    setError("");
    try {
      const current = await memoryRequest<MemoryView>(api, path, signal);
      const currentEntry = currentMemoryEntry(current, entry.text);
      if (!sameMemoryVersion(view, current) || !currentEntry) {
        apply(current);
        setEntryMode(undefined);
        setError("这类偏好已有新改动，已重新读取。本次没有保存。");
        return;
      }
      const forgotten = nextText === undefined;
      const receipt = await memoryRequest<MemoryReceipt>(api, "memory/entry", signal, forgotten ? "DELETE" : "PATCH",
        forgotten ? { kind, text: entry.text } : { kind, old_text: entry.text, new_text: nextText });
      setEntryMode(undefined);
      notify(memoryEntryNotice({ api, kind, view: current, entry: currentEntry, receipt, signal: sessionSignal ?? signal,
        notify, changed: onEntryUndo, forgotten }));
      changed();
      try { apply(await memoryRequest<MemoryView>(api, path, signal)); }
      catch {
        if (!signal.aborted) {
          setOutdated(true);
          setError("已更新，暂时无法读取最新内容。请重新读取。");
        }
      }
    } catch (failure) {
      if (signal.aborted) return;
      if ((failure as { status?: number }).status === 409) {
        setEntryMode(undefined);
        try {
          apply(await memoryRequest<MemoryView>(api, path, signal));
          setError("这条偏好可能已修改，或和另一条重复。已重新读取，本次没有保存。");
        } catch {
          if (!signal.aborted) {
            setOutdated(true);
            setError("没能保存，也暂时无法读取最新内容。请重新读取。");
          }
        }
      } else setError("没能保存，请检查内容后重试。");
    } finally {
      if (!signal.aborted) { work.current = null; setBusy(false); }
    }
  }

  useEffect(() => {
    if (!highlightHashes?.length) return;
    setEditing(false);
    setSearch("");
    setSourceFilter("");
  }, [highlightHashes]);

  function changeView(nextEditing: boolean) {
    setEditing(nextEditing);
    setEntryMode(undefined);
  }

  const longList = (view?.entries.length ?? 0) >= 8;
  const query = search.trim().toLocaleLowerCase();
  const entries = view?.entries.filter(entry => !longList || (
    (!sourceFilter || entry.source_type === sourceFilter) && (!query || entry.text.toLocaleLowerCase().includes(query))
  ));

  const confirmation = restore && <div className="memory-confirm">
    {restore.invalid ? <>
      <p>{tr("这个版本有不再可用的模型分配。当前偏好没有改动。")}</p>
      <ul>{restore.invalid.map((line, i) => <li key={i}><MemoryInlineText text={line} /></li>)}</ul>
    </> : <p>{tr("恢复这个版本会替换当前的「{0}」，不会改动其他类别。", label)}</p>}
    <div className="memory-actions">
      <button type="button" className="primary" disabled={busy || disabled || outdated} onClick={() => void write("restore", restore)}>
        {restore.invalid ? tr("跳过不可用项并恢复") : tr("确认恢复")}
      </button>
      <button type="button" className="memory-action" disabled={busy} onClick={() => { setRestore(undefined); setError(""); }}>{tr("取消")}</button>
    </div>
  </div>;
  const status = <>
    {error && <p className="memory-error" role="alert">{tr(error)}</p>}
    {busy && <small role="status">{tr("正在处理…")}</small>}
    {error && (!view || outdated) && <button type="button" className="memory-action" disabled={busy} onClick={() => {
      if (dirty && !window.confirm(tr("重新读取会丢弃未保存的草稿。继续吗？"))) return;
      setHistory(false); setRestore(undefined); setRetry((n) => n + 1);
    }}>{tr("重新读取")}</button>}
  </>;

  return <section className="memory-setting" aria-label={label} id={`memory-setting-${kind}`} tabIndex={-1}>
    <div className="memory-setting-tools">
      <div className="memory-switch" role="group" aria-label={tr("{0}显示方式", label)}>
        <button type="button" aria-pressed={!editing} onClick={() => changeView(false)}>{tr("条目")}{view && ` ${view.entries.length}`}</button>
        <button type="button" aria-pressed={editing} onClick={() => changeView(true)}>{tr("纯文本")}</button>
      </div>
      <div className="memory-tool-actions">
        <button type="button" className="memory-action" disabled={!view || busy} onClick={() => { if (!outdated) setError(""); setHistory(true); setRestore(undefined); }}>
          <History aria-hidden="true" />{tr("历史")}
        </button>
        <button type="button" className="memory-action" title={tr("撤回上次改动")} disabled={!view?.can_undo || dirty || busy || disabled || outdated || Boolean(restore)}
          onClick={() => void write("restore")}><Undo2 aria-hidden="true" />{tr("撤回")}</button>
      </div>
    </div>
    {!history && <>{status}{confirmation}</>}
    {dirty && !editing && <p className="memory-hint">{tr("有未保存的草稿，切回纯文本可继续编辑。")}</p>}
    {view && (editing ? <>
      <textarea rows={7} className="memory-editor memory-full-editor" aria-label={label} autoFocus
        placeholder={placeholders[kind]} disabled={busy || disabled} maxLength={kind === "instructions" ? 16000 : 8192}
        value={text} onChange={(event) => setText(event.target.value)} />
      <div className="memory-actions memory-edit-actions">
        {dirty && <button type="button" className="memory-action" disabled={busy} onClick={() => setText(view.content)}>{tr("放弃草稿")}</button>}
        <button type="button" className="primary" disabled={!dirty || busy || disabled || outdated} onClick={() => void write("save")}>{tr("保存{0}", label)}</button>
      </div>
    </> : view.entries.length ? <>
      {longList && <div className="memory-filters">
        <input type="search" aria-label={tr("筛选记忆")} placeholder={tr("筛选记忆…")} value={search} onChange={event => { setSearch(event.target.value); setEntryMode(undefined); }} />
        <div className="memory-actions" role="group" aria-label={tr("按来源筛选")}>
          {[["", tr("全部")], ...Object.entries(sourceNames).filter(([type]) => type !== "legacy")].map(([type, name]) =>
            <button key={type} type="button" className="memory-action" aria-pressed={sourceFilter === type}
              onClick={() => { setSourceFilter(type); setEntryMode(undefined); }}>{name}</button>)}
        </div>
      </div>}
      {!entries?.length && <p className="memory-hint">{tr("没找到符合条件的记忆。")}</p>}
      <ul className="memory-list">{entries?.map((entry) => {
        const key = `${entry.line_no}:${entry.text}`;
        const opened = expanded === key;
        const updated = compactMemoryDate(entry.updated_at);
        const hasSource = Boolean(entry.source_message_id || entry.source_excerpt);
        const writeDisabled = busy || disabled || dirty || outdated || !currentMemoryEntry(view, entry.text);
        return <li className={"memory-row" + (entry.entry_hash && highlightHashes?.includes(entry.entry_hash) ? " is-conflict-entry" : "")} key={key}>
          <button type="button" className="memory-row-toggle" aria-expanded={opened} disabled={busy && Boolean(entryMode)} onClick={() => {
            setExpanded(opened ? undefined : key); setEntryMode(undefined);
          }}>
            <span className="memory-row-head">
              <MemoryInlineText text={entry.text} clamp heading={opened} links={false} />
              <ChevronDown aria-hidden="true" />
            </span>
            {!opened && <small className="memory-meta">
              {sourceNames[entry.source_type] ?? tr("来源未记录")}{updated && ` · ${updated}`}{hasSource && tr(" · 有原话")}
            </small>}
          </button>
          {opened && <div className="memory-setting-detail">
            <p><MemoryInlineText text={entry.text} /></p>
            <MemorySource key={entry.source_message_id} id={entry.source_message_id} excerpt={entry.source_excerpt} date={entry.updated_at}
              api={api} open={openConversation} variant="card" disabled={busy}
              unavailable={entry.message_available === false && hasSource} />
            {kind === "instructions" ? <div className="memory-actions memory-entry-actions memory-edit-actions">
              <button type="button" className="memory-action" disabled={busy || disabled} onClick={() => changeView(true)}>{tr("去纯文本编辑")}</button>
            </div> : entryMode === "edit" ? <MemoryEntryEditor original={entry.text} busy={Boolean(writeDisabled)}
              onSave={value => void writeEntry(entry, value)} onCancel={() => setEntryMode(undefined)} />
            : entryMode === "forget" ? <MemoryForgetConfirm busy={Boolean(writeDisabled)}
              onForget={() => void writeEntry(entry)} onCancel={() => setEntryMode(undefined)} />
            : <div className="memory-actions memory-entry-actions memory-edit-actions">
              <button type="button" className="memory-action" disabled={writeDisabled} onClick={() => setEntryMode("edit")}>{tr("修改")}</button>
              <button type="button" className="memory-action is-danger" disabled={writeDisabled} onClick={() => setEntryMode("forget")}>{tr("忘掉")}</button>
            </div>}
          </div>}
        </li>;
      })}</ul>
    </> : <p className="memory-hint">{tr("暂无可单独查看的条目。切换到「纯文本」即可查看或编辑完整内容。")}</p>)}
    {history && <MemoryHistory api={api} path={path} label={label} busy={busy} disabled={dirty || disabled || outdated}
      openConversation={openConversation} restoring={restore?.id} onSelect={(id) => { setRestore(id == null ? undefined : { id }); if (!outdated) setError(""); }}
      onDismiss={() => { setHistory(false); setRestore(undefined); if (!outdated) setError(""); }}>
      {status}{confirmation}
      {dirty && <p className="memory-hint">{tr("请先保存或放弃草稿，再恢复历史版本。")}</p>}
    </MemoryHistory>}
  </section>;
}

function MemoryHistory({ api, path, label, busy, disabled, restoring, onSelect, onDismiss, openConversation, children }: {
  api: MemoryApi; path: string; label: string; busy: boolean; disabled?: boolean;
  restoring?: number; onSelect: (id?: number) => void; onDismiss: () => void; openConversation: (id: number) => void; children: React.ReactNode;
}) {
  const [items, setItems] = useState<MemorySnapshot[]>();
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [selected, setSelected] = useState<number>();
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    setItems(undefined);
    void memoryRequest<{ snapshots: MemorySnapshot[] }>(api, `${path}/snapshots?limit=50`, controller.signal)
      .then(({ snapshots }) => setItems(snapshots)).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [api, path, retry]);
  return <ModalDialog sheet className="memory-history" aria-label={tr("{0} · 历史版本", label)} onDismiss={onDismiss}
    onCancel={(event) => { if (busy) event.preventDefault(); }}>
    <header data-sheet-header><SheetHandle /><h2>{label} {tr("· 历史版本")}</h2><DialogClose /></header>
    <div className="memory-history-body">
      <p className="memory-hint">{tr("选一条记录，查看这次加了什么、删了什么。")}</p>
      {error ? <div className="memory-actions"><p role="alert">{tr("没能读取历史版本。")}</p>
        <button type="button" className="memory-action" onClick={() => setRetry((n) => n + 1)}>{tr("重试")}</button></div>
        : !items ? <p role="status">{tr("正在读取历史版本…")}</p> : !items.length && <p role="status">{tr("还没有历史版本。")}</p>}
      <ol className="memory-list">{items?.map((item, i) => <li key={item.id}>
        <button type="button" className="memory-action memory-history-item" aria-expanded={selected === item.id} disabled={busy}
          onClick={() => { setSelected(selected === item.id ? undefined : item.id); onSelect(); }}>
          <strong>{actorNames[item.actor] ?? tr("内容更新")}</strong><time dateTime={item.created_at}>{trustDate(item.created_at)}</time>
        </button>
        {selected === item.id && <div className="memory-history-detail">
          {i === items.length - 1 ? <p className="memory-hint">{tr("这是最早保留的版本，以下为当时的内容。")}</p>
            : !item.added_lines.length && !item.removed_lines.length && <p className="memory-hint">{tr("没有文字增删。")}</p>}
          <MemoryDiff added={item.added_lines} removed={item.removed_lines} baseline={i === items.length - 1} />
          <MemorySource key={item.source_message_id} id={item.source_message_id} api={api} open={openConversation} disabled={busy} />
          {restoring === item.id ? children : <button type="button" className="memory-action" disabled={disabled || busy}
            onClick={() => onSelect(item.id)}>{tr("恢复到此版本")}</button>}
        </div>}
      </li>)}</ol>
      {restoring === undefined && children}
    </div>
  </ModalDialog>;
}

function MemoryDiff({ added, removed, baseline }: { added: string[]; removed: string[]; baseline: boolean }) {
  return <div className="trust-diff">
    {!baseline && !!removed.length && <section><h4>{tr("删去")}</h4>{removed.map((line, i) => <p className="trust-removed" key={i}><MemoryInlineText text={line || tr("（空行）")} stripBullet /></p>)}</section>}
    {!!added.length && <section><h4>{baseline ? tr("当时的内容") : tr("加入")}</h4>{added.map((line, i) => <p className={baseline ? "" : "trust-added"} key={i}><MemoryInlineText text={line || tr("（空行）")} stripBullet /></p>)}</section>}
  </div>;
}
