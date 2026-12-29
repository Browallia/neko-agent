import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import type { SubscribeEvents } from "./use-events";

type LatestRelease = {
  version: string;
  published_at?: string | null;
  highlights: string[];
  highlights_truncated?: boolean;
  notes_url?: string | null;
  breaking?: boolean;
  requires_manual_upgrade?: boolean;
};

type VersionInfo = {
  current_version: string;
  latest_version: string | null;
  latest_release?: LatestRelease | null;
  disk_version?: string | null;
  restart_required?: boolean;
  build_drift?: boolean;
  disk_build_id?: string;
  disk_schema_version?: number | null;
  schema_drift?: boolean;
  can_restart?: boolean;
  can_cancel_restart?: boolean;
  restart_block_reason?: "auth" | "readonly" | "requires_policy" | null;
  restart_status?: { id: string; status: string; phase?: string; busy_reasons?: string[]; active_subtasks?: number } | null;
  update_available: boolean;
  can_check: boolean;
  can_apply: boolean;
  deploy_mode?: string;
  update_block_reason?: "windows_manual";
  manual_update_commands?: string[];
  last_error: string | null;
  pending_update: {
    status?: string;
    target_version?: string;
    error?: string;
    rollback_error?: string;
  };
};

type Action = "check" | "apply" | "cancel" | "restart" | "cancelRestart" | "deferRestart" | "checkpoint";
type Api = (path: string, options?: RequestInit) => Promise<Response>;

const stages: Record<string, string> = {
  get downloading() { return tr("正在校验更新包和准备依赖"); },
  get staged() { return tr("更新已准备就绪"); },
  get draining() { return tr("等待会话、任务和审批结束"); },
  get cutover() { return tr("正在切换版本"); },
  get verifying() { return tr("正在核验新版"); },
  get verified() { return tr("更新完成"); },
  get rollback_draining() { return tr("等待会话、任务和审批结束后回滚"); },
  get rolling_back() { return tr("正在回滚"); },
  get rollback_verifying() { return tr("正在核验旧版"); },
  get rolled_back() { return tr("已恢复到旧版"); },
  get failed() { return tr("更新失败"); },
  get interrupted() { return tr("更新进程已中断"); },
  get cancelled() { return tr("更新已取消"); },
  get cancelling() { return tr("正在取消"); },
};
const cancellable = new Set(["downloading", "staged", "draining"]);
const active = new Set([
  ...cancellable, "cutover", "verifying", "rollback_draining", "rolling_back", "rollback_verifying", "cancelling",
]);
const unsuccessful = new Set(["failed", "rolled_back", "cancelled", "interrupted"]);
const dismissedKey = "neko_dismissed_update_version";

export function canPrepareUpdate(info: VersionInfo | undefined, latest: string | null) {
  const release = info?.latest_release;
  return Boolean(info?.restart_required && info.disk_version === latest && latest && info.can_apply
    && !info.build_drift && !info.schema_drift
    && (!info.restart_status || ["cancelled", "verified"].includes(info.restart_status.status))
    && !(release?.version === latest && (release.breaking || release.requires_manual_upgrade)));
}

