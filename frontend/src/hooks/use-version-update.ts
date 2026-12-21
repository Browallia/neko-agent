import { useEffect, useRef, useState } from "react";
import type { SubscribeEvents } from "./use-events";

type VersionInfo = {
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  can_check: boolean;
  can_apply: boolean;
  deploy_mode?: string;
  last_error: string | null;
  pending_update: {
    status?: string;
    target_version?: string;
    error?: string;
    rollback_error?: string;
  };
};

type Action = "check" | "apply" | "cancel";
type Api = (path: string, options?: RequestInit) => Promise<Response>;

const stages: Record<string, string> = {
  downloading: "正在校验更新包和准备依赖",
  staged: "更新已准备就绪",
  draining: "等待会话、任务和审批结束",
  cutover: "正在切换版本",
  verifying: "正在核验新版",
  verified: "更新完成",
  rollback_draining: "等待会话、任务和审批结束后回滚",
  rolling_back: "正在回滚",
  rollback_verifying: "正在核验旧版",
  rolled_back: "已恢复到旧版",
  failed: "更新失败",
  interrupted: "更新进程已中断",
  cancelled: "更新已取消",
  cancelling: "正在取消",
};
const cancellable = new Set(["downloading", "staged", "draining"]);
const active = new Set([
  ...cancellable, "cutover", "verifying", "rollback_draining", "rolling_back", "rollback_verifying", "cancelling",
]);
const unsuccessful = new Set(["failed", "rolled_back", "cancelled", "interrupted"]);
const dismissedKey = "neko_dismissed_update_version";

export function useVersionUpdate(
  enabled: boolean, api: Api, subscribe: SubscribeEvents, onManualUpdate: (active: boolean) => void,
) {
  const [info, setInfo] = useState<VersionInfo>();
  const [actionError, setActionError] = useState<{ kind: Action; message: string }>();
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState<Action>();
  const [checked, setChecked] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [dismissed, setDismissed] = useState(() => {
    try { return window.localStorage.getItem(dismissedKey); } catch { return null; }
  });
  const run = useRef<(kind: Action) => Promise<void>>(async () => {});

  useEffect(() => {
    if (!enabled) {
      setInfo(undefined);
      setBusy(undefined);
      setChecked(false);
      setCancelling(false);
      setActionError(undefined);
      setLoadError("");
      onManualUpdate(false);
      return;
    }
    const lifecycle = new AbortController();
    let read: AbortController | undefined;
    let acting = false;
    let refreshAfterAction = false;

    function accept(data: VersionInfo) {
      const status = data.pending_update.status || "";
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
      if (kind === "apply") onManualUpdate(true);
      try {
        const response = await api("system/update/" + kind, { method: "POST", signal: lifecycle.signal });
        const data = await response.json();
        if (lifecycle.signal.aborted) return;
        if (kind === "check") {
          accept(data);
          setChecked(true);
        } else if (kind === "apply") {
          setInfo(current => current && {
            ...current, pending_update: { status: data.status, target_version: data.target_version },
          });
        } else {
          setCancelling(true);
          onManualUpdate(false);
        }
      } catch (error) {
        if (lifecycle.signal.aborted) return;
        if (kind === "apply") onManualUpdate(false);
        setActionError({ kind, message: (error as Error).message });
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
      if (type === "sync" || type === "update_status") void load();
    });
    void load();
    return () => { lifecycle.abort(); read?.abort(); unsubscribe(); };
  }, [enabled, api, subscribe, onManualUpdate]);

  const latest = info?.update_available ? info.latest_version : null;
  const status = cancelling ? "cancelling" : info?.pending_update.status || "";

  return {
    info, latest, busy, checked,
    pending: active.has(status),
    canCancel: Boolean(info?.can_apply && cancellable.has(status)),
    stage: stages[status],
    error: actionError?.message || loadError || info?.last_error || info?.pending_update.error,
    applyError: actionError?.kind === "apply" ? actionError.message : undefined,
    action: (kind: Action) => run.current(kind),
    announce: Boolean(latest && latest !== dismissed),
    dismiss: () => {
      if (!latest) return;
      setDismissed(latest);
      try { window.localStorage.setItem(dismissedKey, latest); } catch { /* Keep dismissal for this session. */ }
    },
  };
}

export type VersionUpdate = ReturnType<typeof useVersionUpdate>;
