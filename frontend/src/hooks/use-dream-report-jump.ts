import { useEffect, useRef, useState } from "react";
import type { Destination } from "../components/library";
import type { DreamEntry } from "../lib/dream-types";
import type { DreamConflictPair } from "../lib/memory-conflicts";

export function useDreamReportJump(active: boolean, dest: Destination, dreams: DreamEntry[]) {
  const pending = useRef(false);
  const [highlight, setHighlight] = useState<DreamConflictPair>();
  useEffect(() => {
    setHighlight(undefined);
  }, [active, dest]);
  useEffect(() => {
    if (!active || !pending.current || !dreams.length) return;
    if (dest.focus && !dreams.some(entry => entry.day === dest.dreamDay)) return;
    const frame = requestAnimationFrame(() => {
      const conflict = dest.focus && document.getElementById("dream-review-conflicts");
      pending.current = false;
      if (conflict) conflict.focus({ preventScroll: true });
      (conflict || document.getElementById("recent-dreams"))?.scrollIntoView({ block: "start" });
    });
    return () => cancelAnimationFrame(frame);
  }, [active, dest, dreams]);
  function edit(pair: DreamConflictPair) {
    setHighlight(pair);
    const editor = document.getElementById(`memory-setting-${pair.kind}`);
    editor?.focus({ preventScroll: true });
    editor?.scrollIntoView({ block: "start" });
  }
  return { pending, edit, highlight, clearHighlight: () => setHighlight(undefined) };
}
