import { useEffect, useState } from "react";
import type { SubscribeEvents } from "../hooks/use-events";
import "./update-banner.css";

export function UpdateBanner({ build, onRefresh }: { build: string; onRefresh: () => void }) {
  return (
    <section className="update-banner" aria-label="界面更新">
      <span role="status">{build === "reload" ? "部分界面资源需要重新加载" : "Neko 界面已更新"}</span>
      <button type="button" className="pill" onClick={onRefresh}>刷新界面</button>
    </section>
  );
}

type VersionInfo = {
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  can_check: boolean;
  can_apply: boolean;
  last_error: string | null;
  pending_update: { status?: string; error?: string; rollback_error?: string };
};

const stages: Record<string, string> = {
  downloading: "正在校验更新包和准备依赖",
  staged: "更新已准备就绪",
  draining: "等待会话、任务和审批结束",
  cutover: "正在切换版本",
  verifying: "正在核验新版",
  verified: "更新完成",
  rolling_back: "正在回滚",
  rollback_verifying: "正在核验旧版",
  rolled_back: "已恢复到旧版",
  failed: "更新失败",
  interrupted: "更新进程已中断",
  cancelled: "更新已取消",
  cancelling: "正在取消",
};
const cancellable = new Set(["downloading", "staged", "draining"]);

export function VersionPanel({ api, subscribe, onManualUpdate }: {
  api: (path: string, options?: RequestInit) => Promise<Response>;
  subscribe: SubscribeEvents;
  onManualUpdate: (active: boolean) => void;
}) {
  const [info, setInfo] = useState<VersionInfo>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [requested, setRequested] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    async function load() {
      try {
        const response = await api("version", { signal: abort.signal });
        const data = await response.json() as VersionInfo;
        if (!abort.signal.aborted) {
          setInfo(data);
          setRequested(current => current === "cancelling" && cancellable.has(data.pending_update.status || "") ? current : "");
          if (["failed", "rolled_back", "cancelled", "interrupted"].includes(data.pending_update.status || "")) {
            onManualUpdate(false);
          }
        }
      } catch (err) {
        if (!abort.signal.aborted) setError((err as Error).message);
      }
    }
    void load();
    const unsubscribe = subscribe(({ type }) => {
      if (type === "sync" || type === "update_status") void load();
    });
    return () => { abort.abort(); unsubscribe(); };
  }, [api, subscribe, onManualUpdate]);

  async function action(kind: "check" | "apply" | "cancel") {
    setBusy(true);
    setError("");
    if (kind === "apply") onManualUpdate(true);
    try {
      const response = await api("system/update/" + kind, { method: "POST" });
      const data = await response.json();
      if (kind === "check") setInfo(data);
      else setRequested(kind === "cancel" ? "cancelling" : data.status);
      if (kind === "cancel") onManualUpdate(false);
    } catch (err) {
      if (kind === "apply") onManualUpdate(false);
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const status = requested || info?.pending_update.status || "";
  const pending = cancellable.has(status) || ["cutover", "verifying", "cancelling", "rolling_back", "rollback_verifying"].includes(status);
  return (
    <section className="card">
      <b>应用版本{info && " " + info.current_version}</b>
      {info?.update_available && <p>可更新到 {info.latest_version}</p>}
      {stages[status] && <p role="status">{stages[status]}</p>}
      {(error || info?.last_error) && <p role="alert">{error || info?.last_error}</p>}
      {info?.pending_update.error && <p role="alert">{info.pending_update.error}</p>}
      {info?.pending_update.rollback_error && <p role="alert">{info.pending_update.rollback_error}</p>}
      <div className="row">
        <button type="button" className="pill" disabled={busy || !info?.can_check}
          onClick={() => void action("check")}>检查更新</button>
        {info?.update_available && info.can_apply && <button type="button" className="pill"
          disabled={busy || pending} onClick={() => void action("apply")}>一键平滑更新</button>}
        {cancellable.has(status) && info?.can_apply && <button type="button" className="pill"
          disabled={busy} onClick={() => void action("cancel")}>取消更新</button>}
      </div>
    </section>
  );
}
