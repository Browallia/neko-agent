import { ChevronRight, Info } from "lucide-react";
import type { VersionUpdate } from "../hooks/use-version-update";
import { DialogClose, ModalDialog } from "./modal-dialog";
import "./update-banner.css";

function displayVersion(version: string) {
  return version.startsWith("v") ? version : "v" + version;
}

export function UpdateBanner({ build, onRefresh }: { build: string; onRefresh: () => void }) {
  return (
    <section className="update-banner" aria-label="界面更新">
      <span role="status">{build === "reload" ? "部分界面资源需要重新加载" : "Neko 界面已更新"}</span>
      <button type="button" className="pill update-primary" onClick={onRefresh}>刷新界面</button>
    </section>
  );
}

export function VersionNotice({ build, onRefresh, update, onOpen }: {
  build: string;
  onRefresh: () => void;
  update: VersionUpdate;
  onOpen: () => void;
}) {
  if (build) return <UpdateBanner build={build} onRefresh={onRefresh} />;
  if (!update.announce) return null;

  const transaction = update.info?.pending_update;
  const version = update.noticeVersion;
  const updating = update.pending || update.busy === "apply";
  const canApply = update.info?.can_apply && update.latest && version === update.latest;
  const relevant = !transaction?.target_version || transaction.target_version === version;
  const stage = update.busy === "apply" ? "正在发起更新" : relevant ? update.stage : "";
  const error = update.applyError || (relevant && (transaction?.error || transaction?.rollback_error));

  return (
    <section className="update-banner release-notice" aria-label="新版本更新">
      <span role="status">{version
        ? (version === update.latest ? "发现新版本 " : "应用更新 ") + displayVersion(version)
        : "应用更新"}{stage && " · " + stage}</span>
      <div className="release-actions">
        <button type="button" className="pill" disabled={updating} onClick={update.dismiss}>忽略</button>
        <button type="button" className="pill update-primary"
          disabled={Boolean(canApply && (update.busy || update.pending))}
          onClick={canApply ? () => void update.action("apply") : onOpen}>
          {canApply ? "更新" : "查看详情"}
        </button>
      </div>
      {error && <span className="release-error" role="alert">{error}</span>}
    </section>
  );
}

export function SidebarVersionButton({ update, onOpen }: {
  update: VersionUpdate;
  onOpen: () => void;
}) {
  const version = update.info?.current_version;
  const label = version ? displayVersion(version) : "版本";
  const canCheck = update.info?.can_check && !update.pending;
  const hint = update.latest ? "有新版本" : canCheck ? "检查更新" : "查看详情";
  const description = label + " · " + hint;
  return (
    <button type="button" className="sidebar-footer-row sidebar-version" aria-haspopup="dialog"
      aria-label={description} title={description} data-update={Boolean(update.latest)} onClick={() => {
        onOpen();
        if (canCheck && !update.latest) void update.action("check");
      }}>
      <Info className="sidebar-version-icon" aria-hidden="true" />
      <span className="sidebar-version-number">{label}</span>
      <span className="sidebar-version-meta" aria-hidden="true">
        {update.latest && <span className="sidebar-version-dot" />}
        <span className="sidebar-version-hint">{hint}</span>
        <ChevronRight className="sidebar-footer-arrow sidebar-version-arrow" aria-hidden="true" />
      </span>
    </button>
  );
}

export function VersionDialog({ open, onDismiss, build, onRefresh, update }: {
  open: boolean;
  onDismiss: () => void;
  build: string;
  onRefresh: () => void;
  update: VersionUpdate;
}) {
  return (
    <ModalDialog open={open} className="version-dialog" aria-label="应用版本" onDismiss={onDismiss}>
      <header>
        <h2>应用版本</h2>
        <div className="spacer" />
        <DialogClose />
      </header>
      <div className="version-dialog-body">
        {open && build && <UpdateBanner build={build} onRefresh={onRefresh} />}
        <VersionPanel update={update} />
      </div>
    </ModalDialog>
  );
}

export function VersionPanel({ update }: { update: VersionUpdate }) {
  const { info, latest, busy, pending, canCancel, checked, stage, error, action } = update;
  const canCheck = info?.can_check ?? Boolean(error);
  const status = busy === "check" ? "正在检查更新"
    : busy === "apply" ? "正在发起更新"
    : stage || (checked && !latest && !error ? "已是最新版本" : "");

  return (
    <section className="card version-panel">
      <b>应用版本{info?.current_version && " " + displayVersion(info.current_version)}</b>
      {latest && <p>可更新到 {displayVersion(latest)}</p>}
      {status && <p role="status">{status}</p>}
      {error && <p role="alert">{error}</p>}
      {info?.pending_update.rollback_error && <p role="alert">{info.pending_update.rollback_error}</p>}
      {latest && !info?.can_apply && (
        info?.deploy_mode === "external" || !info?.can_check
          ? <p>当前会话无法从网页安装，请联系部署管理员更新。</p>
          : <p>网页更新不可用。对于 systemd 等托管的服务，请在托管器外的安装目录运行 <code>python -m backend.ops.updater apply</code>。需要手动迁移的版本请按发布说明操作。</p>
      )}
      <div className="row">
        <button type="button" className="pill" disabled={Boolean(busy) || !canCheck || pending}
          onClick={() => void action("check")}>检查更新</button>
        {latest && info?.can_apply && <button type="button" className="pill"
          disabled={Boolean(busy) || pending} onClick={() => void action("apply")}>一键平滑更新</button>}
        {canCancel && <button type="button" className="pill"
          disabled={Boolean(busy)} onClick={() => void action("cancel")}>取消更新</button>}
      </div>
    </section>
  );
}
