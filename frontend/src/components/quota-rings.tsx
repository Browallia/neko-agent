import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronRight, RefreshCw } from "lucide-react";
import type { Quotas } from "./insights";
import { PROVIDER_META, type ProviderKey } from "../lib/model-meta";

type QuotaBucket = {
  label: string;
  amount?: string;
  percent?: number;
  reset?: string;
};

type RingSource = {
  key: ProviderKey;
  name: string;
  color: string;
  soft: string;
  track: string;
  fillPercent: number; // 0..100 for SVG arc
  headline: string; // concise value e.g. "74%", "¥19.5", "…"
  isWarning: boolean;
  isLoading: boolean;
  sourceLabel: string;
  buckets: QuotaBucket[];
  at?: string;
};

function formatBucketLabel(label: string) {
  return label
    .replace("Claude and GPT", "Claude / GPT")
    .replace("weekly", "7 天")
    .replace("168h", "7 天")
    .replace("5h", "5 小时");
}

function formatResetShort(reset?: string) {
  if (!reset) return "";
  const d = new Date(reset);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  if (sameDay) {
    return (
      d.toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }) + " 重置"
    );
  }
  return (
    d.toLocaleString("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }) + " 重置"
  );
}

function formatCurrency(label: string, amount: string) {
  const num = Number(amount);
  const sym = label === "USD" ? "$" : label === "CNY" ? "¥" : label + " ";
  if (Number.isNaN(num)) return sym + amount;
  return sym + num.toFixed(2);
}

function formatCompactCurrency(label: string, amount: string) {
  const num = Number(amount);
  const sym = label === "USD" ? "$" : label === "CNY" ? "¥" : "";
  if (Number.isNaN(num)) return sym + amount;
  if (num >= 100) return sym + Math.round(num);
  return sym + (Math.round(num * 10) / 10).toString();
}

