import { useEffect, useState } from "react";
import { Badge, Connection, DshConnection, type Connections } from "./connections";
import { BrandImage } from "./model-brand";
import { formatBucketLabel, quotaTone, quotaReset, quotaProviders, resolveProviderMeta, type DynamicProviders } from "../lib/model-meta";
import { runnerLabels } from "./subtasks";

type Bucket = {
  label: string;
  amount?: string;
  percent?: number;
  reset?: string;
};
export type Quotas = Record<
  string,
  {
    source: string;
    at?: string;
    rings?: Bucket[];
    kind?: "extra";
    title?: string;
    badge_status?: "ready" | "logged_out" | "unconfigured" | "error";
    manage_url?: string;
  }
>;

const extraLabels = {
  ready: "已就绪", logged_out: "待登录", unconfigured: "待配余额令牌", error: "查询异常",
};

function localLink(url?: string) {
  const match = url?.match(/^http:\/\/(?:127\.0\.0\.1|localhost):([0-9]{1,5})\/[^\s\\]*$/);
  return match && +match[1] > 0 && +match[1] <= 65535 ? url : undefined;
}

function QuotaLine({ bucket, now, color, track }: {
  bucket: Bucket; now: number; color: string; track: string;
}) {
  const { percent, label, amount, reset } = bucket;
  const countdown = quotaReset(reset, now);
  const currency = label === "CNY" ? "¥" : label === "USD" ? "$" : "";
  const hasMeter = percent != null && Number.isFinite(percent);
  return <div className="bucket" data-tone={quotaTone(percent)}>
    <span>{formatBucketLabel(label)}{amount != null && " 余额"}</span>
    {countdown && <time dateTime={reset} title={countdown.exact}>
      {countdown.remaining}<span>{countdown.exact}</span>
    </time>}
    <b>{amount != null ? currency + amount : hasMeter ? `${percent}%` : "—"}</b>
    {hasMeter && <div className="quota-track" style={{ background: track }} aria-hidden="true">
      <div style={{ background: `var(--warning-ink, ${color})`, transform: `scaleX(${Math.min(100, Math.max(0, percent)) / 100})` }} />
    </div>}
  </div>;
}

export function Gauges({
  accounts,
  data,
  usage = {},
  ollama,
  models, routes, providers,
}: {
  accounts: Connections;
  models?: Record<string, string | null>;
  routes?: Record<string, string[]>;
  providers?: DynamicProviders;
  data?: Quotas;
  ollama?: string | null;
  usage: Record<string, { tokens: number; estimated: number }>;
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [data]);
  const sources = quotaProviders(models, routes, data, providers);
  const extras = Object.keys(data ?? {}).filter(key => data?.[key].kind === "extra");
  const keys = new Set(["agy", "codex", ...sources, ...extras, "dsh", "deepseek", "ollama"]);
  return (
    <>
      {[...keys].map((key) => {
        const info = data?.[key];
        const meta = resolveProviderMeta(key, providers);
        const service = key === "agy" || key === "codex" || key === "deepseek" ? key : undefined;
        const status = info?.badge_status ?? "error";
        const link = info?.kind === "extra" && localLink(info.manage_url);
        const local = key === "ollama";
        const reported =
          (usage[key]?.tokens || 0) - (usage[key]?.estimated || 0);
        const buckets = info?.rings || [];
        return (
          <div className="card gauges" key={key} data-deepseek-connection={key === "deepseek" ? "" : undefined}>
            <div className="row">
              <span className="gauge-head-title">
                <BrandImage provider={key} className="quota-logo" fallback={<span className="ui-dot" style={{ background: meta.color }} />} />
                <b>{key === "dsh" ? meta.name : info?.title || runnerLabels[key] || meta.name}</b>
              </span>
              {service || key === "dsh" ? (
                <Badge state={accounts.auth?.[service ?? "dsh"]} />
              ) : info?.kind === "extra" ? (
                <span className={`auth-badge ${status}`}><i />{extraLabels[status]}</span>
              ) : (
                <small>
                  {info?.at &&
                    new Date(info.at).toLocaleString("zh-CN", {
                      hour: "2-digit",
                      minute: "2-digit",
                      hour12: false,
                    })}
                </small>
              )}
            </div>
            <div className="gauge-source">
              {buckets.some(bucket => bucket.percent != null) && "剩余额度 · "}
              {local
                ? ollama
                  ? `本机运行 · ${ollama} · 无订阅限制`
                  : "未配置"
                : key === "dsh"
                  ? `${meta.tagline}${accounts.auth?.dsh?.shares_key_with === "deepseek" ? " · 余额与 DeepSeek 共享" : ""}`
                  : info?.source || (data ? "无法读取额度" : "正在读取…")}
            </div>
            <div className="buckets">
              {buckets.map((b) => (
                <QuotaLine key={b.label}
                  now={now}
                  bucket={b}
                  color={meta.color}
                  track={meta.track}
                />
              ))}
            </div>
            {!local && info?.at && (
              <small>
                更新于 {new Date(info.at).toLocaleTimeString("zh-CN")}{" "}
              </small>
            )}
            {reported > 0 && (
              <small>
                本应用累计 · 供应商已上报 {reported.toLocaleString()} Token
              </small>
            )}
            {key === "dsh" ? <DshConnection accounts={accounts} /> : service && <Connection service={service} accounts={accounts} />}
            {link && (
              <a className="quota-manage" href={link} target="_blank" rel="noopener noreferrer">
                配置模型源与余额令牌 ↗
              </a>
            )}
          </div>
        );
      })}
    </>
  );
}
