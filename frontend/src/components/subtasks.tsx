import { readingSize } from "../i18n/format.ts";
import { tr, getLocale } from "../i18n/index.ts";
import { createPortal } from "react-dom";
import "./execution.css";
import { PreviousConclusion, type TaskLineage } from "./task-lineage";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { effortLabel, type ProviderEfforts } from "./codex-effort";
import type { SubscribeEvents } from "../hooks/use-events";
import type { BlockerKind, CallbackMeta, CallbackStatus, Turn } from "../lib/chat-types";
import { agentAuthHeaders, readAgentToken, throwIfAgentAuthFailed } from "../lib/agent-token";
import { boardStatusLabels } from "../lib/subtask-board";
import { groupMessageSubtasks } from "../lib/subtask-dependencies.ts";
import {
  buildDrawerMessagePayload,
  buildReportEndpoint,
  safeSnapshot,
  createOptimisticMessage,
  formatElapsedMs,
  formatModelFallback,
  mergeExecutionSteps,
  mergeThreadMessages,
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
  RotateCcw,
  ArrowUp,
  Workflow,
  Slash,
  Square,
} from "lucide-react";
import { currentActivity, ExecutionProgress, type Milestone, type TraceGroup } from "./subtask-progress";
import { formatModelDisplay, type CodexChannels } from "../lib/model-meta";
import { Markdown } from "./markdown";
import { CollapsibleContent } from "./collapsible-content";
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
  latest_milestone?: string | null;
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

