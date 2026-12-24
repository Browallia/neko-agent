import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import ts from "typescript";
import { clearMediaCache, type MediaApi } from "../src/lib/media-cache.ts";

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "../lib/media-cache") return nextResolve(specifier + ".ts", context);
    if (specifier === "./modal-dialog") return nextResolve(specifier + ".tsx", context);
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (url.endsWith(".tsx")) {
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      });
      return { format: "module", source: outputText, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});
const { ImageLightbox } = await import("../src/components/image-lightbox.tsx");
loader.deregister();

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const images = [
  { path: "media/one", name: "One" },
  { path: "media/two", name: "Two" },
];

function setup(t: TestContext, api: MediaApi) {
  clearMediaCache();
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const close = t.mock.fn();
  t.after(() => { act(() => root.unmount()); container.remove(); clearMediaCache(); });
  return {
    container,
    render: (items = images, initialIndex = 0) =>
      act(async () => root.render(createElement(ImageLightbox, { images: items, initialIndex, api, close }))),
  };
}

test("empty galleries render nothing and invalid indices remain safe after a list shrinks", async t => {
  const api = t.mock.fn<MediaApi>(async () => new Response("image"));
  const { container, render } = setup(t, api);
  await render([], 100);
  assert.equal(container.querySelector("dialog"), null);
  assert.equal(api.mock.callCount(), 0);
  await render(images, 100);
  assert.equal(container.querySelector("img")?.alt, "Two");
  await render(images.slice(0, 1), 100);
  assert.equal(container.querySelector("img")?.alt, "One");
});

test("zoom and download wait for the image load; a decode error reloads the blob", async t => {
  const api = t.mock.fn<MediaApi>(async () => new Response("image"));
  const { container, render } = setup(t, api);
  await render(images, -10);
  const enlarge = container.querySelector<HTMLButtonElement>('button[aria-label="放大"]')!;
  assert.equal(enlarge.disabled, true);
  assert.equal(container.querySelector("a[download]"), null);
  const img = container.querySelector("img")!;
  act(() => img.dispatchEvent(new window.Event("error")));
  const retry = [...container.querySelectorAll("button")].find(button => button.textContent?.includes("重试"))!;
  assert.match(retry.textContent!, /图片无法解码/);
  await act(async () => retry.click());
  assert.equal(api.mock.callCount(), 2);
  assert.equal(enlarge.disabled, true);
  act(() => container.querySelector("img")!.dispatchEvent(new window.Event("load")));
  assert.equal(enlarge.disabled, false);
  assert.equal(container.querySelector("a[download]")?.getAttribute("download"), "One");
});

function fittedBitmap(container: HTMLElement) {
  const stage = container.querySelector<HTMLElement>(".image-lightbox-stage")!;
  const img = stage.querySelector("img")!;
  Object.defineProperties(stage, {
    clientWidth: { value: 390 }, clientHeight: { value: 740 },
  });
  stage.getBoundingClientRect = () => new window.DOMRect(0, 52, 390, 740) as unknown as DOMRect;
  Object.defineProperties(img, {
    complete: { value: true }, naturalWidth: { value: 2880 },
    offsetWidth: { value: 390 }, offsetHeight: { value: 293 },
  });
  act(() => img.dispatchEvent(new window.Event("load")));
  return { stage, img };
}

function pointer(target: EventTarget, type: string, pointerId: number, clientX: number, clientY: number, pointerType = "touch") {
  target.dispatchEvent(new window.PointerEvent(type, {
    bubbles: true, button: type === "pointermove" ? -1 : 0, pointerId, clientX, clientY, pointerType,
  }) as unknown as Event);
}

test("mouse drag clamps to the fitted bitmap bounds and releases outside the stage even if capture throws", async t => {
  const { container, render } = setup(t, async () => new Response("image"));
  await render();
  const { img } = fittedBitmap(container);
  const capture = t.mock.fn(() => { throw new Error("capture unavailable"); });
  img.setPointerCapture = capture;
  const enlarge = container.querySelector<HTMLButtonElement>('button[aria-label="放大"]')!;
  act(() => enlarge.click());
  assert.equal(img.style.transform, "translate(0px, 0px) scale(1.25)");
  const footer = container.querySelector(".image-lightbox-footer")!;
  act(() => {
    pointer(img, "pointerdown", 1, 195, 420, "mouse");
    pointer(footer, "pointermove", 1, 380, 810, "mouse");
    pointer(footer, "pointerup", 1, 380, 810, "mouse");
    pointer(img, "pointermove", 1, 10, 420, "mouse");
  });
  assert.equal(capture.mock.callCount(), 1);
  assert.equal(img.style.transform, "translate(48.75px, 0px) scale(1.25)");
});

test("pinch hands off to the remaining finger; cancelled swipes do not change slides", async t => {
  const { container, render } = setup(t, async () => new Response("image"));
  await render();
  const { stage, img } = fittedBitmap(container);
  act(() => {
    pointer(img, "pointerdown", 1, 145, 422);
    pointer(img, "pointerdown", 2, 245, 422);
    pointer(img, "pointermove", 2, 345, 422);
    pointer(img, "pointerup", 2, 345, 422);
    pointer(img, "pointermove", 1, 65, 422);
    pointer(img, "pointerup", 1, 65, 422);
  });
  assert.equal(img.style.transform, "translate(-30px, 0px) scale(2)");
  const fit = container.querySelector<HTMLButtonElement>('button[aria-label="适配屏幕"]')!;
  act(() => fit.click());
  act(() => {
    pointer(img, "pointerdown", 1, 200, 422);
    pointer(stage, "pointermove", 1, 80, 422);
    pointer(stage, "pointercancel", 1, 80, 422);
    pointer(stage, "pointerup", 1, 80, 422);
  });
  assert.equal(container.querySelector("img")?.alt, "One");
  await act(async () => {
    pointer(img, "pointerdown", 1, 200, 422);
    pointer(stage, "pointermove", 1, 80, 422);
    pointer(stage, "pointerup", 1, 80, 422);
  });
  assert.equal(container.querySelector("img")?.alt, "Two");
});

test("touch double-tap uses where the gesture started when pointerup targets the stage", async t => {
  const { container, render } = setup(t, async () => new Response("image"));
  await render();
  const { stage, img } = fittedBitmap(container);
  for (let i = 0; i < 2; i++) {
    act(() => {
      pointer(img, "pointerdown", 1, 195, 422);
      pointer(stage, "pointerup", 1, 195, 422);
    });
  }
  assert.equal(img.style.transform, "translate(0px, 0px) scale(2)");
});
