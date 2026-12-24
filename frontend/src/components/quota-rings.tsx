import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronRight, RefreshCw } from "lucide-react";
import type { Quotas } from "./insights";
import { modelLogo } from "./model-picker";
import { PROVIDER_META, formatBucketLabel, quotaTone, quotaOrbit, quotaProviders, resolveProviderMeta, type DynamicProviders, type ProviderKey } from "../lib/model-meta";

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
  track: string;
  fillPercent: number; // 0..100 for SVG arc
  headline: string; // concise value e.g. "74%", "¥19.5", "…"
  isLoading: boolean;
  sourceLabel: string;
  buckets: QuotaBucket[];
  at?: string;
};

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
  providers,
  subtaskRoutes,
  collapsed,
  onOpenDrawer,
  onRefresh,
}: {
  quotas?: Quotas;
  loading?: boolean;
  providers?: DynamicProviders;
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
    const enabled = quotaProviders(modelsByProvider, subtaskRoutes, quotas, providers);
    if (modelsByProvider?.deepseek || subtaskRoutes?.deepseek?.length ||
      (quotas?.deepseek && quotas.deepseek.source !== "未配置")) enabled.push("deepseek");

    if (!enabled.length) {
      const hasOllama = Boolean(modelsByProvider?.ollama);
      const fallbackKey: ProviderKey = hasOllama ? "ollama" : "local";
      const meta = PROVIDER_META[fallbackKey];
      return [
        {
          key: fallbackKey,
          name: meta.name,
          color: meta.color,
          track: meta.track,
          fillPercent: 100,
          headline: hasOllama ? "本机" : "离线",
          isLoading: false,
          sourceLabel: hasOllama
            ? `本机模型 · ${modelsByProvider?.ollama}`
            : "仅本地规则 · 无订阅限制",
          buckets: [],
        },
      ];
    }

    return enabled.map((key) => {
      const meta = resolveProviderMeta(key, providers);
      const info = quotas?.[key];
      const buckets = info?.rings || [];
      const isLoading = !quotas;

      let fillPercent = 0;
      let headline = isLoading ? "…" : "—";

      if (key === "deepseek") {
        const bal = buckets[0];
        if (bal?.amount != null) headline = formatCompactCurrency(bal.label, bal.amount);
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
        }
      }

      return {
        key,
        name: meta.name,
        color: meta.color,
        track: meta.track,
        fillPercent,
        headline,
        isLoading,
        sourceLabel: info?.source || (isLoading ? "正在获取额度…" : "暂未取得额度"),
        buckets,
        at: info?.at,
      };
    });
  }, [quotas, modelsByProvider, subtaskRoutes, providers]);

  const orbits = sources.filter(src => !["deepseek", "local", "ollama"].includes(src.key));
  const tooltip = sources.map(src => `${src.name} ${src.headline}`).join(" · ");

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
      // Open above the grid so the card never intercepts the adjacent device/version buttons.
      if (!collapsed || vw < 1024) {
        setCoords({ left: rect.left, bottom: Math.max(14, vh - rect.top + 6) });
        return;
      }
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
          style={{ ...coords, maxHeight: `calc(100dvh - ${coords.bottom + 12}px)` }}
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
                  {modelLogo(src.key) ? <img className="quota-logo" src={modelLogo(src.key)} alt="" data-provider={src.key} />
                    : <span className="ui-dot" style={{ background: src.color }} />}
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
                          <b>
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
                      const tone = quotaTone(b.percent);
                      const resetText = formatResetShort(b.reset);
                      return (
                        <div className="qr-bar-item" data-tone={tone} key={b.label}>
                          <div className="qr-bar-meta">
                            <span className="qr-bar-label">
                              {formatBucketLabel(b.label)}
                            </span>
                            <span className="qr-bar-right">
                              {resetText && (
                                <small className="qr-reset">{resetText}</small>
                              )}
                              <b className="qr-pct">
                                {tone === "unknown" ? "—" : `${pct}%`}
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
                                transform: `scaleX(${pct / 100})`,
                                background: `var(--warning-ink, ${src.color})`,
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
          (loading ? " loading" : "")
        }
        aria-label="模型与额度"
        aria-description={tooltip}
        aria-haspopup="dialog"
        title={`模型与额度 · ${tooltip}`}
        onFocus={event => { if (event.currentTarget.matches(":focus-visible")) openHover(); }}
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
          <svg viewBox="0 0 28 28" className="qr-svg" width="28" height="28" fill="none">
            {!orbits.length && <circle cx="14" cy="14" r="12.5" stroke="var(--text-tertiary)" strokeWidth="2" />}
            {orbits.map((src, index) => {
              const geometry = quotaOrbit(orbits.length, index);
              const known = src.buckets.some(b => typeof b.percent === "number");
              return (
                <g key={src.key} data-provider={src.key} transform="rotate(-90 14 14)" stroke={src.color}>
                  <circle cx="14" cy="14" {...geometry} opacity={known ? .16 : .6}
                    strokeDasharray={known ? undefined : "2 2"} className={src.isLoading ? "qr-track-pulse" : ""} />
                  {known && <circle cx="14" cy="14" {...geometry} className="qr-arc"
                    pathLength="100" strokeDasharray="100" strokeDashoffset={100 - src.fillPercent}
                    strokeLinecap={src.fillPercent ? "round" : "butt"} />}
                </g>
              );
            })}
          </svg>
        </div>
      </button>
      {hoverCard}
    </div>
  );
}
