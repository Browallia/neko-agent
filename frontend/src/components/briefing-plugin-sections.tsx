import { useId } from "react";
import { AlertTriangle, ArrowUpRight, HeartPulse, Sparkles } from "lucide-react";
import type { BriefingPluginSection, BriefingTone, BriefingSparkline } from "../lib/chat-types";

function toneClass(tone?: BriefingTone): string {
  switch (tone) {
    case "ok":
      return "is-ok";
    case "warn":
      return "is-warn";
    case "danger":
      return "is-danger";
    case "info":
      return "is-info";
    default:
      return "is-neutral";
  }
}

const weekdays = "日一二三四五六";
const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

export function isHealthSection(item: BriefingPluginSection) {
  return /健康|运动|睡眠|health|sleep/i.test([item.plugin_id, item.title, item.section_id, item.sparkline?.label].join(" "))
    || Array.isArray(item.sleep_hours_7d);
}

function trendFor(item: BriefingPluginSection): BriefingSparkline | undefined {
  if (item.display?.density === "compact" || item.display?.show_sparkline === false) return;
  if (Array.isArray(item.sparkline?.values) && item.sparkline.values.length >= 2) {
    if (!item.sparkline.label && item.sparkline.values.length === 7 && /睡眠|sleep/i.test(`${item.section_id} ${item.title}`)) {
      return { ...item.sparkline, label: "近 7 天睡眠" };
    }
    return item.sparkline;
  }
  if (Array.isArray(item.sleep_hours_7d) && item.sleep_hours_7d.length === 7) {
    return { label: "近 7 天睡眠", values: item.sleep_hours_7d, unit: "小时" };
  }
}

function Trend({ series, endDate }: { series: BriefingSparkline; endDate?: string }) {
  const gradient = useId();
  const { values, unit = "", dates } = series;
  // Match the host's 31-point bound. Never silently shift dates over invalid samples.
  if (values.length < 2 || values.length > 31 || !values.every(Number.isFinite)) return null;
  const low = Math.min(...values), high = Math.max(...values);
  const average = values.reduce((sum, v) => sum + v, 0) / values.length;
  if (!Number.isFinite(average) || !Number.isFinite(high - low)) return null;
  const sleep = /睡眠|sleep/i.test(series.label ?? "");
  const label = series.label || "变化趋势";
  function format(value: number) {
    if (sleep && /^(?:h|hours?|小时|时)?$/i.test(unit) && value >= 0 && value <= 24) {
      const minutes = Math.round(value * 60);
      return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
    }
    return `${numberFormat.format(value)}${unit ? " " + unit : ""}`;
  }
  // Calendar days are anchored to this edition, not the browser's current day.
  const end = Date.parse((endDate ?? "").slice(0, 10) + "T00:00:00Z");
  const y = (value: number) => high === low ? 24 : 39 - (value - low) / (high - low) * 31;
  const dx = 312 / (values.length - 1);
  const points = values.map((value, i) => {
    const date = dates?.length === values.length ? new Date(dates[i])
      : new Date(end - (values.length - 1 - i) * 86400000);
    const iso = Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 10) : "";
    const day = !iso ? String(i + 1) : values.length <= 7 ? weekdays[date.getUTCDay()] : iso.slice(5).replace("-", "/");
    return { x: 14 + dx * i, y: y(value), day, title: `${iso || day}：${format(value)}` };
  });
  const path = points.map((point, i) => i === 0 ? `M${point.x} ${point.y}`
    : `C${point.x - dx * .58} ${points[i - 1].y} ${point.x - dx * .42} ${point.y} ${point.x} ${point.y}`).join(" ");
  const ticks = points.length > 7 ? 5 : points.length;
  return <figure className="briefing-trend">
    <figcaption><span>{label}</span><span>平均 {format(average)}</span></figcaption>
    <svg viewBox="0 0 340 48" role="img" aria-label={`${label}，${points.map(p => p.title).join("；")}`}>
      <defs>
        <linearGradient id={gradient} x1="0" y1="0" x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".24" />
          <stop offset="1" stopColor="currentColor" stopOpacity="0" />
        </linearGradient>
      </defs>
      <line x1="14" x2="326" y1={y(average)} y2={y(average)} stroke="currentColor" strokeOpacity=".48" strokeDasharray="3 4" />
      <path d={`${path} V48 H14 Z`} fill={`url(#${gradient})`} />
      <path d={path} stroke="currentColor" strokeWidth="1.8" fill="none" />
      {points.map((point, i) => <circle key={i} cx={point.x} cy={point.y} r={i === points.length - 1 ? 3.6 : 2.6}
        stroke="currentColor" strokeWidth="1.5" fill={i === points.length - 1 ? "currentColor" : "var(--bg-surface)"}>
        <title>{point.title}</title>
      </circle>)}
    </svg>
    <div className="briefing-trend-axis" aria-hidden="true">
      {Array.from({ length: ticks }, (_, i) => {
        const point = points[Math.round(i * (points.length - 1) / (ticks - 1))];
        return <span key={i} style={{ left: `${point.x / 340 * 100}%` }}>{point.day}</span>;
      })}
    </div>
  </figure>;
}

