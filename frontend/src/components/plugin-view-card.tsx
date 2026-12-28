import { tr, getLocale, subscribeLanguage } from "../i18n/index.ts";
import { APPEARANCE_ATTRIBUTES, currentResolvedTheme, readSandboxThemeAliases } from "../lib/theme";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Info, LayoutDashboard, Loader2, Play, RefreshCw, Sparkles } from "lucide-react";
import type {
  BriefingTone,
  PluginViewBlock,
  PluginViewCardData,
  PluginViewSegment,
} from "../lib/chat-types";
import { randomBridgeToken } from "../plugin-views/host-bridge.ts";
import { StackedBarsChart } from "./stacked-bars-chart.tsx";
import "./plugin-view-card.css";

export const SANDBOX_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; frame-src 'none'; object-src 'none'; base-uri 'none';";

const SERIES_COLORS = [
  "var(--accent-primary)",
  "var(--status-ok)",
  "var(--domain-work)",
  "var(--domain-stock)",
  "var(--status-warn)",
  "var(--status-danger)",
];

function toneColor(tone?: BriefingTone, fallbackIndex = 0): string {
  switch (tone) {
    case "ok":
      return "var(--status-ok)";
    case "warn":
      return "var(--status-warn)";
    case "danger":
      return "var(--status-danger)";
    case "info":
      return "var(--domain-work)";
    default:
      return SERIES_COLORS[fallbackIndex % SERIES_COLORS.length];
  }
}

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

function currentHostViewport(): "mobile" | "desktop" {
  if (typeof window === "undefined") return "desktop";
  return window.innerWidth <= 640 ? "mobile" : "desktop";
}

function hostThemeTokens(): Record<string, string> {
  return readSandboxThemeAliases(window.getComputedStyle(document.documentElement));
}

export function buildSandboxedSrcDoc(
  fragmentHtml: string,
  theme: "light" | "dark",
  bridgeToken: string,
): string {
  // Keep token values out of HTML markup and apply each through the CSSOM.
  const initialTokens = JSON.stringify(hostThemeTokens()).replace(/</g, "\\u003c");
  // Defense-in-depth: strip any residual forbidden meta/base tags on client too
  const safeFragment = fragmentHtml.replace(/<\s*(?:meta|base)\b[^>]*>/gi, "");
  const safeToken = JSON.stringify(bridgeToken).replace(/</g, "\\u003c");
  return `<!DOCTYPE html>
<html lang="${getLocale()}" data-theme="${theme}">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${SANDBOX_CSP}">
<style>
:root[data-theme="dark"] { color-scheme: dark; }
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--neko-bg);
  color: var(--neko-text);
  font-family: var(--neko-font-sandbox);
  font-size: 13px;
  line-height: 1.5;
  overflow-x: hidden;
}
body { padding: 12px; }
svg { max-width: 100%; height: auto; }
.neko-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; }
.neko-kpi { background: var(--neko-surface); border: 1px solid var(--neko-border); border-radius: var(--neko-radius-sandbox-kpi); padding: 10px; }
.neko-pill { display: inline-flex; align-items: center; padding: 2px 8px; border-radius: var(--neko-radius-sandbox-pill); border: 1px solid var(--neko-border); font-size: 11px; color: var(--neko-text-muted); }
@media (max-width: 560px) { body { padding: 10px; } .neko-grid { grid-template-columns: 1fr; } }
</style>
<script>
(function() {
  var style = document.documentElement.style;
  Object.entries(${initialTokens}).forEach(function(entry) { style.setProperty(entry[0], entry[1]); });
})();
</script>
</head>
<body>
${safeFragment}
<script>
(function() {
  var TOKEN = ${safeToken};
  function reportHeight() {
    try {
      var h = Math.max(
        document.body ? document.body.scrollHeight : 0,
        document.documentElement ? document.documentElement.scrollHeight : 0
      );
      window.parent.postMessage({ type: "neko:resize", token: TOKEN, height: h }, "*");
    } catch (e) {}
  }
  window.nekoView = {
    get locale() { return document.documentElement.lang; },
    requestParams: function(params) {
      if (params && typeof params === "object") {
        window.parent.postMessage({ type: "neko:request_param", token: TOKEN, params: params }, "*");
      }
    },
    askChat: function(prompt) {
      if (typeof prompt === "string" && prompt.trim()) {
        window.parent.postMessage({ type: "neko:ask_chat", token: TOKEN, prompt: prompt.trim() }, "*");
      }
    }
  };
  window.addEventListener("message", function(ev) {
    var msg = ev.data;
    if (ev.source !== window.parent || !msg || msg.token !== TOKEN) return;
    if (msg.type === "neko:locale" && (msg.locale === "en" || msg.locale === "zh-CN")) {
      document.documentElement.lang = msg.locale;
      window.dispatchEvent(new CustomEvent("locale", { detail: msg.locale }));
      reportHeight();
    }
    if (msg.type === "neko:theme" && msg.tokens && typeof msg.tokens === "object") {
      if (msg.theme) document.documentElement.setAttribute("data-theme", msg.theme);
      var root = document.documentElement.style;
      Object.keys(msg.tokens).forEach(function(k) { root.setProperty(k, msg.tokens[k]); });
      reportHeight();
    }
  });
  if (typeof ResizeObserver !== "undefined" && document.body) {
    new ResizeObserver(reportHeight).observe(document.body);
  }
  window.addEventListener("load", reportHeight);
  setTimeout(reportHeight, 40);
})();
</script>
</body>
</html>`;
}

