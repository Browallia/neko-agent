import { tr } from "../i18n/index.ts";
import { canPrepareUpdate, type VersionUpdate } from "../hooks/use-version-update.ts";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import "./update-banner.css";

function displayVersion(version: string) {
  return version.startsWith("v") ? version : "v" + version;
}

function safeNotesUrl(value?: string | null) {
  if (typeof value !== "string" || !/^https:\/\/[^/]/.test(value) || value.length > 4096 || /[\s\\]/u.test(value)
    || Array.from(value).some(char => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127)) return null;
  try {
    const url = new URL(value);
    if (url.hostname && !url.username && !url.password && !url.port && !url.hash) return url.href;
  } catch { /* Invalid external link: keep the notes as plain text. */ }
  return null;
}

function matchingRelease(info: VersionUpdate["info"], latest: VersionUpdate["latest"]) {
  return latest && info?.latest_release?.version === latest ? info.latest_release : null;
}

function releaseHighlights(release: ReturnType<typeof matchingRelease>) {
  return Array.isArray(release?.highlights)
    ? release.highlights.filter(item => typeof item === "string" && item.trim()).slice(0, 4)
    : [];
}

function releaseDate(value?: string | null) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(value)
    || !Number.isFinite(Date.parse(value))) return null;
  const date = value.slice(0, 10);
  const utc = new Date(`${date}T00:00:00Z`);
  return !date.startsWith("0000") && Number.isFinite(utc.getTime()) && utc.toISOString().slice(0, 10) === date
    ? date : null;
}

function needsManualUpgrade(release: ReturnType<typeof matchingRelease>) {
  return release?.breaking || release?.requires_manual_upgrade;
}

export function UpdateBanner({ build, onRefresh }: { build: string; onRefresh: () => void }) {
  return (
    <section className="update-banner" aria-label={tr("界面更新")}>
      <span role="status">{build === "reload" ? tr("部分界面资源需要重新加载") : tr("Neko 界面已更新")}</span>
      <button type="button" className="pill update-primary" onClick={onRefresh}>{tr("刷新界面")}</button>
    </section>
  );
}

export function VersionNotice({ build, onRefresh, update, onOpen }: {
  build: string;
  onRefresh: () => void;
  update: VersionUpdate;
  onOpen: () => void;
}) {
  if (update.restartNotice) return <RestartBanner update={update} />;
  if (build) return <UpdateBanner build={build} onRefresh={onRefresh} />;
  if (!update.announce) return null;

  const transaction = update.info?.pending_update;
  const version = update.noticeVersion;
  const updating = update.pending || update.busy === "apply";
  const release = matchingRelease(update.info, update.latest);
  const canApply = update.info?.can_apply && update.info.update_block_reason !== "windows_manual"
    && update.latest && version === update.latest && !needsManualUpgrade(release);
  const relevant = !transaction?.target_version || transaction.target_version === version;
  const stage = update.busy === "apply" ? tr("正在发起更新") : relevant ? update.stage : "";
  const firstHighlight = !updating && version === update.latest
    ? releaseHighlights(release)[0] : null;
  const error = update.applyError || (relevant && (transaction?.error || transaction?.rollback_error));

  return (
    <section className="update-banner release-notice" aria-label={tr("新版本更新")}>
      <span role="status">{version
        ? (version === update.latest ? tr("发现新版本 ") : tr("应用更新 ")) + displayVersion(version)
        : tr("应用更新")}{stage && " · " + stage}</span>
      {firstHighlight && <span className="release-preview">{firstHighlight}</span>}
      <div className="release-actions">
        {canApply && <button type="button" className="pill" aria-haspopup="dialog" onClick={onOpen}>{tr("详情")}</button>}
        <button type="button" className="pill" disabled={updating} onClick={update.dismiss}>{tr("忽略")}</button>
        <button type="button" className="pill update-primary"
          disabled={Boolean(canApply && (update.busy || update.pending))}
          onClick={canApply ? () => void update.action("apply") : onOpen}>
          {canApply ? tr("更新") : tr("查看详情")}
        </button>
      </div>
      {error && <span className="release-error" role="alert">{error}</span>}
    </section>
  );
}

