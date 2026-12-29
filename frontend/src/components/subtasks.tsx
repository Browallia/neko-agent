import { readingSize } from "../i18n/format.ts";
import { tr, getLocale } from "../i18n/index.ts";
import { createPortal } from "react-dom";
import "./execution.css";
import { PreviousConclusion, ResumeLink, type TaskLineage } from "./task-lineage";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { effortLabel, type ProviderEfforts } from "./codex-effort";
import type { SubscribeEvents } from "../hooks/use-events";
import type { BlockerKind, CallbackMeta, CallbackStatus, Turn } from "../lib/chat-types";
import { agentAuthHeaders, readAgentToken, throwIfAgentAuthFailed } from "../lib/agent-token";
import { boardStatusLabels } from "../lib/subtask-board";
import { groupMessageSubtasks } from "../lib/subtask-dependencies.ts";
import {
  buildCardStatsText,
  buildDrawerMessagePayload,
  buildReportEndpoint,
  safeSnapshot,
  createOptimisticMessage,
  formatCacheHitRate,
  formatElapsedMs,
  formatModelFallback,
  formatStepDuration,
  formatTokensCompact,
  isStepDefaultExpanded,
  mergeExecutionSteps,
  mergeThreadMessages,
  stepKindMeta,
  statusLabels,
  workspaceSummary,
  type SubtaskMessage,
  type SubtaskModelFallback,
  type SubtaskStats,
  type SubtaskStep,
  type SubtaskWorkspace,
} from "../lib/subtask-ui";
import { Fragment, type ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Clock3,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  FileText,
  Pause,
  Play,
  RotateCcw,
  ArrowUp,
  Workflow,
  Slash,
  Square,
} from "lucide-react";
import { ModelBrand } from "./model-brand";
import { formatModelDisplay, type CodexChannels } from "../lib/model-meta";
import { Markdown } from "./markdown";
import { ApprovalCard } from "./approval-card";
import type { ApprovalDecisionScope, ApprovalItem } from "../lib/approval-types";

export { statusLabels };

export const runnerLabels: Record<string, string> = {
  get auto() { return tr("智能自动"); },
  agy: "AGY",
  codex: "Codex",
  claude: "Claude",
  dsh: "DSH",
  deepseek: "DeepSeek",
  ollama: "Ollama",
  get local() { return tr("本地规则"); },
};

export function formatRunnerName(provider: string, model?: string | null): string {
  const base = runnerLabels[provider] || provider;
  const cleanModel = (model || "").trim();
  if (!cleanModel || cleanModel === "default") {
    return base;
  }
  const fmt = formatModelDisplay(provider, cleanModel);
  if (fmt.raw === "default") {
    return base;
  }
  return `${base} · ${fmt.channel ? fmt.channel + " · " : ""}${fmt.title}${fmt.tier ? " " + fmt.tier : ""}`;
}

export function humanizeProgress(progress?: string | null): string {
  const raw = (progress || "").trim();
  if (!raw) return tr("执行分析中…");
  if (/执行步骤\s*[:：]\s*tool|step_update|tool_call|tool_use/i.test(raw)) {
    return tr("调用工具…");
  }
  if (/执行步骤\s*[:：]\s*(thinking|thought|reasoning)/i.test(raw)) {
    return tr("深度推理中…");
  }
  if (/正在启动\s*(agy|codex)\s*cli/i.test(raw)) {
    return tr("准备执行环境…");
  }
  if (/(agy|codex)\s*会话已(就绪|启动)/i.test(raw)) {
    return tr("检索上下文…");
  }
  if (/^(正在生成回复|codex 输出)[:：]/i.test(raw)) {
    return tr("生成分析结果…");
  }
  return raw;
}

export type Subtask = TaskLineage & {
  quota_fallback_from?: string;
  model_fallback?: SubtaskModelFallback;
  id: number;
  message_id: number | null;
  owner?: string;
  execution_status?: keyof typeof statusLabels;
  delivery_status?: string;
  source_message_id?: number | null;
  depends_on?: number[] | null;
  depends_on_json?: string | null;
  dependency_mode?: string | null;
  anchor_message_id?: number | null;
  turn?: Turn;
  origin_turn?: Turn;
  result_turn?: Turn;
  title: string;
  prompt: string;
  target_provider: string;
  target_model: string;
  target_effort?: string;
  status: keyof typeof statusLabels;
  result: string | null;
  report_path?: string | null;
  delivery_report_path?: string | null;
  report_chars?: number | null;
  error: string | null;
  attempt: number;
  tokens: number;
  estimated: number;
  created_at: string;
  started_at?: string | null;
  finished_at: string | null;
  delivery_mode?: string;
  workdir?: string | null;
  workspace?: SubtaskWorkspace;
  progress?: string | null;
  runner_meta?: string | null;
  result_message_id?: number | null;
  step_count?: number;
  files_count?: number;
};

export function pending(task: Subtask) {
  return task.status === "queued" || task.status === "running" || task.status === "waiting_approval";
}

type Report = {
  id: number;
  title: string;
  filename: string;
  path: string;
  content: string;
  chars: number;
};

export function ReportChip({ id, filename, chars, json, endpoint, fallbackTitle, compact, footer }: {
  id: number;
  filename?: string | null;
  chars?: number | null;
  json: (path: string) => Promise<any>;
  endpoint?: string;
  fallbackTitle?: string;
  compact?: boolean;
  footer?: boolean;
}) {
  const [open, setOpen] = useState(false);
  if (!filename) return null;
  const reportEndpoint = buildReportEndpoint(id, filename, endpoint);
  const size = chars == null ? "" : readingSize(chars, !!footer);
  const charsPerMinute = 3000;
  const minutes = footer && chars != null && chars > 0 ? Math.max(1, Math.round(chars / charsPerMinute)) : null;
  const className = footer ? "subtask-report-footer" : compact ? "board-report-action" : "subtask-report-chip";
  return <>
    <button type="button" className={className} aria-haspopup="dialog" title={filename} onClick={() => setOpen(true)}>
      <FileText aria-hidden="true" />
      <span>{tr("阅读完整报告")}</span>
      {!compact && size && <small>· {size}{minutes && tr(" · {0} 分钟阅读", minutes)}</small>}
      {footer && <ArrowRight className="subtask-report-arrow" aria-hidden="true" />}
    </button>
    {open && createPortal(
      <ReportViewer endpoint={reportEndpoint} fallbackTitle={fallbackTitle} json={json} close={() => setOpen(false)} />,
      document.body,
    )}
  </>;
}

