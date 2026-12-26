import { tr } from "../i18n/index.ts";
import { useState, type ReactNode } from "react";

import { QrCode } from "./qr-code";
import { httpsUrl, PluginSetupGuide, type SetupGuide } from "./plugin-setup-guide";

export type StatusPanel = {
  badge?: { label?: string; tone?: string };
  phase?: string;
  summary?: string;
  access_url?: { label?: string; url?: string; show_qr?: boolean; ephemeral?: boolean };
  alerts?: { tone?: string; text?: string }[];
  checklist?: { id?: string; label?: string; status?: string; detail?: string }[];
  logs?: string[];
  setup_guide?: SetupGuide;
};

const checkLabels: Record<string, string> = { get pass() { return tr("通过"); }, get fail() { return tr("失败"); }, get warn() { return tr("警告"); }, get skip() { return tr("跳过"); }, get pending() { return tr("待检查"); } };
const phaseLabels: Record<string, string> = {
  get stopped() { return tr("已停止"); },
  get starting() { return tr("启动中"); },
  get running() { return tr("运行中"); },
  get reconnecting() { return tr("重连中"); },
  get degraded() { return tr("运行异常"); },
  get error() { return tr("运行失败"); },
};

export function hasPluginDiagnostics(panel?: StatusPanel | null) {
  return Boolean(panel && (httpsUrl(panel.access_url?.url) || panel.setup_guide
    || (Array.isArray(panel.alerts) && panel.alerts.some((alert) => typeof alert?.text === "string" && alert.text.trim()))
    || (Array.isArray(panel.checklist) && panel.checklist.some((check) => typeof check?.label === "string" && check.label.trim()))
    || (Array.isArray(panel.logs) && panel.logs.some((line) => typeof line === "string" && line.trim()))));
}

export function PluginStatusPanel({ panel, description, fallbackBadge, onAction, canAct }: {
  panel: StatusPanel;
  description: string;
  fallbackBadge: ReactNode;
  onAction?: (id: string) => void;
  canAct?: (id: string) => boolean;
}) {
  const access = panel.access_url;
  const url = httpsUrl(access?.url);
  const badge = typeof panel.badge?.label === "string" && panel.badge.label.trim();
  const phase = typeof panel.phase === "string" && panel.phase.trim();
  const alerts = Array.isArray(panel.alerts) ? panel.alerts : [];
  const checks = Array.isArray(panel.checklist) ? panel.checklist : [];
  const logs = Array.isArray(panel.logs) ? panel.logs : [];
  const [copyMessage, setCopyMessage] = useState("");

  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setCopyMessage(tr("地址已复制"));
    } catch {
      setCopyMessage(tr("复制失败，请手动复制地址"));
    }
  }

  return (
    <section className="plugin-group plugin-status-panel" aria-label={tr("插件状态")}>
      <div className="plugin-status-summary">
        {badge ? <strong data-tone={panel.badge?.tone}>{badge}</strong>
          : phase ? <strong>{Object.hasOwn(phaseLabels, phase) ? phaseLabels[phase] : phase}</strong>
          : fallbackBadge}
        <p>{typeof panel.summary === "string" ? panel.summary : description}</p>
      </div>
      <div className="plugin-status-controls">
        {panel.setup_guide && <PluginSetupGuide guide={panel.setup_guide}
          onAction={onAction} canAct={canAct} folded />}
        {(url || alerts.length || checks.length || logs.length) ? (
          <div className="plugin-diagnostics">
            {url && (
              <div className="plugin-access">
                {typeof access?.label === "string" && <strong>{access.label}</strong>}
                <a href={url} target="_blank" rel="noopener noreferrer">{url}</a>
                <button type="button" className="pill" onClick={() => void copy()}>{tr("复制地址")}</button>
                {copyMessage && <small role="status">{copyMessage}</small>}
                {access?.ephemeral === true && <p>{tr("此地址会随服务重启变更。")}</p>}
                {access?.show_qr === true && <QrCode url={url} className="plugin-qr" />}
              </div>
            )}
            {alerts.map((alert, index) =>
              typeof alert?.text === "string" && <p key={index} data-tone={alert.tone}>{alert.text}</p>)}
            {checks.length > 0 && (
              <ul className="plugin-checklist">
                {checks.map((check, index) => typeof check?.label === "string" && (
                  <li key={index}>
                    <span>{check.label}</span>
                    {typeof check.status === "string" && (
                      <strong data-tone={check.status} title={check.status}>
                        {Object.hasOwn(checkLabels, check.status) ? checkLabels[check.status] : tr("状态未知")}
                      </strong>
                    )}
                    {typeof check.detail === "string" && <small>{check.detail}</small>}
                  </li>
                ))}
              </ul>
            )}
            {logs.length > 0 && (
              <pre>{logs.filter((line) => typeof line === "string").join("\n")}</pre>
            )}
          </div>
        ) : null}
      </div>
    </section>
  );
}
