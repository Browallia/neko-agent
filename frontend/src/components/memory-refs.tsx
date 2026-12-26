import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";
import { ArrowUpRight, Bookmark, ChevronDown } from "lucide-react";
import { currentMemoryEntry, memoryEntryNotice, memoryRefLabel, memoryRefs, memoryRequest, type MemoryApi,
  type MemoryNotice, type MemoryReceipt, type MemoryRef, type MemoryView } from "../lib/memory-trust";
import { MemoryEntryEditor, MemoryForgetConfirm } from "./memory-entry-actions";
import { MemoryInlineText } from "./memory-inline-text";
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
    <summary><Bookmark aria-hidden="true" />{tr("参考了")} {memoryRefLabel(items)}<ChevronDown aria-hidden="true" /></summary>
    {open && <MemoryRefsList {...props} items={items} />}
  </details>;
}

function MemoryRefsList({ items, api, signal, revision, changed, notify, openConversation, openWiki }: Props & { items: MemoryRef[] }) {
  const [views, setViews] = useState<{ profile?: MemoryView; behavior?: MemoryView }>({});
  const [expanded, setExpanded] = useState(() => {
    const prefs = items.filter((item) => item.kind !== "wiki");
    return prefs.length === 1 && [...prefs[0].text].length <= 60 ? items.indexOf(prefs[0]) : -1;
  });
  const [mode, setMode] = useState<"edit" | "forget">();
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
      notify(memoryEntryNotice({ api, kind: item.kind, view, entry, receipt, signal, notify, changed, forgotten: text === undefined }));
    } catch (error) {
      if (signal.aborted) return;
      if ((error as { status?: number }).status === 409) {
        setMode(undefined);
        setIssue({ index, text: tr("这条偏好已变更或存在重复，没有保存。") });
        changed();
      } else setIssue({ index, text: tr("没能保存，请确认内容不为空、不含敏感信息后重试。") });
    } finally { if (!signal.aborted) setBusy(false); }
  }

  return <div className="memory-capsule-body">
    <ul className="memory-list">{items.map((item, index) => {
      if (item.kind === "wiki") return <li key={index} className="memory-row memory-wiki-row">
        <div className="memory-wiki-label">
          <span className="memory-chip" data-kind="wiki">{tr("Wiki 笔记")}{item.as_of && tr(" · 当时的版本")}</span>
          <strong title={item.title}>{item.title}</strong>
        </div>
        <button type="button" className="memory-action is-source" onClick={() => openWiki(item.page_id, item.as_of)}>
          {item.as_of ? tr("看旧版") : tr("打开")}<ArrowUpRight aria-hidden="true" />
        </button>
      </li>;
      const view = checked === checkKey ? views[item.kind] : undefined;
      const entry = currentMemoryEntry(view, item.text);
      const opened = expanded === index;
      const sourceMatches = item.source_message_id == null || item.source_message_id === entry?.source_message_id;
      return <li key={index} className={`memory-row${opened ? " is-open" : ""}`}>
        <button type="button" className="memory-row-toggle" aria-expanded={opened} disabled={busy} onClick={() => {
          setExpanded(opened ? -1 : index); setMode(undefined); setIssue(undefined);
        }}>
          <span className="memory-row-head">
            <span className="memory-chip" data-kind={item.kind}>{item.kind === "profile" ? tr("关于我") : tr("回复习惯")}</span>
            {view && !entry && <small className="memory-meta">{tr("后来已改")}</small>}
            <ChevronDown aria-hidden="true" />
          </span>
          <span className={opened ? "memory-sr-only" : undefined}><MemoryInlineText text={item.text} clamp links={false} /></span>
        </button>
        {opened && <div className="memory-capsule-detail">
          <p><MemoryInlineText text={item.text} /></p>
          {checked !== checkKey ? <small role="status">{tr("正在核对这条偏好…")}</small> : !view ? <div className="memory-actions">
            <small role="status">{tr("暂时无法核对。")}</small><button type="button" className="memory-action" onClick={() => setRetry((n) => n + 1)}>{tr("重试")}</button>
          </div> : !entry && <small>{tr("这条偏好后来已变更，或无法在当前记忆中唯一找到。")}</small>}
          {mode === "edit" && entry ? <MemoryEntryEditor original={item.text} busy={busy}
            onSave={(text) => void update(index, item, text)} onCancel={() => { setMode(undefined); setIssue(undefined); }} />
          : mode === "forget" && entry ? <MemoryForgetConfirm busy={busy} onForget={() => void update(index, item)}
            onCancel={() => { setMode(undefined); setIssue(undefined); }} />
          : <MemorySource key={item.source_message_id ?? entry?.source_message_id} id={item.source_message_id ?? entry?.source_message_id}
            excerpt={sourceMatches ? entry?.source_excerpt : undefined} date={sourceMatches ? entry?.updated_at : undefined}
            unavailable={sourceMatches && entry?.message_available === false && Boolean(entry.source_message_id || entry.source_excerpt)}
            api={api} open={openConversation} disabled={busy} actions={entry && <>
              <button type="button" className="memory-action" disabled={busy} onClick={() => { setIssue(undefined); setMode("edit"); }}>{tr("修改")}</button>
              <button type="button" className="memory-action is-danger" disabled={busy} onClick={() => { setIssue(undefined); setMode("forget"); }}>{tr("忘掉")}</button>
            </>} />}
          {issue?.index === index && <small role="alert">{issue.text}</small>}
        </div>}
      </li>;
    })}</ul>
    <p className="memory-hint">{tr("这是 Neko 回答时参考的内容，不会随你之后的修改而改写。")}</p>
  </div>;
}