function MiniSparkline({ values, tone }: { values: number[]; tone?: BriefingTone }) {
  if (values.length < 2) return null;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const w = 100;
  const h = 24;
  const points = values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * w;
      const y = h - 3 - ((v - min) / span) * (h - 6);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  return (
    <svg className="pvc-spark" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" aria-hidden="true">
      <polyline
        fill="none"
        stroke={toneColor(tone, 0)}
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={points}
      />
    </svg>
  );
}

type ChartBlock = Extract<PluginViewBlock, { type: "bar_line_chart" }>;

const chartTickFormatter = new Intl.NumberFormat("en", { maximumSignificantDigits: 10, useGrouping: false });
const chartCompactFormatter = new Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 4 });
const chartValueFormatter = new Intl.NumberFormat("en", { maximumSignificantDigits: 15, useGrouping: false });

function formatChartTick(value: number) {
  const magnitude = Math.abs(value);
  if ((magnitude > 0 && magnitude < 0.001) || magnitude >= 1e15) {
    return Number(value.toPrecision(4)).toExponential();
  }
  return magnitude >= 10_000 ? chartCompactFormatter.format(value) : chartTickFormatter.format(value);
}

function chartScale(values: number[], startsAtZero: boolean, top: number, bottom: number) {
  const maxMagnitude = Math.max(...values.map(Math.abs));
  const unit = maxMagnitude > 1e300 || (maxMagnitude > 0 && maxMagnitude < 1e-300) ? maxMagnitude : 1;
  const dataMin = Math.min(...values) / unit;
  const dataMax = Math.max(...values) / unit;
  const margin = (dataMax - dataMin || Math.abs(dataMax) || 1) * 0.12;
  const low = startsAtZero ? Math.min(0, dataMin < 0 ? dataMin - margin : 0) : dataMin - margin;
  const high = startsAtZero ? Math.max(0, dataMax > 0 ? dataMax + margin : 0) : dataMax + margin;
  const roughStep = (high - low || 1) / 3;
  const magnitude = 10 ** Math.floor(Math.log10(roughStep));
  const step = magnitude * ([1, 2, 2.5, 4, 5, 10].find((n) => n >= roughStep / magnitude) ?? 10);
  const first = Math.floor(low / step + 1e-10);
  const last = Math.max(first + 1, Math.ceil(high / step - 1e-10));
  return {
    ticks: Array.from({ length: last - first + 1 }, (_, i) => {
      const normalized = (first + i) * step;
      return { y: bottom - (i / (last - first)) * (bottom - top), value: normalized * unit };
    }),
    y: (value: number) => bottom - ((value / unit / step - first) / (last - first)) * (bottom - top),
  };
}

function chartTextWidth(text: string) {
  return Array.from(text).reduce((width, char) => {
    return width + (/[0-9]/.test(char) ? 7 : /[. /:-]/.test(char) ? 4 : /[\x00-\x7f]/.test(char) ? 8 : 12);
  }, 0);
}

function chartBarPath(x: number, y: number, base: number, width: number) {
  const right = x + width;
  const end = y === base ? y - 1 : y;
  const radius = Math.min(7, width / 2, Math.abs(base - end));
  const shoulder = end + Math.sign(base - end) * radius;
  return `M${x},${base} V${shoulder} Q${x},${end} ${x + radius},${end} H${right - radius} Q${right},${end} ${right},${shoulder} V${base} Z`;
}

