const editableInput = [
  "textarea", "input:not([type])", "input[type=text]", "input[type=search]",
  "input[type=email]", "input[type=url]", "input[type=tel]", "input[type=password]",
  "input[type=number]",
].map((selector) => `${selector}:not(:disabled, [readonly])`).join(", ");

export function installAppViewport(win: Window) {
  const viewport = win.visualViewport;
  const root = win.document.documentElement;
  const settleEvents = ["resize", "orientationchange", "pageshow", "focusin", "focusout"];
  let frame: number | undefined;
  let settleTimer: number | undefined;
  let lastHeight: number | undefined;
  let lastOffsetTop: number | undefined;
  let keyboardOpen = false;
  let restorePending = false;

  function sync() {
    // Keep the layout and the user's pan position stable during pinch zoom.
    if (viewport && Math.abs(viewport.scale - 1) > 0.01) return;

    const height = Math.round(viewport && viewport.height > 0 ? viewport.height : win.innerHeight);
    const offsetTop = Math.max(0, Math.round(viewport?.offsetTop ?? 0));
    if (height > 0 && height !== lastHeight) {
      root.style.setProperty("--app-height", `${height}px`);
      lastHeight = height;
    }
    if (offsetTop !== lastOffsetTop) {
      root.style.setProperty("--app-offset-top", `${offsetTop}px`);
      lastOffsetTop = offsetTop;
    }

    const active = win.document.activeElement as HTMLElement | null;
    const editing = active?.isContentEditable || active?.matches(editableInput);
    const layoutHeight = Math.max(root.clientHeight, win.innerHeight);
    // Keep the keyboard styling through blur until the viewport has recovered.
    keyboardOpen = layoutHeight - height > 120 && Boolean(editing || keyboardOpen);
    root.classList.toggle("is-keyboard-open", keyboardOpen);

    if (restorePending && !editing && !keyboardOpen && offsetTop === 0
      && (win.scrollX !== 0 || win.scrollY !== 0)) {
      restorePending = false;
      win.scrollTo({ left: 0, top: 0, behavior: "instant" });
    }
  }

  function queueSync() {
    if (frame !== undefined) return;
    frame = win.requestAnimationFrame(() => {
      frame = undefined;
      sync();
    });
  }

  function syncAfterTransition() {
    restorePending = true;
    queueSync();
    // Safari can publish the final rotation or keyboard geometry after the first frame.
    win.clearTimeout(settleTimer);
    settleTimer = win.setTimeout(queueSync, 300);
  }

  sync();
  viewport?.addEventListener("resize", queueSync);
  viewport?.addEventListener("scroll", queueSync);
  for (const event of settleEvents) win.addEventListener(event, syncAfterTransition);

  return () => {
    viewport?.removeEventListener("resize", queueSync);
    viewport?.removeEventListener("scroll", queueSync);
    for (const event of settleEvents) win.removeEventListener(event, syncAfterTransition);
    if (frame !== undefined) win.cancelAnimationFrame(frame);
    win.clearTimeout(settleTimer);
    root.style.removeProperty("--app-height");
    root.style.removeProperty("--app-offset-top");
    root.classList.remove("is-keyboard-open");
  };
}
