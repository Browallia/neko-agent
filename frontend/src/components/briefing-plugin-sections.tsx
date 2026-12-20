import { AlertTriangle, Sparkles } from "lucide-react";
import type { BriefingPluginSection, BriefingTone } from "../lib/chat-types";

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

export function BriefingPluginSections({
  items,
  onAsk,
  onOpenDetail,
}: {
  items: BriefingPluginSection[];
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
        const showAlerts = item.display?.show_alerts !== false;
        return (
          <article
            key={`${item.plugin_id}:${item.section_id}`}
            className={`briefing-plugin-card status-${item.status || "ok"}${compact ? " is-compact" : ""}`}
          >
            <header className="briefing-plugin-head">
              <div className="briefing-plugin-titles">
                <span className="briefing-plugin-title">{item.title}</span>
                {item.subtitle && (
                  <span className="briefing-plugin-subtitle">{item.subtitle}</span>
                )}
              </div>
              {item.badge?.label && (
                <span className={`briefing-plugin-badge ${toneClass(item.badge.tone)}`}>
                  {item.badge.label}
                </span>
              )}
            </header>

            {item.summary && (
              <p className="briefing-plugin-summary">{item.summary}</p>
            )}

            {showMetrics && !!item.metrics?.length && (
              <div className="briefing-plugin-metrics">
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

            {(item.data_as_of || (item.ask_prompt && onAsk) || (item.detail_view && onOpenDetail)) && (
              <footer className="briefing-plugin-footer">
                {item.data_as_of && (
                  <span className="briefing-plugin-asof">
                    更新：{item.data_as_of.slice(0, 16).replace("T", " ")}
                  </span>
                )}
                <div className="briefing-plugin-actions">
                  {item.detail_view && onOpenDetail && (
                    <button
                      type="button"
                      className="briefing-plugin-action"
                      onClick={() => onOpenDetail(item)}
                    >
                      {item.detail_view.label || "查看详细看板"}
                    </button>
                  )}
                  {item.ask_prompt && onAsk && (
                    <button
                      type="button"
                      className="briefing-plugin-action"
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