export function ReportChip({ id, filename, chars, json, endpoint, fallbackTitle, compact }: {
  id: number;
  filename?: string | null;
  chars?: number | null;
  json: (path: string) => Promise<any>;
  endpoint?: string;
  fallbackTitle?: string;
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  if (!filename) return null;
  const reportEndpoint = buildReportEndpoint(id, filename, endpoint);
  const size = chars == null ? "" : readingSize(chars, false);
  return <>
    <button type="button" className={compact ? "task-row-action" : "subtask-report-chip"} aria-haspopup="dialog" title={compact ? undefined : filename} onClick={() => setOpen(true)}>
      {!compact && <FileText aria-hidden="true" />}
      <span>{tr(compact ? "查看报告" : "阅读完整报告")}</span>
      {!compact && size && <small>· {size}</small>}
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

function formatDuration(task: Subtask): string | null {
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

function chatReport(task: Subtask) {
  return task.delivery_report_path === undefined ? task.report_path : task.delivery_report_path;
}

function TaskTrack({ tasks, children, json }: { tasks: Subtask[]; children: ReactNode; json: (path: string) => Promise<Execution> }) {
  const completed = tasks.filter(task => task.status === "done" && !deliveryWarning(task)).length;
  const allDone = completed === tasks.length;
  const [expanded, setExpanded] = useState<boolean>();
  const open = expanded ?? !allDone;
  const id = useId();
  const runningIndex = tasks.findIndex(task => task.status === "running");
  const current = runningIndex >= 0 ? tasks[runningIndex] : tasks.find(task => task.status === "waiting_approval")
    ?? tasks.find(task => task.status === "paused_budget" || task.status === "failed" || deliveryWarning(task));
  const reportTask = allDone ? tasks.slice().reverse().find(task => chatReport(task)) : undefined;
  return <div className="task-track">
    <div className="track-header">
      <button type="button" className="track-heading" aria-controls={id} aria-expanded={open} onClick={() => setExpanded(!open)}>
        <Workflow aria-hidden="true" />
        <span className="track-text">
          <strong>{safeSnapshot(tasks[0].title)}</strong>
          <span className="track-meta">
            {current && <span>{current.status === "running" ? tr("进行中") : deliveryWarning(current) ?? statusLabels[current.status]}</span>}
            {runningIndex >= 0 && <span>{tr("第{0}步", runningIndex + 1)}</span>}
            <span>{allDone ? tr("全部完成") : tr("{0}/{1} 已完成", completed, tasks.length)}</span>
          </span>
        </span>
        <ChevronDown aria-hidden="true" />
      </button>
      {!open && reportTask && <ReportChip id={reportTask.id} filename={chatReport(reportTask)} json={json} compact />}
    </div>
    <div className="task-rail" hidden={!open} id={id}>{children}</div>
  </div>;
}

export function ChatSubtaskCards({ tasks, renderTask, json }: {
  tasks: readonly Subtask[];
  renderTask: (task: Subtask) => ReactNode;
  json: (path: string) => Promise<Execution>;
}) {
  if (!tasks.length) return null;
  return <div className="chat-subtask-stack">
    {groupMessageSubtasks(tasks).map(group => group.tasks.length === 1
      ? <Fragment key={group.id}>{renderTask(group.tasks[0])}</Fragment>
      : <TaskTrack key={group.id} tasks={group.tasks} json={json}>{group.tasks.map(task => renderTask(task))}</TaskTrack>)}
  </div>;
}

export type BoardRow = { matched?: boolean };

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

function TaskWorkspace({ workspace }: { workspace: SubtaskWorkspace }) {
  const [open, setOpen] = useState(false);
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
  const duration = formatDuration(task);
  const pendingApproval = approvals.find(a => a.status === "pending");
  const waiting = status === "waiting_approval" || Boolean(pendingApproval);
  const retryable = status === "failed" || status === "cancelled";
  const warning = deliveryWarning(task);
  const displayStatus = waiting ? "waiting_approval" : warning ? "failed" : status;
  const statusLabel = waiting ? tr("待确认") : warning ?? (status === "running" ? tr("运行中")
    : status === "paused_budget" ? tr("已暂停") : boardStatusLabels[status]);
  const progress = waiting ? safeSnapshot(pendingApproval?.action_summary)
    : status === "running" ? safeSnapshot(task.latest_milestone) : "";
  const reportPath = board ? task.report_path : chatReport(task);
  const open = () => setExpanded(true);

  return (
    <div className={`subtask-capsule ${displayStatus}${board ? " board-row" : ""}`}
      data-task-id={task.id} data-task-located={located ? task.id : undefined}
      data-match={board?.matched === undefined ? undefined : board.matched ? "yes" : "no"}>
      <button type="button" className="subtask-bar" aria-haspopup="dialog" onClick={open}>
        <span className="subtask-indicator" aria-hidden="true">
          {waiting ? <AlertCircle /> : status === "running" ? <span className="subtask-pulse-dot" />
            : status === "queued" ? <Clock3 /> : status === "paused_budget" ? <Pause />
            : warning || status === "failed" ? <AlertCircle /> : status === "done" ? <Check /> : <Slash />}
        </span>
        <span className="subtask-title">{safeSnapshot(task.title)}</span>
        <span className="subtask-meta">
          <span className="subtask-state">{statusLabel}</span>
          {duration && status === "done" && <span className="subtask-duration">{duration}</span>}
          {progress && <span className="subtask-action-line" title={progress}>{progress}</span>}
        </span>
        <ChevronRight className="subtask-chevron" aria-hidden="true" />
      </button>
      {waiting ? <button type="button" className="task-row-action" aria-haspopup="dialog" onClick={open}>{tr("查看事项")}</button>
        : retryable ? <button type="button" className="task-row-action" disabled={blocked} onClick={() => act("retry")}>{tr("重试")}</button>
        : status === "done" && !warning && (reportPath
          ? <ReportChip id={task.id} filename={reportPath} json={json} compact />
          : task.result && <button type="button" className="task-row-action" aria-haspopup="dialog" onClick={open}>{tr("查看结果")}</button>)}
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
  milestones?: Milestone[];
  execution_trace?: TraceGroup[];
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
  const scrollRef = useRef<HTMLDivElement>(null);
  const threadRef = useRef<HTMLDetailsElement>(null);
  const stickBottomRef = useRef(false);
  const read = useRef(json);
  read.current = json;

  const [snapshot, setTask] = useState<Execution>();
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  const [retryRoute, setRetryRoute] = useState("");
  const retryModels = Object.entries(routes).flatMap(([provider, models]) =>
    models.map((model) => ({ provider, model, key: JSON.stringify([provider, model]) })),
  );

  // Direct drawer chat state
  const deliveryModeName = `delivery-mode-${useId()}`;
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

  const mergedSteps = useMemo(() => mergeExecutionSteps(task?.steps || []), [task?.steps]);
  const request = task?.prompt?.trim();
  const serverThread = useMemo(
    () => (task?.messages || []).filter(msg =>
      // The initial dispatch is also stored (or synthesized for older tasks) as the first user turn.
      !(request && msg.turn_seq === 1 && msg.role === "user" && msg.source === "main_chat" && msg.content.trim() === request),
    ),
    [task?.messages, request],
  );
  const threadMessages = useMemo(
    () => mergeThreadMessages(serverThread, optimisticMsgs),
    [serverThread, optimisticMsgs],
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
    const thread = threadRef.current;
    if (!el || !thread || !threadMessages.length) return;
    if (stickBottomRef.current) thread.open = true; // The first follow-up may have just mounted the thread.
    if (!thread.open) return;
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
    if (!optimisticMsgs.length || !serverThread.length) return;
    const serverSet = new Set(
      serverThread
        .filter((m) => m.role === "user")
        .map((m) => `${m.mode}:${m.content.trim()}`),
    );
    setOptimisticMsgs((prev) =>
      prev.filter((m) => !serverSet.has(`${m.mode}:${m.content.trim()}`)),
    );
  }, [serverThread, optimisticMsgs.length]);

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
  const isBudgetPaused = task.status === "paused_budget";
  const activity = task.status === "running" ? currentActivity(task.execution_trace) : "";

  async function submitDrawerMessage() {
    const payload = buildDrawerMessagePayload(draft, sendMode, isActive);
    if (!payload || sending || isBudgetPaused) return;
    setSendError("");
    setSending(true);
    const nextSeq = Math.max(task?.messages?.at(-1)?.turn_seq ?? 0, threadMessages.at(-1)?.turn_seq ?? 0) + 1;
    const optimistic = createOptimisticMessage(id, payload.content, payload.mode, nextSeq);
    if (threadRef.current) threadRef.current.open = true;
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
            <span className="execution-task-number">{tr("子任务")} #{task.id}</span>
            <h1 className="execution-title">{task.title}</h1>
            <span className={"execution-status-pill " + task.status}>
              {task.status === "running" && <span className="subtask-pulse-dot" aria-hidden="true" />}
              {task.waiting_auth ? tr("等待授权") : deliveryWarning(task) ?? (task.status === "running" ? tr("运行中") : statusLabels[task.status])}
            </span>
          </div>
          <div className="execution-meta">{[runnerName, effort, elapsedDisplay].filter(Boolean).join(" · ")}</div>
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

      {/* Scrollable Middle Area */}
      <div className="execution-scroll" ref={scrollRef}>
        {failed && !snapshot ? (
          <p className="execution-empty-msg">{tr("暂时无法读取执行记录，正在自动重试…")}</p>
        ) : (
          <div className="subtask-detail execution-blocks">
            {request && <section className="execution-request">
              <div className="execution-section-head"><h2>{tr("派发给子任务的请求")}</h2></div>
              <CollapsibleContent key={task.id} kind="request">{request}</CollapsibleContent>
            </section>}
            <ExecutionProgress milestones={task.milestones} trace={task.execution_trace} steps={mergedSteps}
              attempt={task.attempt} active={isActive} pruned={task.details_pruned} />
            <PreviousConclusion task={task} />
            {task.workspace && <TaskWorkspace workspace={task.workspace} />}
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

            {isActive ? (task.live_output && <details className="execution-secondary">
              <summary>{tr("实时输出流")}</summary><pre className="exec-live-output">{task.live_output}</pre>
            </details>) : task.result ? (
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

            {/* Multi-Turn Conversation Thread */}
            {threadMessages.length > 0 && (
              <details className="execution-secondary exec-thread-section" ref={threadRef}>
                <summary>{tr("任务内追问（不会发到主对话）")}</summary>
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
              </details>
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
        {activity && <p className="execution-activity"><span className="subtask-pulse-dot" aria-hidden="true" />{activity}</p>}
        {isActive && (
          <fieldset className="exec-mode-bar" aria-label={tr("发送时机")}>
            <label><input type="radio" name={deliveryModeName} checked={sendMode === "queue"} onChange={() => setSendMode("queue")} />{tr("等当前步骤结束")}</label>
            <label><input type="radio" name={deliveryModeName} checked={sendMode === "steer"} onChange={() => setSendMode("steer")} />{tr("立刻调整")}</label>
          </fieldset>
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
            aria-label={tr("补充说明")}
            value={draft}
            disabled={sending}
            placeholder={
              isActive
                ? tr("给任务补充说明…")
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
