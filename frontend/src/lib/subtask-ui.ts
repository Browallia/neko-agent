import { metric } from "../i18n/format.ts";
import { tr } from "../i18n/index.ts";
export const statusLabels = {
  get queued() { return tr("排队中"); },
  get running() { return tr("处理中"); },
  get waiting_approval() { return tr("待确认"); },
  get paused_budget() { return tr("已达到 Token 消耗保护上限"); },
  get done() { return tr("已完成"); },
  get failed() { return tr("未完成"); },
  get cancelled() { return tr("已停止"); },
} as const;

export type StepKind =
  | "thinking"
  | "command"
  | "file_read"
  | "file_edit"
  | "search"
  | "mcp"
  | "web"
  | "plan"
  | "approval"
  | "message";

export type SubtaskStep = {
  attempt: number;
  created_at: string;
  updated_at?: string | null;
  status: "queued" | "running" | "waiting_approval" | "paused_budget" | "done" | "failed" | "cancelled" | null;
  step_status?: "running" | "done" | "failed" | null;
  detail: string | null;
  item_id?: string | null;
  kind?: StepKind | string | null;
  title?: string | null;
  summary?: string | null;
  output_preview?: string | null;
  duration_ms?: number | null;
  event_type?: "lifecycle" | "step";
  seq?: number;
};

export type SubtaskMessage = {
  id: number;
  subtask_id: number;
  turn_seq: number;
  role: "user" | "assistant" | "system";
  source: "main_chat" | "drawer" | "auto";
  mode: "queue" | "steer";
  content: string;
  status: "pending" | "processing" | "done" | "failed";
  created_at: string;
  completed_at?: string | null;
  optimistic?: boolean;
};

export type SubtaskStats = {
  step_counts: {
    total: number;
    command: number;
    file: number;
    file_read: number;
    file_edit: number;
    search: number;
    mcp: number;
    thinking: number;
    failed: number;
  };
  files_touched: string[];
  files_count: number;
  elapsed_ms: number | null;
  tokens: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_input_tokens: number | null;
  num_turns: number;
};

export function formatTokensCompact(tokens?: number | null): string {
  if (!tokens || tokens <= 0) return "";
  return `${metric(tokens)} tok`;
}

export function formatElapsedMs(ms?: number | null): string {
  if (ms == null || ms < 0) return "";
  if (ms < 1000) return tr("<1 秒");
  const sec = Math.floor(ms / 1000);
  if (sec < 60) return tr("{0} 秒", sec);
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  return rem > 0 ? tr("{0} 分 {1} 秒", min, rem) : tr("{0} 分", min);
}

export function formatStepDuration(ms?: number | null): string {
  if (ms == null || ms < 0) return "";
  if (ms < 1000) return `${ms}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const min = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${min}m${rem}s`;
}

export function formatCacheHitRate(
  inputTokens?: number | null,
  cachedTokens?: number | null,
): string | null {
  if (!inputTokens || inputTokens <= 0 || !cachedTokens || cachedTokens <= 0) {
    return null;
  }
  const pct = Math.min(100, Math.round((cachedTokens / inputTokens) * 100));
  return `${pct}%`;
}

export function buildCardStatsText(task: {
  step_count?: number | null;
  files_count?: number | null;
  tokens?: number | null;
}): string {
  const parts: string[] = [];
  if (task.step_count && task.step_count > 0) {
    parts.push(tr("{0} 步", task.step_count));
  }
  if (task.files_count && task.files_count > 0) {
    parts.push(tr("{0} 文件", task.files_count));
  }
  const tok = formatTokensCompact(task.tokens);
  if (tok) {
    parts.push(tok);
  }
  return parts.join(" · ");
}

export type SubtaskWorkspace = {
  repo: string;
  path: string;
  branch: string;
  base_ref?: string | null;
  base_sha: string;
  head_sha?: string;
  changed_file_count?: number;
  changed_files?: string[];
  dirty?: boolean;
};

