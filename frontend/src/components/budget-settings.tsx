import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";

const fields = [
  { key: "budget_pipeline_tokens", get label() { return tr("一条任务最多用多少模型用量"); }, max: 100_000_000 },
  { key: "budget_pipeline_runs", get label() { return tr("一条任务最多运行几次"); }, max: 10_000 },
  { key: "budget_task_steps", get label() { return tr("一次任务最多执行几步"); }, max: 10_000 },
  { key: "budget_daily_tokens", get label() { return tr("一天最多用多少模型用量"); }, max: 100_000_000 },
  { key: "budget_daily_runs", get label() { return tr("一天最多运行几次"); }, max: 10_000 },
  { key: "budget_dreaming_tokens", get label() { return tr("夜间整理每次最多用多少模型用量"); }, max: 100_000_000 },
  { key: "budget_dreaming_calls", get label() { return tr("夜间整理每次最多调用模型几次"); }, max: 10_000 },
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
  const preset = settings.budget_preset ?? "balanced";
  useEffect(() => setValues(settings), [settings]);

  return (
    <form className="card web-search-settings" onSubmit={(event) => {
      event.preventDefault();
      save({
        budget_preset: "custom",
        ...Object.fromEntries(fields.map(({ key }) => [key, Number(values[key])])),
      });
    }}>
      <b>{tr("后台防烧钱保护")}</b>
      <label>
        <span>{tr("达到上限时暂停后台任务")}</span>
        <input type="checkbox" checked={settings.budget_enabled !== "false"} disabled={busy}
          onChange={event => save({ budget_enabled: event.target.checked })} />
      </label>
      <p>{tr("任务暂停后，已完成的步骤和文件都会保留。你可以在主聊天里选择继续或停下。")}</p>
      <label>
        <span>{tr("后台任务运行上限")}</span>
        <select value={preset} disabled={busy}
          onChange={event => save({ budget_preset: event.target.value })}>
          <option value="strict">{tr("省钱优先")}</option>
          <option value="balanced">{tr("省心默认（推荐）")}</option>
          <option value="relaxed">{tr("重度开发")}</option>
          <option value="custom">{tr("自定义")}</option>
        </select>
      </label>
      <p>{tr("同一条任务的子任务和自动续跑合并计算。每日上限在服务器当地午夜重置，你仍可以在主聊天里正常对话。")}</p>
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
      <p>{tr("夜间整理达到上限后，早报照常生成。订阅执行器按运行次数和步数保护，本机模型只在运行太久时暂停。")}</p>
    </form>
  );
}
