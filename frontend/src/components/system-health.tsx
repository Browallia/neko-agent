import { useEffect, useState } from "react";
import { tr } from "../i18n/index.ts";
import { readAgentToken } from "../lib/agent-token.ts";
import { SettingsSection } from "./settings-section";

type Issue = { code: string; errors?: number; critical?: number; count?: number; area?: string; bytes?: number; pages?: number };
type Diagnostics = { issues: Issue[]; last_deep_check: string | null };

export function useSystemHealth(read: (path: string, signal?: AbortSignal) => Promise<Diagnostics>, locked: boolean, open: boolean) {
  const [health, setHealth] = useState<Diagnostics | null>(null);
  useEffect(() => {
    if (locked || !readAgentToken()) { setHealth(null); return; }
    const controller = new AbortController();
    const refresh = () => read("system/health", controller.signal).then(data => {
      if (!controller.signal.aborted) setHealth(Array.isArray(data?.issues) ? data : null);
    }).catch(() => { if (!controller.signal.aborted) setHealth(null); });
    void refresh();
    const timer = window.setInterval(refresh, 30 * 60 * 1000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [read, locked, open]);
  return health;
}

function describe(issue: Issue) {
  switch (issue.code) {
    case "sqlite_integrity": return tr("SQLite 快速检查发现异常");
    case "sqlite_unavailable": return tr("SQLite 快速检查未完成");
    case "service_log_errors": return tr("近期服务日志 · ERROR {0} · CRITICAL {1}", issue.errors ?? 0, issue.critical ?? 0);
    case "orphan_worktrees": return tr("孤儿 Wiki 工作树 · {0}", issue.count ?? 0);
    case "orphan_task_worktrees": return tr("孤儿子任务工作树 · {0}", issue.count ?? 0);
    case "large_tmp": return tr("临时目录体积过大 · {0} · {1} 字节", issue.area ?? "", issue.bytes ?? 0);
    case "tmp_scan_limit": return tr("临时目录扫描达到上限 · {0}", issue.area ?? "");
    case "large_wal": return tr("SQLite WAL 较大 · {0} MiB", Math.ceil((issue.bytes ?? 0) / 1048576));
    case "free_pages": return tr("SQLite 待回收页 · {0}", issue.pages ?? 0);
    default: return issue.code;
  }
}

export function SystemHealth({health}: {health: Diagnostics | null}) {
  const state = !health ? "—" : health.issues.length ? tr("需关注") : "OK";
  return <SettingsSection id="system-health" label={tr("系统诊断")} value={state}>
    <div className="card">{health?.issues.length ? <ul>{health.issues.map((issue,i) => <li key={i}>{describe(issue)}</li>)}</ul> : state}
      {health?.last_deep_check && <small>{tr("最近深度检查 · {0}", new Date(health.last_deep_check).toLocaleString())}</small>}
    </div>
  </SettingsSection>;
}