const callbackLabels: Record<CallbackStatus, string> = {
  get done() { return tr("已完成"); },
  get partial() { return tr("部分完成"); },
  get failed() { return tr("未完成"); },
  get blocked() { return tr("受阻"); },
  get waiting_auth() { return tr("等待授权"); },
};

function deliveryWarning(task: Subtask) {
  if (task.status !== "done" && task.status !== "failed") return;
  const outcome = task.delivery_status;
  if (outcome === "blocked" || outcome === "partial" || outcome === "waiting_auth" || outcome === "failed") {
    return callbackLabels[outcome];
  }
}

const blockerLabels: Record<BlockerKind, string> = {
  none: "",
  get code() { return tr("代码可修"); },
  get human_gate() { return tr("需人工确认"); },
  get env_sandbox() { return tr("环境受限"); },
};

const continuationPrefix = /^【自动续跑 #(\d+)】/;

export function isContinuationTurn(turn: Pick<Turn, "content" | "continuation_meta">) {
  return Boolean(turn.continuation_meta) || continuationPrefix.test(turn.content.trimStart());
}

export function ContinuationBanner({ turn }: { turn: Pick<Turn, "content" | "continuation_meta"> }) {
  const content = turn.content.trimStart();
  const prefix = continuationPrefix.exec(content);
  const meta = turn.continuation_meta;
  const instruction = content.slice(prefix?.[0].length ?? 0).trim();
  const id = meta?.plan_id ?? prefix?.[1];
  const tasks = meta?.subtasks ?? [];
  const status = meta?.halt_reason ? tr("已自动暂停")
    : meta?.status === "failed" ? tr("未完成") : meta?.status === "cancelled" ? tr("已停止") : "";
  const linked = tasks.slice(0, 2).map(task => tr("#{0}（{1}）", task.id, callbackLabels[task.callback_status])).join(tr("、"));
  const label = [
    meta?.event_summary ? tr("已收到关注的动态") : id === undefined ? tr("自动续跑") : tr("自动续跑 #{0}", id), status,
    linked && `${linked}${tasks.length > 2 ? tr(" 等 {0} 项", tasks.length) : ""}`,
  ].filter(Boolean).join(" · ");
  const caption = <><RotateCcw aria-hidden="true" /><span>{label}</span></>;
  return instruction ? <details className="continuation-banner">
    <summary>{caption}<ChevronDown aria-hidden="true" /></summary>
    {meta?.event_summary && <div className="continuation-instruction">{tr("收到的动态 · {0}", meta.event_summary)}</div>}
    <div className="continuation-instruction">{meta?.event_summary ? tr("此前安排 · {0}", instruction) : instruction}</div>
  </details> : <div className="continuation-banner"><div>{caption}</div></div>;
}

export function CallbackBanner({ status, meta, quotedText }: {
  status?: CallbackStatus;
  meta?: CallbackMeta;
  quotedText?: string | null;
}) {
  const prefix = quotedText?.split(" · ", 1)[0] || "";
  const state = status ?? (
    /^(等待授权|Awaiting authorization)/i.test(prefix) ? "waiting_auth"
      : /部分完成|partially completed/i.test(prefix) ? "partial"
        : /受阻|Task blocked/i.test(prefix) ? "blocked"
          : /未完成|失败|Task failed/i.test(prefix) ? "failed" : "done"
  );
  const Icon = state === "done" ? CheckCircle2 : state === "waiting_auth" ? Clock3 : AlertCircle;
  const blocker = meta?.blocker_kind && blockerLabels[meta.blocker_kind];
  const label = [callbackLabels[state], blocker, meta?.pending_wrapup && tr("待收尾"), meta?.title].filter(Boolean).join(" · ");
  return <div className={`callback-banner ${state}`}>
    <Icon aria-hidden="true" />
    <span>{label}</span>
  </div>;
}

export function CallbackDelivery({ meta, reportPath, reportChars, executionLabel, ...drawerProps }:
  ExecutionDrawerProps & { meta?: CallbackMeta; reportPath?: string | null; reportChars?: number | null; executionLabel?: string }
) {
  const [open, setOpen] = useState(false);
  const artifacts = meta?.artifacts ?? [];
  const verified = meta?.verified ?? [];
  const count = meta?.artifact_count ?? artifacts.length;
  const summary = [
    meta?.executor && formatRunnerName(meta.executor),
    formatElapsedMs(meta?.elapsed_ms),
    count > 0 && tr("{0} 项产物", count),
    meta?.verification_summary,
  ].filter(Boolean).join(" · ");
  return <div className="callback-delivery">
    {summary && <details className="callback-details">
      <summary aria-label={tr("执行与交付明细 · {0}", summary)}>
        <span>{summary}</span><ChevronDown aria-hidden="true" />
      </summary>
      <div className="callback-details-body">
        {artifacts.length > 0 && <>
          <strong>{tr("产物")}</strong>
          <ul>{artifacts.map((item, index) => <li key={index}>{item}</li>)}</ul>
          {artifacts.length < count && <small>{tr("展示前")} {artifacts.length} {tr("项产物")}</small>}
        </>}
        {verified.length > 0 && <>
          <strong>{tr("验证")}</strong>
          <ul>{verified.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </>}
        {!artifacts.length && !verified.length && <span>{tr("无产物或验证记录")}</span>}
      </div>
    </details>}
    <button type="button" className="callback-execution" onClick={() => setOpen(true)}>
      {executionLabel ?? tr("查看执行步骤")} <ArrowUpRight aria-hidden="true" />
    </button>
    <ReportChip id={drawerProps.id} filename={reportPath} chars={reportChars}
      fallbackTitle={tr("后台任务完整报告")} json={drawerProps.json} />
    {open && createPortal(
      <ExecutionDrawer {...drawerProps} close={() => setOpen(false)} />,
      document.body,
    )}
  </div>;
}

function ReportViewer({ endpoint, fallbackTitle, json, close }: {
  endpoint: string;
  fallbackTitle?: string;
  json: (path: string) => Promise<Report>;
  close: () => void;
}) {
  const titleId = useId();
  const read = useRef(json);
  read.current = json;
  const [report, setReport] = useState<Report>();
  const [error, setError] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let closed = false;
    read.current(endpoint)
      .then((data) => { if (!closed) setReport(data); })
      .catch(() => { if (!closed) setError(true); });
    return () => { closed = true; };
  }, [endpoint]);

  function download() {
    if (!report) return;
    const blob = new Blob([report.content], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = report.filename;
    link.click();
    URL.revokeObjectURL(url);
  }

  return <ModalDialog sheet className="drawer subtask-report-viewer"
    aria-labelledby={titleId}
    onDismiss={close}>
    <header data-sheet-header>
      <div>
        <h2 id={titleId}>{report?.title || fallbackTitle || tr("完整报告")}</h2>
        {report && <small>{report.filename} · {readingSize(report.chars)}</small>}
      </div>
      <SheetHandle />
      <div className="subtask-report-actions">
        <button type="button" disabled={!report} onClick={async () => {
          if (!report) return;
          try { await navigator.clipboard.writeText(report.content); setCopied(true); setTimeout(() => setCopied(false), 1500); } catch { /* unavailable */ }
        }}>{copied ? <Check /> : <Copy />}{copied ? tr("已复制") : tr("复制 Markdown")}</button>
        <button type="button" disabled={!report} onClick={download}><Download />{tr("下载 .md")}</button>
        <DialogClose label={tr("关闭报告")} />
      </div>
    </header>
    <div className="subtask-report-content">
      {error ? <p role="alert">{tr("报告暂时无法读取。")}</p> : report ? <Markdown text={report.content} /> : <p>{tr("正在读取报告…")}</p>}
    </div>
  </ModalDialog>;
}

