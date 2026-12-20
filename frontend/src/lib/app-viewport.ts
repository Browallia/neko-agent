export function installAppViewport(win: Window) {
  const viewport = win.visualViewport;
  const root = win.document.documentElement;
  const settleEvents = ["resize", "orientationchange", "pageshow", "focusin", "focusout"];
  let frame: number | undefined;
  let settleTimer: number | undefined;
  let lastHeight: number | undefined;

  function sync() {
    // Keep the layout and the user's pan position stable during pinch zoom.
    if (viewport && Math.abs(viewport.scale - 1) > 0.01) return;

    const height = viewport && viewport.height > 0 ? viewport.height : win.innerHeight;
    if (height > 0 && height !== lastHeight) {
      root.style.setProperty("--app-height", `${height}px`);
      lastHeight = height;
    }
    if (win.scrollX !== 0 || win.scrollY !== 0) {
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
    queueSync();
    // Safari can publish the final rotation or keyboard geometry after the first frame.
    win.clearTimeout(settleTimer);
    settleTimer = win.setTimeout(queueSync, 300);
  }

  sync();
  viewport?.addEventListener("resize", queueSync);
  viewport?.addEventListener("scroll", queueSync);
  win.addEventListener("scroll", queueSync);
  for (const event of settleEvents) win.addEventListener(event, syncAfterTransition);

  return () => {
    viewport?.removeEventListener("resize", queueSync);
    viewport?.removeEventListener("scroll", queueSync);
    win.removeEventListener("scroll", queueSync);
    for (const event of settleEvents) win.removeEventListener(event, syncAfterTransition);
    if (frame !== undefined) win.cancelAnimationFrame(frame);
    win.clearTimeout(settleTimer);
    root.style.removeProperty("--app-height");
  };
}
