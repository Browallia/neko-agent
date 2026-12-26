import { tr } from "../i18n/index.ts";
import { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, Clock3, X } from "lucide-react";
import { todoDisplayDetail, todoDisplaySummary, todoShortDueLabel } from "../lib/todo-display";
import "./chat-status-bar.css";

export type StatusBarTodo = {
  id: number;
  content: string;
  summary?: string | null;
  domain?: string | null;
  space_slug?: string | null;
  space_name?: string | null;
  status: "todo" | "done";
  due_at: string | null;
};

type Props = {
  todos: StatusBarTodo[];
  spaceNames: Record<string, string>;
  todayIso?: string;
  onCompleteTodo: (id: number) => Promise<boolean>;
  onLocateTodo?: (id: number) => void;
};

function spaceTone(slug?: string | null): string {
  if (slug === "life" || slug === "daily" || slug === "work" || slug === "stock") return slug;
  return "custom";
}

export function ChatStatusBar({
  todos,
  spaceNames,
  todayIso,
  onCompleteTodo,
  onLocateTodo,
}: Props) {
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState<ReadonlySet<number>>(new Set());
  const [completedFlash, setCompletedFlash] = useState<ReadonlySet<number>>(new Set());
  const [error, setError] = useState("");
  const inFlight = useRef(new Set<number>());
  const triggerRef = useRef<HTMLButtonElement>(null);

  const openTodos = useMemo(
    () => todos.filter((item) => item.status === "todo"),
    [todos],
  );

  const hasTodos = openTodos.length > 0;

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  useEffect(() => {
    if (!hasTodos) setOpen(false);
  }, [hasTodos]);

  if (!hasTodos) return null;

  const nextSummary = todoDisplaySummary(openTodos[0]);

  async function handleComplete(id: number) {
    if (inFlight.current.has(id)) return;
    inFlight.current.add(id);
    setSaving(new Set(inFlight.current));
    setError("");
    try {
      const ok = await onCompleteTodo(id);
      if (ok) {
        setCompletedFlash((prev) => new Set(prev).add(id));
        window.setTimeout(() => {
          setCompletedFlash((prev) => {
            if (!prev.has(id)) return prev;
            const next = new Set(prev);
            next.delete(id);
            return next;
          });
        }, 420);
      } else {
        setError(tr("待办未能完成，请重试"));
      }
    } catch {
      setError(tr("待办未能完成，请重试"));
    } finally {
      inFlight.current.delete(id);
      setSaving(new Set(inFlight.current));
    }
  }

  return (
    <div className="chat-status-strip-wrap">
      <div className="chat-status-strip" role="region" aria-label={tr("未完成待办")}>
        <button
          ref={triggerRef}
          type="button"
          className={"chat-status-todo-btn" + (open ? " is-open" : "")}
          aria-expanded={open}
          aria-controls="chat-status-todo-popover"
          onClick={() => {
            setError("");
            setOpen((value) => !value);
          }}
        >
          <span className="chat-status-todo-check" aria-hidden="true">
            <Check />
          </span>
          <span className="chat-status-todo-count">{openTodos.length} {tr("项待办")}</span>
          {nextSummary && (
            <>
              <span className="chat-status-sep" aria-hidden="true">·</span>
              <span className="chat-status-todo-next">{tr("下一项：")}{nextSummary}</span>
            </>
          )}
          <ChevronDown className="chat-status-caret" aria-hidden="true" />
        </button>
      </div>

      {open && (
        <>
          <button
            type="button"
            className="chat-status-backdrop"
            aria-label={tr("关闭待办列表")} title={tr("关闭待办列表")}
            onClick={() => setOpen(false)}
          />
          <div
            id="chat-status-todo-popover"
            className="chat-status-popover"
            role="dialog"
            aria-label={tr("未完成待办")}
          >
            <div className="chat-status-popover-head">
              <div className="chat-status-popover-title">
                <strong>{tr("未完成待办")}</strong>
                <span className="chat-status-popover-badge">{openTodos.length}</span>
              </div>
              <button
                type="button"
                className="chat-status-popover-close"
                aria-label={tr("关闭待办面板")} title={tr("关闭待办面板")}
                onClick={() => setOpen(false)}
              >
                <X />
              </button>
            </div>

            {openTodos.length > 0 ? (
              <ul className="chat-status-todo-list">
                {openTodos.map((item) => {
                  const summary = todoDisplaySummary(item);
                  const detail = todoDisplayDetail(item);
                  const due = todoShortDueLabel(item.due_at, todayIso);
                  const slug = item.space_slug || item.domain || "";
                  const spaceLabel = item.space_name || (slug ? spaceNames[slug] : "") || "";
                  const busy = saving.has(item.id);
                  const doneFlash = completedFlash.has(item.id);

                  return (
                    <li
                      key={item.id}
                      className={
                        "chat-status-todo-item" +
                        (busy || doneFlash ? " is-completing" : "")
                      }
                    >
                      <button
                        type="button"
                        className="chat-status-todo-checkbox"
                        role="checkbox"
                        aria-checked={busy || doneFlash}
                        aria-label={tr("完成待办：{0}", summary)} title={tr("完成待办：{0}", summary)}
                        disabled={busy || doneFlash}
                        onClick={() => void handleComplete(item.id)}
                      >
                        {(busy || doneFlash) && <Check aria-hidden="true" />}
                      </button>

                      <div className="chat-status-todo-body">
                        <div className="chat-status-todo-summary">{summary}</div>
                        {detail && (
                          <div className="chat-status-todo-detail">{detail}</div>
                        )}
                        {(due || spaceLabel || onLocateTodo) && (
                          <div className="chat-status-todo-meta">
                            {spaceLabel && (
                              <span className={`chat-status-space-tag tone-${spaceTone(slug)}`}>
                                {spaceLabel}
                              </span>
                            )}
                            {due && (
                              <span
                                className={
                                  "chat-status-due-tag" +
                                  (due.overdue ? " is-overdue" : "")
                                }
                              >
                                <Clock3 aria-hidden="true" />
                                {due.label}
                              </span>
                            )}
                            {onLocateTodo && (
                              <button
                                type="button"
                                className="chat-status-locate-btn"
                                onClick={() => {
                                  setOpen(false);
                                  onLocateTodo(item.id);
                                }}
                              >
                                {tr("定位原文")}
                              </button>
                            )}
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="chat-status-popover-empty">{tr("所有待办都已完成")}</p>
            )}

            {error && (
              <p className="chat-status-popover-error" role="alert">
                {error}
              </p>
            )}
          </div>
        </>
      )}
    </div>
  );
}
