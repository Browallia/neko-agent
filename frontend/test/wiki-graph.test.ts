import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import { graphCategory, type WikiGraphNode } from "../src/lib/wiki/wiki-types.ts";

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(/\/wiki-(local-graph|types)$/.test(specifier) ? specifier + ".ts" : specifier, context);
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
  assert.equal(el.querySelectorAll(".wiki-local-svg > path").length, 1);
  assert.ok(el.querySelector("path.is-relation"));
  assert.equal(el.querySelectorAll("svg circle:not(.wiki-node-ring)").length, 2);
  assert.equal(el.querySelectorAll(".wiki-node-ring").length, 1);
  assert.doesNotMatch(el.textContent!, /节点 3/);
  act(() => [...el.querySelectorAll("button")].find(button => button.getAttribute("aria-label") === "显示两跳")!.click());
  assert.equal(el.querySelectorAll(".wiki-local-svg > path").length, 2);
  const far = el.querySelector('[aria-label="节点 3"]')!;
  act(() => far.dispatchEvent(new window.FocusEvent("focusin", { bubbles: true })));
  assert.equal(el.querySelector("path.is-semantic")?.getAttribute("data-active"), "true");
  assert.equal(el.querySelector("path.is-relation")?.getAttribute("data-active"), "false");
  assert.equal(el.querySelector(".is-current")?.getAttribute("data-active"), "false");
  const node = el.querySelector('[role="button"][aria-label="节点 2"]')!;
  act(() => node.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })));
  act(() => [...el.querySelectorAll("button")].find((button) => button.getAttribute("aria-label") === "展开全局图谱")!.click());
  assert.deepEqual(opened, [2]);
  assert.equal(expands, 1);
});

test("graph palette follows entity categories, not private space identifiers", () => {
  assert.equal(graphCategory({ title: "读书笔记" }), "concept");
  assert.equal(graphCategory({ title: "项目", space_name: "项目" }), "space");
  assert.equal(graphCategory({ title: "架构决策" }), "decision");
  assert.equal(graphCategory({ title: "架构决策", entities: ["项目", "复盘"] }), "review");
  assert.equal(graphCategory({ title: "复盘", entities: ["Space"] }), "space");
});
