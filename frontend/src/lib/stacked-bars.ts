import { shortWeekday } from "../i18n/format.ts";
import { tr } from "../i18n/index.ts";
import type { StackedBarsData, StackedBarsItem, StackedBarsTone } from "./chat-types.ts";

export const STACKED_BAR_MIN_TARGET_WIDTH = 44;
const tones: StackedBarsTone[] = ["deep", "mid", "accent", "warm", "info", "warn"];

export function stackedBarTone(tone: StackedBarsTone | undefined, index: number) {
  // Never interpolate an unchecked plugin value into a CSS property.
  return tone && tones.includes(tone) ? tone : tones[index % tones.length];
}

export function stackedBarDay(item: StackedBarsItem) {
  if (!item.date) return { title: item.label || "", weekday: "", monthDay: "", day: "" };
  const day = new Date(`${item.date}T00:00:00Z`).getUTCDay();
  const weekday = shortWeekday(day);
  return {
    title: [item.date, weekday && tr("周{0}", weekday), item.label].filter(Boolean).join(" "),
    weekday,
    monthDay: item.date.slice(5),
    day: item.date.slice(8),
  };
}

export function stackedBarPage(count: number, capacity: number, anchor: number) {
  if (!count) return { start: 0, end: 0 };
  // Count pages from the latest record so the default page is always full.
  anchor = Math.max(0, Math.min(count - 1, anchor));
  const end = count - Math.floor((count - 1 - anchor) / capacity) * capacity;
  return { start: Math.max(0, end - capacity), end };
}

export function stackedBarParts(chart: StackedBarsData, item: StackedBarsItem, hiddenKey?: string) {
  return chart.series.flatMap((series, index) => {
    if (series.key === hiddenKey) return [];
    const value = Object.hasOwn(item.segments, series.key) ? item.segments[series.key] : 0;
    return [{ ...series, tone: stackedBarTone(series.tone_slot, index), value }];
  });
}

export function stackedBarScale(peak: number) {
  // Leave space for totals above the tallest bar, and use round scale labels.
  const max = (peak || 1) / .83;
  const roughStep = Math.max(1e-12, max / 4);
  const order = 10 ** Math.floor(Math.log10(roughStep));
  const step = ([1, 2, 2.5, 5, 10].find(n => n * order >= roughStep) || 10) * order;
  const ticks = [0, step, step * 2, step * 3].filter(tick => tick <= max);
  return { max, ticks };
}

export function stackedBarAverage({ items, average, show_average }: StackedBarsData) {
  if (average) return average;
  if (!show_average || !items.length) return;
  const dates = items.flatMap(item => item.date ? [Date.parse(`${item.date}T00:00:00Z`)] : []);
  const isWeek = items.length === 7 && new Set(dates).size === 7
    && Math.max(...dates) - Math.min(...dates) === 6 * 86400000;
  return {
    value: items.reduce((sum, item) => sum + item.total, 0) / items.length,
    label: isWeek ? tr("7 日均值") : tr("均值"),
  };
}
