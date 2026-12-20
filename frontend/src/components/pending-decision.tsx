import { X } from "lucide-react";

export function PendingDecision({
  summary,
  disabled,
  onLocate,
  onCancel,
}: {
  summary: string;
  disabled: boolean;
  onLocate: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="pending-decision">
      <button type="button" className="pending-decision-link" onClick={onLocate}>
        <span className="pending-decision-dot" aria-hidden="true" />
        <strong>Knock</strong>
        <span className="pending-decision-summary">{summary}</span>
      </button>
      <button type="button" className="pending-decision-close" aria-label="关闭 Knock"
        onClick={onCancel} disabled={disabled}>
        <X aria-hidden="true" />
      </button>
    </div>
  );
}