export function workspaceSummary({ changed_file_count, changed_files, dirty, head_sha }: SubtaskWorkspace): string {
  const count = changed_file_count ?? changed_files?.length;
  if (count) return tr("变更 {0} 个文件", count);
  if (dirty) return tr("有未提交修改");
  if (changed_files) return tr("无文件变更");
  return head_sha || dirty === false ? tr("暂无文件清单") : tr("暂无快照");
}

export type SubtaskModelFallback = {
  from_model: string;
  to_model: string;
  from_attempt: number;
  to_attempt: number;
  trigger: "automatic" | "manual";
};

export function formatModelFallback(fallback?: SubtaskModelFallback | null): string {
  if (!fallback) return "";
  const label = fallback.trigger === "automatic" ? tr("失败后按记忆规则自动接力") : tr("重试时按记忆规则接力");
  return `${label} · ${fallback.from_model} → ${fallback.to_model}`;
}

export function stepKindMeta(kind?: string | null): { label: string; symbol: string } {
  switch (kind) {
    case "command":
      return { label: tr("命令"), symbol: "▶" };
    case "file_edit":
      return { label: tr("编辑"), symbol: "✎" };
    case "file_read":
      return { label: tr("读取"), symbol: "📖" };
    case "search":
      return { label: tr("检索"), symbol: "⌕" };
    case "web":
      return { label: tr("联网"), symbol: "🌐" };
    case "mcp":
      return { label: "MCP", symbol: "⚙" };
    case "thinking":
      return { label: tr("思考"), symbol: "💭" };
    case "plan":
      return { label: tr("计划"), symbol: "☑" };
    case "approval":
      return { label: tr("确认"), symbol: "🛡" };
    case "model_fallback":
      return { label: tr("模型接力"), symbol: "⇄" };
    default:
      return { label: tr("步骤"), symbol: "·" };
  }
}

export function isStepDefaultExpanded(step: SubtaskStep): boolean {
  return step.step_status === "failed" && Boolean(step.output_preview);
}

/**
 * Defensively merge execution steps by (attempt, item_id) so duplicate start/complete
 * frames never double-render, preserving chronological sequence.
 */
export function mergeExecutionSteps(steps: SubtaskStep[]): SubtaskStep[] {
  const result: SubtaskStep[] = [];
  const byKey = new Map<string, number>();

  for (const step of steps) {
    if (step.status || step.event_type === "lifecycle") {
      result.push(step);
      continue;
    }
    const itemId = (step.item_id || "").trim();
    if (!itemId) {
      result.push(step);
      continue;
    }
    const key = `${step.attempt}:${itemId}`;
    const existingIdx = byKey.get(key);
    if (existingIdx === undefined) {
      byKey.set(key, result.length);
      result.push(step);
    } else {
      const prev = result[existingIdx];
      result[existingIdx] = {
        ...prev,
        ...step,
        created_at: prev.created_at,
        title: step.title || prev.title,
        summary: step.summary || prev.summary,
        output_preview: step.output_preview ?? prev.output_preview,
        duration_ms: step.duration_ms ?? prev.duration_ms,
        step_status: step.step_status ?? prev.step_status,
      };
    }
  }
  return result;
}

export function buildDrawerMessagePayload(
  content: string,
  mode: "queue" | "steer",
  isActive: boolean,
): { content: string; mode: "queue" | "steer" } | null {
  const clean = content.trim();
  if (!clean) return null;
  return {
    content: clean.slice(0, 4000),
    mode: isActive ? mode : "queue",
  };
}

export function createOptimisticMessage(
  subtaskId: number,
  content: string,
  mode: "queue" | "steer",
  nextSeq: number,
): SubtaskMessage {
  return {
    id: -Date.now(),
    subtask_id: subtaskId,
    turn_seq: nextSeq,
    role: "user",
    source: "drawer",
    mode,
    content: content.trim(),
    status: "pending",
    created_at: new Date().toISOString(),
    completed_at: null,
    optimistic: true,
  };
}

