import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { installChatScroll, type ChatScrollOptions } from "../src/lib/chat-scroll.ts";

function createChat(t: TestContext, options?: ChatScrollOptions) {
  let resize: () => void;
  let disconnected = false;
  class Observer {
    constructor(callback: () => void) { resize = callback; }
    observe() {}
    disconnect() { disconnected = true; }
  }
  Object.defineProperty(globalThis, "ResizeObserver", {
    value: Observer, configurable: true,
  });
  t.after(() => Reflect.deleteProperty(globalThis, "ResizeObserver"));

  let width = 390;
  let height = 600;
  let turnHeight = 500;
  let top = 0;
  const thread = { querySelectorAll: () => turns };
  const turns = Array.from({ length: 6 }, (_, index) => ({
    id: "turn" + (index + 1),
    parentElement: thread,
    getBoundingClientRect() {
      const relativeTop = index * turnHeight - feed.scrollTop;
      return { top: relativeTop, bottom: relativeTop + turnHeight, height: turnHeight };
    },
  }));
  const nestedDecision = {
    id: "decision-2",
    parentElement: turns[1],
    getBoundingClientRect() {
      const relativeTop = 1 * turnHeight + 120 - feed.scrollTop;
      return { top: relativeTop, bottom: relativeTop + 140, height: 140 };
    },
  };
  const feed = Object.assign(new EventTarget(), {
    ownerDocument: {
      getElementById: (id: string) =>
        id === nestedDecision.id ? nestedDecision : turns.find((turn) => turn.id === id),
    },
    clientTop: 0,
    getBoundingClientRect: () => ({ top: 0 }),
    scrollTo(options: ScrollToOptions) {
      lastScroll = options;
      this.scrollTop = options.top ?? 0;
    },
  });
  let lastScroll: ScrollToOptions | undefined;
  Object.defineProperties(feed, {
    clientWidth: { get: () => width },
    clientHeight: { get: () => height },
    scrollHeight: { get: () => turns.length * turnHeight },
    scrollTop: {
      get: () => Math.min(top, feed.scrollHeight - height),
      set: (value: number) => { top = Math.max(0, Math.min(value, feed.scrollHeight - height)); },
    },
  });
  const element = feed as unknown as HTMLElement;
  let visible = false;
  const controller = installChatScroll(
    element,
    thread as unknown as HTMLElement,
    (value) => { visible = value; },
    options,
  );
  return {
    controller,
    get top() { return element.scrollTop; },
    get end() { return element.scrollHeight - height; },
    get visible() { return visible; },
    get lastScroll() { return lastScroll; },
    get disconnected() { return disconnected; },
    scroll(top: number) {
      element.scrollTop = top;
      feed.dispatchEvent(new Event("scroll"));
    },
    layout(nextWidth: number, nextHeight: number, nextTurnHeight: number) {
      width = nextWidth;
      height = nextHeight;
      turnHeight = nextTurnHeight;
      // Model the browser clamping the position before the observer callback.
      this.scroll(element.scrollTop);
      resize!();
      feed.dispatchEvent(new Event("scroll"));
    },
  };
}

test("starts at the latest turn and follows it through rotation and keyboard resizing within 80px", (t) => {
  const chat = createChat(t);
  assert.equal(chat.top, chat.end);
  chat.scroll(chat.end - 80);
  chat.layout(844, 195, 180);
  assert.equal(chat.top, chat.end);
  chat.layout(390, 600, 500);
  assert.equal(chat.top, chat.end);
  chat.layout(390, 350, 500);
  assert.equal(chat.top, chat.end);
});

test("keeps the historical turn and its proportional offset through reflow and scroll clamping", (t) => {
  const chat = createChat(t);
  chat.scroll(1150); // 30% into the third turn.
  chat.layout(844, 195, 180);
  assert.equal(chat.top, 414);
  chat.layout(844, 680, 180);
  assert.equal(chat.top, chat.end);
  chat.layout(390, 600, 500);
  assert.equal(chat.top, 1150);
  assert.equal(chat.visible, true);
});

test("shows the return button beyond 240px, preserves history as content grows, and hides on return", (t) => {
  const chat = createChat(t);
  chat.scroll(chat.end - 240);
  assert.equal(chat.visible, false);
  chat.scroll(chat.end - 241);
  assert.equal(chat.visible, true);
  chat.layout(390, 600, 550);
  assert.equal(chat.top, 2159 * 1.1);
  assert.equal(chat.visible, true);

  chat.controller.scrollToBottom("smooth");
  assert.equal(chat.lastScroll?.behavior, "smooth");
  chat.scroll(chat.end);
  assert.equal(chat.visible, false);
  chat.controller.dispose();
  assert.equal(chat.disconnected, true);
  chat.scroll(0);
  assert.equal(chat.visible, false);
});

test("scrollToTurn locks anchor so ResizeObserver height growth never drags back to bottom", (t) => {
  const chat = createChat(t);
  assert.equal(chat.top, chat.end);

  const ok = chat.controller.scrollToTurn("turn2", "smooth");
  assert.equal(ok, true);
  assert.equal(chat.lastScroll?.behavior, "smooth");
  // turn2 starts at y=500, height=500 -> taller than 85% of viewport? 500 vs 510 -> centered: 500 - (600-500)/2 = 450
  assert.equal(chat.top, 450);
  assert.equal(chat.visible, true);

  // Images / Markdown / cards finish rendering and grow every turn from 500px to 720px.
  chat.layout(390, 600, 720);
  // Must remain anchored to turn2 (starts at 720, height=720 >= 85% of 600 -> 720 - 16 = 704), NOT dragged to bottom (3720).
  assert.equal(chat.top, 704);
  assert.notEqual(chat.top, chat.end);
  assert.equal(chat.visible, true);

  // Another height growth still keeps turn2 anchored.
  chat.layout(390, 600, 900);
  assert.equal(chat.top, 884);
  assert.notEqual(chat.top, chat.end);
});

test("initialTargetId anchors on mount without snapping to bottom first, and nested decision targets work", (t) => {
  const chat = createChat(t, { initialTargetId: "turn2" });
  assert.equal(chat.top, 450);
  assert.notEqual(chat.top, chat.end);

  // ResizeObserver during mount keeps turn2 anchored.
  chat.layout(390, 600, 620);
  assert.equal(chat.top, 604);
  assert.notEqual(chat.top, chat.end);

  // Jumping to nested decision element inside turn2 works and stays anchored.
  assert.equal(chat.controller.scrollToTurn("decision-2", "instant"), true);
  const afterDecision = chat.top;
  assert.ok(afterDecision < chat.end - 500);
  chat.layout(390, 600, 760);
  assert.notEqual(chat.top, chat.end);
  assert.equal(chat.controller.scrollToTurn("turn-missing"), false);
});
