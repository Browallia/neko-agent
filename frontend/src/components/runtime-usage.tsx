import { useEffect, useState } from "react";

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
}: {
  api: (path: string, options?: RequestInit) => Promise<Response>;
  refreshKey?: number;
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
    <section className="card">
      <h3>近 30 天运行统计</h3>
      {failed ? <p>暂无法加载统计</p> : !rows ? <p>正在加载…</p> : !rows.length && <p>暂无运行记录</p>}
      {rows?.map((row) => (
        <p key={row.provider}>
          <b>{row.provider}</b> · {row.runs} 次运行 · {row.failed} 次未正常完成
          {row.ttft_ms !== null && ` · 平均首字 ${row.ttft_ms} ms`}
          {row.input_tokens !== null && ` · 输入 ${row.input_tokens.toLocaleString()} tokens`}
          {row.output_tokens !== null && ` · 输出 ${row.output_tokens.toLocaleString()} tokens`}
          {row.cache_observed_input_tokens && row.cached_input_tokens !== null
            ? ` · 缓存命中 ${(100 * row.cached_input_tokens / row.cache_observed_input_tokens).toFixed(1)}%` : ""}
          {row.tool_calls > 0 && ` · 工具成功 ${row.tool_calls - row.tool_errors}/${row.tool_calls}`}
        </p>
      ))}
    </section>
  );
}