function RestartBanner({ update, showRestart = true }: { update: VersionUpdate; showRestart?: boolean }) {
  if (!update.restartNotice) return null;
  return (
    <section className="update-banner release-notice restart-notice" aria-label={tr("服务重启")}>
      <span role="status">{update.restartNotice}</span>
      <div className="release-actions">
        {update.canDismissRestart && <button type="button" className="pill"
          onClick={update.dismissRestart}>{tr("忽略")}</button>}
        {update.canCancelRestart && <>
          <button type="button" className="pill" disabled={Boolean(update.busy)}
            onClick={() => void update.action("deferRestart")}>{tr("继续聊天并推迟重启")}</button>
          <button type="button" className="pill" disabled={Boolean(update.busy)} onClick={() => {
            if (window.confirm(tr("暂停领取新任务，等待正在执行的任务安全结束后重启？"))) void update.action("checkpoint");
          }}>{tr("安全暂停任务并重启")}</button>
        </>}
        {update.canCancelRestart && <button type="button" className="pill"
          disabled={Boolean(update.busy)} onClick={() => void update.action("cancelRestart")}>{tr("取消重启")}</button>}
        {showRestart && update.restartLabel && <button type="button" className="pill update-primary"
          disabled={Boolean(update.busy)} onClick={() => void update.action("restart")}>{update.restartLabel}</button>}
      </div>
      {update.restartError && <span className="release-error" role="alert">{update.restartError}</span>}
    </section>
  );
}

export function SidebarVersionButton({ update, onOpen }: {
  update: VersionUpdate;
  onOpen: () => void;
}) {
  const version = update.info?.current_version;
  const label = version ? displayVersion(version) : tr("版本");
  const canCheck = update.info?.can_check && !update.pending;
  const hint = update.latest ? tr("有新版本") : canCheck ? tr("检查更新") : tr("查看详情");
  const description = label + " · " + hint;
  return (
    <button type="button" className="sidebar-footer-row sidebar-version" aria-haspopup="dialog"
      aria-label={description} title={description} data-update={Boolean(update.latest)} onClick={() => {
        onOpen();
        if (canCheck && !update.latest) void update.action("check");
      }}>
      <span className="sidebar-version-number">{label}</span>
      {update.latest && <span aria-hidden="true" className="sidebar-version-dot" />}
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
    <ModalDialog open={open} sheet className="version-dialog" aria-label={tr("应用版本")} onDismiss={onDismiss}>
      <header data-sheet-header>
        <SheetHandle />
        <h2>{tr("应用版本")}</h2>
        <div className="spacer" />
        <DialogClose />
      </header>
      <div className="version-dialog-body">
        {open && <RestartBanner update={update} showRestart={false} />}
        {open && build && <UpdateBanner build={build} onRefresh={onRefresh} />}
        <VersionPanel update={update} inDialog />
      </div>
    </ModalDialog>
  );
}

