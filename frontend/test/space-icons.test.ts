import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import { resolveSpaceIcon, searchSpaceIcons, spaceIconGroups } from "../src/lib/space-icons.ts";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const extensions = new Map([
  ["../lib/space-icons", ".ts"],
  ["./modal-dialog", ".tsx"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (extensions.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { SpaceIconPicker } = await import("../src/components/space-icon-picker.tsx");
loader.deregister();

test("space icon keys are unique, API-compatible, and resolve to their catalog entries", () => {
  const icons = spaceIconGroups.flatMap((group) => group.icons);
  assert.ok(icons.length >= 60);
  assert.equal(new Set(icons.map(({ key }) => key)).size, icons.length);
  for (const icon of icons) {
    assert.match(icon.key, /^[a-z0-9-]{1,24}$/);
    assert.match(icon.label, /\p{Script=Han}/u);
    assert.equal(resolveSpaceIcon({ slug: "daily", icon: icon.key }), icon);
  }
});

test("existing built-ins retain their icon and other spaces fall back to Feather", () => {
  for (const [slug, key] of [
    ["life", "coffee"], ["daily", "calendar-check"], ["work", "briefcase-business"], ["stock", "trending-up"],
  ]) {
    assert.equal(resolveSpaceIcon({ slug, icon: "legacy" }).key, key);
    assert.equal(resolveSpaceIcon({ slug }).key, key);
  }
  for (const icon of ["", "unknown", "__proto__", null, undefined]) {
    assert.equal(resolveSpaceIcon({ slug: "reading", icon }).key, "feather");
  }
  assert.equal(resolveSpaceIcon({ slug: "life", icon: "feather" }).key, "feather");
});

test("search combines multilingual terms, icon names and aliases within matching groups", () => {
  const keys = (query: string) => searchSpaceIcons(query).flatMap(({ icons }) => icons.map(({ key }) => key));
  assert.equal(searchSpaceIcons("  "), spaceIconGroups);
  assert.deepEqual(keys("   读书 BOOKOPEN  "), ["book-open"]);
  assert.deepEqual(keys("BAR CHART 3"), ["bar-chart-3"]);
  assert.deepEqual(keys("工作与项目 办公"), ["briefcase"]);
  assert.ok(keys("数据").includes("database"));
  assert.deepEqual(keys("不存在的名称"), []);
});

test("space picker reports the selected icon and closes its dialog", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const selections: string[] = [];
  await act(async () => root.render(createElement(SpaceIconPicker, {
    space: { slug: "reading", icon: "" },
    onSelect: (icon) => selections.push(icon),
  })));
  const trigger = container.querySelector<HTMLButtonElement>(".space-icon-trigger")!;
  await act(async () => trigger.click());
  const dialog = window.document.querySelector("dialog[open]");
  assert.ok(dialog);
  assert.equal(dialog.querySelector('button[aria-pressed="true"]')?.textContent, "羽毛");
  assert.deepEqual(selections, []);
  const camera = Array.from(dialog.querySelectorAll("button")).find((button) => button.textContent === "相机");
  assert.ok(camera);
  await act(async () => camera.click());
  assert.deepEqual(selections, ["camera"]);
  assert.equal(window.document.querySelector("dialog[open]"), null);
});
