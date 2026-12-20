import assert from "node:assert/strict";
import test from "node:test";
import { installAppViewport } from "../src/lib/app-viewport.ts";

function createViewportWindow(withVisualViewport = true) {
  const viewport = Object.assign(new EventTarget(), { height: 844, scale: 1 });
  const properties = new Map<string, string>();
  const frames = new Map<number, () => void>();
  const timers = new Map<number, () => void>();
  let nextId = 0;
  const win = Object.assign(new EventTarget(), {
    visualViewport: withVisualViewport ? viewport : null,
    innerHeight: 844,
    scrollX: 0,
    scrollY: 0,
    document: {
      documentElement: {
        style: {
          setProperty: (key: string, value: string) => properties.set(key, value),
          removeProperty: (key: string) => properties.delete(key),
        },
      },
    },
    scrollTo(options: ScrollToOptions) {
      assert.deepEqual(options, { left: 0, top: 0, behavior: "instant" });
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

test("the keyboard and page restore resync height, while pinch zoom can pan the viewport", () => {
  const harness = createViewportWindow();
  const { win, viewport } = harness;
  harness.install();

  viewport.height = 500;
  win.dispatchEvent(new Event("focusin"));
  viewport.dispatchEvent(new Event("resize"));
  harness.flushFrame();
  assert.equal(harness.height(), "500px");

  viewport.height = 844;
  win.scrollY = 15;
  win.dispatchEvent(new Event("focusout"));
  harness.settle();
  assert.equal(harness.height(), "844px");
  assert.equal(win.scrollY, 0);

  viewport.scale = 2;
  viewport.height = 422;
  win.scrollY = 70;
  viewport.dispatchEvent(new Event("scroll"));
  win.dispatchEvent(new Event("scroll"));
  harness.flushFrame();
  assert.equal(harness.height(), "844px");
  assert.equal(win.scrollY, 70);

  viewport.scale = 1;
  viewport.height = 817;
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
});
