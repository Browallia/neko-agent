import { useCallback, useEffect, useRef, useState } from "react";
import { DROP_LIMIT, mergeDropReceipt, type DropReceipt } from "../lib/batch-d";
import type { SubscribeEvents } from "./use-events";

export type DropApi = (path: string, options?: RequestInit) => Promise<Response>;

export function useDrops(enabled: boolean, api: DropApi, subscribe: SubscribeEvents) {
  const [receipts, setReceipts] = useState<DropReceipt[]>([]);
  const [loadError, setLoadError] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const request = useRef<{ abort: AbortController; updates: DropReceipt[] } | null>(null);
  const apply = useCallback((receipt: DropReceipt) => {
    request.current?.updates.push(receipt);
    setReceipts(current => mergeDropReceipt(current, receipt).slice(0, DROP_LIMIT * 2));
  }, []);
  const refresh = useCallback(async () => {
    if (!enabled) return;
    request.current?.abort.abort();
    const read = { abort: new AbortController(), updates: [] as DropReceipt[] };
    request.current = read;
    try {
      const snapshot: DropReceipt[] = await (await api(`drops?limit=${DROP_LIMIT}`, { signal: read.abort.signal })).json();
      if (!Array.isArray(snapshot)) throw Error("Invalid drop list");
      if (!read.abort.signal.aborted) {
        setReceipts(read.updates.reduce(mergeDropReceipt, snapshot).slice(0, DROP_LIMIT * 2));
        setLoadError(false);
        setLoaded(true);
      }
    } catch {
      if (!read.abort.signal.aborted) setLoadError(true);
    } finally {
      if (request.current === read) request.current = null;
    }
  }, [api, enabled]);
  useEffect(() => {
    if (!enabled) {
      setReceipts([]);
      setLoadError(false);
      setLoaded(false);
      return;
    }
    const unsubscribe = subscribe(event => {
      if (event.type === "drop_updated") apply(event.receipt);
      if (event.type === "sync") void refresh();
    });
    return () => { unsubscribe(); request.current?.abort.abort(); };
  }, [enabled, subscribe, apply, refresh]);
  return { receipts, loadError, loaded, apply, refresh };
}