type Page = {
  items: Subtask[];
  routes: Record<string, string[]>;
  codex_efforts?: Record<string, string[]>;
  codex_channels?: CodexChannels;
  provider_efforts?: ProviderEfforts;
  cursor: number;
};

export function useSubtasks(
  enabled: boolean,
  json: (path: string) => Promise<any>,
  subscribe: SubscribeEvents,
  sync: (tasks: Subtask[]) => void,
) {
  const [tasks, setTasks] = useState<Record<number, Subtask>>({});
  const [providerEfforts, setProviderEfforts] = useState<ProviderEfforts>({});
  const [codexEfforts, setCodexEfforts] = useState<Record<string, string[]>>({});
  const [codexChannels, setCodexChannels] = useState<CodexChannels>({});
  const [routes, setRoutes] = useState<Page["routes"]>({});
  const [warning, setWarning] = useState("");
  const latest = useRef(tasks);
  const jsonRef = useRef(json);
  const syncRef = useRef(sync);
  jsonRef.current = json;
  syncRef.current = sync;

  const merge = useCallback((rows: Subtask[], force = false) => {
    if (!rows.length) return;
    const next = { ...latest.current };
    const accepted: Subtask[] = [];
    for (const row of rows) {
      const old = next[row.id];
      if (
        !force &&
        old &&
        (old.attempt > row.attempt ||
          (old.attempt === row.attempt &&
            old.status !== row.status &&
            (!pending(old) || row.status === "queued")))
      ) {
        continue;
      }
      next[row.id] = row;
      accepted.push(row);
    }
    latest.current = next;
    setTasks(next);
    if (accepted.length) syncRef.current(accepted);
  }, []);

  useEffect(() => {
    if (!enabled) return;
    let closed = false;
    let cursor: number | undefined;
    let syncing = false;
    let dirty = false;
    let syncProgress = false;
    const progress = new Set<number>();

    async function reconcile() {
      if (syncing) return;
      syncing = true;
      do {
        dirty = false;
        await reconcileOnce();
      } while (!closed && dirty);
      syncing = false;
    }

    async function reconcileOnce() {
      try {
        if (cursor === undefined) {
          let page: Page = await jsonRef.current("subtasks?limit=100");
          const initial = page.cursor;
          const rows = [...page.items];
          while (!closed && page.items.length === 100) {
            page = await jsonRef.current(
              "subtasks?limit=100&before=" + page.items[99].id,
            );
            rows.push(...page.items);
          }
          if (closed) return;
          setRoutes(page.routes);
          setCodexEfforts(page.codex_efforts ?? {});
          setCodexChannels(page.codex_channels ?? {});
          setProviderEfforts(page.provider_efforts ?? {});
          merge(rows, true);
          cursor = initial;
        }
        let events: (Subtask & { event_id: number })[];
        do {
          events = await jsonRef.current("subtasks/events?after=" + cursor);
          if (closed) return;
          if (events.length) {
            merge(events);
            cursor = events.at(-1)!.event_id;
          }
        } while (events.length === 100);

        const ids = new Set(progress);
        progress.clear();
        if (syncProgress) {
          syncProgress = false;
          for (const task of Object.values(latest.current)) {
            if (task.status === "running" || task.status === "waiting_approval") ids.add(task.id);
          }
        }
        if (ids.size) {
          const updated = await Promise.all(
            Array.from(ids, (id) => jsonRef.current("subtasks/" + id).catch(() => null)),
          );
          const valid = updated.filter(Boolean) as Subtask[];
          if (valid.length && !closed) merge(valid);
        }
        setWarning("");
      } catch {
        if (!closed) setWarning(tr("后台状态同步中断，正在重连…"));
      }
    }
    const unsubscribe = subscribe((event) => {
      if (event.type === "server_restarting") {
        setWarning(tr("服务正在平滑重启，正在等待恢复…"));
        return;
      }
      if (event.type === "offline") {
        setWarning(tr("后台状态同步中断，正在重连…"));
        return;
      }
      if (event.type === "sync") syncProgress = true;
      else if (event.type === "subtask_progress" && typeof event.id === "number") progress.add(event.id);
      else if (event.type !== "subtasks" && event.type !== "providers") return;
      dirty = true;
      void reconcile();
    });
    void reconcile();
    return () => {
      closed = true;
      unsubscribe();
    };
  }, [enabled, merge, subscribe]);

  return { tasks, routes, codexEfforts, codexChannels, providerEfforts, merge, warning };
}

function useLiveElapsed(startedAt?: string | null, active = false): number | null {
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!active || !startedAt) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [active, startedAt]);
  if (!active || !startedAt) return null;
  const startMs = Date.parse(startedAt);
  if (Number.isNaN(startMs)) return null;
  return Math.max(0, nowMs - startMs);
}

function formatDuration(task: Subtask, liveMs: number | null): string | null {
  if (task.status === "running" && liveMs !== null) {
    return formatElapsedMs(liveMs);
  }
  let ms = 0;
  if (task.runner_meta) {
    try {
      const meta = JSON.parse(task.runner_meta);
      if (typeof meta.duration_ms === "number" && meta.duration_ms > 0) {
        ms = meta.duration_ms;
      }
    } catch {
      /* ignore */
    }
  }
  if (!ms && task.started_at && task.finished_at) {
    ms = Date.parse(task.finished_at) - Date.parse(task.started_at);
  }
  if (ms <= 0) return null;
  return formatElapsedMs(ms);
}

