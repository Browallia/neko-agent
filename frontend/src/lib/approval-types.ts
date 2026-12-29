import { tr } from "../i18n/index.ts";
export type ApprovalDecisionScope = "once" | "session" | "rule" | "deny";
export type ApprovalStatus =
  | "pending"
  | "approved"
  | "denied"
  | "expired"
  | "cancelled";

export type SuggestedRule = {
  kind: string;
  pattern: string;
  category?: string;
  label?: string;
  match_key?: string;
};

export type ApprovalImpactScope = {
  session_title?: string;
  paths?: string[];
  hosts?: string[];
  reversible?: boolean;
  adapter?: string;
};

export type ApprovalItem = {
  id: string;
  version?: number;
  scope_type: "main_chat" | "subtask";
  message_id?: number | null;
  subtask_id?: number | null;
  subtask_attempt?: number | null;
  adapter: string;
  risk_level: "L1" | "L2" | "L3";
  category: string;
  tool_name: string;
  action_summary: string;
  command_preview?: string | null;
  impact_scope?: ApprovalImpactScope | null;
  rule_id: string;
  fingerprint: string;
  session_key: string;
  suggested_rule?: SuggestedRule | null;
  status: ApprovalStatus;
  decision_scope?: ApprovalDecisionScope | null;
  decision_reason?: string | null;
  created_at: string;
  expires_at: string;
  resolved_at?: string | null;
  consumed_at?: string | null;
};

const CATEGORY_LABELS: Record<string, string> = {
  get tool_action() { return tr("调用工具"); },
  get destructive_delete() { return tr("毁灭性删除"); },
  get prod_deploy() { return tr("强推 / 发布"); },
  get credential() { return tr("敏感凭证"); },
  get out_of_workspace() { return tr("越界写入"); },
  get system_modify() { return tr("系统配置修改"); },
  get outbound() { return tr("对外发送或修改外部数据"); },
  get space_delete() { return tr("删除空间"); },
  get schedule_change() { return tr("定时任务变更"); },
  get policy_change() { return tr("安全策略保护"); },
  get secret_access() { return tr("核心私钥保护"); },
};

export function categoryLabel(category?: string | null): string {
  return category && Object.hasOwn(CATEGORY_LABELS, category) ? CATEGORY_LABELS[category] : tr("需要确认");
}

export function approvalSource(item: ApprovalItem): string {
  if (item.subtask_id) return tr("子任务 #{0}", item.subtask_id);
  if (item.adapter === "project" || item.session_key?.startsWith("lead:")) {
    const title = item.impact_scope?.session_title;
    return title ? tr("项目会话 · {0}", title) : tr("项目会话");
  }
  return item.scope_type === "subtask" ? tr("子任务") : tr("主会话");
}

export function remainingSeconds(expiresAt?: string | null, nowMs = Date.now()): number {
  if (!expiresAt) return 0;
  const target = Date.parse(expiresAt);
  if (Number.isNaN(target)) return 0;
  return Math.max(0, Math.ceil((target - nowMs) / 1000));
}

export function formatCountdown(expiresAt?: string | null, nowMs = Date.now()): string {
  const sec = remainingSeconds(expiresAt, nowMs);
  if (sec <= 0) return tr("已超时");
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function formatApprovalReceipt(item: ApprovalItem): {
  icon: "approved" | "denied" | "expired" | "cancelled";
  label: string;
  detail: string;
} {
  const target = item.action_summary || categoryLabel(item.category);
  if (item.status === "approved") {
    const scopeLabel =
      item.decision_scope === "rule"
        ? tr("已记住规则")
        : item.decision_scope === "session"
          ? tr("本会话放行")
          : tr("已批准一次");
    return { icon: "approved", label: scopeLabel, detail: target };
  }
  if (item.status === "denied") {
    const detail = item.decision_reason
      ? tr("{0} · 原因：{1}", target, item.decision_reason)
      : target;
    return { icon: "denied", label: tr("已拒绝"), detail };
  }
  if (item.status === "expired") {
    return { icon: "expired", label: tr("已超时自动拒绝"), detail: target };
  }
  return { icon: "cancelled", label: tr("已取消"), detail: target };
}

export function upsertApproval(list: ApprovalItem[], item: ApprovalItem): ApprovalItem[] {
  const idx = list.findIndex((x) => x.id === item.id);
  if (idx === -1) {
    return [item, ...list];
  }
  if ((list[idx].version ?? 1) > (item.version ?? 1)) return list;
  const next = list.slice();
  next[idx] = { ...next[idx], ...item };
  return next;
}

export function buildResolvePayload(
  decision: ApprovalDecisionScope,
  reason?: string,
): { decision: ApprovalDecisionScope; reason: string } {
  return {
    decision,
    reason: (reason || "").trim().slice(0, 500),
  };
}
