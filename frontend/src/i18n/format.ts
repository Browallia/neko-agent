import { getLocale, tr } from "./index.ts";

// getUTCDay is Sunday-first. Compact Chinese chart labels omit 周 on narrow axes.
const week = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"] as const;
export function shortWeekday(day: number) {
  const key = week[day];
  return key ? (getLocale() === "zh-CN" ? key[1] : tr(key)) : "";
}

const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
export function metric(value: number) {
  return Number.isFinite(value) ? compact.format(value) : "—";
}

// Reports supply character counts, not word counts. Never guess words from bytes.
export function readingSize(chars: number, footer?: boolean) {
  if (getLocale() === "en") return chars === 1 ? tr("1 个字符") : tr("{0} 个字符", chars.toLocaleString("en-US"));
  if (footer && chars >= 10000) return `约 ${+(chars / 10000).toFixed(1)} 万字`;
  if (footer === false && chars >= 1000) return `约 ${+(chars / 1000).toFixed(1)}k 字`;
  return tr("{0} 字", chars.toLocaleString("zh-CN"));
}

const builtInSpaces = { life: "生活", daily: "日常", work: "工作", stock: "股票" } as const;
export function spaceLabel(space: { slug: string; name: string }) {
  const key = builtInSpaces[space.slug as keyof typeof builtInSpaces];
  return key && key === space.name ? tr(key) : space.name;
}
