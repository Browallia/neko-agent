import { SettingsSection } from "./settings-section";
import { metric } from "../i18n/format.ts";
import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";
import { resolveProviderMeta, type DynamicProviders } from "../lib/model-meta";
import { BrandImage } from "./model-brand";

type Usage = {
  provider: string;
  runs: number;
  failed: number;
  ttft_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_input_tokens: number | null;
  cache_observed_input_tokens: number | null;
  tool_calls: number;
  tool_errors: number;
};

export function RuntimeUsage({
  api,
  refreshKey = 0,
  providers,
}: {
  api: (path: string, options?: RequestInit) => Promise<Response>;
  refreshKey?: number;
  providers?: DynamicProviders;
}) {
  const [rows, setRows] = useState<Usage[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setFailed(false);
    api("runtime/usage", { signal: controller.signal })
      .then((response) => response.json())
      .then((result) => { if (active) setRows(result); })
      .catch(() => {
        if (active && !controller.signal.aborted) setFailed(true);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [api, refreshKey]);

  const summary = failed ? tr("暂无法加载统计") : !rows ? tr("正在加载…") : !rows.length ? tr("暂无运行记录")
    : tr("{0} 次运行", rows.reduce((total, row) => total + row.runs, 0));
  return <SettingsSection id="usage" label={tr("近 30 天运行统计")} value={summary}>
    <section className="card runtime-usage" id="usage">
      {failed ? <p>{tr("暂无法加载统计")}</p> : !rows ? <p>{tr("正在加载…")}</p> : !rows.length && <p>{tr("暂无运行记录")}</p>}
      {rows?.map(row => (
        <div className="usage-provider" key={row.provider}>
          <b className="gauge-head-title">
            <BrandImage provider={row.provider} className="quota-logo" />
            {resolveProviderMeta(row.provider, providers).name}
          </b>
          <dl>
            <dt>{tr("运行")}</dt><dd>{row.runs} {tr("次")}</dd>
            <dt>{tr("未正常完成")}</dt><dd>{row.failed} {tr("次")}</dd>
            {row.ttft_ms != null && <><dt>{tr("平均首字")}</dt><dd>{row.ttft_ms} ms</dd></>}
            {row.input_tokens != null && <><dt>{tr("输入")}</dt><dd>{metric(row.input_tokens)} tokens</dd></>}
            {row.output_tokens != null && <><dt>{tr("输出")}</dt><dd>{metric(row.output_tokens)} tokens</dd></>}
            {!!row.cache_observed_input_tokens && row.cached_input_tokens != null && <>
              <dt>{tr("缓存命中")}</dt><dd>{(100 * row.cached_input_tokens / row.cache_observed_input_tokens).toFixed(1)}%</dd>
            </>}
            {row.tool_calls > 0 && <><dt>{tr("工具成功")}</dt><dd>{row.tool_calls - row.tool_errors}/{row.tool_calls}</dd></>}
          </dl>
        </div>
      ))}
    </section>
  </SettingsSection>;
}
