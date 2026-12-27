import { useLayoutEffect, useRef, type ComponentPropsWithoutRef, type RefObject } from "react";
import { ArrowUp } from "lucide-react";
import { tr } from "../i18n/index.ts";

function fitInput(input: HTMLTextAreaElement, measure: HTMLTextAreaElement) {
  const height = `${Math.max(44, measure.scrollHeight + measure.offsetHeight - measure.clientHeight)}px`;
  if (input.style.height !== height) input.style.height = height;
}

type Props = Omit<ComponentPropsWithoutRef<"textarea">, "value"> & {
  input: RefObject<HTMLTextAreaElement | null>;
  draft: string;
  submit: () => void;
  composing?: RefObject<boolean>;
};

export function ChatInput({ input, draft, submit, composing, onKeyDown, ...props }: Props) {
  const measure = useRef<HTMLTextAreaElement>(null);
  // Measure wrapping off-flow so typing never collapses the focused input.
  useLayoutEffect(() => {
    if (input.current && measure.current) fitInput(input.current, measure.current);
  }, [draft, input]);

  useLayoutEffect(() => {
    const field = input.current;
    const mirror = measure.current;
    const Observer = field?.ownerDocument.defaultView?.ResizeObserver;
    if (!field || !mirror || !Observer) return;
    const observer = new Observer(() => fitInput(field, mirror));
    observer.observe(mirror);
    return () => observer.disconnect();
  }, [input]);

  return <div className="composer-input">
    <textarea {...props} ref={input} rows={1} value={draft} onKeyDown={e => {
      if (composing?.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
      onKeyDown?.(e);
      if (!e.defaultPrevented && e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        submit();
      }
    }} />
    <textarea ref={measure} className="composer-measure" aria-hidden="true" tabIndex={-1}
      rows={1} readOnly value={draft} />
  </div>;
}

export function SendButton({ disabled, onClick, className = "send" }: {
  disabled?: boolean; onClick: () => void; className?: string;
}) {
  return <button type="button" className={className} aria-label={tr("发送")} title={tr("发送")}
    disabled={disabled} onClick={onClick}><ArrowUp aria-hidden="true" /></button>;
}
