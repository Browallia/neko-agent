import { tr } from "../i18n/index.ts";
import { useEffect, useId, useState } from "react";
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
  inbox = false,
  onResolve,
}: {
  item: ApprovalItem;
  compact?: boolean;
  inbox?: boolean;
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
  const ruleHintId = useId();
  const native = item.tool_name === "native_command";
  const onceOnly = native || item.risk_level !== "L1";
  const ruleLabel = onceOnly ? undefined : item.suggested_rule?.label;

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
        aria-label={tr("{0}：{1}", receipt.label, receipt.detail)}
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
  const showReversible = !native && typeof scope.reversible === "boolean";
  const paths = Array.isArray(scope.paths) ? scope.paths.filter(Boolean) : [];

  async function handleAction(decision: ApprovalDecisionScope, reason = "") {
    if (submitting || secLeft <= 0) return;
    setError("");
    setSubmitting(decision);
    try {
      await onResolve(item.id, buildResolvePayload(decision, reason));
    } catch (err) {
      setError(tr("提交确认失败，请重试"));
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <section
      className={"ac-card" + (compact ? " compact" : "")}
      data-neko-protected="approval-card"
      aria-label={tr("操作确认")}
    >
      <div className="ac-head">
        <div className="ac-badges">
          <span className="ac-level-badge">
            <ShieldAlert aria-hidden="true" />
            {inbox && (item.risk_level === "L2" || item.risk_level === "L3") ? tr("高危操作确认") : item.risk_level === "L3" ? tr("高风险确认") : tr("需要确认")}
          </span>
          <span className="ac-cat-badge">{tr("操作：")}{native ? tr("沙箱外执行命令") : categoryLabel(item.category)}</span>
          {item.scope_type === "subtask" && item.subtask_id && (
            <span className="ac-cat-badge">{tr("子任务 #")}{item.subtask_id}</span>
          )}
        </div>
        <span className={"ac-timer" + (secLeft <= 30 ? " urgent" : "")}>
          <Clock3 aria-hidden="true" />
          {tr("剩余")} {countdown}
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
              {expanded ? tr("收起命令预览") : tr("展开完整预览")}
            </button>
          )}
        </div>
      )}

      {(showReversible || paths.length > 0) && <div className="ac-scope-row">
        {showReversible && <span className={"ac-scope-chip" + (scope.reversible === false ? " warn" : "")}>
          {tr("可撤销：")}{scope.reversible === false ? tr("否") : tr("是")}
        </span>}
        {paths.slice(0, 2).map((p) => (
          <span key={p} className="ac-scope-chip" title={p}>
            {tr("路径：")}{p}
          </span>
        ))}
      </div>}

      {ruleLabel && (
        <p className="ac-rule-hint" id={ruleHintId}>
          {tr("记住后将直接放行：")}{ruleLabel}
        </p>
      )}

      <div className="ac-actions">
        <button
          type="button"
          className="ac-btn primary"
          disabled={Boolean(submitting) || secLeft <= 0}
          onClick={() => void handleAction("once")}
        >
          <Check aria-hidden="true" />
          {submitting === "once" ? tr("提交中…") : tr("批准一次")}
        </button>
        {!onceOnly && (
          <button
            type="button"
            className="ac-btn"
            disabled={Boolean(submitting) || secLeft <= 0}
            onClick={() => void handleAction("session")}
          >
            <ShieldCheck aria-hidden="true" />
            {submitting === "session" ? tr("提交中…") : tr("本会话放行")}
          </button>
        )}
        {!onceOnly && item.suggested_rule && (
          <button
            type="button"
            className="ac-btn"
            disabled={Boolean(submitting) || secLeft <= 0}
            aria-describedby={ruleLabel ? ruleHintId : undefined}
            onClick={() => void handleAction("rule")}
          >
            <BookmarkPlus aria-hidden="true" />
            {submitting === "rule" ? tr("保存中…") : tr("以后同类操作不再询问")}
          </button>
        )}
        <button
          type="button"
          className="ac-btn danger"
          disabled={Boolean(submitting) || secLeft <= 0}
          onClick={() => {
            if (!denyOpen) {
              setDenyOpen(true);
            } else {
              void handleAction("deny", denyReason);
            }
          }}
        >
          <X aria-hidden="true" />
          {tr("拒绝")}
        </button>
      </div>

      {denyOpen && (
        <div className="ac-deny-box">
          <input
            type="text"
            className="ac-deny-input"
            maxLength={300}
            disabled={Boolean(submitting) || secLeft <= 0}
            placeholder={tr("可选：告诉 Neko 为什么拒绝（如：先只预览，不要真的删除）")}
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
              disabled={Boolean(submitting) || secLeft <= 0}
              onClick={() => {
                setDenyOpen(false);
                setDenyReason("");
              }}
            >
              {tr("取消")}
            </button>
            <button
              type="button"
              className="ac-btn danger"
              disabled={Boolean(submitting) || secLeft <= 0}
              onClick={() => void handleAction("deny", denyReason)}
            >
              {submitting === "deny" ? tr("拒绝中…") : tr("确认拒绝")}
            </button>
          </div>
        </div>
      )}

      {error && <p className="ac-error">{error}</p>}
    </section>
  );
}
