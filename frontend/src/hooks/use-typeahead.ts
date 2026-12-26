import { useEffect, useState } from "react";
import type { AppApi } from "../lib/batch-a";

export function useTypeahead<T>(api: AppApi, path: string | null, delay = 180) {
  const [receipt, setReceipt] = useState<{ path: string; data?: T; error?: true }>();
  useEffect(() => {
    setReceipt(undefined);
    if (path === null) return;
    const request = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const data: T = await (await api(path, { signal: request.signal })).json();
        if (!request.signal.aborted) setReceipt({ path, data });
      } catch {
        if (!request.signal.aborted) setReceipt({ path, error: true });
      }
    }, delay);
    return () => {
      window.clearTimeout(timer);
      request.abort();
    };
  }, [api, path, delay]);
  const current = receipt?.path === path ? receipt : undefined;
  return { data: current?.data, error: current?.error, loading: path !== null && !current };
}