function metricValue(value: string) {
  // Keep the plugin's formatted values, including separators, deltas and units.
  return String(value).split(/(?<=\d)\s*(小时|分钟|时|分|步|h|min|%)/g).map((part, i) =>
    i % 2 ? <small key={i}>{part}</small> : part);
}

export function BriefingPluginSections({
  items,
  endDate,
  onAsk,
  onOpenDetail,
}: {
  items: BriefingPluginSection[];
  endDate?: string;
  onAsk?: (prompt: string) => void;
  onOpenDetail?: (section: BriefingPluginSection) => void;
}) {
  if (!items.length) return null;
  return (
    <div className="briefing-plugin-list">
      {items.map((item) => {
        const compact = item.display?.density === "compact";
        const showMetrics = !compact && item.display?.show_metrics !== false;
        const showHighlights = !compact && item.display?.show_highlights !== false;
        const series = trendFor(item);
        const health = isHealthSection(item);
        const updated = item.data_as_of?.slice(0, 16).replace("T", " ");
        const sync = updated && updated.length === 16 && updated.startsWith(endDate ?? "-") ? updated.slice(11) : updated;
        const showAlerts = item.display?.show_alerts !== false;
        return (
          <article
            key={`${item.plugin_id}:${item.section_id}`}
            data-health={health || undefined}
            className={`briefing-plugin-card status-${item.status || "ok"}${compact ? " is-compact" : ""}`}
          >
            <header className="briefing-plugin-head">
              {health && <HeartPulse aria-hidden="true" />}
              <div className="briefing-plugin-titles">
                <span className="briefing-plugin-title">{item.title}</span>
                {item.subtitle && (
                  <span className="briefing-plugin-subtitle">{item.subtitle}</span>
                )}
              </div>
              {health && item.plugin_name && item.plugin_name !== item.title && <small>{item.plugin_name}</small>}
              {sync && <time title={updated} dateTime={item.data_as_of}>{sync} 更新</time>}
              {item.badge?.label && (
                <span className={`briefing-plugin-badge ${toneClass(item.badge.tone)}`}>
                  {item.badge.label}
                </span>
              )}
            </header>

            {showMetrics && !!item.metrics?.length && (
              <div className="briefing-plugin-metrics" data-count={item.metrics.length}>
                {item.metrics.slice(0, 4).map((metric, idx) => (
                  <div
                    key={`${metric.label}-${idx}`}
                    className={`briefing-plugin-metric ${toneClass(metric.tone)}`}
                  >
                    <span className="briefing-plugin-metric-label">{metric.label}</span>
                    <strong className="briefing-plugin-metric-value">{health ? metricValue(metric.value) : metric.value}</strong>
                    {metric.delta && (
                      <small className="briefing-plugin-metric-delta">{metric.delta}</small>
                    )}
                  </div>
                ))}
              </div>
            )}

            {item.summary && <p className="briefing-plugin-summary">{item.summary}</p>}
            {series && <Trend series={series} endDate={endDate ?? item.data_as_of} />}

            {showHighlights && !!item.highlights?.length && (
              <ul className="briefing-plugin-highlights">
                {item.highlights.slice(0, 3).map((text, idx) => (
                  <li key={idx}>{text}</li>
                ))}
              </ul>
            )}

            {showAlerts && !!item.alerts?.length && (
              <ul className="briefing-plugin-alerts">
                {item.alerts.slice(0, 3).map((alert, idx) => (
                  <li
                    key={idx}
                    className={`briefing-plugin-alert ${toneClass(alert.tone || "warn")}`}
                  >
                    <AlertTriangle aria-hidden="true" />
                    <span>{alert.text}</span>
                  </li>
                ))}
              </ul>
            )}

            {((item.ask_prompt && onAsk) || (item.detail_view && onOpenDetail)) && (
              <footer className="briefing-plugin-footer">
                <div className="briefing-plugin-actions">
                  {item.detail_view && onOpenDetail && (
                    <button
                      type="button"
                      className="briefing-plugin-action"
                      onClick={() => onOpenDetail(item)}
                    >
                      {item.detail_view.label || "查看看板"} <ArrowUpRight aria-hidden="true" />
                    </button>
                  )}
                  {item.ask_prompt && onAsk && (
                    <button
                      type="button"
                      className="briefing-plugin-action briefing-ask"
                      onClick={() => onAsk(item.ask_prompt!)}
                    >
                      <Sparkles aria-hidden="true" />
                      让 Neko 解读
                    </button>
                  )}
                </div>
              </footer>
            )}
          </article>
        );
      })}
    </div>
  );
}
