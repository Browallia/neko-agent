import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import {
  computeFitTransform,
  computeWikiGraphLayout,
  nodeRadius,
  resolveRelationLabel,
  type WikiGraphData,
  type WikiGraphEdge,
  type WikiGraphNode,
} from "../src/lib/wiki-graph-layout.ts";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  FormData: window.FormData,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");

const extensions = new Map([
  ["../lib/wiki-graph-layout", ".ts"],
  ["../lib/space-icons", ".ts"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (extensions.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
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

const { WikiGraph } = await import("../src/components/wiki-graph.tsx");
loader.deregister();

const sampleNodes: WikiGraphNode[] = [
  {
    id: 1,
    slug: "arch-v1",
    title: "架构初版",
    summary: "最初单体方案设计",
    space_slug: "work",
    space_name: "工作",
    source: "manual",
    pinned: true,
    degree: 2,
    updated_at: "2026-12-19",
    has_conflict: false,
  },
  {
    id: 2,
    slug: "arch-v2",
    title: "架构二版",
    summary: "演进为异步事件架构",
    space_slug: "work",
    space_name: "工作",
    source: "subtask",
    pinned: false,
    degree: 2,
    updated_at: "2026-12-20",
    has_conflict: false,
  },
  {
    id: 3,
    slug: "risk-rule",
    title: "投资纪律",
    summary: "切忌满仓追高，分批建仓",
    space_slug: "stock",
    space_name: "投资",
    source: "manual",
    pinned: false,
    degree: 1,
    updated_at: "2026-12-20",
    has_conflict: true,
  },
  {
    id: 4,
    slug: "camping",
    title: "露营清单",
    summary: "天幕与手冲壶",
    space_slug: "life",
    space_name: "生活",
    source: "manual",
    pinned: false,
    degree: 0,
    updated_at: "2026-12-18",
    has_conflict: false,
  },
];

const sampleEdges: WikiGraphEdge[] = [
  {
    source: 2,
    target: 1,
    kind: "relation",
    relation: "evolves",
    relation_label: "演进自",
  },
  {
    source: 2,
    target: 3,
    kind: "wikilink",
    relation: "conflicts",
    relation_label: "冲突",
  },
  {
    source: 1,
    target: 3,
    kind: "semantic",
    relation: null,
    relation_label: null,
  },
];

const sampleData: WikiGraphData = {
  nodes: sampleNodes,
  edges: sampleEdges,
  spaces: [
    { slug: "work", name: "工作", count: 2 },
    { slug: "stock", name: "投资", count: 1 },
    { slug: "life", name: "生活", count: 1 },
  ],
  stats: { node_count: 4, edge_count: 3, orphan_count: 1 },
};

test("force-directed layout produces deterministic finite non-overlapping coordinates", () => {
  // Empty and single-node edge cases
  const empty = computeWikiGraphLayout([], []);
  assert.equal(empty.nodes.length, 0);

  const single = computeWikiGraphLayout([sampleNodes[0]], []);
  assert.equal(single.nodes.length, 1);
  assert.ok(Number.isFinite(single.nodes[0].x));
  assert.ok(Number.isFinite(single.nodes[0].y));

  // Multi-node convergence & determinism
  const runA = computeWikiGraphLayout(sampleNodes, sampleEdges);
  const runB = computeWikiGraphLayout(sampleNodes, sampleEdges);
  assert.equal(runA.nodes.length, 4);
  for (let i = 0; i < runA.nodes.length; i++) {
    assert.ok(Number.isFinite(runA.nodes[i].x));
    assert.ok(Number.isFinite(runA.nodes[i].y));
    assert.equal(runA.nodes[i].x, runB.nodes[i].x);
    assert.equal(runA.nodes[i].y, runB.nodes[i].y);
  }

  // Pairwise non-overlap check
  for (let i = 0; i < runA.nodes.length; i++) {
    for (let j = i + 1; j < runA.nodes.length; j++) {
      const a = runA.nodes[i];
      const b = runA.nodes[j];
      const dist = Math.hypot(a.x - b.x, a.y - b.y);
      assert.ok(dist >= a.radius + b.radius, `nodes ${a.id} and ${b.id} overlap (${dist})`);
    }
  }

  // Radius mapping and fit transform sanity
  assert.ok(nodeRadius(5) > nodeRadius(1));
  assert.ok(nodeRadius(1) > nodeRadius(0));
  const fit = computeFitTransform(runA.bounds, 390, 320);
  assert.ok(Number.isFinite(fit.x) && Number.isFinite(fit.y) && fit.scale > 0);
  assert.equal(resolveRelationLabel(sampleEdges[0]), "演进自");
  assert.equal(resolveRelationLabel(sampleEdges[2]), null);
});

test("WikiGraph renders nodes/edges, filters by space, highlights neighbors & relations, and opens pages", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });

  const opened: number[] = [];

  function Harness() {
    const [activeSpace, setActiveSpace] = useState("");
    return createElement(WikiGraph, {
      data: sampleData,
      activeSpace,
      onSelectSpace: setActiveSpace,
      onOpenPage: (id: number) => opened.push(id),
    });
  }

  await act(async () => root.render(createElement(Harness)));

  // Renders all 4 nodes and 3 edges
  assert.equal(container.querySelectorAll(".wg-node").length, 4);
  assert.equal(container.querySelectorAll(".wg-edge").length, 3);
  assert.match(
    container.querySelector('[data-testid="wiki-graph-stats"]')?.textContent ?? "",
    /4 节点 · 3 关联 · 1 孤立/,
  );

  // Select node #2 ("架构二版"): highlights 1-hop neighbors (#1, #3), dims orphan (#4), shows edge labels & preview card
  const node2 = container.querySelector<SVGGElement>('.wg-node[data-node-id="2"]');
  assert.ok(node2);
  await act(async () => {
    node2.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
  });

  assert.ok(node2.classList.contains("is-selected"));
  const node4 = container.querySelector<SVGGElement>('.wg-node[data-node-id="4"]');
  assert.ok(node4?.classList.contains("is-dimmed"));
  const node1 = container.querySelector<SVGGElement>('.wg-node[data-node-id="1"]');
  assert.ok(node1?.classList.contains("is-neighbor"));

  // Semantic relation labels appear on connected edges when selected
  const edgeLabels = [...container.querySelectorAll(".wg-edge-label text")].map(
    (el) => el.textContent,
  );
  assert.ok(edgeLabels.includes("演进自"));
  assert.ok(edgeLabels.includes("冲突"));

  // Preview card lists related links ("关联脉络") and opens page callback
  const preview = container.querySelector(".wiki-graph-preview");
  assert.ok(preview);
  assert.match(preview.textContent ?? "", /架构二版/);
  assert.match(preview.textContent ?? "", /关联脉络/);
  assert.match(preview.textContent ?? "", /演进自/);
  assert.match(preview.textContent ?? "", /架构初版/);

  // Clicking neighbor chip in preview switches focus to node #1
  const neighborBtn = [...preview.querySelectorAll("button.wiki-graph-rel-chip")].find((btn) =>
    btn.textContent?.includes("架构初版"),
  );
  assert.ok(neighborBtn);
  await act(async () => neighborBtn.click());
  assert.match(container.querySelector(".wiki-graph-preview-title")?.textContent ?? "", /架构初版/);

  // Clicking "打开专页" invokes onOpenPage with focused node id (1)
  const openBtn = container.querySelector<HTMLButtonElement>(".wiki-graph-open-btn");
  assert.ok(openBtn);
  await act(async () => openBtn.click());
  assert.deepEqual(opened, [1]);

  // Space filter pill narrows graph to "工作" space (2 nodes, 1 edge)
  const workPill = [...container.querySelectorAll("button.wiki-graph-chip")].find((b) =>
    b.textContent?.includes("工作"),
  );
  assert.ok(workPill);
  await act(async () => workPill.click());
  assert.equal(container.querySelectorAll(".wg-node").length, 2);
  assert.equal(container.querySelectorAll(".wg-edge").length, 1);
});

test("WikiGraph renders gentle empty state when no nodes exist", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });

  await act(async () =>
    root.render(
      createElement(WikiGraph, {
        data: {
          nodes: [],
          edges: [],
          spaces: [],
          stats: { node_count: 0, edge_count: 0, orphan_count: 0 },
        },
        activeSpace: "",
        onSelectSpace: () => {},
        onOpenPage: () => {},
      }),
    ),
  );

  assert.equal(container.querySelectorAll(".wg-node").length, 0);
  assert.match(container.textContent ?? "", /尚未沉淀 Wiki 知识节点/);
});
