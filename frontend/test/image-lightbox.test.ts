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
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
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
