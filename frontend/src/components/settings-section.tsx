import type { ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { tr } from "../i18n/index.ts";
import "./settings-section.css";

export function enabledText(enabled: boolean) {
  return enabled ? tr("已开启") : tr("已关闭");
}

// Leave the form mounted: closing a section must not discard a draft or reset a save.
export function SettingsSection({ id, label, value, children }: {
  id: string; label: string; value: string; children: ReactNode;
}) {
  return <details className="settings-section" id={`settings-${id}`}>
    <summary>
      <b>{label}</b>
      <span title={value}>{value}</span>
      <ChevronDown aria-hidden="true" />
    </summary>
    <div className="settings-content">{children}</div>
  </details>;
}

export function revealSetting(id: string) {
  const section = document.getElementById(`settings-${id}`);
  if (!(section instanceof HTMLDetailsElement)) return;
  section.open = true;
  section.querySelector("summary")?.focus({ preventScroll: true });
  section.scrollIntoView({ block: "start" });
}
