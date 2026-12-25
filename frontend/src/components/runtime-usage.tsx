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

  return (
    <section className="card runtime-usage" id="usage">
      <h3>近 30 天运行统计</h3>
      {failed ? <p>暂无法加载统计</p> : !rows ? <p>正在加载…</p> : !rows.length && <p>暂无运行记录</p>}
      {rows?.map(row => (
        <div className="usage-provider" key={row.provider}>
          <b className="gauge-head-title">
            <BrandImage provider={row.provider} className="quota-logo" />
            {resolveProviderMeta(row.provider, providers).name}
          </b>
          <dl>
            <dt>运行</dt><dd>{row.runs} 次</dd>
            <dt>未正常完成</dt><dd>{row.failed} 次</dd>
            {row.ttft_ms != null && <><dt>平均开始回复用时</dt><dd>{(row.ttft_ms / 1000).toLocaleString("zh-CN", { maximumFractionDigits: 3 })} 秒</dd></>}
            {row.input_tokens != null && <><dt title="模型统计内容长短的单位，不等同于字数">输入字词量</dt><dd>{row.input_tokens.toLocaleString()}</dd></>}
            {row.output_tokens != null && <><dt title="模型统计内容长短的单位，不等同于字数">回复字词量</dt><dd>{row.output_tokens.toLocaleString()}</dd></>}
            {!!row.cache_observed_input_tokens && row.cached_input_tokens != null && <>
              <dt>已复用的输入比例</dt><dd>{(100 * row.cached_input_tokens / row.cache_observed_input_tokens).toFixed(1)}%</dd>
            </>}
            {row.tool_calls > 0 && <><dt>工具成功</dt><dd>{row.tool_calls - row.tool_errors}/{row.tool_calls}</dd></>}
          </dl>
        </div>
      ))}
    </section>
  );
}
