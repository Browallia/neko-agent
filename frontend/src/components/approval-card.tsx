import { useEffect, useState } from "react";
import {
  BookmarkPlus,
  Check,
  CheckCircle2,
  Clock3,
  ShieldAlert,
  ShieldCheck,
  Slash,
  X,
  XCircle,
} from "lucide-react";
import "./approval-card.css";
import {
  buildResolvePayload,
  categoryLabel,
  formatApprovalReceipt,
  formatCountdown,
  remainingSeconds,
  type ApprovalDecisionScope,
  type ApprovalItem,
} from "../lib/approval-types";

export function ApprovalCard({
  item,
  compact = false,
  onResolve,
}: {
  item: ApprovalItem;
  compact?: boolean;
  onResolve: (
    approvalId: string,
    payload: { decision: ApprovalDecisionScope; reason: string },
  ) => Promise<void>;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [submitting, setSubmitting] = useState<ApprovalDecisionScope | null>(null);
  const [denyOpen, setDenyOpen] = useState(false);
  const [denyReason, setDenyReason] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState("");

  const isPending = item.status === "pending";

  useEffect(() => {
    if (!isPending) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [isPending, item.expires_at]);

  if (!isPending) {
    const receipt = formatApprovalReceipt(item);
    return (
      <div
        className={"ac-receipt " + receipt.icon}
        role="status"
        aria-label={`${receipt.label}：${receipt.detail}`}
      >
        {receipt.icon === "approved" ? (
          <CheckCircle2 aria-hidden="true" />
        ) : receipt.icon === "denied" ? (
          <XCircle aria-hidden="true" />
        ) : receipt.icon === "expired" ? (
          <Clock3 aria-hidden="true" />
        ) : (
          <Slash aria-hidden="true" />
        )}
        <span className="ac-receipt-label">{receipt.label}</span>
        <span className="ac-receipt-detail" title={receipt.detail}>
          · {receipt.detail}
        </span>
      </div>
    );
  }

  const secLeft = remainingSeconds(item.expires_at, nowMs);
  const countdown = formatCountdown(item.expires_at, nowMs);
  const previewText = (item.command_preview || "").trim();
  const isLongPreview = previewText.length > 220 || previewText.split("\n").length > 4;
  const scope = item.impact_scope || {};
  const paths = Array.isArray(scope.paths) ? scope.paths.filter(Boolean) : [];

  async function handleAction(decision: ApprovalDecisionScope, reason = "") {
    if (submitting) return;
    setError("");
    setSubmitting(decision);
    try {
      await onResolve(item.id, buildResolvePayload(decision, reason));
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交确认失败，请重试");
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <section
      className={"ac-card" + (compact ? " compact" : "")}
      data-neko-protected="approval-card"
      aria-label="高危操作安全确认"
    >
      <div className="ac-head">
        <div className="ac-badges">
          <span className="ac-level-badge">
            <ShieldAlert aria-hidden="true" />
            {item.risk_level} · 高危确认
          </span>
          <span className="ac-cat-badge">{categoryLabel(item.category)}</span>
          {item.scope_type === "subtask" && item.subtask_id && (
            <span className="ac-cat-badge">子任务 #{item.subtask_id}</span>
          )}
        </div>
        <span className={"ac-timer" + (secLeft <= 30 ? " urgent" : "")}>
          <Clock3 aria-hidden="true" />
          剩余 {countdown}
        </span>
      </div>

      <p className="ac-summary">{item.action_summary}</p>

      {previewText && (
        <div className="ac-preview-wrap">
          <pre className={"ac-preview" + (expanded ? " expanded" : "")}>
            <code>{previewText}</code>
          </pre>
          {isLongPreview && (
            <button
              type="button"
              className="ac-expand-btn"
              onClick={() => setExpanded((v) => !v)}
            >
              {expanded ? "收起命令预览" : "展开完整预览"}
            </button>
          )}
        </div>
      )}

      <div className="ac-scope-row">
        <span className={"ac-scope-chip" + (scope.reversible === false ? " warn" : "")}>
          可回滚：{scope.reversible === false ? "否" : "是"}
        </span>
        <span className="ac-scope-chip">工具：{item.tool_name}</span>
        {item.adapter && <span className="ac-scope-chip">执行器：{item.adapter}</span>}
        {paths.slice(0, 2).map((p) => (
          <span key={p} className="ac-scope-chip" title={p}>
            路径：{p}
          </span>
        ))}
      </div>

      {item.suggested_rule?.label && (
        <p className="ac-rule-hint">
          可沉淀收敛规则：{item.suggested_rule.label}
        </p>
      )}

      <div className="ac-actions">
        <button
          type="button"
          className="ac-btn primary"
          disabled={Boolean(submitting)}
          onClick={() => void handleAction("once")}
        >
          <Check aria-hidden="true" />
          {submitting === "once" ? "提交中…" : "批准一次"}
        </button>
        <button
          type="button"
          className="ac-btn"
          disabled={Boolean(submitting)}
          onClick={() => void handleAction("session")}
        >
          <ShieldCheck aria-hidden="true" />
          {submitting === "session" ? "提交中…" : "本会话放行"}
        </button>
        {item.suggested_rule && (
          <button
            type="button"
            className="ac-btn"
            disabled={Boolean(submitting)}
            onClick={() => void handleAction("rule")}
          >
            <BookmarkPlus aria-hidden="true" />
            {submitting === "rule" ? "保存中…" : "记住规则"}
          </button>
        )}
        <button
          type="button"
          className="ac-btn danger"
          disabled={Boolean(submitting)}
          onClick={() => {
            if (!denyOpen) {
              setDenyOpen(true);
            } else {
              void handleAction("deny", denyReason);
            }
          }}
        >
          <X aria-hidden="true" />
          拒绝
        </button>
      </div>

      {denyOpen && (
        <div className="ac-deny-box">
          <input
            type="text"
            className="ac-deny-input"
            maxLength={300}
            disabled={Boolean(submitting)}
            placeholder="可选：告诉助手拒绝原因（如：先只做 dry-run 不要真删）"
            value={denyReason}
            onChange={(e) => setDenyReason(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void handleAction("deny", denyReason);
              }
            }}
          />
          <div className="ac-deny-actions">
            <button
              type="button"
              className="ac-btn"
              disabled={Boolean(submitting)}
              onClick={() => {
                setDenyOpen(false);
                setDenyReason("");
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="ac-btn danger"
              disabled={Boolean(submitting)}
              onClick={() => void handleAction("deny", denyReason)}
            >
              {submitting === "deny" ? "拒绝中…" : "确认拒绝"}
            </button>
          </div>
        </div>
      )}

      {error && <p className="ac-error">{error}</p>}
    </section>
  );
}
