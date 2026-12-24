import type { ReactNode } from "react";
import { DialogClose, ModalDialog, SheetHandle } from "../modal-dialog";

export function WikiDialog({ title, onDismiss, children, variant = "", busy = false, modal = true }: {
  title: string; onDismiss: () => void; children: ReactNode; variant?: string; busy?: boolean; modal?: boolean;
}) {
  return <ModalDialog modal={modal} sheet sheetQuery="(width < 840px)" className={`wiki-dialog ${variant}`} aria-label={title}
    onCancel={(event) => { if (busy) event.preventDefault(); }} onDismiss={() => { if (!busy) onDismiss(); }}>
    <header data-sheet-header>
      <SheetHandle />
      <h2>{title}</h2>
      <DialogClose />
    </header>
    <div className="wiki-dialog-body">{children}</div>
  </ModalDialog>;
}
