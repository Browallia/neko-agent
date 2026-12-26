import { tr } from "../i18n/index.ts";
import { useState } from "react";

export function MemoryEntryEditor({ original, busy, onSave, onCancel }: {
  original: string; busy: boolean; onSave: (text: string) => void; onCancel: () => void;
}) {
  const [draft, setDraft] = useState(original);
  // The preference file stores one entry per line. Only normalize the newly edited value.
  const next = draft.replace(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/g, " ").trim();
  const canSave = !busy && next.length > 0 && next !== original && !next.includes("\0");
  return <form className="memory-entry-edit" onSubmit={(event) => {
    event.preventDefault();
    if (canSave) onSave(next);
  }}>
    <textarea className="memory-editor" aria-label={tr("修改这条偏好")} autoFocus rows={3} maxLength={8192} value={draft}
      disabled={busy} onChange={(event) => setDraft(event.target.value)} onKeyDown={(event) => {
        if (event.nativeEvent.isComposing) return;
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          if (!busy) onCancel();
        } else if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
          event.preventDefault();
          event.stopPropagation();
          if (canSave && !event.repeat) onSave(next);
        }
      }} />
    <small className="memory-meta">{tr("可用双星号加粗，用反引号标出关键词。")}</small>
    <div className="memory-actions memory-edit-actions">
      <button type="button" className="memory-action" disabled={busy} onClick={onCancel}>{tr("取消")}</button>
      <button type="submit" className="primary" disabled={!canSave}>{tr("保存")}</button>
    </div>
  </form>;
}

export function MemoryForgetConfirm({ busy, onForget, onCancel }: {
  busy: boolean; onForget: () => void; onCancel: () => void;
}) {
  return <div className="memory-confirm is-danger">
    <p>{tr("忘掉后，之后的回复不再参考这条偏好。")}</p>
    <div className="memory-actions memory-edit-actions">
      <button type="button" className="memory-action" autoFocus disabled={busy} onClick={onCancel}>{tr("取消")}</button>
      <button type="button" className="memory-action is-danger" disabled={busy} onClick={onForget}>{tr("确认忘掉")}</button>
    </div>
  </div>;
}
