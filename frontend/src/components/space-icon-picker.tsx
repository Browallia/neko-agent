import { tr } from "../i18n/index.ts";
import { useId, useLayoutEffect, useRef, useState } from "react";
import { Search } from "lucide-react";
import { createPortal } from "react-dom";
import { resolveSpaceIcon, searchSpaceIcons } from "../lib/space-icons";
import { dismissDialog, DialogClose, ModalDialog } from "./modal-dialog";
import "../styles/space-icons.css";

export function SpaceIcon({ space }: { space: Parameters<typeof resolveSpaceIcon>[0] }) {
  const { Icon, tone } = resolveSpaceIcon(space);
  return <Icon className="space-icon" data-space-icon-tone={tone} aria-hidden="true" />;
}

export function SpaceIconPicker({
  space,
  label = tr("选择空间图标"),
  disabled,
  onSelect,
}: {
  space: Parameters<typeof resolveSpaceIcon>[0];
  label?: string;
  disabled?: boolean;
  onSelect: (key: string) => void;
}) {
  const title = useId();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const results = useRef<HTMLDivElement>(null);
  const selected = resolveSpaceIcon(space);
  const groups = searchSpaceIcons(query);

  useLayoutEffect(() => {
    if (open) search.current?.focus({ preventScroll: true });
  }, [open]);

  return (
    <>
      <button
        ref={trigger}
        type="button"
        className="space-icon-trigger"
        title={tr("选择图标 · {0}", selected.label)}
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => {
          setQuery("");
          setOpen(true);
        }}
      >
        <SpaceIcon space={space} />
      </button>
      {open && createPortal(
        <ModalDialog
          ref={dialog}
          className="space-icon-dialog"
          aria-labelledby={title}
          onDismiss={() => {
            setOpen(false);
            trigger.current?.focus({ preventScroll: true });
          }}
          onKeyDown={(e) => {
            if (e.key === "Escape") e.stopPropagation();
          }}
        >
          <div className="space-icon-dialog-title">
            <h2 id={title}>{label}</h2>
            <DialogClose label={tr("关闭图标选择器")} />
          </div>
          <label className="space-icon-search">
            <Search aria-hidden="true" />
            <input
              ref={search}
              type="search"
              aria-label={tr("搜索图标")}
              placeholder={tr("搜索图标，例如 读书、AI")}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                results.current?.scrollTo(0, 0);
              }}
            />
          </label>
          <div className="space-icon-results" ref={results}>
            {!groups.length && <p role="status">{tr("没有匹配的图标")}</p>}
            {groups.map(({ label, icons }) => (
              <div key={label} role="group" aria-label={label}>
                <h3>{label}</h3>
                <div className="space-icon-grid">
                  {icons.map(({ key, label, Icon, tone }) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={selected.key === key}
                      onClick={() => {
                        dismissDialog(dialog.current);
                        onSelect(key);
                      }}
                    >
                      <Icon className="space-icon" data-space-icon-tone={tone} aria-hidden="true" />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </ModalDialog>,
        document.body,
      )}
    </>
  );
}
