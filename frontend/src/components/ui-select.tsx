import { tr } from "../i18n/index.ts";
import { useEffect, useId, useRef, useState } from "react";
import { Check, ChevronDown } from "lucide-react";

export type SelectOption = {
  value: string;
  label: string;
  prefixBadge?: string;
  prefixTone?: string;
  badge?: string;
  badgeTone?: string;
  description?: string;
  meta?: string;
  dotColor?: string;
  disabled?: boolean;
};

export function CustomSelect({
  value,
  options,
  onChange,
  ariaLabel,
  disabled,
  placeholder = tr("请选择"),
  className = "",
}: {
  value: string;
  options: SelectOption[];
  onChange: (value: string) => void;
  ariaLabel?: string;
  disabled?: boolean;
  placeholder?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [flipUp, setFlipUp] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listId = useId();

  const selected = options.find((o) => o.value === value);

  useEffect(() => {
    if (!open) return;
    const rect = triggerRef.current?.getBoundingClientRect();
    const bounds = rootRef.current?.closest("main")?.getBoundingClientRect();
    if (rect) {
      const below = (bounds?.bottom ?? window.innerHeight) - rect.bottom;
      const above = rect.top - (bounds?.top ?? 0);
      const up = below < 272 && above > below;
      setFlipUp(up);
      rootRef.current?.style.setProperty(
        "--menu-space",
        Math.max(0, (up ? above : below) - 10) + "px",
      );
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: PointerEvent) {
      if (!rootRef.current?.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        // Prevent closing a parent <dialog> when only dismissing this dropdown
        e.preventDefault();
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        setActiveIndex((cur) => {
          for (let step = 1; step <= options.length; step++) {
            const next = (cur + step) % options.length;
            if (!options[next].disabled) return next;
          }
          return cur;
        });
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActiveIndex((cur) => {
          for (let step = 1; step <= options.length; step++) {
            const next = (cur - step + options.length) % options.length;
            if (!options[next].disabled) return next;
          }
          return cur;
        });
      } else if (e.key === "Enter" || e.key === " ") {
        if (rootRef.current?.contains(document.activeElement)) {
          e.preventDefault();
          const opt = options[activeIndex];
          if (opt && !opt.disabled) {
            onChange(opt.value);
            setOpen(false);
            triggerRef.current?.focus();
          }
        }
      }
    }

    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open, options, activeIndex, onChange]);

  return (
    <div
      ref={rootRef}
      className={
        "ui-select" + (open ? " open" : "") + (className ? " " + className : "")
      }
    >
      <button
        ref={triggerRef}
        type="button"
        role="combobox"
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-controls={listId}
        aria-haspopup="listbox"
        disabled={disabled}
        className="ui-select-trigger"
        onClick={() => {
          if (!open) {
            const idx = options.findIndex((o) => o.value === value && !o.disabled);
            setActiveIndex(idx < 0 ? options.findIndex((o) => !o.disabled) : idx);
          }
          setOpen(!open);
        }}
      >
        <span className="ui-select-value">
          {selected?.dotColor && (
            <span
              className="ui-dot"
              style={{ background: selected.dotColor }}
            />
          )}
          {selected?.prefixBadge && (
            <span className="model-channel" data-tone={selected.prefixTone} title={selected.prefixBadge}>
              {selected.prefixBadge}
            </span>
          )}
          <span className="ui-select-label">
            {selected ? selected.label : placeholder}
          </span>
          {selected?.badge && (
            <span
              className={
                "model-tier" +
                (selected.badgeTone ? " tone-" + selected.badgeTone : "")
              }
            >
              {selected.badge}
            </span>
          )}
        </span>
        <ChevronDown className="ui-select-chevron" />
      </button>
      {open && (
        <div
          id={listId}
          role="listbox"
          aria-label={ariaLabel}
          className={"ui-select-menu" + (flipUp ? " flip-up" : "")}
        >
          {options.map((opt, idx) => {
            const isSelected = opt.value === value;
            const isFocused = idx === activeIndex;
            return (
              <button
                key={opt.value}
                type="button"
                role="option"
                aria-selected={isSelected}
                disabled={opt.disabled}
                className={
                  "ui-select-option" +
                  (isSelected ? " selected" : "") +
                  (isFocused ? " focused" : "")
                }
                onMouseEnter={() => setActiveIndex(idx)}
                onClick={() => {
                  if (opt.disabled) return;
                  onChange(opt.value);
                  setOpen(false);
                  triggerRef.current?.focus();
                }}
              >
                <span className="ui-select-opt-main">
                  <span className="ui-select-opt-head">
                    {opt.dotColor && (
                      <span
                        className="ui-dot"
                        style={{ background: opt.dotColor }}
                      />
                    )}
                    {opt.prefixBadge && (
                      <span className="model-channel" data-tone={opt.prefixTone} title={opt.prefixBadge}>
                        {opt.prefixBadge}
                      </span>
                    )}
                    <span className="ui-select-opt-title">{opt.label}</span>
                    {opt.badge && (
                      <span
                        className={
                          "model-tier" +
                          (opt.badgeTone ? " tone-" + opt.badgeTone : "")
                        }
                      >
                        {opt.badge}
                      </span>
                    )}
                  </span>
                  {(opt.description || opt.meta) && (
                    <span className="ui-select-opt-sub">
                      {opt.description}
                      {opt.meta && opt.meta !== opt.description && (
                        <span className="ui-select-opt-meta">{opt.meta}</span>
                      )}
                    </span>
                  )}
                </span>
                {isSelected && <Check className="ui-select-check" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
