import { tr } from "../i18n/index.ts";
import { useLayoutEffect, useRef, type ComponentPropsWithoutRef, type PointerEvent, type RefObject } from "react";
import { X } from "lucide-react";
import "./modal-dialog.css";

type DialogProps = Omit<ComponentPropsWithoutRef<"dialog">, "open" | "onClose"> & {
  ref?: RefObject<HTMLDialogElement | null>;
  open?: boolean;
  sheet?: boolean;
  sheetQuery?: string;
  modal?: boolean;
  onDismiss: () => void;
};

type Drag = { id: number; y: number; lastY: number; lastTime: number; velocity: number; moved: boolean };

function outside(e: PointerEvent<HTMLDialogElement>) {
  if (e.target !== e.currentTarget) return false;
  const rect = e.currentTarget.getBoundingClientRect();
  return e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom;
}

function resetDrag(dialog: HTMLDialogElement) {
  if (dialog.dataset.sheetMotion === "closing") dialog.inert = false;
  delete dialog.dataset.sheetMotion;
  dialog.style.removeProperty("--sheet-offset");
  dialog.style.removeProperty("--sheet-x");
  dialog.style.removeProperty("--sheet-mask-strength");
}

// Keep navigation-driven dismissal synchronous: callers immediately transfer focus or open another panel.
const animatedDismissals = new WeakSet<Event>();
export function dismissDialog(dialog: HTMLDialogElement | null, animate = false) {
  if (!dialog?.open) return;
  const DialogEvent = dialog.ownerDocument.defaultView?.Event ?? Event;
  const event = new DialogEvent("cancel", { cancelable: true });
  if (animate) animatedDismissals.add(event);
  dialog.dispatchEvent(event);
}

