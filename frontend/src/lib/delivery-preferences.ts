import { tr } from "../i18n/index.ts";
import { validClock, wholeBetween } from "./watch-schedules.ts";

export const DELIVERY_PRESETS = [
  { value: "strict", get label() { return tr("克制"); }, limit: 5 },
  { value: "balanced", get label() { return tr("省心（推荐）"); }, limit: 30 },
  { value: "relaxed", get label() { return tr("宽松"); }, limit: 60 },
  { value: "custom", get label() { return tr("自定义上限"); }, limit: null },
] as const;

type Preset = typeof DELIVERY_PRESETS[number]["value"];
const defaults = {
  delivery_gate_enabled: "true", delivery_quiet_enabled: "true",
  delivery_quiet_start: "23:00", delivery_quiet_end: "08:00",
  delivery_daily_preset: "balanced" as Preset, delivery_daily_limit: "30",
  delivery_urgent_reserve: "9", delivery_dedup_hours: "24", delivery_suppress_when_web_active: "true",
};
export type DeliveryPreferences = Partial<typeof defaults>;
type IntegerKey = "delivery_daily_limit" | "delivery_dedup_hours" | "delivery_urgent_reserve";
type BooleanKey = "delivery_gate_enabled" | "delivery_quiet_enabled" | "delivery_suppress_when_web_active";
export type DeliveryPatch = Omit<DeliveryPreferences, IntegerKey | BooleanKey> & Partial<Record<IntegerKey, number> & Record<BooleanKey, boolean>>;

export function deliveryValues(settings: DeliveryPreferences) {
  // Stats also carries other preferences; only compare and save these fields.
  return Object.fromEntries(Object.entries(defaults).map(([key, fallback]) =>
    [key, settings[key as keyof DeliveryPreferences] ?? fallback])) as typeof defaults;
}

export function deliveryPatch(settings: DeliveryPreferences, changes: DeliveryPreferences): DeliveryPatch {
  const saved = deliveryValues(settings);
  const values = { ...saved, ...changes };
  if (values.delivery_gate_enabled === "true" && values.delivery_quiet_enabled === "true" && (
    !validClock(values.delivery_quiet_start) || !validClock(values.delivery_quiet_end) || values.delivery_quiet_start === values.delivery_quiet_end
  )) throw new Error(tr("免打扰的开始与结束时间不能相同。若不需要这个时段，可以关掉它。"));

  const seen = (key: keyof DeliveryPreferences) => values[key] !== saved[key];
  const patch: DeliveryPatch = {};
  for (const key of ["delivery_gate_enabled", "delivery_quiet_enabled", "delivery_suppress_when_web_active"] as const) {
    if (seen(key)) patch[key] = values[key] === "true";
  }
  for (const key of ["delivery_quiet_start", "delivery_quiet_end"] as const) {
    if (seen(key)) {
      if (!validClock(values[key])) throw new Error(tr("请填写完整的免打扰时间。"));
      patch[key] = values[key];
    }
  }
  if (seen("delivery_daily_preset")) patch.delivery_daily_preset = values.delivery_daily_preset;
  if (values.delivery_daily_preset === "custom" && (seen("delivery_daily_preset") || seen("delivery_daily_limit"))) {
    if (!wholeBetween(values.delivery_daily_limit, 1, 100)) throw new Error(tr("每日推送上限须为 1 到 100 条的整数。"));
    patch.delivery_daily_limit = Number(values.delivery_daily_limit);
  }
  if (seen("delivery_dedup_hours")) {
    if (!wholeBetween(values.delivery_dedup_hours, 0, 168)) throw new Error(tr("合并相同提醒的时段须为 0 到 168 小时的整数。"));
    patch.delivery_dedup_hours = Number(values.delivery_dedup_hours);
  }
  if (seen("delivery_urgent_reserve")) {
    if (!wholeBetween(values.delivery_urgent_reserve, 0, 20)) throw new Error(tr("紧急提醒的额外名额须为 0 到 20 的整数。"));
    patch.delivery_urgent_reserve = Number(values.delivery_urgent_reserve);
  }
  return patch;
}
