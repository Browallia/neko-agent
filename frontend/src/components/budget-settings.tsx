import { SettingsSection } from "./settings-section";
import { getLocale, tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";

const fields = [
  { key: "budget_pipeline_tokens", get label() { return tr("单条任务 Token 上限"); }, max: 500_000_000 },
  { key: "budget_pipeline_runs", get label() { return tr("单条任务最多运行次数"); }, max: 10_000 },
  { key: "budget_task_steps", get label() { return tr("单次执行最多步数"); }, max: 10_000 },
  { key: "budget_daily_tokens", get label() { return tr("每日 Token 上限"); }, max: 1_000_000_000 },
  { key: "budget_daily_runs", get label() { return tr("每日最多运行次数"); }, max: 10_000 },
  { key: "budget_dreaming_tokens", get label() { return tr("夜间整理 Token 上限"); }, max: 100_000_000 },
  { key: "budget_dreaming_calls", get label() { return tr("夜间整理最多调用次数"); }, max: 10_000 },
] as const;

type FieldKey = (typeof fields)[number]["key"];
type Preset = "strict" | "balanced" | "relaxed" | "custom";

export type BudgetPreferences = Partial<Record<FieldKey, string>> & {
  budget_enabled?: string;
  budget_preset?: Preset;
  budget_dreaming_cloud_fallback?: string;
};

export function BudgetSettings({ settings, busy, save }: {
  settings: BudgetPreferences;
  busy: boolean;
  save: (patch: Record<string, string | number | boolean>) => void;
}) {
  const [values, setValues] = useState<BudgetPreferences>(settings);
  const format = (value: string) => Number(value).toLocaleString(getLocale());
  const preset = settings.budget_preset ?? "balanced";
  useEffect(() => setValues(settings), [settings]);

  const label = { strict: tr("轻量省用"), balanced: tr("日常默认"), relaxed: tr("重度开发"), custom: tr("自定义") };
  return <SettingsSection id="budget" label={tr("Token 消耗保护")}
    value={settings.budget_enabled === "false" ? tr("已关闭") : label[preset]}>
    <form className="card web-search-settings" onSubmit={(event) => {
      event.preventDefault();
      save({
        budget_preset: "custom",
        ...Object.fromEntries(fields.map(({ key }) => [key, Number(values[key])])),
      });
    }}>
      <label>
        <span>{tr("达到上限时暂停后台任务")}</span>
        <input type="checkbox" checked={settings.budget_enabled !== "false"} disabled={busy}
          onChange={event => save({ budget_enabled: event.target.checked })} />
      </label>
      <p>{tr("暂停后，已完成的内容和文件都会保留。你可以在主聊天里选择继续或停下。")}</p>
      <label>
        <span>{tr("保护档位")}</span>
        <select value={preset} disabled={busy}
          onChange={event => save({ budget_preset: event.target.value })}>
          <option value="strict">{tr("轻量省用")}</option>
          <option value="balanced">{tr("日常默认（推荐）")}</option>
          <option value="relaxed">{tr("重度开发")}</option>
          <option value="custom">{tr("自定义")}</option>
        </select>
      </label>
      <p>{tr("以 Token 消耗为主保护，运行次数和步数用于防卡死。同一任务的自动续跑合并计算，每日额度午夜重置，主聊天随时可用。")}</p>
      {preset !== "custom" && settings.budget_daily_tokens && settings.budget_daily_runs && (
        <p>{tr("每日后台：{0} Token，最多运行 {1} 次。", format(settings.budget_daily_tokens), format(settings.budget_daily_runs))}</p>
      )}
      {preset !== "custom" && settings.budget_dreaming_tokens && settings.budget_dreaming_calls && (
        <p>{tr("每次夜间整理：{0} Token，最多调用 {1} 次。", format(settings.budget_dreaming_tokens), format(settings.budget_dreaming_calls))}</p>
      )}
      {preset === "custom" && (
        <>
          {fields.map(({ key, label, max }) => (
            <label key={key}>
              <span>{label}</span>
              <input type="number" min={1} max={max} required value={values[key] ?? ""} disabled={busy}
                onChange={event => setValues(current => ({ ...current, [key]: event.target.value }))} />
            </label>
          ))}
          <button type="submit" disabled={busy}>{tr("保存自定义上限")}</button>
        </>
      )}
      <label>
        <span>{tr("本机模型不可用时，允许夜间整理改用云端模型")}</span>
        <input type="checkbox" checked={settings.budget_dreaming_cloud_fallback === "true"} disabled={busy}
          onChange={event => save({ budget_dreaming_cloud_fallback: event.target.checked })} />
      </label>
      <p>{tr("夜间整理达到上限后，早报照常生成。云端与订阅模型均计入 Token 保护（缓存上下文按 1 折折算），本机模型只在运行太久时暂停。")}</p>
    </form>
  </SettingsSection>;
}
