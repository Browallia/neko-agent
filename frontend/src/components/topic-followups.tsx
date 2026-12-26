import { tr } from "../i18n/index.ts";
import { CheckCircle2, Pause, X } from "lucide-react";
import { useRef, useState } from "react";
import { topicStatusLabels, type TopicFollowupFields, type TopicStatus, type UpdateTopic, type DismissTopicAction } from "../lib/dream-types";

export function TopicWait({ wait_state, wait_note }: TopicFollowupFields) {
  return wait_state === "waiting_external" && (
    <span className="topic-status">{tr("等待外部")}{wait_note && ` · ${wait_note}`}</span>
  );
}

type Props = {
  id: number;
  status: TopicStatus;
  update: UpdateTopic;
  dismiss: DismissTopicAction;
  actions?: string[];
  canRestore?: boolean;
  restoreArchived?: boolean;
  hideStatusControls?: boolean;
  locateAction?: (text: string) => (() => void) | undefined;
};

export function TopicFollowups({ id, status, update, dismiss, actions, canRestore, restoreArchived, hideStatusControls, locateAction }: Props) {
  const pending = useRef(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  async function save(change: () => Promise<boolean>) {
    if (pending.current) return;
    pending.current = true;
    setSaving(true);
    setError("");
    try {
      if (!await change()) setError(tr("保存失败，请重试"));
    } catch {
      setError(tr("保存失败，请重试"));
    } finally {
      pending.current = false;
      setSaving(false);
    }
  }
  const setStatus = (next: TopicStatus) => void save(() => update(id, {
    status: next, status_locked: next !== "active",
  }));
  return <>
    {status === "active" && !!actions?.length && <div className="topic-followups">
      <b>{tr("待跟进")}</b>
      <ul role="list">{actions.map((text) => {
        const locate = locateAction?.(text);
        return <li key={text}>
          <span>{text}{locate && <button type="button" className="topic-action-source" onClick={locate}>{tr("定位原文 ↗")}</button>}</span>
          <button className="topic-followup-dismiss" type="button" disabled={saving} onClick={() => void save(() => dismiss(id, text))}
            aria-label={tr("忽略待跟进：{0}", text)} title={tr("忽略该待跟进")}><X size={14} aria-hidden="true" /></button>
        </li>;
      })}</ul>
    </div>}
    {!hideStatusControls && <div className="topic-actions topic-followup-actions">
      {status === "active" ? <>
        <button type="button" disabled={saving} onClick={() => setStatus("done")}><CheckCircle2 size={14} aria-hidden="true" /> {tr("标记完成")}</button>
        <button type="button" disabled={saving} onClick={() => setStatus("paused")}><Pause size={14} aria-hidden="true" /> {tr("暂停")}</button>
      </> : <>
        <span className={`topic-status ${status}`}>{topicStatusLabels[status]}</span>
        {canRestore && (status !== "archived" || restoreArchived) &&
          <button type="button" disabled={saving} onClick={() => setStatus("active")}>{tr("恢复进行")}</button>}
      </>}
    </div>}
    {error && <small role="alert">{error}</small>}
  </>;
}
