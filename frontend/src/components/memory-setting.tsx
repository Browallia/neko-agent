import { useEffect, useRef, useState } from "react";
import { History, Undo2 } from "lucide-react";
import { isMissingMemoryRoute, memoryLabels, memoryRequest, sameMemoryVersion, trustDate, type MemoryApi,
  type MemoryKind, type MemoryNotice, type MemorySnapshot, type MemoryView } from "../lib/memory-trust";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { MemorySource } from "./memory-source";
import "./memory-trust.css";

const placeholders = {
  profile: "记录你的长期偏好、背景或工作习惯…",
  behavior: "例如：- 回复尽量简短直接\n- 不需要主动提醒",
  instructions: "例如：日常问答用 DeepSeek，复杂分析用 AGY，写代码用 Codex。",
};
const sourceNames: Record<string, string> = { user_chat: "来自对话", user_edit: "手动编辑", dreaming: "夜间整理", legacy: "早期记录" };
const actorNames: Record<string, string> = { assistant: "对话更新", user: "你手动修改", dreaming: "夜间整理", rollback: "恢复旧版本", baseline: "原有版本" };

export function MemorySetting({ kind, api, disabled, notify, openConversation, changed, refreshRevision = 0 }: {
  kind: MemoryKind; api: MemoryApi; disabled?: boolean; notify: (notice: MemoryNotice) => void;
  openConversation: (id: number) => void; changed: () => void; refreshRevision?: number;
}) {
  const label = memoryLabels[kind];
  const path = `memory/${kind}`;
  const [view, setView] = useState<MemoryView>();
  const [text, setText] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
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
        notify({ message: `${label}已保存` });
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
        notify({ message: target?.id ? `已恢复「${label}」` : `已撤回「${label}」上次改动` });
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

  const confirmation = restore && <div className="memory-confirm">
    {restore.invalid ? <>
      <p>这个版本有不再可用的模型分配。当前偏好没有改动。</p>
      <ul>{restore.invalid.map((line, i) => <li key={i}>{line}</li>)}</ul>
    </> : <p>恢复这个版本会替换当前的「{label}」，不会改动其他类别。</p>}
    <div className="memory-actions">
      <button type="button" className="primary" disabled={busy || disabled || outdated} onClick={() => void write("restore", restore)}>
        {restore.invalid ? "跳过不可用项并恢复" : "确认恢复"}
      </button>
      <button type="button" className="memory-action" disabled={busy} onClick={() => { setRestore(undefined); setError(""); }}>取消</button>
    </div>
  </div>;
  const status = <>
    {error && <p className="memory-error" role="alert">{error}</p>}
    {busy && <small role="status">正在处理…</small>}
    {error && (!view || outdated) && <button type="button" className="memory-action" disabled={busy} onClick={() => {
      if (dirty && !window.confirm("重新读取会丢弃未保存的草稿。继续吗？")) return;
      setHistory(false); setRestore(undefined); setRetry((n) => n + 1);
    }}>重新读取</button>}
  </>;

  return <section className="memory-setting" aria-label={label}>
    <div className="memory-setting-tools">
      <div className="memory-switch" role="group" aria-label={`${label}显示方式`}>
        <button type="button" aria-pressed={!editing} onClick={() => setEditing(false)}>条目</button>
        <button type="button" aria-pressed={editing} onClick={() => setEditing(true)}>纯文本</button>
      </div>
      <div className="memory-actions">
        <button type="button" className="memory-action" disabled={!view || busy} onClick={() => { if (!outdated) setError(""); setHistory(true); setRestore(undefined); }}>
          <History aria-hidden="true" />历史版本
        </button>
        <button type="button" className="memory-action" disabled={!view?.can_undo || dirty || busy || disabled || outdated || Boolean(restore)}
          onClick={() => void write("restore")}><Undo2 aria-hidden="true" />撤回上次改动</button>
      </div>
    </div>
    {!history && <>{status}{confirmation}</>}
    {dirty && !editing && <p className="memory-hint">有未保存的草稿，切回纯文本可继续编辑。</p>}
    {view && (editing ? <>
      <textarea rows={kind === "instructions" ? 7 : 4} className="drawer-textarea" aria-label={label}
        placeholder={placeholders[kind]} disabled={busy || disabled} maxLength={kind === "instructions" ? 16000 : 8192}
        value={text} onChange={(event) => setText(event.target.value)} />
      <div className="memory-actions">
        <button type="button" className="primary" disabled={!dirty || busy || disabled || outdated} onClick={() => void write("save")}>保存{label}</button>
        {dirty && <button type="button" className="memory-action" disabled={busy} onClick={() => setText(view.content)}>放弃草稿</button>}
      </div>
    </> : view.entries.length ? <ul className="memory-list">{view.entries.map((entry) => <li key={`${entry.line_no}:${entry.text}`}>
      <p>{entry.text}</p>
      <small className="memory-meta">{sourceNames[entry.source_type] ?? "来源未记录"}{entry.updated_at && ` · ${trustDate(entry.updated_at)}`}</small>
      <MemorySource key={entry.source_message_id} id={entry.source_message_id} excerpt={entry.source_excerpt} api={api} open={openConversation}
        disabled={busy} unavailable={entry.message_available === false && Boolean(entry.source_message_id || entry.source_excerpt)} />
    </li>)}</ul> : <p className="memory-hint">暂无可单独查看的条目。切换到「纯文本」即可查看或编辑完整内容。</p>)}
    {history && <MemoryHistory api={api} path={path} label={label} busy={busy} disabled={dirty || disabled || outdated}
      openConversation={openConversation} restoring={restore?.id} onSelect={(id) => { setRestore(id == null ? undefined : { id }); if (!outdated) setError(""); }}
      onDismiss={() => { setHistory(false); setRestore(undefined); if (!outdated) setError(""); }}>
      {status}{confirmation}
      {dirty && <p className="memory-hint">请先保存或放弃草稿，再恢复历史版本。</p>}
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
  return <ModalDialog sheet className="memory-history" aria-label={`${label} · 历史版本`} onDismiss={onDismiss}
    onCancel={(event) => { if (busy) event.preventDefault(); }}>
    <header data-sheet-header><SheetHandle /><h2>{label} · 历史版本</h2><DialogClose /></header>
    <div className="memory-history-body">
      <p className="memory-hint">选一条记录，查看这次加了什么、删了什么。</p>
      {error ? <div className="memory-actions"><p role="alert">没能读取历史版本。</p>
        <button type="button" className="memory-action" onClick={() => setRetry((n) => n + 1)}>重试</button></div>
        : !items ? <p role="status">正在读取历史版本…</p> : !items.length && <p role="status">还没有历史版本。</p>}
      <ol className="memory-list">{items?.map((item, i) => <li key={item.id}>
        <button type="button" className="memory-action memory-history-item" aria-expanded={selected === item.id} disabled={busy}
          onClick={() => { setSelected(selected === item.id ? undefined : item.id); onSelect(); }}>
          <strong>{actorNames[item.actor] ?? "内容更新"}</strong><time dateTime={item.created_at}>{trustDate(item.created_at)}</time>
        </button>
        {selected === item.id && <div className="memory-history-detail">
          {i === items.length - 1 ? <p className="memory-hint">这是最早保留的版本，以下为当时的内容。</p>
            : !item.added_lines.length && !item.removed_lines.length && <p className="memory-hint">没有文字增删。</p>}
          <MemoryDiff added={item.added_lines} removed={item.removed_lines} baseline={i === items.length - 1} />
          <MemorySource key={item.source_message_id} id={item.source_message_id} api={api} open={openConversation} disabled={busy} />
          {restoring === item.id ? children : <button type="button" className="memory-action" disabled={disabled || busy}
            onClick={() => onSelect(item.id)}>恢复到此版本</button>}
        </div>}
      </li>)}</ol>
      {restoring === undefined && children}
    </div>
  </ModalDialog>;
}

function MemoryDiff({ added, removed, baseline }: { added: string[]; removed: string[]; baseline: boolean }) {
  return <div className="trust-diff">
    {!baseline && !!removed.length && <section><h4>删去</h4>{removed.map((line, i) => <p className="trust-removed" key={i}>{line || "（空行）"}</p>)}</section>}
    {!!added.length && <section><h4>{baseline ? "当时的内容" : "加入"}</h4>{added.map((line, i) => <p className={baseline ? "" : "trust-added"} key={i}>{line || "（空行）"}</p>)}</section>}
  </div>;
}