// Layout-only: the caller supplies the group and the children in display order.
export function TaskTrack({ tasks, children, label = tr("子任务") }: { tasks: Subtask[]; children: ReactNode; label?: string }) {
  const [expanded, setExpanded] = useState(true);
  const id = useId();
  const grouped = tasks.length > 1;
  const completed = tasks.filter(task => task.status === "done" && !deliveryWarning(task)).length;
  const attention = tasks.find(task => task.status === "waiting_approval")
    ?? tasks.find(task => task.status === "failed");
  return (
    <div className={grouped ? "task-track" : undefined}>
      {grouped && <button type="button" className="track-heading" aria-controls={id} aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>
        <Workflow aria-hidden="true" /><strong>{label}</strong>
        <span>{completed} / {tasks.length} {tr("已完成")}</span>
        <span className="track-meter" aria-hidden="true">
          <i style={{ transform: `scaleX(${completed / tasks.length})` }} />
        </span>
        {attention && <span className="track-alert">{statusLabels[attention.status]}</span>}
        <span className="spacer" />{expanded ? tr("收起") : tr("展开")}<ChevronDown aria-hidden="true" />
      </button>}
      <div className={grouped ? "tide-fold" : undefined} inert={grouped && !expanded} id={id}><div>{children}</div></div>
    </div>
  );
}

export function ChatSubtaskCards({ tasks, renderTask }: {
  tasks: readonly Subtask[];
  renderTask: (task: Subtask) => ReactNode;
}) {
  if (!tasks.length) return null;
  return (
    <div className="chat-subtask-stack">
      {groupMessageSubtasks(tasks).map(group => group.tasks.length === 1
        ? <Fragment key={group.id}>{renderTask(group.tasks[0])}</Fragment>
        : <TaskTrack key={group.id} tasks={group.tasks} label={tr("依赖链")}>
            {group.tasks.map(task => renderTask(task))}
          </TaskTrack>)}
    </div>
  );
}

export type BoardRow = {
  relationship?: string;
  matched?: boolean;
};

function WorkspacePath({ label, path }: { label: string; path: string }) {
  const [copyState, setCopyState] = useState<"copied" | "failed">();
  useEffect(() => {
    if (!copyState) return;
    const timer = window.setTimeout(() => setCopyState(undefined), 2000);
    return () => window.clearTimeout(timer);
  }, [copyState]);

  const copyLabel = copyState === "copied" ? tr("{0}路径已复制", label) : tr("复制{0}路径", label);
  return <>
    <dt>{label}</dt>
    <dd className="workspace-path">
      <span>{path}</span>
      <button type="button" aria-label={copyLabel} title={copyLabel} onClick={async () => {
        try {
          await navigator.clipboard.writeText(path);
          setCopyState("copied");
        } catch {
          setCopyState("failed");
        }
      }}>
        {copyState === "copied" ? <Check /> : <Copy />}
      </button>
      {copyState === "failed" && <small role="status">{tr("请选中路径手动复制")}</small>}
    </dd>
  </>;
}

