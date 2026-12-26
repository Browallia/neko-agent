import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, vi } from "vitest";

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const cleanups: (() => void)[] = [];
afterEach(() => {
  cleanups.splice(0).forEach(clean => clean());
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

export function mount(node: ReactNode) {
  const el = document.createElement("div");
  document.body.append(el);
  const root = createRoot(el);
  function unmount() { act(() => root.unmount()); el.remove(); }
  cleanups.push(unmount);
  act(() => root.render(node));
  return { el, render: (next: ReactNode) => act(() => root.render(next)), unmount: () => {
    const i = cleanups.indexOf(unmount);
    if (i >= 0) cleanups.splice(i, 1);
    unmount();
  } };
}
export function click(element?: Element | null) {
  if (!(element instanceof HTMLElement)) throw Error("No clickable element");
  act(() => element.click());
}
export function button(root: ParentNode, text: string) {
  return [...root.querySelectorAll("button")].find(element => (element.getAttribute("aria-label") || element.textContent?.trim()) === text);
}
export function edit(element: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = element instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
  act(() => {
    element.focus();
    Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(element, value);
    element.setSelectionRange(value.length, value.length);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
export function key(element: Element, key: string, options: KeyboardEventInit = {}) {
  act(() => element.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...options })));
}
export async function tick(ms = 0) { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); }
