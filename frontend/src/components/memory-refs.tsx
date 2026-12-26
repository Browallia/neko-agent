import { useEffect, useState } from "react";
import { ArrowUpRight, Bookmark, ChevronDown } from "lucide-react";
import { canUndoForget, contentAfterForgetting, currentMemoryEntry, memoryRefLabel, memoryRefs, memoryRequest, type MemoryApi,
  type MemoryNotice, type MemoryReceipt, type MemoryRef, type MemoryView } from "../lib/memory-trust";
import { MemorySource } from "./memory-source";
import "./memory-trust.css";

type Props = {
  refs?: MemoryRef[] | null; api: MemoryApi; signal: AbortSignal; revision: number; changed: () => void;
  notify: (notice: MemoryNotice) => void; openConversation: (id: number) => void; openWiki: (id: number, asOf?: string) => void;
};

export function MemoryRefsCapsule(props: Props) {
  const items = memoryRefs(props.refs);
  const [open, setOpen] = useState(false);
  if (!items.length) return null;
  return <details className="memory-capsule" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary><Bookmark aria-hidden="true" />参考了 {memoryRefLabel(items)}<ChevronDown aria-hidden="true" /></summary>
    {open && <MemoryRefsList {...props} items={items} />}
  </details>;
}

function MemoryRefsList({ items, api, signal, revision, changed, notify, openConversation, openWiki }: Props & { items: MemoryRef[] }) {
  const [views, setViews] = useState<{ profile?: MemoryView; behavior?: MemoryView }>({});
  const [mode, setMode] = useState<{ index: number; edit?: string }>();
  const [busy, setBusy] = useState(false);
  const [issue, setIssue] = useState<{ index: number; text: string }>();
  const [retry, setRetry] = useState(0);
  const [checked, setChecked] = useState("");
  const kinds = [...new Set(items.flatMap((item) => item.kind === "wiki" ? [] : [item.kind]))].join(",");
  const checkKey = `${kinds}/${revision}/${retry}`;
  useEffect(() => {
    if (!kinds) return;
    const controller = new AbortController();
    const requestSignal = AbortSignal.any([signal, controller.signal]);
    const requested = kinds.split(",") as ("profile" | "behavior")[];
    void Promise.allSettled(requested.map((kind) => memoryRequest<MemoryView>(api, `memory/${kind}`, requestSignal)))
      .then((results) => {
        if (requestSignal.aborted) return;
        setViews(Object.fromEntries(results.flatMap((result, i) => result.status === "fulfilled" ? [[requested[i], result.value]] : [])));
        setChecked(checkKey);
      });
    return () => controller.abort();
  }, [api, checkKey, kinds, signal]);

  async function update(index: number, item: Extract<MemoryRef, { kind: "profile" | "behavior" }>, text?: string) {
    if (busy) return;
    const view = views[item.kind];
    const entry = currentMemoryEntry(view, item.text);
    if (checked !== checkKey || !view || !entry) return;
    setBusy(true);
    setIssue(undefined);
    try {
      const receipt = await memoryRequest<MemoryReceipt>(api, "memory/entry", signal, text === undefined ? "DELETE" : "PATCH",
        text === undefined ? { kind: item.kind, text: item.text } : { kind: item.kind, old_text: item.text, new_text: text });
      setMode(undefined);
      changed();
      const expected = text === undefined ? contentAfterForgetting(view, entry) : undefined;
      let undoing = false;
      notify(text === undefined ? {
        message: "已忘掉这条偏好", duration: 8000,
        undo: receipt.undo_snapshot_id != null && expected !== undefined ? () => {
          if (undoing || signal.aborted) return;
          undoing = true;
          void (async () => {
            try {
              const current = await memoryRequest<MemoryView>(api, `memory/${item.kind}`, signal);
              if (!canUndoForget(current, receipt, expected)) {
                notify({ message: "这类偏好后来又有改动，未撤销。可以到历史版本查看。" });
                return;
              }
              await memoryRequest(api, `memory/${item.kind}/rollback`, signal, "POST", { snapshot_id: receipt.undo_snapshot_id });
              changed();
              notify({ message: "已找回这条偏好" });
            } catch { if (!signal.aborted) notify({ message: "没能找回这条偏好，请到历史版本查看。" }); }
          })();
        } : undefined,
      } : { message: "已更新这条偏好" });
    } catch (error) {
      if (signal.aborted) return;
      if ((error as { status?: number }).status === 409) {
        setMode(undefined);
        setIssue({ index, text: "这条偏好已变更或存在重复，没有保存。" });
        changed();
      } else setIssue({ index, text: "没能保存，请确认内容不为空、不含敏感信息后重试。" });
    } finally { if (!signal.aborted) setBusy(false); }
  }

  return <div className="memory-capsule-body">
    <p className="memory-hint">这是 Neko 回答时参考的内容，不会随你之后的修改而改写。</p>
    <ul className="memory-list">{items.map((item, index) => {
      if (item.kind === "wiki") return <li key={index}>
        <small className="memory-meta">Wiki 笔记{item.as_of && " · 当时的版本"}</small>
        <p>{item.title}</p>
        <button type="button" className="memory-action" onClick={() => openWiki(item.page_id, item.as_of)}>
          {item.as_of ? "查看当时的笔记" : "打开笔记"}<ArrowUpRight aria-hidden="true" />
        </button>
      </li>;
      const view = checked === checkKey ? views[item.kind] : undefined;
      const entry = currentMemoryEntry(view, item.text);
      const edit = mode?.index === index && mode.edit !== undefined ? mode.edit : undefined;
      return <li key={index}>
        <small className="memory-meta">{item.kind === "profile" ? "关于我" : "回复习惯"}</small>
        <p>{item.text}</p>
        {checked !== checkKey ? <small role="status">正在核对这条偏好…</small> : !view ? <div className="memory-actions">
          <small role="status">暂时无法核对。</small><button type="button" className="memory-action" onClick={() => setRetry(retry + 1)}>重试</button>
        </div> : !entry && <small>这条偏好后来已变更，或无法在当前记忆中唯一找到。</small>}
        {edit !== undefined && entry ? <form className="memory-entry-edit" onSubmit={(event) => {
          event.preventDefault(); void update(index, item, edit.trim());
        }}>
          <input aria-label="修改这条偏好" autoFocus maxLength={8192} value={edit} disabled={busy} onChange={(event) => setMode({ index, edit: event.target.value })} />
          <div className="memory-actions">
            <button type="submit" className="primary" disabled={busy || !edit.trim() || edit.trim() === item.text}>保存</button>
            <button type="button" className="memory-action" disabled={busy} onClick={() => { setMode(undefined); setIssue(undefined); }}>取消</button>
          </div>
        </form> : mode?.index === index && entry ? <div className="memory-actions">
          <small>忘掉后，之后的回复不再参考这条偏好。</small>
          <button type="button" className="memory-action is-danger" disabled={busy} onClick={() => void update(index, item)}>确认忘掉</button>
          <button type="button" className="memory-action" disabled={busy} onClick={() => { setMode(undefined); setIssue(undefined); }}>取消</button>
        </div> : <div className="memory-actions">
          <MemorySource key={item.source_message_id ?? entry?.source_message_id} id={item.source_message_id ?? entry?.source_message_id}
            excerpt={item.source_message_id == null || item.source_message_id === entry?.source_message_id ? entry?.source_excerpt : undefined}
            api={api} open={openConversation} disabled={busy} excerptOnFailure />
          {entry && <>
            <button type="button" className="memory-action" disabled={busy} onClick={() => { setIssue(undefined); setMode({ index, edit: item.text }); }}>修改</button>
            <button type="button" className="memory-action" disabled={busy} onClick={() => { setIssue(undefined); setMode({ index }); }}>忘掉</button>
          </>}
        </div>}
        {issue?.index === index && <small role="alert">{issue.text}</small>}

      </li>;
    })}</ul>
  </div>;
}