export function QuotaRingsWidget({
  quotas,
  loading,
  modelsByProvider,
  subtaskRoutes,
  collapsed,
  onOpenDrawer,
  onRefresh,
}: {
  quotas?: Quotas;
  loading?: boolean;
  modelsByProvider?: Record<string, string | null>;
  subtaskRoutes?: Record<string, string[]>;
  collapsed?: boolean;
  onOpenDrawer: () => void;
  onRefresh: () => void;
}) {
  const [hovered, setHovered] = useState(false);
  const [coords, setCoords] = useState<{ left: number; bottom: number }>({
    left: 268,
    bottom: 16,
  });
  const triggerRef = useRef<HTMLButtonElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const closeTimer = useRef<number | undefined>(undefined);

  const sources = useMemo<RingSource[]>(() => {
    const keys: ProviderKey[] = ["agy", "codex", "deepseek"];
    const enabled = keys.filter((k) => {
      if (modelsByProvider?.[k]) return true;
      if (subtaskRoutes?.[k]?.length) return true;
      if (quotas?.[k] && quotas[k].source !== "未配置") return true;
      return false;
    });

    if (!enabled.length) {
      const hasOllama = Boolean(modelsByProvider?.ollama);
      const fallbackKey: ProviderKey = hasOllama ? "ollama" : "local";
      const meta = PROVIDER_META[fallbackKey];
      return [
        {
          key: fallbackKey,
          name: meta.name,
          color: meta.color,
          soft: meta.soft,
          track: meta.track,
          fillPercent: 100,
          headline: hasOllama ? "本机" : "离线",
          isWarning: false,
          isLoading: false,
          sourceLabel: hasOllama
            ? `本机模型 · ${modelsByProvider?.ollama}`
            : "仅本地规则 · 无订阅限制",
          buckets: [],
        },
      ];
    }

    return enabled.map((key) => {
      const meta = PROVIDER_META[key];
      const info = quotas?.[key];
      const buckets = info?.rings || [];
      const isLoading = !quotas;

      let fillPercent = 0;
      let headline = isLoading ? "…" : "—";
      let isWarning = false;

      if (key === "deepseek") {
        const bal = buckets[0];
        if (bal?.amount != null) {
          const num = Number(bal.amount);
          fillPercent =
            num > 0
              ? Math.min(
                  96,
                  Math.max(
                    18,
                    Math.round((Math.log10(num + 1) / Math.log10(101)) * 100),
                  ),
                )
              : 0;
          headline = formatCompactCurrency(bal.label, bal.amount);
          isWarning = num <= 1;
        } else if (!isLoading) {
          fillPercent = 0;
          headline = "—";
        }
      } else {
        const numeric = buckets.filter(
          (b): b is QuotaBucket & { percent: number } =>
            typeof b.percent === "number",
        );
        if (numeric.length > 0) {
          // Pick the tightest window so remaining headroom is never overstated
          const tightest = Math.min(...numeric.map((b) => b.percent));
          fillPercent = Math.max(0, Math.min(100, tightest));
          headline = `${tightest}%`;
          isWarning = tightest <= 15;
        }
      }

      return {
        key,
        name: meta.name,
        color: meta.color,
        soft: meta.soft,
        track: meta.track,
        fillPercent,
        headline,
        isWarning,
        isLoading,
        sourceLabel: info?.source || (isLoading ? "正在获取额度…" : "暂未取得额度"),
        buckets,
        at: info?.at,
      };
    });
  }, [quotas, modelsByProvider, subtaskRoutes]);

  // Adaptive SVG geometry: 1 ring (spacious), 2 rings, or 3 concentric rings
  const ringGeometries = useMemo(() => {
    const count = sources.length;
    if (count === 1) {
      return [{ r: 17.5, strokeWidth: 4.5 }];
    }
    if (count === 2) {
      return [
        { r: 19, strokeWidth: 4.0 },
        { r: 12.5, strokeWidth: 4.0 },
      ];
    }
    return [
      { r: 19.5, strokeWidth: 3.4 },
      { r: 14, strokeWidth: 3.4 },
      { r: 8.5, strokeWidth: 3.4 },
    ];
  }, [sources.length]);

  const scheduleClose = () => {
    window.clearTimeout(closeTimer.current);
    closeTimer.current = window.setTimeout(() => setHovered(false), 180);
  };

  const openHover = () => {
    if (
      typeof window !== "undefined" &&
      (window.innerWidth < 768 || matchMedia("(hover: none)").matches)
    ) {
      return;
    }
    window.clearTimeout(closeTimer.current);
    setHovered(true);
  };

  useEffect(() => {
    return () => window.clearTimeout(closeTimer.current);
  }, []);

  useLayoutEffect(() => {
    if (!hovered) return;
    function updatePos() {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const cardW = 304;
      const preferredLeft = rect.right + 12;
      const left =
        preferredLeft + cardW + 12 <= vw
          ? preferredLeft
          : Math.max(12, vw - cardW - 12);
      const bottom = Math.max(14, Math.min(vh - 220, vh - rect.bottom));
      setCoords({ left, bottom });
    }
    updatePos();
    window.addEventListener("resize", updatePos);
    return () => window.removeEventListener("resize", updatePos);
  }, [hovered, collapsed]);

  useEffect(() => {
    if (!hovered) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setHovered(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [hovered]);

  const latestAt = useMemo(() => {
    const times = sources
      .map((s) => (s.at ? Date.parse(s.at) : 0))
      .filter((t) => t > 0);
    if (!times.length) return "";
    return new Date(Math.max(...times)).toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }, [sources]);

  const hoverCard = hovered
    ? createPortal(
        <div
          ref={cardRef}
          className="qr-hover-card"
          role="tooltip"
          style={{ left: coords.left, bottom: coords.bottom }}
          onMouseEnter={openHover}
          onMouseLeave={scheduleClose}
        >
          <div className="qr-hover-head">
            <div>
              <span className="qr-hover-title">实时模型额度</span>
              {latestAt && <small>更新于 {latestAt}</small>}
            </div>
            <button
              type="button"
              className="qr-refresh-btn"
              aria-label="刷新额度"
              title="刷新额度"
              onClick={(e) => {
                e.stopPropagation();
                onRefresh();
              }}
            >
              <RefreshCw className={loading ? "spin" : ""} />
            </button>
          </div>

          <div className="qr-hover-list">
            {sources.map((src) => (
              <div className="qr-hover-source" key={src.key}>
                <div className="qr-hover-source-head">
                  <span
                    className="ui-dot"
                    style={{ background: src.color }}
                  />
                  <span className="qr-hover-source-name">{src.name}</span>
                  <small className="qr-hover-source-sub">
                    {src.sourceLabel}
                  </small>
                </div>

                {src.key === "deepseek" ? (
                  src.buckets.length > 0 ? (
                    <div className="qr-balance-row">
                      {src.buckets.map((b) => (
                        <div className="qr-balance-pill" key={b.label}>
                          <span>{b.label} 余额</span>
                          <b style={{ color: src.color }}>
                            {b.amount != null
                              ? formatCurrency(b.label, b.amount)
                              : "—"}
                          </b>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="qr-empty-note">{src.sourceLabel}</div>
                  )
                ) : src.buckets.length > 0 ? (
                  <div className="qr-bucket-bars">
                    {src.buckets.map((b) => {
                      const pct = Math.max(0, Math.min(100, b.percent ?? 0));
                      const low = pct <= 15;
                      const resetText = formatResetShort(b.reset);
                      return (
                        <div className="qr-bar-item" key={b.label}>
                          <div className="qr-bar-meta">
                            <span className="qr-bar-label">
                              {formatBucketLabel(b.label)}
                            </span>
                            <span className="qr-bar-right">
                              {resetText && (
                                <small className="qr-reset">{resetText}</small>
                              )}
                              <b
                                className={
                                  "qr-pct" + (low ? " warn" : "")
                                }
                              >
                                {pct}%
                              </b>
                            </span>
                          </div>
                          <div
                            className="qr-bar-track"
                            style={{ background: src.track }}
                          >
                            <div
                              className="qr-bar-fill"
                              style={{
                                width: `${pct}%`,
                                background: low
                                  ? "var(--status-danger)"
                                  : src.color,
                              }}
                            />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="qr-empty-note">{src.sourceLabel}</div>
                )}
              </div>
            ))}
          </div>

          <button
            type="button"
            className="qr-hover-foot"
            onClick={() => {
              setHovered(false);
              onOpenDrawer();
            }}
          >
            <span>查看完整额度与路由设置</span>
            <ChevronRight />
          </button>
        </div>,
        document.body,
      )
    : null;

  return (
    <div
      className="qr-wrap"
      onMouseEnter={openHover}
      onMouseLeave={scheduleClose}
    >
      <button
        ref={triggerRef}
        type="button"
        className={
          "qr-trigger" +
          (sources.length === 1 ? " single" : " multi") +
          (loading ? " loading" : "")
        }
        aria-label="模型与额度"
        onFocus={openHover}
        onBlur={(e) => {
          if (!cardRef.current?.contains(e.relatedTarget as Node)) {
            scheduleClose();
          }
        }}
        onClick={() => {
          setHovered(false);
          onOpenDrawer();
        }}
      >
        <div className="qr-svg-box" aria-hidden="true">
          <svg viewBox="0 0 46 46" className="qr-svg">
            {sources.map((src, idx) => {
              const geom =
                ringGeometries[idx] ||
                ringGeometries[ringGeometries.length - 1];
              const circumference = 2 * Math.PI * geom.r;
              const pct = src.isLoading ? 0 : src.fillPercent;
              const dashOffset = circumference * (1 - pct / 100);
              return (
                <g key={src.key}>
                  <circle
                    cx="23"
                    cy="23"
                    r={geom.r}
                    fill="none"
                    stroke={src.track}
                    strokeWidth={geom.strokeWidth}
                    className={src.isLoading ? "qr-track-pulse" : ""}
                  />
                  {!src.isLoading && pct > 0 && (
                    <circle
                      cx="23"
                      cy="23"
                      r={geom.r}
                      fill="none"
                      stroke={
                        src.isWarning ? "var(--status-danger)" : src.color
                      }
                      strokeWidth={geom.strokeWidth}
                      strokeLinecap="round"
                      strokeDasharray={circumference}
                      strokeDashoffset={dashOffset}
                      transform="rotate(-90 23 23)"
                      className="qr-arc"
                    />
                  )}
                </g>
              );
            })}
            {sources.length === 1 && !sources[0].isLoading && (
              <text
                x="23"
                y="23.5"
                textAnchor="middle"
                dominantBaseline="central"
                className="qr-center-text"
              >
                {sources[0].headline}
              </text>
            )}
          </svg>
        </div>

        <div className="qr-summary">
          <div className="qr-summary-top">
            <span className="qr-summary-title">模型额度</span>
            <ChevronRight className="qr-summary-arrow" />
          </div>
          <div className="qr-legend">
            {sources.map((src) => (
              <span
                key={src.key}
                className={
                  "qr-legend-item" + (src.isWarning ? " warn" : "")
                }
                title={`${src.name}: ${src.headline}`}
              >
                <span
                  className="qr-legend-dot"
                  style={{ background: src.color }}
                />
                <span>
                  {sources.length === 1
                    ? `${src.name} · ${src.headline}`
                    : src.headline}
                </span>
              </span>
            ))}
          </div>
        </div>
      </button>
      {hoverCard}
    </div>
  );
}
