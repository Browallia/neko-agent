import { useState } from "react";
import { Check, Pencil, Sparkles } from "lucide-react";
import { tr } from "../i18n/index.ts";
import { memoryLabels, type MemoryApi } from "../lib/memory-trust.ts";
import type { ConflictScope, DreamConflictPair } from "../lib/memory-conflicts";
import "./memory-conflicts.css";

export type DreamConflictActions = {
  api: MemoryApi;
  refresh: () => Promise<void>;
  edit: (pair: DreamConflictPair) => void;
  ask: (prompt: string) => void;
};

function ConflictCard({ pair, actions }: { pair: DreamConflictPair; actions: DreamConflictActions }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const label = memoryLabels[pair.kind];
  async function dismiss() {
    setBusy(true);
    setError(false);
    try {
      await actions.api("memory/conflicts/dismiss", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: pair.kind, pair_hash: pair.pair_hash }),
      });
    } catch {
      setError(true);
    } finally {
      await actions.refresh().catch(() => {});
      setBusy(false);
    }
  }
  return <article className="dream-conflict-card" aria-label={label}>
    <dl>
      <div><dt>{tr("第一条")}</dt><dd>{pair.a_text || tr("请在偏好中查看这条内容")}</dd></div>
      <div><dt>{tr("第二条")}</dt><dd>{pair.b_text || tr("请在偏好中查看这条内容")}</dd></div>
    </dl>
    <div className="dream-conflict-actions">
      <button type="button" className="primary" onClick={() => actions.edit(pair)}><Pencil aria-hidden="true" />{tr("去编辑偏好")}</button>
      <button type="button" className="pill" onClick={() => actions.ask(tr("帮我核对并理顺「{0}」中可能互相矛盾的偏好。", label))}><Sparkles aria-hidden="true" />{tr("让 Neko 帮我理顺")}</button>
      <button type="button" className="pill dream-conflict-dismiss" disabled={busy} onClick={() => void dismiss()}><Check aria-hidden="true" />{tr("确认无冲突")}</button>
    </div>
    {error && <p role="alert">{tr("没能确认，请刷新后再试。")}</p>}
  </article>;
}

export function DreamMemoryConflicts({ pairs, actions }: { pairs: DreamConflictPair[]; actions: DreamConflictActions }) {
  return (["behavior", "profile"] as ConflictScope[]).map(kind => {
    const group = pairs.filter(pair => pair.kind === kind);
    return group.length ? <div className="dream-conflict-group" key={kind}>
      <h4>{memoryLabels[kind]} · {tr("{0} 处待核对", group.length)}</h4>
      {group.map(pair => <ConflictCard key={pair.pair_hash.join(":")} pair={pair} actions={actions} />)}
    </div> : null;
  });
}
