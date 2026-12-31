import { useEffect, useState, type RefObject } from "react";
import type { Quote } from "../lib/chat-types";

const dockQuery = "(max-width: 768px), (pointer: coarse)";
const bodySelector = "[data-quote-turn-id]";
const controls = "button, input, textarea, select, [contenteditable], .md-code-head";
const actions = "[data-selection-quote-action]";

function elementOf(node: Node | null) {
  return node instanceof Element ? node : node?.parentElement;
}

function readSelection(feed: HTMLElement) {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return;
  const start = elementOf(selection.anchorNode);
  const end = elementOf(selection.focusNode);
  const body = start?.closest<HTMLElement>(bodySelector);
  if (!body || !feed.contains(body) || body !== end?.closest(bodySelector) ||
      start?.closest(controls) || end.closest(controls) || body.closest("[inert]")) return;

  const range = selection.getRangeAt(0);
  if (Array.from(body.querySelectorAll(controls)).some(node => range.intersectsNode(node))) return;
  const text = selection.toString();
  if (!/[^\s\p{Cf}]/u.test(text)) return;
  const role = body.dataset.quoteRole;
  if (role !== "user" && role !== "assistant") return;
  return {
    // Send the complete selection so the server can redact before truncating.
    quote: { reply_to: Number(body.dataset.quoteTurnId), quoted_role: role, quoted_text: text, is_excerpt: true } satisfies Quote,
    rects: Array.from(range.getClientRects()).filter(rect => rect.width > 0 && rect.height > 0),
  };
}

type SelectionQuote = NonNullable<ReturnType<typeof readSelection>> & { docked: boolean; feed: HTMLElement };

export function useSelectionQuote(feedRef?: RefObject<HTMLElement | null>) {
  const [selection, setSelection] = useState<SelectionQuote>();
  useEffect(() => {
    const current = feedRef?.current;
    if (!current) return;
    const feed = current;
    const dock = matchMedia(dockQuery);
    const events = new AbortController();
    const capture = { capture: true, signal: events.signal };
    let timer: number | undefined;
    let dragging = false;

    function dismiss() {
      window.clearTimeout(timer);
      setSelection(undefined);
    }
    function read() {
      const value = !document.querySelector("dialog:modal") && readSelection(feed);
      setSelection(value ? { ...value, docked: dock.matches, feed } : undefined);
    }
    function schedule(event: Event) {
      window.clearTimeout(timer);
      if (event.target instanceof Element && event.target.closest(controls)) return dismiss();
      if (dragging) return;
      if (window.getSelection()?.isCollapsed) return dismiss();
      timer = window.setTimeout(read, dock.matches ? 120 : 60);
    }
    document.addEventListener("selectionchange", schedule, capture);
    document.addEventListener("pointerdown", event => {
      const target = elementOf(event.target as Node);
      if (target?.closest(actions)) {
        window.clearTimeout(timer);
        return;
      }
      dismiss();
      dragging = event.pointerType === "mouse" && event.button === 0 && !!target?.closest(bodySelector);
    }, capture);
    document.addEventListener("pointerup", () => {
      if (!dragging) return;
      dragging = false;
      window.clearTimeout(timer);
      read();
    }, capture);
    document.addEventListener("pointercancel", () => { dragging = false; }, capture);
    document.addEventListener("keydown", event => {
      if (event.key === "Escape") dismiss();
    }, capture);
    document.addEventListener("focusin", event => {
      const target = elementOf(event.target as Node);
      if (target && !feed.contains(target) && !target.closest(actions)) dismiss();
    }, capture);
    // Desktop coordinates go stale on scroll. On touch, keep the dock steady
    // while the browser scrolls to follow a native selection handle.
    window.addEventListener("scroll", () => { if (!dock.matches) dismiss(); }, capture);
    window.addEventListener("resize", dismiss, capture);
    dock.addEventListener("change", dismiss, capture);
    return () => {
      events.abort();
      dismiss();
    };
  }, [feedRef]);

  return {
    selection: feedRef ? selection : undefined,
    clear() {
      window.getSelection()?.removeAllRanges();
      setSelection(undefined);
    },
  };
}