export function mergeThreadMessages(
  serverMessages: SubtaskMessage[],
  optimisticMessages: SubtaskMessage[],
): SubtaskMessage[] {
  if (!optimisticMessages.length) return serverMessages;
  const serverUserContents = new Set(
    serverMessages
      .filter((m) => m.role === "user")
      .map((m) => `${m.mode}:${m.content.trim()}`),
  );
  const remaining = optimisticMessages.filter(
    (opt) => !serverUserContents.has(`${opt.mode}:${opt.content.trim()}`),
  );
  return [...serverMessages, ...remaining];
}

export function buildReportEndpoint(id: number, filename?: string | null, endpoint?: string): string {
  if (endpoint) return endpoint;
  if (filename && filename.trim()) {
    return `subtasks/${id}/report?file=${encodeURIComponent(filename.trim())}`;
  }
  return `subtasks/${id}/report`;
}

export function safeSnapshot(value?: string | null): string {
  if (!value) return "";
  if (/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i.test(value)) return tr("[已隐藏]");
  return value
    .split("\n")
    .map((line) => {
      let out = line.replace(/\bneko_dev_[A-Za-z0-9_-]{24,}/g, tr("[已隐藏]"));
      out = out.replace(
        /\b((?:proxy-)?authorization\s*[:=][ \t]*bearer[ \t]+)(?!(?:token|access[-_]token|bearer[-_]token|your[-_]token|placeholder)\b)[A-Za-z0-9._~+/=-]+/gi,
        tr("$1[已隐藏]"),
      );
      out = out.replace(
        /\b(bearer)[ \t]+(?!(?:token|access[-_]token|bearer[-_]token|your[-_]token|placeholder)\b)(?:[A-Za-z0-9._~+/=-]{32,}|(?=[A-Za-z0-9._~+/=-]*[a-z])(?=[A-Za-z0-9._~+/=-]*[A-Z])[A-Za-z0-9._~+/=-]{20,}|(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{12,})/gi,
        tr("$1 [已隐藏]"),
      );
      out = out.replace(
        /\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token)(\s*[:=]\s*)(?!bearer\b)([^\s"',;}{)]+)/gi,
        tr("$1$2[已隐藏]"),
      );
      out = out.replace(
        /\b([A-Za-z0-9_.-]*(?:token|secret|password|passwd|passphrase|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?code|device[_-]?code|verification[_-]?code)|验证码|授权码|设备码|密码|口令)(['"]?\s*(?:[:=：]|是|为)\s*)(['"]?)(?!\[已隐藏\])([^\s'",;&|}\])]+)\3/gi,
        tr("$1$2[已隐藏]"),
      );
      out = out.replace(
        /\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b/g,
        tr("[已隐藏]"),
      );
      out = out.replace(
        /\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g,
        tr("[已隐藏]"),
      );
      out = out.replace(
        /(?:\/(?:home|Users)\/[^\s'"`,;)}\])）》，。；：/]+(\/[^\s'"`,;)}\])）》，。；：]*)?|[A-Za-z]:[\\/]Users[\\/][^\s'"`,;)}\])）》，。；：\\/]+([\\/][^\s'"`,;)}\])）》，。；：]*)?)/g,
        (_m, posixRest?: string, winRest?: string) => `~${posixRest || winRest || ""}`,
      );
      out = out.replace(/\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b/g, tr("[已隐藏]"));
      out = out.replace(/(?<!\d)1[3-9]\d{9}(?!\d)/g, tr("[已隐藏]"));
      if (/^(?:(?:proxy-)?authorization\s*[:=]\s*)?(?:bearer|basic)\s+\[已隐藏\]$/i.test(out.trim())) {
        return tr("[已隐藏]");
      }
      return out;
    })
    .join("\n");
}
