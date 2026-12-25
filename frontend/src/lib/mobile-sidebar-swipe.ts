// The shell uses a drawer rather than a desktop rail at this breakpoint.
const drawerViewport = "(max-width: 1023px)";
const swipeConflicts = "input, textarea, select, [contenteditable]:not([contenteditable='false']), " +
  "[draggable='true'], [role='slider'], [role='switch'], [role='textbox'], [role='combobox'], " +
  "[role='spinbutton'], [role='checkbox'], [role='radio']";
const openConflicts = `${swipeConflicts}, button, a[href], summary, label, [role='button'], [role='link']`;
const scrollBoundary = "main, aside, .shell, body, html";

type SwipeAction = "open" | "close";

export function sidebarSwipeAction(direction: SwipeAction, dx: number, dy: number): SwipeAction | undefined {
  const travel = direction === "open" ? dx : -dx;
  return travel >= 56 && travel > Math.abs(dy) * 1.4 ? direction : undefined;
}

export function installMobileSidebarSwipe({ main, sidebar, mask, open, allowOpen, setOpen }: {
  main: HTMLElement;
  sidebar: HTMLElement;
  mask: HTMLElement;
  open: boolean;
  allowOpen: boolean;
  setOpen: (open: boolean) => void;
}) {
  const doc = main.ownerDocument;
  const win = doc.defaultView!;
  const viewport = win.matchMedia(drawerViewport);
  const supportsPopover = win.CSS.supports("selector(:popover-open)");
  const conflicts = open ? swipeConflicts : openConflicts;
  let start: { id: number; x: number; y: number } | undefined;
  const reset = () => { start = undefined; };
  const hasOverlay = () => Boolean(doc.querySelector("dialog[open]")) ||
    (supportsPopover && Boolean(doc.querySelector("[popover]:popover-open"))) ||
    Array.from(doc.querySelectorAll('[role="dialog"], [aria-modal="true"]')).some(element =>
      element.checkVisibility?.({ opacityProperty: true, visibilityProperty: true }) ??
      (element.getClientRects().length > 0 && win.getComputedStyle(element).visibility === "visible"));
  const blocked = () => !viewport.matches || (!open && !allowOpen) ||
    doc.getSelection()?.isCollapsed === false || hasOverlay();

  function onStart(event: TouchEvent) {
    // Capture on the document so even a second finger outside the drawer cancels the swipe.
    reset();
    if (event.touches.length !== 1 || blocked()) return;
    const touch = event.touches[0];
    if (!open && touch.clientX < 20) return;

    const path = event.composedPath();
    if (open ? !path.includes(sidebar) && !path.includes(mask) : !path.includes(main)) return;
    for (const target of path) {
      if (!(target instanceof win.Element)) continue;
      // Drawer navigation and the tap-to-dismiss mask can also start a close swipe.
      if (target.matches(conflicts)) return;
      // Only nested scrollers compete with the gesture, not overflow of the shell itself.
      if (target.matches(scrollBoundary)) break;
      if (target.scrollWidth > target.clientWidth &&
        /^(auto|scroll)$/.test(win.getComputedStyle(target).overflowX)) return;
    }
    start = { id: touch.identifier, x: touch.clientX, y: touch.clientY };
  }

  function onMove(event: TouchEvent) {
    if (!start) return;
    const touch = event.touches[0];
    if (event.touches.length !== 1 || touch.identifier !== start.id) return reset();
    const dx = Math.abs(touch.clientX - start.x);
    const dy = Math.abs(touch.clientY - start.y);
    // Once the user starts a vertical scroll, changing direction must not open the drawer.
    if (dy >= 12 && dy >= dx) reset();
  }

  function onEnd(event: TouchEvent) {
    const origin = start;
    reset();
    if (!origin || event.touches.length || event.changedTouches.length !== 1 || blocked()) return;
    const touch = event.changedTouches[0];
    if (touch.identifier !== origin.id) return;
    const action = sidebarSwipeAction(open ? "close" : "open", touch.clientX - origin.x, touch.clientY - origin.y);
    if (!action) return;
    // Only suppress the compatibility click for a committed swipe; leave scrolling, taps and zoom native.
    if (event.cancelable) event.preventDefault();
    setOpen(action === "open");
  }

  const passiveCapture = { capture: true, passive: true };
  doc.addEventListener("touchstart", onStart, passiveCapture);
  doc.addEventListener("touchmove", onMove, passiveCapture);
  doc.addEventListener("touchend", onEnd, { capture: true, passive: false });
  doc.addEventListener("touchcancel", reset, passiveCapture);
  return () => {
    doc.removeEventListener("touchstart", onStart, true);
    doc.removeEventListener("touchmove", onMove, true);
    doc.removeEventListener("touchend", onEnd, true);
    doc.removeEventListener("touchcancel", reset, true);
  };
}
