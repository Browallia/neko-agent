import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import { isPluginHash, usePluginHistory } from "../src/hooks/use-plugin-history.ts";
import { allowWikiNavigation, parseWikiHash, wikiHash } from "../src/lib/wiki/wiki-route.ts";
import { wikiIndex } from "../src/lib/wiki/wiki-index.ts";
import { localGraph } from "../src/lib/wiki/wiki-local-graph.ts";
import { filterGraph, fitGraph, hitNode, labelBudget, makeLayout, neighborhood, nodeTree, zoomAt } from "../src/lib/wiki/wiki-graph-engine.ts";
import type { WikiGraphData, WikiGraphNode } from "../src/lib/wiki/wiki-types.ts";

const window = new Window({ url: "https://neko.example/" });
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const extensions = new Map([
  ["../markdown-artifacts", ".ts"], ["../markdown-links", ".ts"], ["../lib/markdown-artifacts", ".ts"], ["../lib/markdown-links", ".ts"],
  ["./wiki-dialog", ".tsx"], ["../modal-dialog", ".tsx"], ["./artifact-links", ".tsx"],
  ["../../lib/wiki/wiki-types", ".ts"],
  ["../../lib/wiki/wiki-index", ".ts"], ["../../lib/wiki/wiki-markdown", ".ts"],
  ["../../lib/wiki/wiki-route", ".ts"], ["../../lib/wiki/wiki-local-graph", ".ts"],
  ["./wiki-create-dialog", ".tsx"], ["./wiki-inspector", ".tsx"], ["./wiki-reader", ".tsx"],
  ["./wiki-outline", ".tsx"], ["./wiki-page-history", ".tsx"], ["../../lib/wiki/wiki-diff", ".ts"], ["../../lib/memory-trust", ".ts"],
  ["./wiki-sidebar", ".tsx"], ["./wiki-local-graph-svg", ".tsx"], ["./wiki-snapshots-dialog", ".tsx"],
  ["../space-icon-picker", ".tsx"], ["./modal-dialog", ".tsx"], ["../lib/space-icons", ".ts"],
  ["../markdown", ".tsx"], ["../artifact-links", ".tsx"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (extensions.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return { format: "module", shortCircuit: true, source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    }).outputText };
  },
});
const { parseWikiMarkdown } = await import("../src/lib/wiki/wiki-markdown.ts");
const { WikiMarkdownTokens } = await import("../src/components/markdown.tsx");
const { WikiSnapshotsDialog } = await import("../src/components/wiki/wiki-snapshots-dialog.tsx");
const { default: WikiWorkspace } = await import("../src/components/wiki/wiki-workspace.tsx");
loader.deregister();

test("Wiki toolbar exposes the return action and delegates to main navigation", (t) => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "matchMedia");
  Object.defineProperty(globalThis, "matchMedia", { configurable: true, value: window.matchMedia.bind(window) });
  const el = window.document.createElement("div");
  const root = createRoot(el);
  t.after(() => {
    act(() => root.unmount());
    if (original) Object.defineProperty(globalThis, "matchMedia", original);
    else Reflect.deleteProperty(globalThis, "matchMedia");
  });
  let returned = 0;
  act(() => root.render(createElement(WikiWorkspace, {
    api: () => new Promise(() => {}),
    route: { kind: "home" }, spaces: [], navigate: () => assert.fail("unexpected Wiki navigation"),
    navigationGuard: { current: null }, subscribeEvents: () => () => {},
    changed: () => {}, notify: () => {}, openConversation: () => {}, openNavigation: () => {},
    returnToMain: () => { returned++; },
  })));
  const button = el.querySelector<HTMLButtonElement>('.wiki-toolbar button[aria-label="返回主会话"]')!;
  assert.equal(button.title, "返回主会话");
  assert.equal(el.querySelector(".wiki-toolbar-title")?.textContent, "Wiki");
  act(() => button.click());
  assert.equal(returned, 1);
});

function node(id: number, changes: Partial<WikiGraphNode> = {}): WikiGraphNode {
  return { id, slug: `page-${id}`, title: `专页 ${id}`, summary: "", space_slug: "work", space_name: "工作",
    source: "manual", pinned: false, degree: 2, updated_at: "2026-12-22", has_conflict: false, ...changes };
}