export function ModalDialog({ ref, open = true, sheet = false, sheetQuery = "(max-width: 767px)", modal = true, onDismiss, onCancel, onKeyDown, className, children, ...props }: DialogProps) {
  const localRef = useRef<HTMLDialogElement>(null);
  const dialogRef = ref ?? localRef;
  const backdrop = useRef(false);
  const drag = useRef<Drag | null>(null);
  const suppressClick = useRef(false);
  const closeTimer = useRef<number | undefined>(undefined);

  useLayoutEffect(() => {
    if (!open) return;
    const dialog = dialogRef.current!;
    backdrop.current = false;
    suppressClick.current = false;
    if (modal) {
      dialog.setAttribute("autofocus", "");
      dialog.showModal();
      dialog.focus({ preventScroll: true });
    } else {
      dialog.removeAttribute("autofocus");
      dialog.setAttribute("open", "");
    }
    return () => {
      window.clearTimeout(closeTimer.current);
      drag.current = null;
      resetDrag(dialog);
      dialog.close();
    };
  }, [open, modal, dialogRef]);

  function endDrag(e: PointerEvent<HTMLDialogElement>, cancelled = false) {
    const current = drag.current;
    if (!current || current.id !== e.pointerId) return;
    drag.current = null;
    if (!current.moved) return;
    suppressClick.current = true;
    const dialog = e.currentTarget;
    const distance = e.clientY - current.y;
    const flick = distance > 24 && current.velocity > .45 && e.timeStamp - current.lastTime < 90;
    if (!cancelled && (distance >= 80 || flick)) {
      dismissDialog(dialog, true);
    } else {
      dialog.dataset.sheetMotion = "returning";
      dialog.style.setProperty("--sheet-offset", "0px");
      dialog.style.setProperty("--sheet-mask-strength", "100%");
    }
  }

  return (
    <dialog
      {...props}
      ref={dialogRef}
      className={["modal-dialog", sheet && "modal-sheet", className].filter(Boolean).join(" ")}
      tabIndex={-1}
      onCancel={(e) => {
        if (e.target !== e.currentTarget || !e.currentTarget.open) return;
        onCancel?.(e);
        if (e.defaultPrevented) {
          if (e.currentTarget.dataset.sheetMotion === "dragging") resetDrag(e.currentTarget);
          return;
        }
        e.preventDefault();
        const dialog = e.currentTarget;
        const userDismissal = e.nativeEvent.isTrusted || animatedDismissals.has(e.nativeEvent);
        if (userDismissal && dialog.dataset.sheetMotion === "closing") return;
        window.clearTimeout(closeTimer.current);
        drag.current = null;
        const finish = () => {
          resetDrag(dialog);
          dialog.close();
          onDismiss();
        };
        if (!userDismissal || !sheet || typeof dialog.getAnimations !== "function" ||
          window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
          finish();
          return;
        }
        const style = window.getComputedStyle(dialog);
        const duration = parseFloat(style.getPropertyValue("--drawer-exit"));
        if (!duration) {
          finish();
          return;
        }
        const bottom = window.matchMedia(sheetQuery).matches && !style.getPropertyValue("--drawer-side");
        dialog.dataset.sheetMotion = "closing";
        dialog.inert = true;
        dialog.style.setProperty("--sheet-x", bottom ? "0px" : "var(--drawer-side, 100%)");
        dialog.style.setProperty("--sheet-mask-strength", "0%");
        dialog.style.setProperty("--sheet-offset", bottom ? `${dialog.offsetHeight + 8}px` : "0px");
        closeTimer.current = window.setTimeout(finish, duration);
      }}
      onKeyDown={(e) => {
        onKeyDown?.(e);
        if (!modal && e.key === "Escape" && !e.defaultPrevented &&
          (e.target as Element).closest("dialog") === e.currentTarget) {
          e.preventDefault();
          dismissDialog(e.currentTarget, true);
        }
      }}
      onPointerDown={(e) => {
        const target = e.target as Element;
        const dialog = e.currentTarget;
        if (!e.isPrimary || e.button !== 0 || target.closest("dialog") !== dialog) return;
        if (dialog.dataset.sheetMotion === "closing") return;
        backdrop.current = outside(e);
        suppressClick.current = false;
        if (!sheet || !window.matchMedia(sheetQuery).matches) return;
        const handle = target.closest(".sheet-handle");
        const header = target.closest("[data-sheet-header]");
        if (!handle && (!header || target.closest("button, a, input, select, textarea, summary"))) return;
        target.setPointerCapture(e.pointerId);
        drag.current = { id: e.pointerId, y: e.clientY, lastY: e.clientY, lastTime: e.timeStamp, velocity: 0, moved: false };
      }}
      onPointerMove={(e) => {
        const current = drag.current;
        if (!current || current.id !== e.pointerId) return;
        const distance = Math.max(0, e.clientY - current.y);
        if (distance < 5 && !current.moved) return;
        current.moved = true;
        const elapsed = Math.max(1, e.timeStamp - current.lastTime);
        current.velocity = (e.clientY - current.lastY) / elapsed;
        current.lastY = e.clientY;
        current.lastTime = e.timeStamp;
        e.currentTarget.dataset.sheetMotion = "dragging";
        e.currentTarget.style.setProperty("--sheet-offset", `${distance * .82}px`);
        e.currentTarget.style.setProperty("--sheet-mask-strength", `${Math.max(54, 100 - distance * .24)}%`);
      }}
      onPointerUp={(e) => {
        if (!e.isPrimary || (e.target as Element).closest("dialog") !== e.currentTarget) return;
        backdrop.current = backdrop.current && outside(e);
        endDrag(e);
      }}
      onPointerCancel={(e) => endDrag(e, true)}
      onLostPointerCapture={(e) => endDrag(e, true)}
      onClickCapture={(e) => {
        if (e.detail && suppressClick.current && (e.target as Element).closest("dialog") === e.currentTarget) {
          e.preventDefault();
          e.stopPropagation();
          suppressClick.current = false;
        }
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && backdrop.current) dismissDialog(e.currentTarget, true);
      }}
    >
      {children}
    </dialog>
  );
}

export function SheetHandle() {
  return (
    <button className="sheet-handle" type="button" aria-label={tr("关闭抽屉")} title={tr("关闭抽屉")} onClick={(e) => dismissDialog(e.currentTarget.closest("dialog"), true)}>
      <span aria-hidden="true" />
    </button>
  );
}

export function DialogClose({ label = tr("关闭") }: { label?: string }) {
  return (
    <button className="dialog-close" type="button" aria-label={label} title={label} onClick={(e) => dismissDialog(e.currentTarget.closest("dialog"), true)}>
      <X aria-hidden="true" />
    </button>
  );
}