export function VersionPanel({ update, inDialog = false }: { update: VersionUpdate; inDialog?: boolean }) {
  const { info, latest, busy, pending, canCancel, checked, stage, error, action } = update;
  const canCheck = info?.can_check ?? Boolean(error);
  const release = matchingRelease(info, latest);
  const highlights = releaseHighlights(release);
  const notesUrl = safeNotesUrl(release?.notes_url);
  const date = releaseDate(release?.published_at);
  const manual = needsManualUpgrade(release);
  const windowsManual = info?.update_block_reason === "windows_manual";
  const canApply = info?.can_apply && !manual && !windowsManual;
  const diskVersion = info?.restart_required ? info.disk_version : null;
  const prepareUpdate = canApply && canPrepareUpdate(info, latest);
  const showManualRestart = update.restartNeeded && !info?.can_restart && !prepareUpdate;
  const restartGuidance = info?.restart_block_reason === "readonly" || info?.restart_block_reason === "requires_policy"
    ? tr("请让管理员在网页之外重启 Neko。")
    : tr("请让管理员在当前工作完成后重新启动 Neko。");
  const webInstallUnavailable = latest && !update.restartNeeded && !canApply && !manual;
  const showManualApply = webInstallUnavailable && info?.can_check && (windowsManual || info.deploy_mode !== "external");
  const status = busy === "check" ? tr("正在检查更新")
    : busy === "apply" ? tr("正在发起更新")
    : stage || (checked && !latest && !error && !update.restartNeeded ? tr("已是最新版本") : "");

  return (
    <section className={inDialog ? "version-panel" : "card version-panel"}>
      <div className="version-panel-content">
        <div className="version-compare">
          {!inDialog && <b>{tr("应用版本")}</b>}
          {info?.current_version && <span>{tr("当前")} {displayVersion(info.current_version)}</span>}
          {latest && <span className="version-target" aria-label={tr("可更新到 {0}", displayVersion(latest))}>
            <span aria-hidden="true">→</span> {displayVersion(latest)}
          </span>}
          {date && <time dateTime={date}>{date}</time>}
        </div>
        {highlights.length > 0 ? (
          <div className="version-highlights">
            <div className="version-highlights-head">
              <b>{tr("更新内容")}</b>
              {notesUrl && <a href={notesUrl} target="_blank" rel="noopener noreferrer">{tr("完整日志 ↗")}</a>}
            </div>
            <ul>{highlights.map((item, index) => <li key={index}><span>{item}</span></li>)}</ul>
          </div>
        ) : notesUrl && latest && (
          <p className="version-notes-link"><a href={notesUrl} target="_blank" rel="noopener noreferrer">
            {tr("查看")} {displayVersion(latest)} {tr("完整发布说明 ↗")}
          </a></p>
        )}
        {manual && <p className="version-warning">{tr("此版本需要手动升级，请先阅读完整发布说明。")}</p>}
        {diskVersion && info && <p className="version-drift">
          {prepareUpdate
            ? tr("本机已下载 {0}，当前运行 {1}。更新前会自动检查界面和所需组件，重启后生效。", displayVersion(diskVersion), displayVersion(info.current_version))
            : tr("本机已下载 {0}，当前运行 {1}。重启后生效。", displayVersion(diskVersion), displayVersion(info.current_version))}
        </p>}
        {!inDialog && !diskVersion && update.restartNotice && <p role="status">{update.restartNotice}</p>}
        {showManualRestart && <p>{restartGuidance}</p>}
        {status && <p role="status">{status}</p>}
        {error && <p role="alert">{error}</p>}
        {info?.pending_update.rollback_error && <p role="alert">{info.pending_update.rollback_error}</p>}
        {webInstallUnavailable && <p>{windowsManual ? tr("Windows 需手动升级。") : tr("当前无法从网页更新，请联系管理员。")}</p>}
        {showManualApply && <details>
          <summary>{tr("查看更新方法")}</summary>
          {windowsManual ? <>
            <p>{tr("先停止 Neko，在安装根目录用 PowerShell 逐条运行以下命令，成功后重新启动。")}</p>
            {info.manual_update_commands?.map(command => <p key={command}><code>{command}</code></p>)}
          </> : <p>{tr("请让管理员在 Neko 所在设备上安装新版本，然后重新启动。")}</p>}
        </details>}
        {!inDialog && update.restartError && <p role="alert">{update.restartError}</p>}
      </div>
      <div className="row">
        {update.restartLabel && <button type="button" className="pill version-apply"
          disabled={Boolean(busy)} onClick={() => void action("restart")}>{update.restartLabel}</button>}
        <button type="button" className="pill" disabled={Boolean(busy) || !canCheck || pending}
          onClick={() => void action("check")}>{tr("检查更新")}</button>
        {latest && canApply && (prepareUpdate || latest !== (update.restartLabel ? diskVersion : null)) && <button type="button"
          className={update.restartLabel ? "pill" : "pill version-apply"}
          disabled={Boolean(busy) || pending} onClick={() => void action("apply")}>{tr("一键平滑更新")}</button>}
        {canCancel && <button type="button" className="pill"
          disabled={Boolean(busy)} onClick={() => void action("cancel")}>{tr("取消更新")}</button>}
      </div>
    </section>
  );
}
