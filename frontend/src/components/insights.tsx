import { Badge, Connection, DshConnection, type Connections } from "./connections";
import { modelLogo } from "./model-picker";
import { quotaProviders, resolveProviderMeta, type DynamicProviders } from "../lib/model-meta";
import { runnerLabels } from "./subtasks";

type Bucket = {
  label: string;
  amount?: string;
  percent?: number;
  reset?: string;
};
export type Quotas = Record<
  string,
  { source: string; at?: string; rings?: Bucket[] }
>;

function Ring({
  bucket,
  color,
  track,
}: {
  bucket: Bucket;
  color: string;
  track: string;
}) {
  const { percent, label, reset, amount } = bucket;
  const r = 32;
  const c = 2 * Math.PI * r;
  const isBalance = percent == null;
  const numAmount = amount != null ? Number(amount) : 0;
  const visualPct = isBalance
    ? numAmount > 0
      ? Math.min(
          96,
          Math.max(
            20,
            Math.round((Math.log10(numAmount + 1) / Math.log10(101)) * 100),
          ),
        )
      : 0
    : Math.max(0, Math.min(100, percent));
  const strokeColor =
    !isBalance && percent <= 15 ? "var(--status-danger)" : color;
  const dashOffset = c * (1 - visualPct / 100);
  const displayValue =
    amount != null
      ? (label === "CNY" ? "¥" : label === "USD" ? "$" : "") + amount
      : percent + "%";

  return (
    <div className="bucket">
      <div className="meter-svg-wrap">
        <svg viewBox="0 0 76 76" className="meter-svg" aria-hidden="true">
          <circle
            cx="38"
            cy="38"
            r={r}
            fill="none"
            stroke={track}
            strokeWidth="5.5"
          />
          {visualPct > 0 && (
            <circle
              cx="38"
              cy="38"
              r={r}
              fill="none"
              stroke={strokeColor}
              strokeWidth="5.5"
              strokeLinecap="round"
              strokeDasharray={c}
              strokeDashoffset={dashOffset}
              transform="rotate(-90 38 38)"
              className="qr-arc"
            />
          )}
        </svg>
        <b className="meter-val">{displayValue}</b>
      </div>
      <div className="bucket-caption">
        {label
          .replace("Claude and GPT", "Claude / GPT")
          .replace("weekly", "7 天")
          .replace("168h", "7 天")
          .replace("5h", "5 小时")}
        {reset && (
          <small>
            {new Date(reset).toLocaleString("zh-CN", {
              month: "numeric",
              day: "numeric",
              hour: "2-digit",
              minute: "2-digit",
              hour12: false,
            })}{" "}
            重置
          </small>
        )}
      </div>
    </div>
  );
}

export function Gauges({
  accounts,
  data,
  usage,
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
  const keys = new Set(["agy", "codex", ...quotaProviders(models, routes, data, providers), "dsh", "deepseek", "ollama"]);
  return (
    <>
      {[...keys].map((key) => {
        const info = data?.[key];
        const meta = resolveProviderMeta(key, providers);
        const service = key === "agy" || key === "codex" || key === "deepseek" ? key : undefined;
        const logo = modelLogo(key);
        const local = key === "ollama";
        const reported =
          (usage[key]?.tokens || 0) - (usage[key]?.estimated || 0);
        const buckets = info?.rings || [];
        return (
          <div className="card gauges" key={key} data-deepseek-connection={key === "deepseek" ? "" : undefined}>
            <div className="row">
              <span className="gauge-head-title">
                {logo ? <img className="quota-logo" src={logo} alt="" data-provider={key} />
                  : <span className="ui-dot" style={{ background: meta.color }} />}
                <b>{key === "dsh" ? meta.name : runnerLabels[key] || meta.name}</b>
              </span>
              {service || key === "dsh" ? (
                <Badge state={accounts.auth?.[service ?? "dsh"]} />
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
                <Ring
                  key={b.label}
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
          </div>
        );
      })}
    </>
  );
}
