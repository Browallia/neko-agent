import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window, localStorage: window.localStorage, document: window.document, matchMedia: window.matchMedia.bind(window), IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "../lib/theme" ? `${specifier}.ts` : specifier, context);
  },
  load(url, context, nextLoad) {
    if (!url.endsWith("/appearance-picker.tsx")) return nextLoad(url, context);
    return {
      format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
    };
  },
});
const { AppearancePicker } = await import("../src/components/appearance-picker.tsx");
const { useAppearance, usePluginAppearance } = await import("../src/hooks/use-appearance.ts");
hooks.deregister();

const api = async () => new Response();
const onFallback = () => {};
function Picker() {
  const controls = useAppearance();
  usePluginAppearance(controls, [], api, false, onFallback);
  return createElement(AppearancePicker, controls);
}

test("picker renders native Popover controls and changes the two preferences independently", async t => {
  const { document, localStorage } = window;
  localStorage.setItem("theme", "retired");
  localStorage.setItem("palette", "ink");
  document.body.innerHTML = '<div id="appearance"></div>';
  const root = createRoot(document.querySelector("#appearance")!);
  t.after(async () => {
    await act(() => root.unmount());
    await window.close();
  });
  await act(() => root.render(createElement(Picker)));

  const trigger = document.querySelector(".sidebar-theme")!;
  const panel = document.getElementById(trigger.getAttribute("popovertarget")!)!;
  assert.equal(panel.getAttribute("popover"), "auto"); // Native show/dismiss/focus also covered in Playwright.
  const modes = panel.querySelectorAll<HTMLButtonElement>(".theme-modes button");
  const cards = panel.querySelectorAll<HTMLButtonElement>(".theme-card");
  assert.deepEqual(Array.from(modes, button => button.textContent), ["浅色", "深色", "跟随系统"]);
  assert.equal(cards.length, 3);
  assert.equal(panel.querySelectorAll(".theme-swatches i").length, 9);
  assert.equal(modes[0].getAttribute("aria-pressed"), "true");
  assert.equal(cards[2].getAttribute("aria-pressed"), "true");
  await act(() => modes[1].click());
  assert.equal(localStorage.getItem("theme"), "dark");
  assert.equal(localStorage.getItem("palette"), "ink");
  await act(() => cards[1].click());
  assert.equal(localStorage.getItem("theme"), "dark");
  assert.equal(localStorage.getItem("palette"), "hearth");
  assert.deepEqual(Array.from(panel.querySelectorAll('button[aria-pressed="true"]')), [modes[1], cards[1]]);
  assert.match(trigger.getAttribute("aria-label")!, /深色 · 琥珀暖纸/);
  assert.equal(document.documentElement.dataset.resolvedTheme, "dark");
  assert.equal(document.documentElement.dataset.palette, "hearth");
});
