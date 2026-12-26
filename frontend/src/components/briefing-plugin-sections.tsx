import { shortWeekday } from "../i18n/format.ts";
import { tr } from "../i18n/index.ts";
import { useId } from "react";
import { Activity, AlertTriangle, ArrowUpRight, FolderGit2, HeartPulse, LayoutDashboard, Puzzle, Sparkles } from "lucide-react";
import type { BriefingPluginSection, BriefingTone, BriefingSparkline, BriefingLineSparkline } from "../lib/chat-types";
import { StackedBarsChart } from "./stacked-bars-chart.tsx";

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

const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });

const icons = new Map([
  ["activity", Activity],
  ["folder-git-2", FolderGit2],
  ["heart-pulse", HeartPulse],
  ["puzzle", Puzzle],
]);

function trendFor(item: BriefingPluginSection): BriefingSparkline | undefined {
  if (item.display?.density === "compact" || item.display?.show_sparkline === false) return;
  const series = item.sparkline;
  if (series?.kind === "stacked_bars" || Array.isArray(series?.values)) return series;
}

function LineTrend({ series, endDate }: { series: BriefingLineSparkline; endDate?: string }) {
  const gradient = useId();
  const { values, unit = "", dates } = series;
  // Match the host's 31-point bound. Never silently shift dates over invalid samples.
  if (values.length < 2 || values.length > 31 || !values.every(Number.isFinite)) return null;
  const low = Math.min(...values), high = Math.max(...values);
  const average = values.reduce((sum, v) => sum + v, 0) / values.length;
  if (!Number.isFinite(average) || !Number.isFinite(high - low)) return null;
  const label = series.label || tr("变化趋势");
  function format(value: number) {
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
    const day = !iso ? String(i + 1) : values.length <= 7 ? shortWeekday(date.getUTCDay()) : iso.slice(5).replace("-", "/");
    return { x: 14 + dx * i, y: y(value), day, title: tr("{0}：{1}", iso || day, format(value)) };
  });
  const path = points.map((point, i) => i === 0 ? `M${point.x} ${point.y}`
    : `C${point.x - dx * .58} ${points[i - 1].y} ${point.x - dx * .42} ${point.y} ${point.x} ${point.y}`).join(" ");
  const ticks = points.length > 7 ? 5 : points.length;
  return <figure className="briefing-trend">
    <figcaption><span>{label}</span><span>{tr("平均")} {format(average)}</span></figcaption>
    <svg viewBox="0 0 340 48" role="img" aria-label={tr("{0}，{1}", label, points.map(p => p.title).join(tr("；")))}>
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

export function BriefingPluginSections({
  items,
  endDate,
  onAsk,
  onOpenDetail,
  canOpenWorkbench, onOpenWorkbench,
}: {
  items: BriefingPluginSection[];
  endDate?: string;
  onAsk?: (prompt: string) => void;
  onOpenDetail?: (section: BriefingPluginSection) => void;
  canOpenWorkbench?: (section: BriefingPluginSection) => boolean;
  onOpenWorkbench?: (section: BriefingPluginSection) => void;
}) {
  if (!items.length) return null;
  return (
    <div className="briefing-plugin-list">
      {items.map((item) => {
        const compact = item.display?.density === "compact";
        const showMetrics = !compact && item.display?.show_metrics !== false;
        const showHighlights = !compact && item.display?.show_highlights !== false;
        const series = trendFor(item);
        const Icon = icons.get(item.icon ?? "") ?? Puzzle;
        const updated = item.data_as_of?.slice(0, 16).replace("T", " ");
        const sync = updated && updated.length === 16 && updated.startsWith(endDate ?? "-") ? updated.slice(11) : updated;
        const workbench = !!(onOpenWorkbench && item.deep_link && canOpenWorkbench?.(item));
        const showAlerts = item.display?.show_alerts !== false;
        return (
          <article
            key={`${item.plugin_id}:${item.section_id}`}
            className={`briefing-plugin-card status-${item.status || "ok"}${compact ? " is-compact" : ""}`}
          >
            <header className="briefing-plugin-head">
              <Icon size={16} aria-hidden="true" />
              <div className="briefing-plugin-titles">
                <span className="briefing-plugin-title">{item.title}</span>
                {item.subtitle && (
                  <span className="briefing-plugin-subtitle">{item.subtitle}</span>
                )}
              </div>
              {item.plugin_name && item.plugin_name !== item.title && <small>{item.plugin_name}</small>}
              {sync && <time title={updated} dateTime={item.data_as_of}>{sync} {tr("更新")}</time>}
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
                    <strong className="briefing-plugin-metric-value">{metric.value}</strong>
                    {metric.delta && (
                      <small className="briefing-plugin-metric-delta">{metric.delta}</small>
                    )}
                  </div>
                ))}
              </div>
            )}

            {item.summary && <p className="briefing-plugin-summary">{item.summary}</p>}
            {series?.kind === "stacked_bars"
              ? <StackedBarsChart chart={series} variant="briefing" />
              : series && <LineTrend series={series} endDate={endDate ?? item.data_as_of} />}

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

            {(workbench || (item.ask_prompt && onAsk) || (item.detail_view && onOpenDetail)) && (
              <footer className="briefing-plugin-footer">
                <div className="briefing-plugin-actions">
                  {workbench && <button type="button" className="briefing-plugin-action briefing-workbench"
                    onClick={() => onOpenWorkbench?.(item)}>
                    <LayoutDashboard aria-hidden="true" />{tr("进入工作台")} <ArrowUpRight aria-hidden="true" />
                  </button>}
                  {item.detail_view && onOpenDetail && (
                    <button
                      type="button"
                      className="briefing-plugin-action"
                      onClick={() => onOpenDetail(item)}
                    >
                      {item.detail_view.label || tr("查看看板")} <ArrowUpRight aria-hidden="true" />
                    </button>
                  )}
                  {item.ask_prompt && onAsk && (
                    <button
                      type="button"
                      className="briefing-plugin-action briefing-ask"
                      onClick={() => onAsk(item.ask_prompt!)}
                    >
                      <Sparkles aria-hidden="true" />
                      {tr("让 Neko 解读")}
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
