import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { tr } from "../i18n/index.ts";

/** Clip only the visual preview; keep the original content and any nested controls mounted. */
export function CollapsibleContent({ children, kind = "message", longCode = false, reveal = 0 }: {
  children: ReactNode;
  kind?: "message" | "code" | "request";
  longCode?: boolean;
  reveal?: number;
}) {
  const code = kind === "code";
  const id = useId();
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(longCode);
  useLayoutEffect(() => {
    if (reveal) setExpanded(true);
  }, [reveal]);
  useLayoutEffect(() => {
    const outer = viewport.current;
    const inner = content.current;
    if (!outer || !inner || expanded) return;
    const measure = () => setOverflows(code
      ? longCode || inner.offsetHeight > 260
      : outer.scrollHeight > outer.clientHeight + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(inner);
    observer.observe(outer);
    return () => observer.disconnect();
  }, [code, expanded, longCode]);

  const collapsed = !expanded && (!code || overflows);
  return <div className={`content-fold content-fold-${kind}`}>
    <div id={id} ref={viewport} className="content-fold-viewport"
      data-collapsed={collapsed} data-fade={!expanded && overflows}
      onFocusCapture={event => {
        // Don't leave keyboard focus on a link or nested control behind the fade.
        if (collapsed && overflows && event.target.getBoundingClientRect().bottom > event.currentTarget.getBoundingClientRect().bottom - 32) {
          setExpanded(true);
        }
      }}>
      <div ref={content} className="content-fold-inner">{children}</div>
    </div>
    {overflows && <button type="button" className="content-fold-toggle"
      aria-controls={id} aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
      <ChevronDown aria-hidden="true" />
      {expanded ? tr(code ? "收起代码" : "收起") : tr(kind === "message" ? "展开全文" : "展开全部")}
    </button>}
  </div>;
}