function TaskWorkspace({ workspace, defaultOpen = false }: { workspace: SubtaskWorkspace; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  const { path, repo, branch, base_ref, base_sha, head_sha, dirty, changed_files } = workspace;
  return <details className="subtask-workspace" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>
      <span>{tr("代码工作区")}</span>
      <span>{workspaceSummary(workspace)}</span>
      <ChevronDown aria-hidden="true" />
    </summary>
    {open && <dl>
      <WorkspacePath label={tr("独立工作树")} path={path} />
      <WorkspacePath label={tr("原仓库")} path={repo} />
      <dt>{tr("分支")}</dt><dd>{branch}</dd>
      <dt>{tr("基线提交")}</dt><dd>{base_ref && `${base_ref} · `}{base_sha}</dd>
      {head_sha && <><dt>{tr("当前提交")}</dt><dd>{head_sha}</dd></>}
      {dirty != null && <><dt>{tr("未提交修改")}</dt><dd>{dirty ? tr("有") : tr("无")}</dd></>}
      {!!changed_files?.length && <>
        <dt>{tr("变更文件")}</dt>
        <dd className="workspace-files">
          {changed_files.map((file, index) => <div key={index}>{file}</div>)}
          {(workspace.changed_file_count ?? 0) > changed_files.length && <small>{tr("仅显示前 {0} 个文件", changed_files.length)}</small>}
        </dd>
      </>}
    </dl>}
  </details>;
}

export function TaskCard({
  task,
  board,
  located,
  blocked,
  act,
  onLocate,
  json,
  api,
  subscribe,
  routes,
  approvals = [],
  onResolveApproval,
}: {
  task: Subtask;
  board?: BoardRow;
  located?: boolean;
  blocked: boolean;
  act: (action: "retry" | "cancel", body?: { target_model: string; target_provider: string }) => void;
  routes: Record<string, string[]>;
  onLocate?: () => void;
  json: (path: string) => Promise<Execution>;
  api?: (path: string, options?: RequestInit) => Promise<Response>;
  subscribe?: SubscribeEvents;
  approvals?: ApprovalItem[];
  onResolveApproval?: (
    approvalId: string,
    payload: { decision: ApprovalDecisionScope; reason: string },
  ) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);

  const { status } = task;
  const isActive = pending(task);
  const liveMs = useLiveElapsed(task.started_at, status === "running" || status === "waiting_approval");
  const duration = formatDuration(task, liveMs);
  const runnerName = formatRunnerName(task.target_provider, task.target_model);
  const statsText = buildCardStatsText(task);
  const runnerLabel = runnerLabels[task.target_provider] || task.target_provider;

  const pendingApprovals = approvals.filter((a) => a.status === "pending");
  const actionLine =
    status === "paused_budget" ? statusLabels.paused_budget
    : status === "waiting_approval" || pendingApprovals.length > 0
      ? tr("需安全确认：{0}", pendingApprovals[0]?.action_summary || humanizeProgress(safeSnapshot(task.progress)))
      : status === "queued"
        ? tr("正在排队准备…")
        : status === "running"
          ? humanizeProgress(safeSnapshot(task.progress))
        : status === "done"
          ? (task.progress ? safeSnapshot(task.progress) : tr("已完成 · 点击查看轨迹与续聊"))
          : status === "failed"
            ? safeSnapshot(task.error) || tr("执行未完成 · 点击查看错误详情")
            : tr("任务已停止 · 点击继续对话或重试");

  const warning = deliveryWarning(task);
  const statusLabel = pendingApprovals.length ? tr("待确认") : warning ?? (board ? boardStatusLabels : statusLabels)[status];
  const actions = <>
    {isActive && <button type="button" className="subtask-stop-btn" disabled={blocked} onClick={() => act("cancel")}>
      <Square />{tr("停止")}
    </button>}
    {(status === "failed" || status === "cancelled") && (
      <button type="button" className="subtask-retry-btn" disabled={blocked} onClick={() => act("retry")}>
        <RotateCcw />{tr("重试")}
      </button>
    )}
    {board && task.report_path && <ReportChip id={task.id} filename={task.report_path} chars={task.report_chars} json={json} compact />}
  </>;
  const hasActionLine = status !== "done" && status !== "queued" || task.progress || pendingApprovals.length > 0;
  // The chat capsule describes this attempt; the board and execution drawer can still show older reports.
  const reportPath = !board && task.delivery_report_path !== undefined ? task.delivery_report_path : task.report_path;
  const actionText = board
    ? [board.relationship, status === "failed" && task.error ? actionLine : ""].filter(Boolean).join(" · ")
    : hasActionLine ? actionLine : "";

  return (
    <div className={`subtask-capsule ${warning ? "failed" : status}${board ? " board-row" : ""}`}
      data-task-located={located ? task.id : undefined}
      data-match={board?.matched === undefined ? undefined : board.matched ? "yes" : "no"}>
      <button type="button" className="subtask-bar" aria-haspopup="dialog"
        title={`${safeSnapshot(task.title)} · ${runnerName} · ${actionLine}`}
        onClick={() => setExpanded(true)}>
        <span className={"subtask-indicator " + status} aria-hidden="true">
          {status === "queued" ? <Clock3 /> : status === "paused_budget" ? <Pause /> : isActive ? <span className="subtask-pulse-dot" />
            : warning ? <AlertCircle /> : status === "done" ? <Check /> : status === "failed" ? <AlertCircle /> : <Slash />}
        </span>
        <span className="subtask-title">{board && <span className="board-task-id">#{task.id} </span>}{safeSnapshot(task.title)}</span>
        <span className="subtask-meta">
          <span className="subtask-model-tag" title={board ? runnerName : undefined}><ModelBrand provider={task.target_provider} model={task.target_model} />{board ? runnerLabel : runnerName}</span>
          {!board && statsText && <span className="subtask-stats-line" title={statsText}>{statsText}</span>}
          {duration && <span className={"subtask-duration" + (isActive ? " live" : "")}>{duration}</span>}
          {!board && <span className="subtask-meta-compact">
            <ModelBrand provider={task.target_provider} />
            {runnerLabel}
            {task.step_count != null && task.step_count > 0 && tr(" · {0} 步", task.step_count)}
            {duration && ` · ${duration}`}
          </span>}
          <span className="subtask-state">{statusLabel}</span>
          <ChevronRight className="subtask-chevron" aria-hidden="true" />
        </span>
        {actionText && <span className="subtask-action-line" title={actionText}>{actionText}</span>}
      </button>
      {board ? (isActive || status === "failed" || status === "cancelled" || task.report_path) &&
        <div className="board-actions">{actions}</div> : actions}
      {task.resumed_from_subtask_id && <ResumeLink id={task.resumed_from_subtask_id} />}
      {task.model_fallback && <p className="subtask-note">{formatModelFallback(task.model_fallback)}</p>}

      {onResolveApproval && pendingApprovals.length > 0 && !expanded && (
        <div className="subtask-inline-approval">
          {pendingApprovals.map((item) => (
            <ApprovalCard
              key={item.id}
              item={item}
              compact
              onResolve={onResolveApproval}
            />
          ))}
        </div>
      )}

      {task.workspace && <TaskWorkspace workspace={task.workspace} />}
      {!board && reportPath &&
        <ReportChip id={task.id} filename={reportPath} chars={task.report_chars} json={json} footer />}
      {expanded && createPortal(
        <ExecutionDrawer id={task.id} source={task} json={json} api={api} subscribe={subscribe} act={act} blocked={blocked}
          close={() => setExpanded(false)} onLocate={onLocate}
          approvals={approvals} onResolveApproval={onResolveApproval} routes={routes} />,
        document.body,
      )}
    </div>
  );
}

export type Execution = Subtask & {
  blocker_kind?: BlockerKind | null;
  retry_model_selection?: boolean;
  metrics?: { exit_code?: number; num_turns?: number; duration_ms?: number };
  details_pruned?: boolean;
  waiting_auth: boolean;
  steps: SubtaskStep[];
  messages?: SubtaskMessage[];
  live_output?: string;
  stats?: SubtaskStats;
};

type ExecutionDrawerProps = {
  id: number;
  source?: Subtask;
  json: (path: string) => Promise<Execution>;
  api?: (path: string, options?: RequestInit) => Promise<Response>;
  subscribe?: SubscribeEvents;
  act: (action: "retry" | "cancel", body?: { target_model: string; target_provider: string }) => void;
  routes: Record<string, string[]>;
  blocked: boolean;
  onLocate?: () => void;
  approvals?: ApprovalItem[];
  onResolveApproval?: (
    approvalId: string,
    payload: { decision: ApprovalDecisionScope; reason: string },
  ) => Promise<void>;
};

export function ExecutionDrawer({
  id, source, json, api, subscribe, act, blocked, close, onLocate, approvals = [], onResolveApproval, routes,
}: ExecutionDrawerProps & { close: () => void }) {
  const liveBoxRef = useRef<HTMLPreElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickBottomRef = useRef(false);
  const read = useRef(json);
  read.current = json;

  const [snapshot, setTask] = useState<Execution>();
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  const [followLive, setFollowLive] = useState(true);
  const [retryRoute, setRetryRoute] = useState("");
  const retryModels = Object.entries(routes).flatMap(([provider, models]) =>
    models.map((model) => ({ provider, model, key: JSON.stringify([provider, model]) })),
  );
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>({});

  // Direct drawer chat state
  const [draft, setDraft] = useState("");
  const [sendMode, setSendMode] = useState<"queue" | "steer">("queue");
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [optimisticMsgs, setOptimisticMsgs] = useState<SubtaskMessage[]>([]);

  const refreshRef = useRef<() => Promise<void>>(async () => {});

  useEffect(() => {
    let closed = false;
    let timer: number | undefined;
    let inFlight = false;
    let queued = false;

    async function refresh() {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      window.clearTimeout(timer);
      try {
        const next = await read.current("subtasks/" + id + "/execution");
        if (closed) return;
        if (next.id !== id || !Array.isArray(next.steps)) throw Error();
        setTask(next);
        setFailed(false);
        if (pending(next)) {
          // 5s fallback sync (SSE events drive immediate updates)
          timer = window.setTimeout(() => { void refresh(); }, 5000);
        }
      } catch {
        if (closed) return;
        setFailed(true);
        timer = window.setTimeout(() => { void refresh(); }, 5000);
      } finally {
        inFlight = false;
        if (queued && !closed) {
          queued = false;
          void refresh();
        }
      }
    }

    refreshRef.current = refresh;
    void refresh();

    const unsubscribe = subscribe
      ? subscribe((event) => {
          if (closed) return;
          if (
            event.type === "sync" ||
            event.type === "subtasks" ||
            ((event.type === "subtask_progress" || event.type === "subtask_delta") &&
              event.id === id) ||
            ((event.type === "approval_required" || event.type === "approval_resolved") &&
              event.approval?.subtask_id === id)
          ) {
            void refresh();
          }
        })
      : undefined;

    return () => {
      closed = true;
      window.clearTimeout(timer);
      unsubscribe?.();
    };
  }, [id, source?.attempt, source?.status, subscribe]);

  const task: Execution | undefined = snapshot || (source && {
    ...source,
    waiting_auth: false,
    steps: [],
    messages: [],
    live_output: "",
  });

  const isActive = Boolean(task && pending(task));
  const liveMs = useLiveElapsed(task?.started_at, task?.status === "running");

  // Auto-scroll live output buffer when followLive is enabled
  useEffect(() => {
    if (followLive && liveBoxRef.current && task?.live_output) {
      liveBoxRef.current.scrollTop = liveBoxRef.current.scrollHeight;
    }
  }, [task?.live_output, followLive]);

  const mergedSteps = useMemo(() => mergeExecutionSteps(task?.steps || []), [task?.steps]);
  const threadMessages = useMemo(
    () => mergeThreadMessages(task?.messages || [], optimisticMsgs),
    [task?.messages, optimisticMsgs],
  );

  // Reset transient drawer state when switching to another subtask
  useEffect(() => {
    setTask(undefined);
    setFailed(false);
    setDraft("");
    setSendError("");
    setOptimisticMsgs([]);
  }, [id]);

  // Keep thread visible after sending a direct drawer message or receiving new replies near bottom
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !threadMessages.length) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 96;
    if (stickBottomRef.current || nearBottom) {
      stickBottomRef.current = false;
      requestAnimationFrame(() => {
        if (scrollRef.current) {
          scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
        }
      });
    }
  }, [threadMessages.length]);

  // Prune optimistic bubbles once reconciled by server
  useEffect(() => {
    if (!optimisticMsgs.length || !task?.messages?.length) return;
    const serverSet = new Set(
      task.messages
        .filter((m) => m.role === "user")
        .map((m) => `${m.mode}:${m.content.trim()}`),
    );
    setOptimisticMsgs((prev) =>
      prev.filter((m) => !serverSet.has(`${m.mode}:${m.content.trim()}`)),
    );
  }, [task?.messages, optimisticMsgs.length]);

  if (!task) return <ModalDialog sheet className="drawer execution execution-3band"
    aria-label={tr("后台任务执行记录")} onDismiss={close}>
    <header className="execution-header" data-sheet-header>
      <strong>#{id} {tr("执行记录")}</strong>
      <DialogClose label={tr("关闭执行记录")} />
    </header>
    <p className="execution-empty-msg">
      {failed ? tr("暂时无法读取执行记录，正在自动重试…") : tr("正在读取执行记录…")}
    </p>
  </ModalDialog>;

  const runnerName = formatRunnerName(task.target_provider, task.target_model);
  const effort = effortLabel(task.target_effort || "");
  const stats = task.stats;
  const elapsedDisplay = formatElapsedMs(
    task.status === "running" && liveMs !== null
      ? liveMs
      : stats?.elapsed_ms ?? task.metrics?.duration_ms ?? null,
  );
  const cacheRate = formatCacheHitRate(stats?.input_tokens, stats?.cached_input_tokens);
  const isBudgetPaused = task.status === "paused_budget";

  const toggleStep = (key: string, currentExpanded: boolean) => {
    setExpandedSteps((prev) => ({ ...prev, [key]: !currentExpanded }));
  };

  async function submitDrawerMessage() {
    const payload = buildDrawerMessagePayload(draft, sendMode, isActive);
    if (!payload || sending || isBudgetPaused) return;
    setSendError("");
    setSending(true);
    const nextSeq = (threadMessages.at(-1)?.turn_seq || 0) + 1;
    const optimistic = createOptimisticMessage(id, payload.content, payload.mode, nextSeq);
    stickBottomRef.current = true;
    setOptimisticMsgs((prev) => [...prev, optimistic]);
    setDraft("");

    try {
      const token = readAgentToken();
      const fetcher = api
        ? api(`subtasks/${id}/messages`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          })
        : fetch(`./api/subtasks/${id}/messages`, {
            method: "POST",
            cache: "no-store",
            headers: agentAuthHeaders(token, { "Content-Type": "application/json" }),
            body: JSON.stringify(payload),
          }).then(async (res) => {
            throwIfAgentAuthFailed(res, token);
            if (!res.ok) {
              const err = await res.json().catch(() => ({}));
              throw Error(typeof err.detail === "string" ? err.detail : tr("发送失败"));
            }
            return res;
          });
      await fetcher;
      await refreshRef.current();
    } catch (err) {
      setOptimisticMsgs((prev) => prev.filter((m) => m.id !== optimistic.id));
      setDraft(payload.content);
      setSendError(err instanceof Error ? err.message : tr("消息发送失败，请重试"));
    } finally {
      setSending(false);
    }
  }

  return (
    <ModalDialog
      sheet
      className="drawer execution execution-3band"
      aria-label={tr("后台任务执行记录")}
      onDismiss={close}
    >
      {/* Fixed Header */}
      <header className="execution-header" data-sheet-header>
        <SheetHandle />
        <div className="execution-title-wrap">
          <div className="execution-heading">
            <strong className="execution-title">#{task.id} {task.title}</strong>
            {task.resumed_from_subtask_id && <ResumeLink id={task.resumed_from_subtask_id} />}
          </div>
          <span className={"execution-status-pill " + task.status}>
            {task.waiting_auth ? tr("等待授权") : deliveryWarning(task) ?? statusLabels[task.status]}
          </span>
        </div>
        <div className="execution-header-actions">
          {isActive ? (
            <button
              type="button"
              className="subtask-stop-btn"
              aria-label={tr("停止子任务")} title={tr("停止子任务")}
              disabled={blocked}
              onClick={() => act("cancel")}
            >
              <Square fill="currentColor" />
            </button>
          ) : (task.status === "failed" || task.status === "cancelled") ? (
            <button
              type="button"
              className="subtask-retry-btn"
              disabled={blocked}
              onClick={() => act("retry")}
            >
              <RotateCcw />
              {tr("重试")}
            </button>
          ) : null}
          <DialogClose label={tr("关闭执行记录")} />
        </div>
      </header>

      {onResolveApproval && approvals.some((a) => a.status === "pending") && (
        <div className="subtask-approval-banner">
          {approvals
            .filter((a) => a.status === "pending")
            .map((item) => (
              <ApprovalCard
                key={item.id}
                item={item}
                compact
                onResolve={onResolveApproval}
              />
            ))}
        </div>
      )}

      {/* Scrollable Middle Area (4 Separated Blocks) */}
      <div className="execution-scroll" ref={scrollRef}>
        {failed && !snapshot ? (
          <p className="execution-empty-msg">{tr("暂时无法读取执行记录，正在自动重试…")}</p>
        ) : (
          <div className="subtask-detail execution-blocks">
            {/* Block 1: Top Stats Strip */}
            <section className="exec-kpi-strip" aria-label={tr("执行统计")}>
              <div className="exec-kpi-item">
                <span className="exec-kpi-label">{tr("执行器")}</span>
                <strong className="exec-kpi-val">
                  {runnerName}{effort ? ` · ${effort}` : ""}
                </strong>
              </div>
              {elapsedDisplay && (
                <div className="exec-kpi-item">
                  <span className="exec-kpi-label">{tr("耗时")}</span>
                  <strong className="exec-kpi-val">{elapsedDisplay}</strong>
                </div>
              )}
              <div className="exec-kpi-item">
                <span className="exec-kpi-label">{tr("步骤 / 轮次")}</span>
                <strong className="exec-kpi-val">
                  {stats?.step_counts.total ?? mergedSteps.filter((s) => !s.status).length} {tr("步")}
                  {" · "}
                  {stats?.num_turns ?? task.metrics?.num_turns ?? 1} {tr("轮")}
                </strong>
              </div>
              {stats && (stats.step_counts.command > 0 || stats.step_counts.file > 0 || stats.step_counts.search > 0) && (
                <div className="exec-kpi-item">
                  <span className="exec-kpi-label">{tr("分类")}</span>
                  <strong className="exec-kpi-val">
                    {[
                      stats.step_counts.command ? tr("命令 {0}", stats.step_counts.command) : "",
                      stats.step_counts.file ? tr("文件 {0}", stats.files_count || stats.step_counts.file) : "",
                      stats.step_counts.search ? tr("检索 {0}", stats.step_counts.search) : "",
                    ].filter(Boolean).join(" / ")}
                  </strong>
                </div>
              )}
              {(task.tokens > 0 || cacheRate) && (
                <div className="exec-kpi-item">
                  <span className="exec-kpi-label">{tr("Token / 缓存")}</span>
                  <strong className="exec-kpi-val">
                    {formatTokensCompact(task.tokens) || "0 tok"}
                    {cacheRate ? tr(" · 命中 {0}", cacheRate) : ""}
                  </strong>
                </div>
              )}
            </section>

            <PreviousConclusion task={task} />
            {task.workspace && <TaskWorkspace workspace={task.workspace} defaultOpen />}
            {task.quota_fallback_from && (
              <p className="subtask-note">
                {runnerLabels[task.quota_fallback_from] || task.quota_fallback_from}{" "}
                {tr("额度暂满，已自动切换至")} {runnerName}
              </p>
            )}
            {task.model_fallback && (
              <p className="subtask-note">{formatModelFallback(task.model_fallback)}</p>
            )}

            {task.error && <p className="subtask-error">{task.error}</p>}
            {task.status === "failed" && !task.waiting_auth && task.retry_model_selection && retryModels.length > 0 && (
              <form className="execution-retry-model" onSubmit={(event) => {
                event.preventDefault();
                const route = retryModels.find((option) => option.key === retryRoute);
                if (route) act("retry", { target_model: route.model, target_provider: route.provider });
              }}>
                <select aria-label={tr("指定重试模型")} value={retryRoute} onChange={(event) => setRetryRoute(event.target.value)}>
                  <option value="">{tr("指定重试模型")}</option>
                  {retryModels.map(({ provider, model, key }) => (
                    <option key={key} value={key}>{runnerLabels[provider] || provider} · {model}</option>
                  ))}
                </select>
                <button className="subtask-retry-btn" type="submit" disabled={!retryRoute || blocked}>{tr("用所选模型重试")}</button>
              </form>
            )}

            {/* Block 2: Live Stream Output (when running) OR Final Result + Report Chip (when done) */}
            {isActive ? (
              <section className="subtask-section exec-live-section">
                <div className="exec-section-head">
                  <small className="subtask-section-label">
                    {tr("实时输出流")}{task.progress ? ` · ${humanizeProgress(task.progress)}` : ""}
                  </small>
                  <button
                    type="button"
                    className="exec-follow-btn"
                    onClick={() => setFollowLive((v) => !v)}
                  >
                    {followLive ? <Pause size={12} /> : <Play size={12} />}
                    {followLive ? tr("暂停跟随") : tr("自动滚底")}
                  </button>
                </div>
                <pre ref={liveBoxRef} className="exec-live-output">
                  {task.live_output || tr("正在等待回复…")}
                </pre>
              </section>
            ) : task.result ? (
              <section className="subtask-section">
                <div className="exec-section-head">
                  <small className="subtask-section-label">{tr("最终结论")}</small>
                  <div className="subtask-detail-actions">
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          await navigator.clipboard.writeText(task.result || "");
                          setCopied(true);
                          setTimeout(() => setCopied(false), 1500);
                        } catch {
                          /* ignore */
                        }
                      }}
                    >
                      {copied ? <Check /> : <Copy />}
                      {copied ? tr("已复制") : tr("复制结果")}
                    </button>
                    {onLocate && (
                      <button type="button" onClick={() => { close(); onLocate(); }}>
                        <ArrowUpRight />
                        {tr("回到对话")}
                      </button>
                    )}
                  </div>
                </div>
                {task.report_path && (
                  <ReportChip id={task.id} filename={task.report_path} chars={task.report_chars} json={json} />
                )}
                <div className="subtask-result">
                  <Markdown text={task.result} />
                </div>
              </section>
            ) : onLocate ? (
              <div className="subtask-detail-actions">
                <button type="button" onClick={() => { close(); onLocate(); }}>
                  <ArrowUpRight />
                  {tr("回到对话")}
                </button>
              </div>
            ) : null}

            {/* Block 3: Expandable Merged Trajectory List */}
            <section className="subtask-section">
              <div className="exec-section-head">
                <small className="subtask-section-label">{tr("执行步骤（最新在前）")}</small>
                {stats && stats.step_counts.failed > 0 && (
                  <span className="exec-failed-badge">{stats.step_counts.failed} {tr("项异常")}</span>
                )}
              </div>
              {snapshot?.details_pruned ? <p className="exec-muted-hint">{tr("执行明细已归档清理，完整结果见上方报告")}</p> : !failed && !mergedSteps.some((step) => step.detail || step.title) && (
                <p className="exec-muted-hint">
                  {isActive ? tr("等待执行器上报步骤…") : tr("未保存详细步骤，仅显示状态节点。")}
                </p>
              )}
              <ol className="exec-trace-list">
                {mergedSteps.slice().reverse().map((step, index) => {
                  const key = `${step.attempt}-${step.item_id || step.seq || index}-${step.status || "step"}`;
                  if (step.status) {
                    const label =
                      task.waiting_auth &&
                      step.attempt === task.attempt &&
                      ["failed", "done"].includes(step.status)
                        ? tr("等待授权")
                        : statusLabels[step.status];
                    return (
                      <li key={key} className="exec-trace-lifecycle">
                        <span className={"exec-life-dot " + step.status} />
                        <span className="exec-life-label">
                          {task.attempt > 1 ? tr("第 {0} 次 · ", step.attempt) : ""}
                          {label}
                        </span>
                        <time>{new Date(step.created_at).toLocaleTimeString(getLocale())}</time>
                      </li>
                    );
                  }

                  const meta = stepKindMeta(step.kind);
                  const stepSt = step.step_status || "done";
                  const hasPreview = Boolean(step.output_preview);
                  const isOpen =
                    key in expandedSteps
                      ? expandedSteps[key]
                      : isStepDefaultExpanded(step);
                  const durText = formatStepDuration(step.duration_ms);
                  const titleText = step.title || step.detail || tr("执行步骤");

                  return (
                    <li key={key} className={"exec-step-card " + stepSt}>
                      <div
                        className={"exec-step-row" + (hasPreview ? " clickable" : "")}
                        role={hasPreview ? "button" : undefined}
                        tabIndex={hasPreview ? 0 : undefined}
                        aria-expanded={hasPreview ? isOpen : undefined}
                        onClick={() => hasPreview && toggleStep(key, isOpen)}
                        onKeyDown={(e) => {
                          if (!hasPreview) return;
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            toggleStep(key, isOpen);
                          }
                        }}
                      >
                        <span className={"exec-step-icon " + (step.kind || "message")} title={meta.label}>
                          {meta.symbol}
                        </span>
                        <span className="exec-step-title">{titleText}</span>
                        {step.summary && step.summary !== titleText && (
                          <span className="exec-step-summary">{step.summary}</span>
                        )}
                        {durText && !step.summary?.includes(durText) && (
                          <span className="exec-step-dur">{durText}</span>
                        )}
                        <span className={"exec-step-state " + stepSt}>
                          {stepSt === "running" ? tr("进行中") : stepSt === "failed" ? tr("失败") : tr("完成")}
                        </span>
                        {hasPreview && (
                          <span className="exec-step-caret" aria-hidden="true">
                            {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                          </span>
                        )}
                      </div>
                      {hasPreview && isOpen && (
                        <pre className={"exec-step-preview" + (stepSt === "failed" ? " error" : "")}>
                          {step.output_preview}
                        </pre>
                      )}
                    </li>
                  );
                })}
              </ol>
            </section>

            {/* Block 4: Multi-Turn Conversation Thread */}
            {threadMessages.length > 0 && (
              <section className="subtask-section exec-thread-section">
                <small className="subtask-section-label">
                  {tr("任务内追问（不会发到主对话）")}
                </small>
                <div className="exec-thread-list">
                  {threadMessages.map((msg) => (
                    <div
                      key={`${msg.id}-${msg.turn_seq}`}
                      className={`exec-msg-bubble ${msg.role} ${msg.status}`}
                    >
                      <div className="exec-msg-meta">
                        <span className="exec-msg-role">
                          {msg.role === "user" ? tr("你") : tr("子任务助手")}
                        </span>
                        {msg.role === "user" && msg.turn_seq > 1 && (
                          <span className={"exec-msg-mode " + msg.mode}>
                            {msg.mode === "steer" ? tr("立刻调整") : tr("稍后处理")}
                          </span>
                        )}
                        {msg.role === "user" && msg.status !== "done" && (
                          <span className={"exec-msg-status " + msg.status}>
                            {msg.status === "pending"
                              ? tr("等待送达")
                              : msg.status === "processing"
                                ? tr("执行中")
                                : tr("失败")}
                          </span>
                        )}
                        <time>{new Date(msg.created_at).toLocaleTimeString(getLocale())}</time>
                      </div>
                      <div className="exec-msg-body">
                        {msg.role === "assistant" ? (
                          <Markdown text={msg.content} />
                        ) : (
                          msg.content
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}
      </div>

      {/* Fixed Bottom Bar: Direct Drawer Chat Composer */}
      {isBudgetPaused ? (
        <footer className="execution-composer">
          <p role="status">{tr("任务已达到 Token 消耗保护上限，请先在主聊天的确认卡中选择继续或停下。")}</p>
        </footer>
      ) : <footer className="execution-composer">
        {isActive && (
          <div className="exec-mode-bar" role="radiogroup" aria-label={tr("发送时机")}>
            <button
              type="button"
              role="radio"
              aria-checked={sendMode === "queue"}
              className={"exec-mode-pill" + (sendMode === "queue" ? " active" : "")}
              title={tr("不打断当前步骤，做完后再处理这条消息")}
              onClick={() => setSendMode("queue")}
            >
              {tr("等当前步骤结束")}
            </button>
            <button
              type="button"
              role="radio"
              aria-checked={sendMode === "steer"}
              className={"exec-mode-pill steer" + (sendMode === "steer" ? " active" : "")}
              title={tr("会在当前任务中尽快处理，可能打断正在进行的步骤")}
              onClick={() => setSendMode("steer")}
            >
              {tr("立刻调整方向")}
            </button>
          </div>
        )}
        {sendError && <p className="exec-send-error" role="alert">{sendError}</p>}
        <form
          className="exec-input-row"
          onSubmit={(e) => {
            e.preventDefault();
            void submitDrawerMessage();
          }}
        >
          <textarea
            rows={1}
            value={draft}
            disabled={sending}
            placeholder={
              isActive
                ? tr("给正在运行的任务补充说明…")
                : tr("接着这个任务提问，或请 Neko 继续做…")
            }
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void submitDrawerMessage();
              }
            }}
          />
          <button
            type="submit"
            className="exec-send-btn"
            disabled={sending || !draft.trim()}
            aria-label={tr("发送给子任务")}
            title={isActive ? (sendMode === "steer" ? tr("立刻调整") : tr("稍后处理")) : tr("续聊")}
          >
            <ArrowUp aria-hidden="true" />
          </button>
        </form>
      </footer>}
    </ModalDialog>
  );
}
