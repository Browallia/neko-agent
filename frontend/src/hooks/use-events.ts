import { useCallback, useEffect, useRef } from "react";
import { browserDevice, nekoClientId } from "../lib/agent-token";
import { readEvents } from "../lib/event-stream";

import type { DecisionUpdate } from "../lib/pending-inbox";
import type { ApprovalItem } from "../lib/approval-types";
import type { PluginViewCardData, ReplyMedia, ToolTrace, Turn } from "../lib/chat-types";

import type { Subtask } from "../components/subtasks";
import type { CompactionRecord } from "../components/context-compact";

type GatewayEvent = {
  type:
    | "sync"
    | "devices"
    | "device_revoked"
    | "update_status"
    | "offline"
    | "server_restarting"
    | "restart_deferred"
    | "restart_suggested"
    | "subtasks"
    | "subtask_progress"
    | "subtask_delta"
    | "quotas"
    | "dreaming"
    | "briefing"
    | "topics"
    | "plugins"
    | "providers"
    | "skills"
    | "message"
    | "chat_coalescing"
    | "chat_user_message"
    | "chat_steered"
    | "chat_delta"
    | "chat_status"
    | "chat_meta"
    | "chat_started"
    | "chat_done"
    | "decision_updated"
    | "approval_required"
    | "approval_resolved";
};

export type PluginEvent = {
  type: "plugin_event";
  plugin_id: string;
  event: string;
  payload: Record<string, unknown>;
  droppable: boolean;
};

export type PluginNavEvent = {
  type: "plugin_nav";
  id: string;
  plugin_id: string;
  nav_id: string;
  badge_count: number;
  badge_label: string;
  badge_tone: "default" | "attention" | "active";
};

export type AppEvent = (GatewayEvent | PluginEvent | PluginNavEvent) & Partial<DecisionUpdate> & {
  flush_at_ms?: number | null;
  build_id?: string;
  online_count?: number;
  pair_changed?: boolean;
  id?: number | string;
  approval?: ApprovalItem;
  turn?: Turn;
  from_id?: number;
  to_id?: number;
  claimed_ids?: number[];
  merged_ids?: number[];
  seq?: number;
  delta?: string;
  replace?: boolean;
  status?: string;
  decision?: Turn["decision"];
  decision_resolved?: Turn;
  ui_card?: PluginViewCardData;
  reply_media?: ReplyMedia;
  reply_media_omitted?: number;
  subtask?: Subtask;
  tool_call?: ToolTrace;
  tool_result?: ToolTrace;
  compacted?: CompactionRecord;
  approval_required?: ApprovalItem;
  approval_resolved?: ApprovalItem;
};
export type SubscribeEvents = (fn: (event: AppEvent) => void) => () => void;

const RESTART_TIMEOUT_MS = 30_000;

export function useEvents(enabled: boolean, api: (path: string, options?: RequestInit) => Promise<Response>,
  onBuild?: (build?: string | null) => void): SubscribeEvents {
  const listeners = useRef(new Set<(event: AppEvent) => void>());
  const subscribe = useCallback<SubscribeEvents>((fn) => {
    listeners.current.add(fn);
    return () => { listeners.current.delete(fn); };
  }, []);

  useEffect(() => {
    if (!enabled) return;
    const abort = new AbortController();
    let timer: number | undefined;
    let restartTimer: number | undefined;
    let backoff = 1000;
    let restarting = false;
    let lastEventId: number | undefined;
    function publish(event: AppEvent) {
      for (const listener of listeners.current) listener(event);
    }
    async function connect() {
      timer = undefined;
      try {
        const response = await api("events", {
          headers: {
            Accept: "text/event-stream",
            ...(lastEventId === undefined ? {} : { "Last-Event-ID": String(lastEventId) }),
            "X-Neko-Client-Id": nekoClientId(),
            "X-Neko-Client-Name": browserDevice().name,
          },
          signal: abort.signal,
        });
        onBuild?.(response.headers.get("X-Neko-Build"));
        for await (const event of readEvents(response)) {
          if (abort.signal.aborted) return;
          if (event.type === "sync" && Number.isSafeInteger(event.last_event_id)) {
            lastEventId = event.last_event_id;
            for (const id of event.changed_ids ?? []) publish({ type: "message", id });
          }
          if (event.type === "device_revoked") {
            // Revalidate the current credential immediately through the normal 401 path.
            backoff = 0;
            break;
          }
          if (event.type === "server_restarting") {
            // Repeated drain responses share the same deadline until a fresh sync.
            if (restartTimer === undefined) {
              restarting = true;
              backoff = 500;
              restartTimer = window.setTimeout(() => {
                restarting = false;
                publish({ type: "offline" });
              }, RESTART_TIMEOUT_MS);
              publish(event);
            }
            break;
          }
          if (event.type === "sync") {
            onBuild?.(event.build_id);
            window.clearTimeout(restartTimer);
            restartTimer = undefined;
            restarting = false;
          }
          if (!restarting) backoff = 1000;
          publish(event);
        }
      } catch {
        // Reconnect and ask consumers to reconcile persisted state.
      }
      if (!abort.signal.aborted) {
        if (!restarting) publish({ type: "offline" });
        timer = window.setTimeout(connect, backoff);
        backoff = Math.min(Math.max(1000, backoff * 2), restarting ? 5000 : 15000);
      }
    }
    function reconnectWhenVisible() {
      if (document.visibilityState === "visible" && timer !== undefined) {
        window.clearTimeout(timer);
        void connect();
      }
    }
    document.addEventListener("visibilitychange", reconnectWhenVisible);
    void connect();
    return () => {
      document.removeEventListener("visibilitychange", reconnectWhenVisible);
      abort.abort();
      window.clearTimeout(timer);
      window.clearTimeout(restartTimer);
    };
  }, [enabled, api, onBuild]);

  return subscribe;
}
