import { useCallback, useEffect, useRef, useState } from "react";
import type { SubscribeEvents } from "./use-events";
import { sortInbox, type DecisionUpdate, type PendingItem, type PendingSnapshot } from "../lib/pending-inbox";

const EMPTY: PendingSnapshot = { items: [], proposal_count: 0 };

export function usePendingInbox(
  enabled: boolean,
  api: (path: string, options?: RequestInit) => Promise<Response>,
  subscribe: SubscribeEvents,
) {
  const [snapshot, setSnapshot] = useState(EMPTY);
  const [receipts, setReceipts] = useState<Record<string, DecisionUpdate>>({});
  const updates = useRef(new Map<string, DecisionUpdate>());
  const refreshRef = useRef<() => void>(() => {});
  const refresh = useCallback(() => refreshRef.current(), []);
  const apply = useCallback((update: DecisionUpdate) => {
    const old = updates.current.get(update.item_uid);
    if (old && old.state_version > update.state_version) return;
    updates.current.delete(update.item_uid);
    updates.current.set(update.item_uid, update);
    if (updates.current.size > 1000) {
      const first = updates.current.keys().next().value;
      if (first) updates.current.delete(first);
    }
    setSnapshot(current => {
      const existing = current.items.find(item => item.item_uid === update.item_uid);
      if (existing && existing.state_version > update.state_version) return current;
      const items = current.items.filter(item => item.item_uid !== update.item_uid);
      if (update.inbox_item) items.push(update.inbox_item);
      return { ...current, items: sortInbox(items) };
    });
    if (update.status !== "pending") {
      setReceipts(current => Object.fromEntries([
        ...Object.entries(current).filter(([uid]) => uid !== update.item_uid).slice(-99),
        [update.item_uid, update],
      ]));
    }
  }, []);

  useEffect(() => {
    if (!enabled) {
      updates.current.clear();
      setSnapshot(EMPTY);
      setReceipts({});
      return;
    }
    const abort = new AbortController();
    let scheduled: number | undefined;
    let running = false;
    let dirty = false;

    async function load() {
      scheduled = undefined;
      running = true;
      dirty = false;
      try {
        const items: PendingItem[] = [];
        let proposalCount = 0;
        for (let offset = 0; !abort.signal.aborted; offset += 100) {
          const page = await (await api(`pending-decisions?offset=${offset}`, { signal: abort.signal })).json();
          items.push(...page.items);
          proposalCount = page.proposal_count;
          if (offset + page.items.length >= page.count || page.items.length < 100) break;
        }
        if (!abort.signal.aborted && !dirty) {
          setSnapshot({ items: sortInbox(items), proposal_count: proposalCount });

        }
      } catch {
        // Keep the last snapshot until reconnection or foreground reconciliation.
      } finally {
        running = false;
        if (dirty && !abort.signal.aborted) schedule();
      }
    }
    function schedule() {
      dirty = true;
      if (!running && scheduled === undefined) scheduled = window.setTimeout(load, 40);
    }
    refreshRef.current = schedule;
    const unsubscribe = subscribe(event => {
      if (event.type === "decision_updated" && event.item_uid && event.state_version && event.status) {
        apply(event as DecisionUpdate);
        // A concurrent snapshot must not overwrite a newer event.
        if (running) dirty = true;
      } else if (event.type === "briefing" || event.type === "dreaming" || event.type === "sync") {
        schedule();
      }
    });
    function onVisible() {
      if (document.visibilityState === "visible") schedule();
    }
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("online", onVisible);
    schedule();
    return () => {
      abort.abort();
      window.clearTimeout(scheduled);
      refreshRef.current = () => {};
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("online", onVisible);
      unsubscribe();
    };
  }, [enabled, api, subscribe, apply]);

  const nextExpiry = snapshot.items.reduce((next, item) =>
    item.kind === "approval" ? Math.min(next, Date.parse(item.approval.expires_at)) : next, Infinity);
  useEffect(() => {
    if (!enabled || !Number.isFinite(nextExpiry)) return;
    const timer = window.setTimeout(() => {
      for (const item of snapshot.items) {
        if (item.kind === "approval" && Date.parse(item.approval.expires_at) <= Date.now()) {
          apply({ ...item, inbox_item: null, status: "expired", state_version: item.state_version + 1 });
        }
      }
      refresh();
    }, Math.max(0, nextExpiry - Date.now()) + 1000);
    return () => window.clearTimeout(timer);
  }, [enabled, nextExpiry, snapshot.items, refresh, apply]);

  return { ...snapshot, receipts, apply, refresh };
}
