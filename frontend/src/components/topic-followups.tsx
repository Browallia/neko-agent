import { CheckCircle2, Pause, X } from "lucide-react";
import { useRef, useState } from "react";
import { topicStatusLabels, type TopicFollowupFields, type TopicStatus, type UpdateTopic, type DismissTopicAction } from "../lib/dream-types";

export function TopicWait({ wait_state, wait_note }: TopicFollowupFields) {
  return wait_state === "waiting_external" && (
    <span className="topic-status">等待外部{wait_note && ` · ${wait_note}`}</span>
  );
}

type Props = {
  id: number;
  status: TopicStatus;
  update: UpdateTopic;
  dismiss: DismissTopicAction;
  actions?: string[];
  canRestore?: boolean;
};

export function TopicFollowups({ id, status, update, dismiss, actions, canRestore }: Props) {
  const pending = useRef(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  async function save(change: () => Promise<boolean>) {
    if (pending.current) return;
    pending.current = true;
    setSaving(true);
    setError("");
    try {
      if (!await change()) setError("保存失败，请重试");
    } catch {
      setError("保存失败，请重试");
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
      <b>待跟进</b>
      <ul role="list">{actions.map((text) => <li key={text}>
        <span>{text}</span>
        <button className="topic-followup-dismiss" type="button" disabled={saving} onClick={() => void save(() => dismiss(id, text))}
          aria-label={`忽略待跟进：${text}`} title="忽略该待跟进"><X size={14} aria-hidden="true" /></button>
      </li>)}</ul>
    </div>}
    <div className="topic-actions topic-followup-actions">
      {status === "active" ? <>
        <button type="button" disabled={saving} onClick={() => setStatus("done")}><CheckCircle2 size={14} aria-hidden="true" /> 标记完成</button>
        <button type="button" disabled={saving} onClick={() => setStatus("paused")}><Pause size={14} aria-hidden="true" /> 暂停</button>
      </> : <>
        <span className={`topic-status ${status}`}>{topicStatusLabels[status]}</span>
        {canRestore && status !== "archived" &&
          <button type="button" disabled={saving} onClick={() => setStatus("active")}>恢复进行</button>}
      </>}
    </div>
    {error && <small role="alert">{error}</small>}
  </>;
}
