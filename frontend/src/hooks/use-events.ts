import { useCallback, useEffect, useRef } from "react";
import { readEvents } from "../lib/event-stream";

import type { ApprovalItem } from "../lib/approval-types";
import type { Subtask } from "../components/subtasks";
import type { PluginViewCardData, Turn } from "../lib/chat-types";

export type AppEvent = {
  type:
    | "sync"
    | "offline"
    | "subtasks"
    | "subtask_progress"
    | "subtask_delta"
    | "quotas"
    | "dreaming"
    | "briefing"
    | "topics"
    | "plugins"
    | "skills"
    | "message"
    | "chat_queued"
    | "chat_queue_removed"
    | "chat_delta"
    | "chat_status"
    | "chat_tool"
    | "chat_started"
    | "chat_done"
    | "approval_required"
    | "approval_resolved";
  id?: number | string;
  approval?: ApprovalItem;
  turn?: Turn;
  merged_ids?: number[];
  batch_size?: number;
  decision_resolved?: Turn | null;
  delta?: string;
  offset?: number;
  status?: string;
  supports_safe_interrupt?: boolean;
  safe_point?: boolean;
  interrupt_pending?: boolean;
  waiting_for_tool?: boolean;
  tool_result?: { subtask?: Subtask };
  tool_call?: import("../lib/chat-types").ToolTrace;
  event?: "call" | "result";
  ui_card?: PluginViewCardData;
  decision?: Turn["decision"];
  compacted?: { source_count: number };
};
export type SubscribeEvents = (fn: (event: AppEvent) => void) => () => void;

export function useEvents(enabled: boolean, api: (path: string, options?: RequestInit) => Promise<Response>): SubscribeEvents {
  const listeners = useRef(new Set<(event: AppEvent) => void>());
  const subscribe = useCallback<SubscribeEvents>((fn) => {
    listeners.current.add(fn);
    return () => { listeners.current.delete(fn); };
  }, []);

  useEffect(() => {
    if (!enabled) return;
    const abort = new AbortController();
    let timer: number | undefined;
    let backoff = 1000;
    function publish(event: AppEvent) {
      for (const listener of listeners.current) listener(event);
    }
    async function connect() {
      try {
        const response = await api("events", {
          headers: { Accept: "text/event-stream" }, signal: abort.signal,
        });
        for await (const event of readEvents(response)) {
          backoff = 1000;
          publish(event);
        }
      } catch {
        // Reconnect and ask consumers to reconcile persisted state.
      }
      if (!abort.signal.aborted) {
        publish({ type: "offline" });
        timer = window.setTimeout(connect, backoff);
        backoff = Math.min(backoff * 2, 15000);
      }
    }
    void connect();
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [enabled, api]);

  return subscribe;
}
