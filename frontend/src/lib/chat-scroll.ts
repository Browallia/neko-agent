const bottomTolerance = 80;
const returnButtonThreshold = 240;

type ChatPosition =
  | { kind: "bottom" }
  | { kind: "turn"; id: string; offset: number; align?: "top" | "center" }
  | { kind: "top" };

export type ChatScrollOptions = {
  initialTargetId?: string;
};

function distanceFromBottom(feed: HTMLElement) {
  return feed.scrollHeight - feed.clientHeight - feed.scrollTop;
}

function capturePosition(feed: HTMLElement, thread: HTMLElement): ChatPosition {
  if (distanceFromBottom(feed) <= bottomTolerance) return { kind: "bottom" };

  const top = feed.getBoundingClientRect().top + feed.clientTop;
  const turns = thread.querySelectorAll<HTMLElement>(":scope > [data-turn-id]");
  // Find the first turn that intersects the top of the viewport or follows it.
  let start = 0;
  let end = turns.length;
  while (start < end) {
    const middle = (start + end) >>> 1;
    if (turns[middle].getBoundingClientRect().bottom <= top) start = middle + 1;
    else end = middle;
  }

  const turn = turns[start];
  if (!turn) return { kind: "top" };
  const bounds = turn.getBoundingClientRect();
  return {
    kind: "turn",
    id: turn.id,
    offset: bounds.height > 0 ? Math.max(0, (top - bounds.top) / bounds.height) : 0,
    align: "top",
  };
}

function findDirectTurn(feed: HTMLElement, thread: HTMLElement, elementId: string): {
  target: HTMLElement;
  turn: HTMLElement;
} | null {
  const el = feed.ownerDocument.getElementById(elementId);
  if (!el) return null;
  if (el.parentElement === thread) {
    return { target: el, turn: el };
  }
  // Support jumping to an element nested inside a turn (e.g. decision-123).
  let current: HTMLElement | null = el.parentElement;
  while (current && current !== thread) {
    if (current.parentElement === thread) {
      return { target: el, turn: current };
    }
    current = current.parentElement;
  }
  return null;
}

function desiredCenterScrollTop(feed: HTMLElement, target: HTMLElement): number {
  const feedTop = feed.getBoundingClientRect().top + feed.clientTop;
  const bounds = target.getBoundingClientRect();
  const targetTopInContent = feed.scrollTop + (bounds.top - feedTop);
  const maxScrollTop = Math.max(0, feed.scrollHeight - feed.clientHeight);
  // If the turn is taller than the viewport, align near the top with breathing room
  // instead of cutting off the start of the message.
  const desired =
    bounds.height >= feed.clientHeight * 0.85
      ? targetTopInContent - 16
      : targetTopInContent - (feed.clientHeight - bounds.height) / 2;
  return Math.max(0, Math.min(maxScrollTop, desired));
}

export function installChatScroll(
  feed: HTMLElement,
  thread: HTMLElement,
  setReturnButtonVisible: (visible: boolean) => void,
  options?: ChatScrollOptions,
) {
  let position: ChatPosition = options?.initialTargetId
    ? { kind: "turn", id: options.initialTargetId, offset: 0, align: "center" }
    : { kind: "bottom" };
  let width = 0;
  let height = 0;
  let contentHeight = 0;
  let scrollTop = 0;
  let smoothTarget: { id: string; desiredTop: number; expiresAt: number } | null = null;

  function layoutChanged() {
    return feed.clientWidth !== width || feed.clientHeight !== height ||
      feed.scrollHeight !== contentHeight;
  }

  function updateButton() {
    setReturnButtonVisible(distanceFromBottom(feed) > returnButtonThreshold);
  }

  function applyTurnPosition(pos: Extract<ChatPosition, { kind: "turn" }>) {
    const resolved = findDirectTurn(feed, thread, pos.id);
    if (!resolved) {
      position = capturePosition(feed, thread);
      return;
    }
    if (pos.align === "center") {
      feed.scrollTop = desiredCenterScrollTop(feed, resolved.target);
    } else {
      const bounds = resolved.turn.getBoundingClientRect();
      const top = feed.getBoundingClientRect().top + feed.clientTop;
      feed.scrollTop += bounds.top - top + pos.offset * bounds.height;
    }
  }

  function syncLayout() {
    if (!layoutChanged()) return;
    width = feed.clientWidth;
    height = feed.clientHeight;
    contentHeight = feed.scrollHeight;

    if (position.kind === "bottom") {
      feed.scrollTop = contentHeight;
    } else if (position.kind === "turn") {
      applyTurnPosition(position);
      if (smoothTarget && smoothTarget.id === position.id) {
        smoothTarget.desiredTop = feed.scrollTop;
      }
    } else {
      feed.scrollTop = 0;
    }
    scrollTop = feed.scrollTop;
    updateButton();
  }

  function onScroll() {
    // A reflow can clamp scrollTop before ResizeObserver runs. Keep the last
    // reading position until the new geometry has been reconciled.
    if (layoutChanged() || feed.scrollTop === scrollTop) return;
    scrollTop = feed.scrollTop;
    if (smoothTarget) {
      const now = Date.now();
      const settled = Math.abs(feed.scrollTop - smoothTarget.desiredTop) <= 4;
      if (settled) {
        const resolved = findDirectTurn(feed, thread, smoothTarget.id);
        if (resolved) {
          position = { kind: "turn", id: smoothTarget.id, offset: 0, align: "center" };
        }
        smoothTarget = null;
        updateButton();
        return;
      }
      if (now < smoothTarget.expiresAt) {
        // Still animating towards the locked target; keep the turn anchor intact
        // so intermediate scroll frames near the bottom cannot reset position to "bottom".
        updateButton();
        return;
      }
      smoothTarget = null;
    }
    position = capturePosition(feed, thread);
    updateButton();
  }

  const observer = new ResizeObserver(syncLayout);
  observer.observe(feed);
  observer.observe(thread);
  syncLayout();
  feed.addEventListener("scroll", onScroll, { passive: true });

  return {
    syncLayout,
    scrollToTurn(elementId: string, behavior: ScrollBehavior = "smooth"): boolean {
      const resolved = findDirectTurn(feed, thread, elementId);
      if (!resolved) return false;
      // Lock the anchor BEFORE syncing layout or scrolling so ResizeObserver
      // can never drag the user back to the bottom while images/markdown render.
      position = { kind: "turn", id: elementId, offset: 0, align: "center" };
      width = feed.clientWidth;
      height = feed.clientHeight;
      contentHeight = feed.scrollHeight;

      const desiredTop = desiredCenterScrollTop(feed, resolved.target);
      if (behavior === "instant") {
        smoothTarget = null;
        feed.scrollTop = desiredTop;
        scrollTop = feed.scrollTop;
      } else {
        smoothTarget = {
          id: elementId,
          desiredTop,
          expiresAt: Date.now() + 1200,
        };
        if (typeof feed.scrollTo === "function") {
          feed.scrollTo({ top: desiredTop, behavior });
        } else {
          feed.scrollTop = desiredTop;
        }
        scrollTop = feed.scrollTop;
      }
      updateButton();
      return true;
    },
    scrollToBottom(behavior: ScrollBehavior) {
      smoothTarget = null;
      syncLayout();
      feed.scrollTo({ top: feed.scrollHeight, behavior });
      if (behavior === "instant") {
        position = { kind: "bottom" };
        scrollTop = feed.scrollTop;
        updateButton();
      }
    },
    dispose() {
      observer.disconnect();
      feed.removeEventListener("scroll", onScroll);
    },
  };
}