test("Wiki hashes round-trip with safe IDs and preserve the plugin hash namespace", () => {
  assert.deepEqual(parseWikiHash("#wiki"), { kind: "home" });
  assert.deepEqual(parseWikiHash("#wiki/page/39?edit=1"), { kind: "page", id: 39, edit: true });
  assert.deepEqual(parseWikiHash(wikiHash({ kind: "graph", space: "工作 & 项目", focus: 39 })),
    { kind: "graph", space: "工作 & 项目", focus: 39 });
  assert.deepEqual(parseWikiHash("#wiki/page/9007199254740993"), { kind: "home" });
  assert.equal(parseWikiHash("#wiki-evolution-97"), undefined);
  assert.equal(parseWikiHash("#plugins/example"), undefined);
  assert.equal(isPluginHash("#plugins/example"), true);
  assert.equal(isPluginHash("#wiki"), false);
  assert.equal(allowWikiNavigation("#wiki", "#wiki/page/39?edit=1", false, true, () => assert.fail()), false);
});

test("browser back/forward keeps Wiki drafts when departure is cancelled and restores plugin entries", async (t) => {
  type View = "插件" | "Wiki" | "主会话";
  window.history.replaceState(null, "", "/#plugins/demo");
  let dirty = true;
  let allow = false;
  let confirmations = 0;
  let write: ReturnType<typeof usePluginHistory<View>>;
  const el = window.document.createElement("div");
  const root = createRoot(el);
  t.after(() => act(() => root.unmount()));
  function Harness() {
    const [view, setView] = useState<View>("插件");
    const [hash, setHash] = useState(window.location.hash);
    write = usePluginHistory(view, "插件", "主会话", (next, target) => {
      if (view === "Wiki" && !allowWikiNavigation(target, hash, dirty, false, () => {
        confirmations++;
        return allow;
      })) return false;
      setHash(target);
      setView(next);
      return true;
    }, (target) => parseWikiHash(target) ? "Wiki" : undefined);
    return createElement("p", null, view, hash);
  }
  act(() => root.render(createElement(Harness)));
  await act(async () => { window.location.hash = "#wiki/page/39?edit=1"; await window.happyDOM.whenAsyncComplete(); });
  assert.match(el.textContent!, /Wiki#wiki\/page\/39\?edit=1/);
  const len = window.history.length;
  const traverse = (step: number) => act(async () => { window.history.go(step); await window.happyDOM.whenAsyncComplete(); });
  await traverse(-1);
  assert.equal(window.location.hash, "#wiki/page/39?edit=1");
  assert.equal(window.history.length, len);
  assert.equal(confirmations, 1);
  allow = true;
  await traverse(-1);
  assert.equal(el.textContent, "插件#plugins/demo");
  await traverse(1);
  assert.match(el.textContent!, /Wiki#wiki\/page\/39/);
  dirty = false;
  act(() => write("Wiki", "#wiki/graph?focus=39"));
});

test("headings H2–H5 keep stable anchors and Wiki aliases render as text with safe Markdown", (t) => {
  const linkSource = '[[work/API|<img src=x onerror=alert(1)>]] [[API]] [[接口 规范]] [[missing]]';
  const source = `## 概览\n### H3 **接口**\n#### H4 日志\n##### 详情\n### H3 **接口**\n\n> [!warning]- 自定义\n> ${linkSource}\n\n> [!tip]\n> 建议\n\n<script>alert(1)</script>\n[点我](javascript:alert%281%29)\n\n\`[[API]]\``;
  const parsed = parseWikiMarkdown(source);
  assert.deepEqual(parsed.toc.map((item) => item.level), [2, 3, 4, 5, 3]);
  assert.equal(parsed.toc[1].text, "H3 接口");
  assert.notEqual(parsed.toc[1].id, parsed.toc[4].id);
  assert.deepEqual(parseWikiMarkdown(source).toc, parsed.toc);
  const index = wikiIndex([node(1, { slug: "api", title: "接口 规范" })]);
  const target = window.document.createElement("div");
  const root = createRoot(target);
  t.after(() => act(() => root.unmount()));
  act(() => root.render(createElement(WikiMarkdownTokens, { tokens: parsed.tokens, link: (ref, label) =>
    createElement("button", { "data-id": index.resolve(ref)?.id }, label) })));
  assert.equal(target.querySelector("h4")?.id, parsed.toc[2].id);
  assert.equal(target.querySelectorAll("button[data-id='1']").length, 3);
  assert.equal(target.querySelectorAll("button:not([data-id])").length, 1);
  assert.equal(target.querySelector("button")?.textContent, "<img src=x onerror=alert(1)>");
  assert.equal(target.querySelector("details")?.open, false);
  assert.equal(target.querySelector(".wiki-callout.is-tip")?.textContent, "技巧建议");
  assert.equal(target.querySelector("script, img, [onerror], a[href^='javascript:']"), null);
  assert.equal(target.querySelector("code")?.textContent, "[[API]]");
});

test("outline includes level-six headings and skips fenced snippets", () => {
  const parsed = parseWikiMarkdown("## 导读\n\n```md\n## 不是章节\n```\n\n###### 小结");
  assert.deepEqual(parsed.toc.map(({ level, text }) => [level, text]), [[2, "导读"], [6, "小结"]]);
});

test("Wiki Markdown accepts valid page and web links and preserves nested callouts after an empty paragraph", () => {
  const source = [
    "[某页](#wiki/page/39) [越界](#wiki/page/9007199254740993)",
    "[链接](https://example.com/path%20with%20spaces) [空主机](http://) [坏主机](http://%20example.com) [多余斜线](http:///example.com)",
    "> [!note] 标题", ">   ", "> > [!tip]", "> > 内层", "", "### 下一个章节",
  ].join("\n");
  const { tokens, toc } = parseWikiMarkdown(source);
  const links = tokens.flatMap((token) => token.children ?? [])
    .filter((token) => token.type === "link_open").map((token) => token.attrGet("href"));
  assert.deepEqual(links, ["#wiki/page/39", "https://example.com/path%20with%20spaces"]);
  assert.deepEqual(tokens.filter((token) => token.type === "blockquote_open").map((token) => token.meta.wikiCallout.title),
    ["标题", "技巧"]);
  assert.equal(tokens.filter((token) => token.type === "paragraph_open").length, 2);
  assert.equal(tokens.filter((token) => token.type === "paragraph_close").length, 2);
  assert.equal(toc[0].text, "下一个章节");
});

test("graph fit keeps empty, single and coincident nodes centered in tiny canvases and ignores dangling edges", () => {
  const layout = makeLayout([node(1)], [{ source: 1, target: 2, kind: "wikilink" },
    { source: 3, target: 1, kind: "relation" }]);
  assert.deepEqual(layout.links, []);
  layout.simulation.tick(10);
  assert.deepEqual(fitGraph([], 10, 45), { x: 5, y: 22.5, scale: 1 });
  for (const points of [layout.points, [{ ...layout.points[0], radius: 0 }, { ...layout.points[0], radius: 0 }]]) {
    for (const [width, height] of [[0, 0], [10, 45], [45, 45], [390, 844]]) {
      const fit = fitGraph(points, width, height);
      assert.ok(fit.scale >= .25 && fit.scale <= 1.5);
      assert.ok(Math.abs(fit.x + points[0].x * fit.scale - width / 2) < 1e-8);
      assert.ok(Math.abs(fit.y + points[0].y * fit.scale - height / 2) < 1e-8);
    }
  }
});

test("graph index resolves qualified refs before title, rejects ambiguous slugs, and filters visible edges", () => {
  const nodes = [node(1, { slug: "common", title: "规范" }), node(2, { slug: "common", space_slug: "daily" }),
    node(3, { has_conflict: true }), node(4)];
  const idx = wikiIndex(nodes);
  assert.equal(idx.resolve(" WORK/COMMON.md ")?.id, 1);
  assert.equal(idx.resolve("规范")?.id, 1);
  assert.equal(idx.resolve("common"), undefined);
  const data: WikiGraphData = { nodes, spaces: [], stats: { node_count: 4, edge_count: 2, orphan_count: 1 },
    edges: [{ source: 1, target: 3, kind: "relation", relation: "depends_on" },
      { source: 2, target: 3, kind: "semantic" }] };
  const filter = filterGraph(data, { space: "work", kinds: new Set(["relation"]), relation: "depends_on" });
  assert.deepEqual(filter.nodes.map((item) => item.id), [1, 3]);
  assert.equal(filter.edges.length, 1);
  assert.deepEqual(filterGraph(data, { kinds: new Set(["semantic"]), connected: true }).nodes.map((item) => item.id), [2, 3]);
  assert.deepEqual(filterGraph(data, { kinds: new Set(["relation"]), conflicts: true }).nodes.map((item) => item.id), [3]);
  assert.deepEqual([...localGraph(idx.byId, data.edges, 1).positions.keys()], [1, 3]);
  assert.deepEqual([...localGraph(idx.byId, data.edges, 1, 2).positions.keys()], [1, 3, 2]);
  assert.equal(localGraph(idx.byId, data.edges, 3, 2, 2).positions.size, 2);
});

test("500-node force layout converges with finite positions and quadtree uses a 24px touch target", () => {
  const nodes = Array.from({ length: 500 }, (_, i) => node(i + 1, { space_slug: i % 2 ? "work" : "daily" }));
  const layout = makeLayout(nodes, nodes.slice(1).map((item) => ({ kind: "wikilink", source: item.id - 1, target: item.id })));
  layout.simulation.tick(150);
  assert.ok(layout.simulation.alpha() < layout.simulation.alphaMin());
  assert.ok(layout.points.every(({ x, y }) => Number.isFinite(x) && Number.isFinite(y)));
  const point = layout.points[0];
  assert.ok(Number.isFinite(fitGraph(layout.points, 390, 844).x));
  const tree = nodeTree([point]);
  const near = { x: point.x + 45, y: point.y };
  assert.equal(hitNode(tree, near, .5, true)?.id, 1);
  assert.equal(hitNode(tree, near, .5, false), undefined);
  assert.equal(hitNode(tree, { ...near, x: point.x + 49 }, .5, true), undefined);
  assert.deepEqual([.5, 1, 2].map(labelBudget), [8, 25, Infinity]);
  assert.deepEqual(zoomAt({ x: 0, y: 0, scale: 1 }, { x: 10, y: 10 }, { x: 15, y: 10 }, 2), { x: -5, y: -10, scale: 2 });
});

test("snapshot rollback requires a second confirmation, sends the selected SHA and reports recovery", async (t) => {
  const el = window.document.createElement("div");
  window.document.body.append(el);
  const root = createRoot(el);
  t.after(() => { act(() => root.unmount()); el.remove(); });
  const calls: [string, RequestInit | undefined][] = [];
  const recovered: number[] = [];
  let fail = true;
  const api = async (path: string, options?: RequestInit) => {
    calls.push([path, options]);
    if (path.includes("snapshots")) return Response.json({ snapshots: [{ sha: "abcd123", date: "2026-12-22", message: "快照 A" }] });
    if (fail) throw Error("回滚失败");
    return Response.json({ pages: 12 });
  };
  await act(async () => root.render(createElement(WikiSnapshotsDialog, { api, onDismiss() {}, allowRollback: () => true, onPending() {}, onRollback: (count) => recovered.push(count) })));
  const click = (label: string) => act(async () => {
    const button = [...el.querySelectorAll("button")].find((button) => button.textContent === label);
    assert.ok(button, label);
    button.click();
  });
  assert.match(el.textContent!, /最新快照/);
  await click("回滚到此版本");
  assert.match(el.textContent!, /全库级回滚/);
  assert.match(el.querySelector("time")?.textContent ?? "", /2026-12-22/);
  assert.equal(calls.length, 1);
  await click("返回快照列表");
  assert.equal(calls.length, 1);
  await click("回滚到此版本");
  await click("确认回滚整个 Wiki");
  assert.match(el.querySelector("[role='alert']")?.textContent ?? "", /回滚失败/);
  assert.deepEqual(recovered, []);
  fail = false;
  await click("确认回滚整个 Wiki");
  assert.equal(calls[2][0], "wiki/rollback");
  assert.equal(calls[2][1]?.method, "POST");
  assert.deepEqual(JSON.parse(String(calls[2][1]?.body)), { sha: "abcd123" });
  assert.deepEqual(recovered, [12]);
});

test("full-screen local graph follows both directions and applies hop limits after filtering", () => {
  const data: WikiGraphData = {
    nodes: [node(1), node(2), node(3), node(4), node(5)], spaces: [],
    stats: { node_count: 5, edge_count: 4, orphan_count: 0 },
    edges: [{ source: 2, target: 1, kind: "wikilink" }, { source: 1, target: 3, kind: "relation" },
      { source: 4, target: 2, kind: "wikilink" }, { source: 3, target: 5, kind: "semantic" }],
  };
  const filtered = filterGraph(data, { kinds: new Set(["wikilink", "relation"]) });
  assert.deepEqual(neighborhood(filtered, 1, 1).nodes.map(n => n.id), [1, 2, 3]);
  const local = neighborhood(filtered, 1, 2);
  assert.deepEqual(local.nodes.map(n => n.id), [1, 2, 3, 4]);
  assert.equal(local.edges.length, 3);
  for (const width of [390, 960]) {
    const layout = makeLayout(local.nodes, local.edges, { root: 1, width, height: 600 });
    layout.simulation.tick(130);
    assert.ok(layout.points.every(p => Number.isFinite(p.x) && Number.isFinite(p.y)));
    const center = layout.byId.get(1)!;
    assert.equal(hitNode(nodeTree(layout.points), { x: center.x + 25, y: center.y }, 1, false, new Map([[1, 27]]))?.id, 1);
  }
});