export function useVersionUpdate(
  enabled: boolean, api: Api, subscribe: SubscribeEvents, onManualUpdate: (active: boolean) => void,
) {
  const [info, setInfo] = useState<VersionInfo>();
  const [actionError, setActionError] = useState<{ kind: Action; message: string }>();
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState<Action>();
  const [checked, setChecked] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [showOutcome, setShowOutcome] = useState(false);
  const [dismissed, setDismissed] = useState(() => {
    try { return window.localStorage.getItem(dismissedKey); } catch { return null; }
  });
  const [restartSuggested, setRestartSuggested] = useState(false);
  const [dismissedRestart, setDismissedRestart] = useState("");
  const [reconnecting, setReconnecting] = useState(false);
  const run = useRef<(kind: Action) => Promise<void>>(async () => {});

  useEffect(() => {
    if (!enabled) {
      setInfo(undefined);
      setBusy(undefined);
      setChecked(false);
      setCancelling(false);
      setShowOutcome(false);
      setActionError(undefined);
      setLoadError("");
      setDismissedRestart("");
      setRestartSuggested(false);
      setReconnecting(false);
      onManualUpdate(false);
      return;
    }
    const lifecycle = new AbortController();
    let read: AbortController | undefined;
    let acting = false;
    let refreshAfterAction = false;
    let previousRestartId: string | undefined;
    let previousTransaction: VersionInfo["pending_update"] | undefined;

    function accept(data: VersionInfo) {
      const transaction = data.pending_update;
      const status = transaction.status || "";
      const newStage = stages[status] && previousTransaction &&
        (previousTransaction.status !== transaction.status ||
          previousTransaction.target_version !== transaction.target_version);
      if (active.has(status) || newStage) setShowOutcome(true);
      if (newStage) {
        setActionError(error => error?.kind === "apply" ? undefined : error);
      }
      previousTransaction = transaction;
      previousRestartId = data.restart_status?.id;
      setInfo(data);
      setLoadError("");
      if (!cancellable.has(status)) setCancelling(false);
      if (unsuccessful.has(status)) onManualUpdate(false);
    }

    async function load() {
      if (acting) {
        refreshAfterAction = true;
        return;
      }
      read?.abort();
      const request = new AbortController();
      read = request;
      try {
        const response = await api("version", { signal: request.signal });
        const data = await response.json() as VersionInfo;
        if (!request.signal.aborted) accept(data);
      } catch (error) {
        if (!request.signal.aborted) setLoadError((error as Error).message);
      }
    }

    run.current = async (kind) => {
      if (acting || lifecycle.signal.aborted) return;
      acting = true;
      read?.abort();
      setBusy(kind);
      setActionError(undefined);
      if (kind === "check") setChecked(false);
      if (kind === "restart") setDismissedRestart("");
      if (kind === "apply") {
        setShowOutcome(true);
        onManualUpdate(true);
      }
      try {
        const path = kind === "restart" ? "system/restart"
          : kind === "checkpoint" ? "system/restart/checkpoint"
          : kind === "cancelRestart" || kind === "deferRestart" ? "system/restart/cancel" : "system/update/" + kind;
        const send = (id?: string) => api(path, {
          method: "POST",
          signal: lifecycle.signal,
          ...((kind === "cancelRestart" || kind === "checkpoint" || kind === "deferRestart") && {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id, ...(kind === "checkpoint" && { confirmed: true }), ...(kind === "deferRestart" && { defer: true }) }),
          }),
        });
        const response = await send(previousRestartId).catch(async error => {
          if (kind !== "cancelRestart" || error?.status !== 409) throw error;
          const fresh: VersionInfo = await (await api("version", { signal: lifecycle.signal })).json();
          const current = fresh.restart_status?.id;
          if (!fresh.can_cancel_restart || !current || current === previousRestartId) throw error;
          return send(current);
        });
        const data = await response.json();
        if (lifecycle.signal.aborted) return;
        if (kind === "restart") setRestartSuggested(false);
        if (kind === "check") {
          accept(data);
          setChecked(true);
        } else if (kind === "apply") {
          setInfo(current => current && {
            ...current, pending_update: { status: data.status, target_version: data.target_version },
          });
        } else if (kind === "cancel") {
          setCancelling(true);
          onManualUpdate(false);
        }
      } catch (error) {
        if (lifecycle.signal.aborted) return;
        if (kind === "apply") onManualUpdate(false);
        const message = kind === "restart" ? (error as { status?: number })?.status === 429
          ? tr("刚刚已安排过重启，请等一分钟再试。") : tr("暂时无法发起重启，请稍后再试。")
          : kind === "cancelRestart" ? tr("暂时无法取消重启，请稍后再试。") : (error as Error).message;
        setActionError({ kind, message });
      } finally {
        acting = false;
        if (!lifecycle.signal.aborted) {
          setBusy(undefined);
          if (kind !== "check" || refreshAfterAction) void load();
          refreshAfterAction = false;
        }
      }
    };

    const unsubscribe = subscribe(({ type }) => {
      if (type === "restart_suggested") {
        setRestartSuggested(true);
        setDismissedRestart("");
      }
      if (type === "server_restarting") setReconnecting(true);
      if (type === "sync" || type === "offline") setReconnecting(false);
      if (type === "sync" || type === "update_status") void load();
    });
    void load();
    return () => { lifecycle.abort(); read?.abort(); unsubscribe(); };
  }, [enabled, api, subscribe, onManualUpdate]);

  const latest = info?.update_available ? info.latest_version : null;
  const transaction = info?.pending_update;
  const status = cancelling ? "cancelling" : transaction?.status || "";
  const pending = active.has(status);
  const applyError = actionError?.kind === "apply" ? actionError.message : undefined;
  const updating = pending || busy === "apply";
  const showTransaction = updating || (showOutcome && Boolean(stages[status] || applyError));
  const noticeVersion = showTransaction && busy !== "apply" && !applyError
    ? transaction?.target_version || latest : latest;

  const restart = info?.restart_status;
  const waiting = restart?.status === "restart_pending" || restart?.status === "scheduled" || restart?.status === "draining";
  const switching = (reconnecting && !updating) || restart?.status === "stopping" || restart?.status === "starting"
    || restart?.status === "verifying" || restart?.status === "rolling_back";
  const restartFailed = restart?.status === "failed" || restart?.status === "rolled_back";
  const timedOut = restart?.status === "deferred_busy";
  const restartNeeded = Boolean(restartSuggested || info?.restart_required || info?.build_drift || info?.schema_drift || timedOut || restartFailed);
  const prepareUpdate = canPrepareUpdate(info, latest);
  const restartKey = JSON.stringify([restart?.id, restart?.status, info?.disk_build_id, info?.disk_version, info?.disk_schema_version]);
  const restartNotice = busy === "restart" ? tr("正在安排重启…")
    : switching ? tr("正在重启，连接恢复后会自动继续。") + (restart?.phase ? ` · ${restart.phase}` : "")
    : waiting ? tr("正在等待当前工作完成后重启")
      + (restart.active_subtasks ? tr("（还有 {0} 项任务进行中）", restart.active_subtasks) : "")
      + (restart.phase ? ` · ${restart.phase}` : "")
      + (restart.busy_reasons?.length ? ` · ${restart.busy_reasons.join("、")}` : "")
      + tr("。发消息可推迟重启。")
    : restartKey === dismissedRestart ? ""
    : timedOut ? tr("等了太久，服务暂未重启。你可以稍后再试。")
    : restartFailed ? tr("服务重启未成功，可以再试一次。")
    : updating ? ""
    : prepareUpdate ? ""
    : restartSuggested ? tr("子任务建议重启，尚未安排。")
    : info?.restart_required || info?.schema_drift ? tr("更新已就绪，重启后生效。")
    : info?.build_drift ? tr("界面已有新改动，重启后生效。") : "";
  const restartError = actionError?.kind === "restart" || actionError?.kind === "cancelRestart" || actionError?.kind === "deferRestart" || actionError?.kind === "checkpoint"
    ? actionError.message : undefined;

  return {
    info, latest, busy, checked,
    restartNotice, restartNeeded, switchingNow: reconnecting,
    restartError,
    canCancelRestart: Boolean((info?.can_cancel_restart ?? info?.can_restart) && waiting && !switching),
    restartLabel: restartNeeded && info?.can_restart && !waiting && !switching && !updating && !prepareUpdate
      ? timedOut ? tr("重新平滑重启") : restartFailed ? tr("重试重启") : tr("平滑重启") : "",
    canDismissRestart: !waiting && !switching && busy !== "restart",
    dismissRestart: () => { setRestartSuggested(false); setDismissedRestart(restartKey); },
    pending,
    canCancel: Boolean(info?.can_apply && cancellable.has(status)),
    stage: stages[status],
    error: (restartError ? undefined : actionError?.message) || loadError || info?.last_error || info?.pending_update.error,
    applyError,
    action: (kind: Action) => run.current(kind),
    noticeVersion,
    announce: showTransaction || Boolean(latest && latest !== dismissed),
    dismiss: () => {
      if (updating) return;
      setShowOutcome(false);
      if (!noticeVersion) return;
      setDismissed(noticeVersion);
      try { window.localStorage.setItem(dismissedKey, noticeVersion); } catch { /* Keep dismissal for this session. */ }
    },
  };
}

export type VersionUpdate = ReturnType<typeof useVersionUpdate>;
