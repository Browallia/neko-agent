import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import type { WikiGraphNode } from "../src/lib/wiki/wiki-types.ts";

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier.endsWith("/wiki-local-graph") ? specifier + ".ts" : specifier, context);
  },
  load(url, context, nextLoad) {
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
    };
  },
});
const { WikiLocalGraph } = await import("../src/components/wiki/wiki-local-graph-svg.tsx");
loader.deregister();

test("the SVG shows one hop, opens nodes by keyboard and expands into the global graph", (t) => {
  const el = window.document.createElement("div");
  window.document.body.append(el);
  const root = createRoot(el);
  t.after(() => { act(() => root.unmount()); el.remove(); });
  const nodes = new Map<number, WikiGraphNode>([1, 2, 3].map((id) => [id, {
    id, slug: "node-" + id, title: "节点 " + id, summary: "",
    space_slug: "work", space_name: "工作", source: "manual", pinned: false,
    degree: 1, updated_at: "", has_conflict: false,
  }]));
  const opened: number[] = [];
  let expands = 0;
  act(() => root.render(createElement(WikiLocalGraph, {
    id: 1, nodes, edges: [{ source: 1, target: 2, kind: "relation" }, { source: 2, target: 3, kind: "semantic" }],
    openPage: (id) => opened.push(id), openGraph: () => { expands++; },
  })));
  assert.equal(el.querySelectorAll("line").length, 1);
  assert.ok(el.querySelector("line.is-relation"));
  assert.equal(el.querySelectorAll("svg [r]").length, 2);
  assert.doesNotMatch(el.textContent!, /节点 3/);
  const node = el.querySelector('[role="button"][aria-label="节点 2"]')!;
  act(() => node.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })));
  act(() => [...el.querySelectorAll("button")].find((button) => button.textContent?.startsWith("展开"))!.click());
  assert.deepEqual(opened, [2]);
  assert.equal(expands, 1);
});
