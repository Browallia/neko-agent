import assert from "node:assert/strict";
import test from "node:test";
import { installAppViewport } from "../src/lib/app-viewport.ts";

function createViewportWindow(withVisualViewport = true) {
  const viewport = Object.assign(new EventTarget(), { height: 844, offsetTop: 0, scale: 1 });
  const properties = new Map<string, string>();
  const classes = new Set<string>();
  const propertyWrites: string[] = [];
  const scrollCalls: ScrollToOptions[] = [];
  const frames = new Map<number, () => void>();
  const timers = new Map<number, () => void>();
  let nextId = 0;
  const win = Object.assign(new EventTarget(), {
    visualViewport: withVisualViewport ? viewport : null,
    innerHeight: 844,
    scrollX: 0,
    scrollY: 0,
    document: {
      activeElement: null as { matches: (selector: string) => boolean } | null,
      documentElement: {
        clientHeight: 844,
        classList: {
          toggle: (key: string, on: boolean) => on ? classes.add(key) : classes.delete(key),
          remove: (key: string) => classes.delete(key),
        },
        style: {
          setProperty: (key: string, value: string) => {
            propertyWrites.push(key);
            properties.set(key, value);
          },
          removeProperty: (key: string) => properties.delete(key),
        },
      },
    },
    scrollTo(options: ScrollToOptions) {
      assert.deepEqual(options, { left: 0, top: 0, behavior: "instant" });
      scrollCalls.push(options);
      this.scrollX = this.scrollY = 0;
    },
    requestAnimationFrame(callback: () => void) {
      frames.set(++nextId, callback);
      return nextId;
    },
    cancelAnimationFrame: (id: number) => frames.delete(id),
    setTimeout(callback: () => void, delay: number) {
      assert.equal(delay, 300);
      timers.set(++nextId, callback);
      return nextId;
    },
    clearTimeout: (id: number) => timers.delete(id),
  });

  function flush(callbacks: Map<number, () => void>) {
    for (const [id, callback] of [...callbacks]) {
      callbacks.delete(id);
      callback();
    }
  }

  return {
    win,
    viewport,
    height: () => properties.get("--app-height"),
    offsetTop: () => properties.get("--app-offset-top"),
    keyboardOpen: () => classes.has("is-keyboard-open"),
    propertyWrites,
    scrollCalls,
    focusInput() {
      win.document.activeElement = { matches: (selector) => selector.includes("textarea") };
      win.dispatchEvent(new Event("focusin"));
    },
    blurInput() {
      win.document.activeElement = null;
      win.dispatchEvent(new Event("focusout"));
    },
    install: () => installAppViewport(win as unknown as Window),
    flushFrame() {
      assert.ok(frames.size <= 1);
      flush(frames);
    },
    settle() {
      assert.ok(timers.size <= 1);
      flush(timers);
      this.flushFrame();
    },
  };
}

test("rotation syncs the visual viewport and reads the final height even without another resize event", () => {
  const harness = createViewportWindow();
  const { win, viewport } = harness;
  harness.install();
  assert.equal(harness.height(), "844px");

  viewport.height = 390;
  win.scrollY = 65;
  win.dispatchEvent(new Event("orientationchange"));
  viewport.dispatchEvent(new Event("resize"));
  viewport.dispatchEvent(new Event("scroll"));
  harness.flushFrame();
  assert.equal(harness.height(), "390px");
  assert.equal(win.scrollY, 0);

  win.dispatchEvent(new Event("orientationchange"));
  harness.flushFrame();
  assert.equal(harness.height(), "390px");
  viewport.height = 844;
  win.scrollY = 42;
  harness.settle();
  assert.equal(harness.height(), "844px");
  assert.equal(win.scrollY, 0);
});

test("iOS keyboard tracks the rounded visual rectangle without fighting native scrolling", () => {
  const harness = createViewportWindow();
  const { win, viewport } = harness;
  harness.install();
  harness.focusInput();

  // WebKit may pan to the focused input before reporting the smaller height.
  viewport.offsetTop = 180.1;
  win.scrollY = 180;
  viewport.dispatchEvent(new Event("scroll"));
  harness.flushFrame();
  assert.equal(harness.height(), "844px");
  assert.equal(harness.offsetTop(), "180px");
  assert.equal(harness.scrollCalls.length, 0);

  viewport.height = 460.2;
  viewport.dispatchEvent(new Event("resize"));
  harness.flushFrame();
  assert.equal(harness.height(), "460px");
  assert.ok(harness.keyboardOpen());

  const writes = harness.propertyWrites.length;
  viewport.height = 460.4;
  viewport.offsetTop = 180.3;
  viewport.dispatchEvent(new Event("scroll"));
  harness.flushFrame();
  assert.equal(harness.propertyWrites.length, writes);

  // Candidate bar expands and contracts while WebKit keeps the caret in view.
  for (const height of [416, 460]) {
    viewport.height = height;
    win.scrollY += 1;
    viewport.dispatchEvent(new Event("resize"));
    viewport.dispatchEvent(new Event("scroll"));
    harness.flushFrame();
    assert.equal(harness.height(), `${height}px`);
  }
  assert.equal(win.scrollY, 182);
  assert.equal(harness.scrollCalls.length, 0);

  harness.blurInput();
  harness.flushFrame();
  assert.ok(harness.keyboardOpen());
  assert.equal(harness.scrollCalls.length, 0);

  viewport.height = 844;
  viewport.offsetTop = -0.2;
  viewport.dispatchEvent(new Event("resize"));
  harness.flushFrame();
  harness.settle();
  assert.equal(harness.height(), "844px");
  assert.equal(harness.offsetTop(), "0px");
  assert.equal(harness.keyboardOpen(), false);
  assert.equal(win.scrollY, 0);
  assert.equal(harness.scrollCalls.length, 1);
});

test("page restore resyncs after pinch zoom without interrupting pinch pan", () => {
  const harness = createViewportWindow();
  const { win, viewport } = harness;
  harness.install();

  viewport.scale = 2;
  viewport.height = 422;
  viewport.offsetTop = 83;
  win.scrollY = 70;
  viewport.dispatchEvent(new Event("scroll"));
  harness.flushFrame();
  assert.equal(harness.height(), "844px");
  assert.equal(harness.offsetTop(), "0px");
  assert.equal(win.scrollY, 70);

  viewport.scale = 1;
  viewport.height = 817;
  viewport.offsetTop = 0;
  win.dispatchEvent(new Event("pageshow"));
  harness.flushFrame();
  assert.equal(harness.height(), "817px");
  assert.equal(win.scrollY, 0);
});

test("window resize works without visualViewport and cleanup cancels pending sync", () => {
  const harness = createViewportWindow(false);
  const { win } = harness;
  const dispose = harness.install();
  win.innerHeight = 390;
  win.dispatchEvent(new Event("resize"));
  harness.flushFrame();
  assert.equal(harness.height(), "390px");
  win.dispatchEvent(new Event("resize"));
  dispose();
  win.dispatchEvent(new Event("pageshow"));
  harness.settle();
  assert.equal(harness.height(), undefined);
  assert.equal(harness.offsetTop(), undefined);
  assert.equal(harness.keyboardOpen(), false);
});