function BarLineChartBlock({ block }: { block: ChartBlock }) {
  const plotRef = useRef<HTMLDivElement>(null);
  const id = useId();
  const [width, setWidth] = useState(480);
  const [hovered, setHovered] = useState<number | null>(null);
  const [focused, setFocused] = useState<number | null>(null);
  const [selected, setSelected] = useState<number | null>(null);

  const count = block.labels.length;
  const series = block.series.map((item, index) => ({
    ...item,
    index,
    color: toneColor(item.tone, index),
    unit: item.unit || block.unit || "",
    values: Array.from({ length: count }, (_, i) => {
      const value = item.values[i];
      return typeof value === "number" && Number.isFinite(value) ? value : null;
    }),
  })).filter((item) => item.values.some((value) => value !== null));
  const hasData = series.length > 0;

  useEffect(() => {
    const plot = plotRef.current;
    if (!plot) return;
    const updateWidth = () => {
      if (plot.clientWidth > 0) setWidth(plot.clientWidth);
    };
    updateWidth();
    if (typeof window.ResizeObserver !== "function") return;
    const observer = new window.ResizeObserver(updateWidth);
    observer.observe(plot);
    return () => observer.disconnect();
  }, [hasData]);

  useEffect(() => {
    setHovered(null);
    setFocused(null);
    setSelected(null);
  }, [block]);

  if (!hasData) return <div className="pvc-empty">{tr("暂无图表数据")}</div>;

  const bars = series.filter((item) => item.kind === "bar");
  const curves = series.filter((item) => item.kind !== "bar");
  const leftSeries = bars.length ? bars : curves;
  const rightSeries = bars.length ? curves : [];
  const rawBand = block.reference_band;
  const band = rawBand && Number.isFinite(rawBand.min) && Number.isFinite(rawBand.max) && rawBand.min <= rawBand.max
    ? rawBand : undefined;
  // Legacy bands have no series ID. A matching block unit can identify the bar axis.
  const bandOnRight = rightSeries.length > 0 && (!block.unit ||
    !leftSeries.some((item) => item.unit === block.unit) ||
    rightSeries.some((item) => item.unit === block.unit));
  const height = width < 440 ? 184 : 224;
  const top = 20;
  const bottom = height - 8;

  function makeAxis(items: typeof series, withBand: boolean, zero: boolean) {
    const values = items.flatMap((item) => item.values.filter((value) => value !== null));
    if (withBand && band) values.push(band.min, band.max);
    const scale = chartScale(values, zero, top, bottom);
    const ticks = scale.ticks
      .filter(({ value }) => Number.isFinite(value))
      .map(({ value, y }) => ({ y, label: formatChartTick(value) }));
    return {
      ...scale,
      ticks,
      gutter: Math.max(20, ...ticks.map((tick) => chartTextWidth(tick.label) + 11)),
      units: Array.from(new Set(items.map((item) => item.unit).filter(Boolean))).join(" / "),
      color: items[0].color,
    };
  }

  const left = makeAxis(leftSeries, !bandOnRight, bars.length > 0);
  const right = rightSeries.length ? makeAxis(rightSeries, bandOnRight, false) : null;
  const bandAxis = bandOnRight && right ? right : left;
  const plotL = left.gutter;
  const plotR = width - (right?.gutter ?? 8);
  const plotW = Math.max(1, plotR - plotL);
  const slotW = plotW / count;
  const xAt = (index: number) => plotL + (index + 0.5) * slotW;
  const barGap = Math.min(4, slotW * 0.12 / Math.max(1, bars.length - 1));
  const barW = Math.min(34, (slotW * 0.76 - (bars.length - 1) * barGap) / Math.max(1, bars.length));

  const active = hovered ?? focused ?? selected;
  const activeIndex = active !== null && active < count ? active : null;
  const year = block.labels[0].slice(0, 4);
  const shortDates = block.labels.every((label) => /^\d{4}-\d{2}-\d{2}$/.test(label) && label.startsWith(year));
  const labels = block.labels.map((label) => shortDates ? label.slice(5) : label);
  const labelStep = Math.max(1, Math.ceil((Math.max(...labels.map(chartTextWidth)) + 8) / slotW));
  const labelIndices = labels.map((_, index) => index).filter((index) => index % labelStep === 0);
  if (labelIndices.length > 1) labelIndices[labelIndices.length - 1] = count - 1;
  const barGroups = bars.map((item, barIndex) => ({
    item,
    points: item.values.flatMap((value, index) => value === null ? [] : [{
      index,
      value,
      x: xAt(index) + (barIndex - (bars.length - 1) / 2) * (barW + barGap),
      y: left.y(value),
    }]),
  }));
  const curveGroups = curves.map((item) => {
    const scale = right ?? left;
    const segments: { index: number; x: number; y: number }[][] = [];
    let segment: (typeof segments)[number] = [];
    item.values.forEach((value, index) => {
      if (value === null) {
        segment = [];
        return;
      }
      if (!segment.length) segments.push(segment);
      segment.push({ index, x: xAt(index), y: scale.y(value) });
    });
    return { item, segments };
  });
  const occupied = curveGroups.flatMap(({ segments }) =>
    segments.flatMap((points) => points.map(({ x, y }) => ({ x, y: y + 4, width: 10 }))),
  );
  const barLabels = barGroups.flatMap(({ points }) => points.filter(({ index }) => count <= 10 || index === activeIndex)
    .map(({ value, x, y }) => {
      const text = formatChartTick(value);
      const width = chartTextWidth(text);
      const halfWidth = Math.min(width, plotW) / 2;
      const center = Math.max(plotL + halfWidth, Math.min(x, plotR - halfWidth));
      const origin = Math.max(11, Math.min(y + (value < 0 ? 12 : -6), height - 3));
      const neighbors = occupied.filter((other) => Math.abs(other.x - center) < (other.width + width) / 2 + 2);
      const candidates = [origin, ...neighbors.flatMap((other) => [other.y - 13, other.y + 13])];
      const baseline = candidates
        .filter((candidate) => candidate >= 11 && candidate <= height - 3 &&
          neighbors.every((other) => Math.abs(other.y - candidate) >= 13))
        .sort((a, b) => Math.abs(a - origin) - Math.abs(b - origin))[0] ?? origin;
      occupied.push({ x: center, y: baseline, width });
      return { x: center, y: baseline, text };
    }));

  return (
    <div className="pvc-chart-wrap">
      {(left.units || right?.units) && (
        <div className="pvc-chart-units">
          <span data-axis="left" style={{ color: left.color }}>{left.units}</span>
          {right && <span data-axis="right" style={{ color: right.color }}>{right.units}</span>}
        </div>
      )}
      <div className="pvc-chart-plot" ref={plotRef}>
        <svg className="pvc-chart-svg" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={block.title || tr("趋势图表")}>
          <defs>
            {series.map((item) => (
              <linearGradient key={item.index} id={`${id}-series-${item.index}`} x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stopColor={item.color} stopOpacity={item.kind === "bar" ? 0.94 : 0.21} />
                <stop offset="100%" stopColor={item.color} stopOpacity={item.kind === "bar" ? 0.45 : 0} />
              </linearGradient>
            ))}
          </defs>

          {band && (
            <rect
              className="pvc-chart-band"
              x={plotL}
              y={bandAxis.y(band.max)}
              width={plotW}
              height={Math.max(1, bandAxis.y(band.min) - bandAxis.y(band.max))}
            />
          )}
          {left.ticks.map((tick) => (
            <line className="pvc-chart-gridline" key={tick.y} x1={plotL} x2={plotR} y1={tick.y} y2={tick.y} />
          ))}
          {activeIndex !== null && (
            <line className="pvc-chart-guide" x1={xAt(activeIndex)} x2={xAt(activeIndex)} y1={top} y2={bottom} />
          )}
          {[left, right].map((axis, side) => {
            if (!axis) return null;
            const edge = side ? plotR : plotL;
            const direction = side ? 1 : -1;
            return (
              <g className="pvc-chart-axis" key={side} data-axis={side ? "right" : "left"} style={{ color: axis.color }}>
                <line className="pvc-chart-axis-rule" x1={edge} x2={edge} y1={top} y2={bottom} />
                {axis.ticks.map((tick) => (
                  <g key={tick.y}>
                    <line className="pvc-chart-axis-rule" x1={edge} x2={edge + direction * 4} y1={tick.y} y2={tick.y} />
                    <text x={edge + direction * 8} y={tick.y} dominantBaseline="central" textAnchor={side ? "start" : "end"}>
                      {tick.label}
                    </text>
                  </g>
                ))}
              </g>
            );
          })}

          {barGroups.map(({ item, points }) => (
            <g key={item.index}>
              {points.map(({ index, x, y }) => (
                <path
                  key={index}
                  className="pvc-chart-bar"
                  data-active={index === activeIndex}
                  d={chartBarPath(x - barW / 2, y, left.y(0), barW)}
                  fill={`url(#${id}-series-${item.index})`}
                  stroke={item.color}
                />
              ))}
            </g>
          ))}
          {curveGroups.map(({ item, segments }) => (
            <g key={item.index} style={{ color: item.color }}>
              {segments.map((points) => {
                const first = points[0];
                const last = points[points.length - 1];
                const line = points.map((point, i) => `${i ? "L" : "M"}${point.x},${point.y}`).join(" ");
                return (
                  <g key={first.index}>
                    {points.length > 1 && (
                      <>
                        <path d={`${line} L${last.x},${bottom} H${first.x} Z`} fill={`url(#${id}-series-${item.index})`} />
                        <path className="pvc-chart-line" d={line} />
                      </>
                    )}
                    {points.map((point) => (
                      <circle
                        key={point.index}
                        className="pvc-chart-node"
                        cx={point.x}
                        cy={point.y}
                        r={point.index === activeIndex ? 5 : Math.min(3.5, slotW * 0.28)}
                      />
                    ))}
                  </g>
                );
              })}
            </g>
          ))}
          {barLabels.map(({ x, y, text }, index) => (
            <text key={index} className="pvc-chart-value" x={x} y={y} textAnchor="middle">{text}</text>
          ))}
        </svg>

        <div
          className="pvc-chart-targets"
          role="group"
          aria-label={block.title || tr("趋势图表")}
          style={{ left: plotL, right: width - plotR }}
          onPointerLeave={() => setHovered(null)}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              setSelected(null);
              setHovered(null);
              setFocused(null);
              return;
            }
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            const target = event.target as HTMLButtonElement;
            const next = event.key === "ArrowLeft" ? target.previousElementSibling : target.nextElementSibling;
            if (next instanceof window.HTMLButtonElement) {
              event.preventDefault();
              next.focus();
            }
          }}
        >
          {block.labels.map((label, index) => (
            <button
              key={index}
              type="button"
              className="pvc-chart-target"
              aria-label={label}
              aria-pressed={selected === index}
              aria-describedby={activeIndex === index ? `${id}-tooltip` : undefined}
              tabIndex={index === (focused ?? selected ?? 0) ? 0 : -1}
              onPointerEnter={(event) => { if (event.pointerType !== "touch") setHovered(index); }}
              onFocus={() => setFocused(index)}
              onBlur={() => setFocused(null)}
              onClick={(event) => {
                if (event.detail > 0) setFocused(null);
                setSelected(selected === index ? null : index);
              }}
            />
          ))}
        </div>

        {activeIndex !== null && (
          <div
            id={`${id}-tooltip`}
            className="pvc-chart-tooltip"
            role="tooltip"
            style={{ [xAt(activeIndex) < width / 2 ? "right" : "left"]: 0 }}
          >
            <strong>{block.labels[activeIndex]}</strong>
            {series.map((item) => {
              const value = item.values[activeIndex];
              return (
                <div key={item.index} className="pvc-chart-tooltip-row">
                  <span className="pvc-legend-swatch" style={{ background: item.color }} />
                  <span>{item.name}</span>
                  <b>{value === null ? "—" : [chartValueFormatter.format(value), item.unit].filter(Boolean).join(" ")}</b>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="pvc-chart-labels" aria-hidden="true" style={{ marginInline: `${plotL}px ${width - plotR}px`, gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))` }}>
        {labelIndices.map((index) => (
          <span
            key={index}
            style={{
              gridColumn: index + 1,
              width: Math.max(1, Math.min(labelStep * slotW - 6, 2 * Math.min(xAt(index), width - xAt(index)))),
            }}
            data-active={activeIndex === index}
          >
            {labels[index]}
          </span>
        ))}
      </div>
      <div className="pvc-chart-legend">
        {series.map((item) => (
          <span key={item.index} className="pvc-legend-item">
            <span className="pvc-chart-swatch" data-kind={item.kind === "bar" ? "bar" : "line"} style={{ color: item.color }} />
            <span>{item.name}{item.unit && <small> ({item.unit})</small>}</span>
          </span>
        ))}
        {band?.label && (
          <span className="pvc-legend-item">
            <span className="pvc-chart-swatch pvc-chart-band" />
            <span>{band.label}</span>
          </span>
        )}
      </div>
    </div>
  );
}

function StackedBarTrack({
  segments,
  unit,
}: {
  segments: PluginViewSegment[];
  unit?: string;
}) {
  const total = segments.reduce((acc, s) => acc + Math.max(0, s.value), 0);
  if (total <= 0) return <div className="pvc-empty">{tr("暂无分段数据")}</div>;
  return (
    <>
      <div className="pvc-stacked-track" role="img" aria-label={tr("分段占比条")}>
        {segments.map((seg, idx) => {
          const pct = (seg.value / total) * 100;
          return (
            <div
              key={`${seg.label}-${idx}`}
              className="pvc-stacked-seg"
              style={{
                width: `${pct.toFixed(2)}%`,
                background: toneColor(seg.tone, idx),
              }}
              title={`${seg.label}: ${seg.display || `${seg.value}${unit || ""}`} (${pct.toFixed(0)}%)`}
            />
          );
        })}
      </div>
      <div className="pvc-stacked-legend">
        {segments.map((seg, idx) => {
          const pct = (seg.value / total) * 100;
          return (
            <span key={`${seg.label}-${idx}`} className="pvc-legend-item">
              <span
                className="pvc-legend-swatch"
                style={{ background: toneColor(seg.tone, idx) }}
              />
              {seg.label} {seg.display || `${seg.value}${unit || ""}`} ({pct.toFixed(0)}%)
            </span>
          );
        })}
      </div>
    </>
  );
}

function DeclarativeBlockRenderer({ block }: { block: PluginViewBlock }) {
  const head = (block.title || block.subtitle) && (
    <div className="pvc-block-head">
      {block.title && <h5 className="pvc-block-title">{block.title}</h5>}
      {block.subtitle && <p className="pvc-block-sub">{block.subtitle}</p>}
    </div>
  );

  switch (block.type) {
    case "kpi_grid":
      return (
        <section className="pvc-block" data-block-type="kpi_grid">
          {head}
          <div
            className="pvc-kpi-grid"
            style={
              block.columns
                ? ({ "--pvc-kpi-cols": String(block.columns) } as React.CSSProperties)
                : undefined
            }
          >
            {block.items.map((item, idx) => (
              <div
                key={`${item.label}-${idx}`}
                className={`pvc-kpi-item ${toneClass(item.tone)}`}
              >
                <span className="pvc-kpi-label">{item.label}</span>
                <div className="pvc-kpi-val-row">
                  <strong className="pvc-kpi-value">{item.value}</strong>
                  {item.unit && <span className="pvc-kpi-unit">{item.unit}</span>}
                </div>
                {item.delta && <span className="pvc-kpi-delta">{item.delta}</span>}
                {item.sparkline && item.sparkline.length >= 2 && (
                  <MiniSparkline values={item.sparkline} tone={item.tone} />
                )}
              </div>
            ))}
          </div>
        </section>
      );

    case "bar_line_chart":
      return (
        <section className="pvc-block" data-block-type="bar_line_chart">
          {head}
          <BarLineChartBlock block={block} />
        </section>
      );

    case "stacked_bars":
      return (
        <section className="pvc-block" data-block-type="stacked_bars">
          {head}
          <StackedBarsChart chart={block} variant="dashboard" />
        </section>
      );

    case "stacked_bar":
      return (
        <section className="pvc-block" data-block-type="stacked_bar">
          {head}
          {block.rows && block.rows.length > 0 ? (
            <div className="pvc-stacked-list">
              {block.rows.map((row, idx) => (
                <div key={`${row.label}-${idx}`} className="pvc-stacked-row">
                  <div className="pvc-stacked-meta">
                    <strong>{row.label}</strong>
                    {row.total_label && <span>{row.total_label}</span>}
                  </div>
                  <StackedBarTrack segments={row.segments} unit={block.unit} />
                </div>
              ))}
            </div>
          ) : block.segments && block.segments.length > 0 ? (
            <div className="pvc-stacked-row">
              <StackedBarTrack segments={block.segments} unit={block.unit} />
            </div>
          ) : (
            <div className="pvc-empty">{tr("暂无占比数据")}</div>
          )}
        </section>
      );

    case "heatmap_calendar": {
      const vals = block.cells.map((c) => c.value);
      const maxVal = Math.max(...vals, 1);
      return (
        <section className="pvc-block" data-block-type="heatmap_calendar">
          {head}
          <div className="pvc-heatmap-grid">
            {block.cells.map((cell, idx) => {
              const level =
                typeof cell.level === "number"
                  ? Math.max(0, Math.min(4, cell.level))
                  : cell.value <= 0
                    ? 0
                    : Math.min(4, Math.max(1, Math.ceil((cell.value / maxVal) * 4)));
              const shortDay = cell.date.length >= 10 ? cell.date.slice(8, 10) : cell.date.slice(-2);
              return (
                <div
                  key={`${cell.date}-${idx}`}
                  className="pvc-heat-cell"
                  data-level={level}
                  title={`${cell.date}: ${cell.value}${block.unit || ""}${cell.note ? ` · ${cell.note}` : ""}`}
                >
                  {shortDay}
                </div>
              );
            })}
          </div>
        </section>
      );
    }

    case "alert_list":
      return (
        <section className="pvc-block" data-block-type="alert_list">
          {head}
          <ul className="pvc-alert-list">
            {block.items.map((item, idx) => {
              const Icon =
                item.tone === "ok"
                  ? CheckCircle2
                  : item.tone === "info"
                    ? Info
                    : AlertTriangle;
              return (
                <li
                  key={idx}
                  className={`pvc-alert-item ${toneClass(item.tone || "warn")}`}
                >
                  <Icon aria-hidden="true" />
                  <div className="pvc-alert-body">
                    {item.title && <strong>{item.title}</strong>}
                    <span>{item.text}</span>
                    {item.suggestion && <small>{item.suggestion}</small>}
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      );

    case "data_table":
      return (
        <section className="pvc-block" data-block-type="data_table">
          {head}
          <div className="pvc-table-wrap">
            {block.rows.length === 0 ? (
              <div className="pvc-empty">{block.empty_text || tr("暂无数据记录")}</div>
            ) : (
              <table className="pvc-table">
                <thead>
                  <tr>
                    {block.columns.map((col) => (
                      <th key={col.key} style={{ textAlign: col.align || "left" }}>
                        {col.label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {block.rows.map((row, rIdx) => (
                    <tr key={rIdx}>
                      {block.columns.map((col) => (
                        <td key={col.key} style={{ textAlign: col.align || "left" }}>
                          {row[col.key] ?? ""}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </section>
      );
  }
}

export function SandboxedHtmlFrame({
  html,
  title,
  heightHint = 320,
  maxHeight = 720,
  onRequestParams,
  onAskChat,
}: {
  html: string;
  title: string;
  heightHint?: number;
  maxHeight?: number;
  onRequestParams?: (params: Record<string, unknown>) => void;
  onAskChat?: (prompt: string) => void;
}) {
  const [bridgeToken] = useState(randomBridgeToken);
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState<number>(Math.max(120, Math.min(maxHeight, heightHint)));

  // Snapshot the host when the content changes. Subsequent theme changes must
  // not replace srcDoc, which would reset the plugin's own UI state.
  const srcDoc = useMemo(
    () => buildSandboxedSrcDoc(html, currentResolvedTheme(), bridgeToken),
    [html, bridgeToken],
  );
  const syncLanguage = useCallback(() => {
    iframeRef.current?.contentWindow?.postMessage({ type: "neko:locale", token: bridgeToken, locale: getLocale() }, "*");
  }, [bridgeToken]);
  useEffect(() => subscribeLanguage(syncLanguage), [syncLanguage]);
  const syncTheme = useCallback(() => {
    iframeRef.current?.contentWindow?.postMessage(
      { type: "neko:theme", token: bridgeToken, theme: currentResolvedTheme(), tokens: hostThemeTokens() },
      "*",
    );
  }, [bridgeToken]);

  useEffect(() => {
    const observer = new MutationObserver(syncTheme);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: APPEARANCE_ATTRIBUTES });
    return () => observer.disconnect();
  }, [syncTheme]);

  useEffect(() => {
    function onMessage(ev: MessageEvent) {
      if (!iframeRef.current || ev.source !== iframeRef.current.contentWindow || ev.origin !== "null") return;
      const data = ev.data;
      if (!data || typeof data !== "object" || data.token !== bridgeToken) return;
      if (data.type === "neko:resize" && typeof data.height === "number" && Number.isFinite(data.height)) {
        const clamped = Math.max(120, Math.min(maxHeight, Math.ceil(data.height) + 4));
        setHeight(clamped);
      } else if (
        data.type === "neko:request_param" &&
        data.params &&
        typeof data.params === "object" &&
        onRequestParams
      ) {
        onRequestParams(data.params as Record<string, unknown>);
      } else if (data.type === "neko:ask_chat" && typeof data.prompt === "string" && onAskChat) {
        onAskChat(data.prompt);
      }
    }
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [bridgeToken, maxHeight, onAskChat, onRequestParams]);

  return (
    <div className="pvc-sandbox-wrap">
      <iframe
        ref={iframeRef}
        className="pvc-sandbox-frame"
        title={title}
        srcDoc={srcDoc}
        onLoad={() => { syncTheme(); syncLanguage(); }}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        style={{ height: `${height}px` }}
      />
    </div>
  );
}

export type ViewRenderFetcher = (
  pluginId: string,
  viewId: string,
  params?: Record<string, unknown>,
  options?: {
    theme?: "light" | "dark";
    viewport?: "mobile" | "desktop";
    surface?: "chat_card" | "briefing_card" | "briefing_drawer" | "plugin_preview";
    allow_disabled?: boolean;
    signal?: AbortSignal;
  },
) => Promise<PluginViewCardData>;

export function PluginViewCard({
  card,
  renderView,
  subscribeEvents,
  onAsk,
  onOpen,
  surface = "chat_card",
  compact = false,
  allowDisabled = false,
}: {
  card: PluginViewCardData;
  renderView?: ViewRenderFetcher;
  subscribeEvents?: import("../hooks/use-events").SubscribeEvents;
  onAsk?: (prompt: string) => void;
  onOpen?: () => void;
  surface?: "chat_card" | "briefing_card" | "briefing_drawer" | "plugin_preview";
  compact?: boolean;
  allowDisabled?: boolean;
}) {
  const [current, setCurrent] = useState<PluginViewCardData>(card);
  const [expanded, setExpanded] = useState<boolean>(
    card.live_render !== false && card.rendered !== false,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setCurrent(card);
    setExpanded(card.live_render !== false && card.rendered !== false);
    setError("");
  }, [card]);

  const triggerRender = useCallback(
    async (overrideParams?: Record<string, unknown>) => {
      if (!renderView) {
        setExpanded(true);
        return;
      }
      setLoading(true);
      setError("");
      try {
        const next = await renderView(
          current.plugin_id,
          current.view_id,
          overrideParams ?? current.params ?? {},
          {
            theme: currentResolvedTheme(),
            viewport: currentHostViewport(),
            surface,
            allow_disabled: allowDisabled,
          },
        );
        setCurrent({ ...next, rendered: true });
        setExpanded(true);
      } catch (err) {
        setError(err instanceof Error ? err.message : tr("视图渲染失败"));
      } finally {
        setLoading(false);
      }
    },
    [allowDisabled, current.params, current.plugin_id, current.view_id, renderView, surface],
  );

  // Live cards read the canonical view. Events cannot supply HTML or change the target.
  useEffect(() => {
    if (!subscribeEvents || !renderView || !expanded || card.live_render === false) return;
    let timer: number | undefined;
    let controller: AbortController | undefined;
    const unsubscribe = subscribeEvents(event => {
      if (event.type !== "plugin_event" || event.plugin_id !== card.plugin_id ||
          event.event !== "view_invalidated" || event.payload.view_id !== card.view_id ||
          JSON.stringify(event.payload.params) !== JSON.stringify(card.params)) return;
      window.clearTimeout(timer);
      controller?.abort();
      timer = window.setTimeout(async () => {
        const request = controller = new AbortController();
        try {
          const next = await renderView(card.plugin_id, card.view_id, card.params, { surface, signal: request.signal });
          if (!request.signal.aborted) {
            setCurrent(next);
            setError("");
          }
        } catch {
          if (!request.signal.aborted) setError(tr("暂时无法更新，显示上次进展"));
        }
      }, 250);
    });
    return () => { unsubscribe(); window.clearTimeout(timer); controller?.abort(); };
  }, [card, expanded, renderView, subscribeEvents, surface]);

  const hasContent =
    current.mode === "sandbox_html"
      ? Boolean(current.html && current.html.trim())
      : Boolean(current.spec && current.spec.blocks && current.spec.blocks.length > 0);

  return (
    <article
      className={`pvc-card${compact ? " is-compact" : ""}`}
      data-neko-part="viz-card"
      data-plugin-id={current.plugin_id}
      data-view-id={current.view_id}
      data-view-mode={current.mode}
    >
      <header className="pvc-header">
        <div className="pvc-titles">
          <div className="pvc-title-row">
            <h4 className="pvc-title">{current.title}</h4>
            {current.plugin_name && (
              <span className="pvc-badge">{current.plugin_name}</span>
            )}
          </div>
          {current.subtitle && <p className="pvc-subtitle">{current.subtitle}</p>}
        </div>
        <div className="pvc-actions">
          {onOpen && (
            <button type="button" className="pvc-btn" onClick={onOpen}>
              <LayoutDashboard /> {tr("查看详情")}
            </button>
          )}
          {renderView && expanded && (
            <button
              type="button"
              className="pvc-btn"
              disabled={loading}
              aria-label={tr("刷新 {0}", current.title)}
              onClick={() => void triggerRender()}
            >
              {loading ? <Loader2 className="spin" /> : <RefreshCw />}
              {tr("刷新")}
            </button>
          )}
          {current.ask_prompt && onAsk && (
            <button
              type="button"
              className="pvc-btn"
              onClick={() => onAsk(current.ask_prompt!)}
            >
              <Sparkles />
              {tr("让 Neko 解读")}
            </button>
          )}
        </div>
      </header>

      {error && (
        <div className="pvc-error" role="alert">
          <AlertTriangle aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {!expanded ? (
        <div className="pvc-deferred" data-deferred="true">
          {current.fallback_markdown ? (
            <p className="pvc-fallback">{current.fallback_markdown}</p>
          ) : (
            <p className="pvc-deferred-hint">
              {tr("展开后会加载最新数据。")}
            </p>
          )}
          <button
            type="button"
            className="pvc-btn is-primary"
            disabled={loading}
            onClick={() => void triggerRender()}
          >
            {loading ? <Loader2 className="spin" /> : <Play />}
            {loading ? tr("正在加载…") : tr("展开查看")}
          </button>
        </div>
      ) : loading && !hasContent ? (
        <div className="pvc-empty">
          <Loader2 className="spin" aria-hidden="true" />
          <span>{tr("正在加载看板…")}</span>
        </div>
      ) : current.status === "error" ? (
        <div className="pvc-error" role="alert">
          <AlertTriangle aria-hidden="true" />
          <span>{current.fallback_markdown || tr("看板数据加载失败，请点击刷新重试。")}</span>
        </div>
      ) : current.mode === "sandbox_html" ? (
        current.html?.trim() ? (
          <SandboxedHtmlFrame
            html={current.html}
            title={current.title}
            heightHint={current.height_hint}
            maxHeight={current.max_height}
            onRequestParams={renderView ? (p) => void triggerRender(p) : undefined}
            onAskChat={onAsk}
          />
        ) : (
          <div className="pvc-empty">
            <LayoutDashboard aria-hidden="true" />
            <span>{current.fallback_markdown || tr("暂无可视化内容")}</span>
          </div>
        )
      ) : current.spec && current.spec.blocks.length > 0 ? (
        <div className="pvc-blocks">
          {current.spec.blocks.map((block, idx) => (
            <DeclarativeBlockRenderer key={`${block.type}-${idx}`} block={block} />
          ))}
        </div>
      ) : (
        <div className="pvc-empty">
          <LayoutDashboard aria-hidden="true" />
          <span>
            {current.spec?.empty_message || current.fallback_markdown || tr("暂无可展示的数据")}
          </span>
        </div>
      )}

      {(current.as_of || current.spec?.disclaimer) && (
        <footer className="pvc-footer">
          {current.spec?.disclaimer && (
            <p className="pvc-disclaimer">{current.spec.disclaimer}</p>
          )}
          {current.as_of && (
            <span>{tr("数据时间：")}{current.as_of.slice(0, 16).replace("T", " ")}</span>
          )}
        </footer>
      )}
    </article>
  );
}
