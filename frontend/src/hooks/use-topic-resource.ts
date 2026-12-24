import { useEffect, useState } from "react";
import type { SubscribeEvents } from "./use-events";
import { isTopicRefreshEvent } from "../lib/topic-navigation";

export function useTopicResource<T>(
  path: string | null, api: (path: string, options?: RequestInit) => Promise<Response>,
  subscribe: SubscribeEvents, revision: number, detail = false,
) {
  const [state, setState] = useState<{ path: string; data?: T; error?: string }>();
  useEffect(() => {
    if (!path) {
      setState(undefined);
      return;
    }
    const key = path;
    const controller = new AbortController();
    let timer: number | undefined;
    let running = false;
    let dirty = false;
    function schedule() {
      dirty = true;
      if (!running && timer === undefined) {
        timer = window.setTimeout(() => { timer = undefined; void load(); }, 300);
      }
    }
    async function load() {
      running = true;
      dirty = false;
      try {
        const data: T = await (await api(key, { signal: controller.signal })).json();
        if (!controller.signal.aborted) setState({ path: key, data });
      } catch (error) {
        if (!controller.signal.aborted) setState((current) => ({
          path: key, data: current?.path === key ? current.data : undefined,
          error: (error as Error).message,
        }));
      } finally {
        running = false;
        if (dirty && !controller.signal.aborted) schedule();
      }
    }
    // Navigation loads immediately. SSE coalesces updates without cancelling in-flight requests.
    void load();
    const unsubscribe = subscribe(({ type }) => { if (isTopicRefreshEvent(type, detail)) schedule(); });
    return () => {
      unsubscribe();
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [path, api, subscribe, revision, detail]);
  return {
    data: path && state?.path === path ? state.data ?? null : null,
    error: path && state?.path === path ? state.error ?? "" : "",
    update: (apply: (data: T) => T) => setState((current) =>
      current?.data && current.path === path ? { ...current, data: apply(current.data) } : current),
  };
}
