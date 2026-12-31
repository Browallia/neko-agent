import { useLayoutEffect, useRef, type RefObject } from "react";
import { createPortal } from "react-dom";
import { Reply, X } from "lucide-react";
import { useSelectionQuote } from "../hooks/use-selection-quote";
import { tr } from "../i18n/index.ts";
import type { Quote } from "../lib/chat-types";
import "./selection-quote-bar.css";

const gap = 8;
const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));

export function SelectionQuoteBar({ feed, input, onQuote }: {
  feed?: RefObject<HTMLElement | null>;
  input: RefObject<HTMLTextAreaElement | null>;
  onQuote: (quote: Quote) => void;
}) {
  const { selection, clear } = useSelectionQuote(feed);
  const float = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    const button = float.current;
    if (!button || !selection) return;
    const { width, height } = button.getBoundingClientRect();
    const bounds = selection.feed.getBoundingClientRect();
    const left = Math.max(0, bounds.left) + gap;
    const right = Math.min(document.documentElement.clientWidth, bounds.right) - gap;
    const top = Math.max(0, bounds.top) + gap;
    const bottom = Math.min(window.innerHeight, bounds.bottom) - gap;
    const visible = selection.rects.filter(rect => rect.bottom > top && rect.top < bottom && rect.right > left && rect.left < right);
    const first = visible[0];
    const last = visible.at(-1);
    const above = first ? first.top - gap - height : top;
    const x = first ? (Math.max(first.left, left) + Math.min(first.right, right)) / 2 : (left + right) / 2;
    const y = first && above >= top ? above : (last ? last.bottom + gap : bottom - height);
    button.style.left = `${clamp(x - width / 2, left, right - width)}px`;
    button.style.top = `${clamp(y, top, bottom - height)}px`;
  }, [selection]);

  if (!selection) return null;
  const { quote, docked } = selection;
  function apply() {
    onQuote(quote);
    clear();
    // Keep focus in the tap's activation gesture for mobile soft keyboards.
    input.current?.focus({ preventScroll: true });
  }
  const quoteButton = <button type="button" ref={docked ? undefined : float}
    className={docked ? "selection-quote-apply" : "selection-quote-float"}
    data-selection-quote-action onPointerDown={event => event.preventDefault()} onClick={apply}>
    <Reply aria-hidden="true" />{tr("引用")}
  </button>;
  if (!docked) return createPortal(quoteButton, document.body);

  return <div className="selection-quote-dock" data-selection-quote-action>
    <div className="selection-quote-copy">
      <strong>{tr("已选片段")}</strong>
      <span>{quote.quoted_text.replace(/\s+/g, " ").trim()}</span>
    </div>
    {quoteButton}
    <button type="button" className="selection-quote-clear" aria-label={tr("取消选择")}
      onPointerDown={event => event.preventDefault()} onClick={clear}><X aria-hidden="true" /></button>
  </div>;
}
