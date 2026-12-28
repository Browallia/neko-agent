import { useState, type FormEvent } from "react";
import { tr } from "../i18n/index.ts";
import { contextSettingsChanged, type ContextSettings } from "./context-compact";
import { SettingsSection } from "./settings-section";

export function RotationSettings({ settings, busy, save }: {
  settings: ContextSettings;
  busy: boolean;
  save: (patch: { context_rotate_max_tokens: number | null; context_idle_rotate_hours: number }) => Promise<void>;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);
  const max = settings.context_rotate_max_tokens || "";
  const idle = settings.context_idle_rotate_hours;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const tokens = String(form.get("tokens") ?? "");
    const hours = String(form.get("hours") ?? "");
    if (saving || busy || !contextSettingsChanged(tokens, hours, settings)) return;
    setSaving(true);
    setError(false);
    try {
      await save({ context_rotate_max_tokens: tokens ? Number(tokens) : null, context_idle_rotate_hours: Number(hours) });
    } catch { setError(true); }
    finally { setSaving(false); }
  }
  return <SettingsSection id="rotation" label={tr("上下文轮转")} value={max ? `${max} tokens` : "70%"}>
    <form className="card web-search-settings" key={`${max}:${idle}`} onSubmit={event => void submit(event)}>
      <label><span>{tr("Token 上限")}</span><input name="tokens" defaultValue={max} type="number" min={4096} placeholder="70%" disabled={saving || busy} /></label>
      <label><span>{tr("无对话多久后整理（小时）")}</span><input name="hours" defaultValue={idle} type="number" required min={0} max={8760} disabled={saving || busy} /></label>
      <p>{tr("Token 上限留空时按模型窗口的 70% 自动整理。闲置时间填 0 表示关闭闲置整理。")}</p>
      <button type="submit" disabled={saving || busy}>{saving ? tr("保存中…") : tr("保存设置")}</button>
      {error && <p role="alert">{tr("没能保存，请再试一次")}</p>}
    </form>
  </SettingsSection>;
}
