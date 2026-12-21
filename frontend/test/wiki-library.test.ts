import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import type { Destination, Request } from "../src/components/library.tsx";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  FormData: window.FormData,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const extensions = new Map([
  ["../lib/briefing-ui", ".ts"],
  ["../lib/dream-types", ".ts"],
  ["./skills", ".tsx"],
  ["./skill-proposal-card", ".tsx"],
  ["./space-topics", ".tsx"],
  ["./topic-followups", ".tsx"],
  ["./subtasks", ".tsx"],
  ["./codex-effort", ".tsx"],
  ["./approval-card", ".tsx"],
  ["../lib/approval-types", ".ts"],
  ["../lib/model-meta", ".ts"],
  ["../lib/todo-display", ".ts"],
  ["../lib/agent-token", ".ts"],
  ["../lib/subtask-ui", ".ts"],
  ["./markdown", ".tsx"],
  ["./space-icon-picker", ".tsx"],
  ["./modal-dialog", ".tsx"],
  ["../lib/space-icons", ".ts"],
  ["./artifact-links", ".tsx"],
  ["../lib/markdown-artifacts", ".ts"],
  ["./wiki-graph", ".tsx"],
  ["../lib/wiki-graph-layout", ".ts"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (extensions.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css"))
      return { format: "module", source: "", shortCircuit: true };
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
const { DreamReportView } = await import("../src/components/dream-report.tsx");
const { BriefingDetails, Library } = await import("../src/components/library.tsx");
const { OpenMarkdownArtifact } = await import("../src/components/artifact-links.tsx");
loader.deregister();

test("Wiki catalog shows structural issues, opens pages by ID and refreshes after editing", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const page = {
    id: 201,
    title: "旧索引",
    space_slug: "daily",
    summary: "摘要见 docs/summary.md。",
    conclusions: "结论见 README.md",
    discipline_rule: "阅读（docs/principles.md）",
    conflict_note: "",
    timeline: [{ at: "2026-12-18T04:37:00", text: "设计位于/home/example/neko-agent/docs/design.md。继续讨论。" }],
    links: [],
    raw_refs: [],
    updated_at: "2026-12-18",
  };
  const calls: string[] = [];
  const artifacts: string[] = [];
  let issues = [
    { code: "orphan_page", wiki_page_id: page.id, text: "旧索引 · 孤立 Wiki 页面" },
    { code: "broken_link", wiki_page_id: page.id, text: "旧索引 · 存在无效双向链 [[旧路径]]" },
  ];
  const request: Request = async (path, method = "GET", body) => {
    calls.push(method + " " + path);
    if (path === "wiki") return [];
    if (path === "wiki/lint") return { issues };
    assert.equal(path, "wiki/201");
    if (method === "PUT") {
      assert.equal((body as { summary: string }).summary, "已修订索引");
      page.summary = "已修订索引";
      issues = [];
    }
    return { ...page };
  };

  function Harness() {
    const [dest, visit] = useState<Destination>({ tab: "记忆" });
    return createElement(OpenMarkdownArtifact.Provider, { value: (path) => artifacts.push(path) },
      createElement(Library, { dest, visit, request, spaces: [], children: () => null }));
  }
  async function click(label: string) {
    const button = [...container.querySelectorAll("button")].find(
      (node) => node.textContent?.trim().startsWith(label),
    );
    assert.ok(button, label);
    await act(async () => button.click());
  }

  await act(async () => root.render(createElement(Harness)));
  assert.deepEqual(calls, []);
  await click("Wiki");
  const lint = container.querySelector("details.wiki-lint");
  assert.equal(lint?.querySelector("summary")?.textContent, "Wiki 巡检 · 2 项");
  assert.equal(lint?.hasAttribute("open"), true);
  assert.match(lint?.textContent ?? "", /无效双向链/);
  await click("旧索引 · 孤立 Wiki 页面");
  assert.ok(calls.includes("GET wiki/201"));
  assert.equal(container.querySelector("h1")?.textContent, "旧索引");
  const timelinePath = "/home/example/neko-agent/docs/design.md";
  const timeline = container.querySelector(".evolution p");
  assert.equal(timeline?.textContent, "设计位于design.md。继续讨论。");
  assert.equal(timeline?.querySelector("a")?.nextSibling?.textContent, "。继续讨论。");
  for (const path of ["docs/summary.md", "README.md", "docs/principles.md", timelinePath]) {
    const link = [...container.querySelectorAll<HTMLAnchorElement>("a.markdown-artifact-link")].find(
      (node) => node.title === path,
    );
    assert.ok(link, path);
    await act(async () => link.click());
    assert.equal(artifacts.at(-1), path);
  }
  await click("编辑");
  const summary = container.querySelector<HTMLTextAreaElement>('textarea[name="summary"]');
  assert.ok(summary);
  summary.value = "已修订索引";
  const form = container.querySelector("form");
  assert.ok(form);
  await act(async () => {
    form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  assert.ok(calls.includes("PUT wiki/201"));
  assert.equal(container.querySelector(".reader > p")?.textContent, "已修订索引");
  await click("← 返回目录");
  assert.equal(calls.filter((call) => call === "GET wiki/lint").length, 2);
  assert.equal(container.querySelector(".wiki-lint"), null);
});


test("Dreaming cards keep the report and proposal actions without a redundant title", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const destinations: Destination[] = [];
  const resolved: string[] = [];
  act(() => root.render(createElement(BriefingDetails, {
    cards: [
      { kind: "dreaming", day: "2026-12-19", text: "整理完成" },
      { kind: "proposal", id: "proposal-1", text: "保存偏好" },
    ],
    visit: (d) => destinations.push(d),
    resolveProposal: async (id, action) => { resolved.push(id, action); return true; },
    resolving: null,
  })));
  assert.doesNotMatch(container.textContent!, /早报详情与提案/);
  const [report, accept] = container.querySelectorAll("button");
  act(() => report.click());
  assert.deepEqual(destinations, [{ tab: "记忆", dreamDay: "2026-12-19" }]);
  await act(async () => accept.click());
  assert.deepEqual(resolved, ["proposal-1", "accept"]);
});


test("Wiki directory debounces backend search and locates a reader page and its neighbors", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });

  const calls: string[] = [];
  const samplePage = {
    id: 301,
    title: "图谱专页",
    space_slug: "work",
    summary: "这是图谱测试专页",
    conclusions: "",
    discipline_rule: "",
    conflict_note: "",
    timeline: [],
    links: [],
    raw_refs: [],
    updated_at: "2026-12-20",
  };
  const request: Request = async (path, method = "GET") => {
    calls.push(method + " " + path);
    if (path === "wiki") return [samplePage];
    if (path === "wiki/lint") return { issues: [] };
    if (path.startsWith("wiki?")) {
      const params = new URLSearchParams(path.split("?")[1]);
      assert.equal(params.get("q"), "向量检索");
      assert.equal(params.get("space"), "work");
      return [samplePage];
    }
    if (path === "wiki/graph") {
      const node = {
        id: 301, slug: "graph-page", title: "图谱专页", summary: "这是图谱测试专页",
        space_slug: "work", space_name: "工作", source: "manual", pinned: false,
        degree: 1, updated_at: "2026-12-20", has_conflict: false,
        as_of: "2026-Q3", entities: ["FTS5"],
      };
      return {
        nodes: [node, { ...node, id: 302, title: "邻接专页" }, { ...node, id: 303, degree: 0, title: "其他专页" }],
        edges: [{ source: 301, target: 302, kind: "wikilink" }],
        spaces: [{ slug: "work", name: "工作", count: 3 }],
        stats: { node_count: 3, edge_count: 1, orphan_count: 1 },
      };
    }
    if (path === "wiki/301") return samplePage;
    return null;
  };

  function Harness() {
    const [dest, visit] = useState<Destination>({ tab: "Wiki" });
    return createElement(Library, {
      dest,
      visit,
      request,
      spaces: [
        {
          slug: "work",
          name: "工作",
          keywords: "",
          description: "",
          sort_order: 1,
          archived: 0,
          message_count: 0,
          page_count: 1,
          topic_count: 0,
        },
      ],
      children: () => null,
    });
  }

  await act(async () => root.render(createElement(Harness)));
  assert.equal(calls.includes("GET wiki/graph"), false);
  const selectSpace = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "工作");
  assert.ok(selectSpace);
  await act(async () => selectSpace.click());
  const input = container.querySelector<HTMLInputElement>('[aria-label="搜索 Wiki"]');
  assert.ok(input);
  const setValue = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
  assert.ok(setValue);
  for (const value of ["旧的搜索", "向量检索"]) {
    await act(async () => {
      setValue.call(input, value);
      input.dispatchEvent(new window.Event("input", { bubbles: true }));
    });
  }
  assert.equal(calls.filter((call) => call.startsWith("GET wiki?")).length, 0);
  await act(async () => new Promise((resolve) => setTimeout(resolve, 300)));
  assert.equal(calls.filter((call) => call.startsWith("GET wiki?")).length, 1);
  const hit = container.querySelector<HTMLButtonElement>("button.shelf");
  assert.ok(hit);
  assert.match(hit.textContent ?? "", /图谱专页/);
  await act(async () => hit.click());

  const locate = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "在图谱中定位");
  assert.ok(locate);
  await act(async () => locate.click());
  assert.ok(calls.includes("GET wiki/graph"));
  assert.match(container.querySelector(".wiki-graph-preview-body")?.textContent ?? "", /图谱专页.*2026-Q3.*FTS5/);
  assert.match(container.querySelector(".wiki-graph-preview-links")?.textContent ?? "", /邻接专页/);
  assert.match(container.querySelector('[data-node-id="303"]')?.getAttribute("class") ?? "", /dim/);
  const openBtn = container.querySelector<HTMLButtonElement>(".wiki-graph-open-btn");
  assert.ok(openBtn);
  await act(async () => openBtn.click());
  assert.equal(calls.filter((call) => call === "GET wiki/301").length, 2);
  assert.equal(container.querySelector("h1")?.textContent, "图谱专页");
});

test("Wiki reader renders structured Markdown, source actions, relations and protected edits", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const artifacts: string[] = [];
  const locations: number[] = [];
  const writes: unknown[] = [];
  const detail = {
    id: 7,
    space_slug: "work",
    title: "架构对比",
    summary: "目前的取舍",
    conclusions: "### 关键指标\n\n| 版本 | 结果 |\n| --- | --- |\n| A | 通过 |",
    updated_at: "2026-12-20",
    as_of: "2026-Q4",
    edit_lock: "manual_body",
    pinned: 1,
    timeline: [{ at: "2026-12-20", kind: "auto_append", delta: "新增对比", source_ref: "reports/comparison.md" }],
    links: [{ id: 10, title: "底层规范", relation_label: "依赖" }],
    backlinks: [{ id: 11, title: "后续方案", relation_label: "演进自" }],
    sources: [
      { kind: "subtask_report", path: "reports/comparison.md", label: "完整对比", message_id: 295 },
      { kind: "raw_note", path: "memory/raw/296-abc.md", label: "快照 A" },
      { kind: "raw_note", path: "memory/raw/297-abc.md", label: "快照 B" },
      { kind: "raw_note", path: "memory/raw/298-abc.md", label: "快照 C" },
    ],
  };
  const request: Request = async (path, method, body) => {
    if (method === "PUT") writes.push(body);
    if (path === "wiki/8") return {
      ...detail, id: 8, conclusions: detail.summary,
      timeline: [{ at: "2026-12-20", kind: "auto_append", text: detail.summary }],
    };
    if (path === "wiki/9") return {
      ...detail, id: 9,
      timeline: [
        { at: "invalid-a", text: "时间未知 A" },
        { at: "2026-12-21", text: "较新" },
        { at: "2026-12-20", text: "较早" },
        { at: "invalid-b", text: "时间未知 B" },
      ],
    };
    assert.equal(path, "wiki/7");
    return detail;
  };

  function render(page: number) {
    return createElement(OpenMarkdownArtifact.Provider, { value: (path) => artifacts.push(path) },
      createElement(Library, {
        dest: { tab: "Wiki", page }, visit: () => {}, request, spaces: [],
        locate: (id) => locations.push(id), children: () => null,
      }));
  }
  async function click(label: string) {
    const button = [...container.querySelectorAll("button")].find((node) => node.textContent?.includes(label));
    assert.ok(button, label);
    await act(async () => button.click());
  }

  await act(async () => root.render(render(7)));
  assert.match(container.textContent!, /已受手工保护.*截至 2026-Q4/);
  assert.equal(container.querySelector(".wiki-body table td")?.textContent, "A");
  assert.match(container.textContent!, /1 条自动追加进展/);
  assert.match(container.textContent!, /依赖 · 底层规范/);
  assert.match(container.textContent!, /演进自 · 后续方案/);
  assert.equal(container.querySelectorAll(".wiki-sources li").length, 3);
  const source = container.querySelector<HTMLAnchorElement>(".wiki-sources a");
  assert.ok(source);
  await act(async () => source.click());
  assert.deepEqual(artifacts, ["reports/comparison.md"]);
  await click("原对话 #295");
  assert.deepEqual(locations, [295]);
  await click("查看其余");
  assert.equal(container.querySelectorAll(".wiki-sources li").length, 4);
  await click("编辑");
  await click("预览 Markdown");
  assert.ok(container.querySelector("form table"));
  const review = container.querySelector<HTMLInputElement>('input[name="review_after"]');
  assert.ok(review);
  review.value = "2027-01-10";
  await act(async () => {
    container.querySelector("form")?.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  assert.deepEqual(writes, [{
    title: detail.title, summary: detail.summary, conclusions: detail.conclusions,
    discipline_rule: "", conflict_note: "", as_of: "2026-Q4", review_after: "2027-01-10", pinned: true,
  }]);

  await act(async () => root.render(render(8)));
  assert.equal(container.querySelector(".wiki-body"), null);
  assert.equal(container.querySelector(".evolution"), null);
  assert.equal(container.querySelector('a[href="#wiki-evolution-8"]'), null);

  await act(async () => root.render(render(9)));
  assert.deepEqual([...container.querySelectorAll(".evolution p")].map((p) => p.textContent),
    ["较新", "较早", "时间未知 B", "时间未知 A"]);
});
test("Skill proposal expands in the report and briefing and supports legacy text", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const skill = {
    title: "发布核对清单",
    trigger: "发布前检查",
    executor: "claude",
    when_not_to_use: "仅改错字时跳过",
    steps: ["", "核对接口", " \t", "运行迁移", "检查回滚", "记录验收结果"],
    content_preview: "## 执行步骤\n1. 核对接口\n2. 运行迁移\n3. 检查回滚\n4. 记录验收结果",
    evidence_summary: "两次发布均完成核对",
    evidence_sources: [{ id: 17, day: "2026-12-19", topic_id: 1 }],
  };
  const resolved: string[] = [];
  const located: number[] = [];
  const common = {
    resolveProposal: async (id: string, action: string) => { resolved.push(id, action); return true; },
    resolving: null,
  };
  const proposal = { kind: "skill", id: "skill-1", text: "保存清单", status: "pending" as const, skill };
  const report = {
    version: 2 as const, day: "2026-12-22", headline: "整理完成",
    stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 2 },
    topics: [], todos: [], insights: [],
    proposals: [proposal, { id: "legacy", kind: "skill", text: "旧版提案原文", status: "accepted" as const }],
    brief_note: "", conflicts_text: "",
  };
  const view = {
    ...common, entries: [{ day: report.day, memory: "", report }],
    select: () => {}, space: "", clearSpace: () => {}, expanded: true, toggleExpanded: () => {},
    locate: (id: number) => located.push(id), enter: () => {}, toggle: async () => true,
    todoStates: new Map<number, boolean>(),
    updateTopic: async () => true, dismissTopicAction: async () => true,
  };
  const card = () => container.querySelector(".skill-briefing-card")!;
  const button = (label: string) => [...card().querySelectorAll("button")].find((node) => node.textContent?.trim() === label)!;

  act(() => root.render(createElement(DreamReportView, view)));
  const legacy = container.querySelectorAll(".skill-briefing-card")[1];
  assert.equal(legacy.querySelector(".skill-briefing-fallback")?.textContent, "旧版提案原文");
  assert.equal(Boolean(legacy.querySelector(".skill-briefing-steps")), false);
  assert.equal(card().querySelector(".skill-briefing-executor")?.textContent?.trim(), "执行器 · Claude");
  assert.match(card().textContent!, /仅改错字时跳过/);
  assert.match(card().textContent!, /两次发布均完成核对/);
  const stepList = () => card().querySelector(".skill-briefing-steps ol")!;
  assert.deepEqual([...stepList().children].map((step) => step.textContent), ["核对接口", "运行迁移", "检查回滚"]);
  act(() => button("展开全部 4 步").click());
  assert.equal(stepList().children.length, 4);
  assert.match(card().querySelector("details .md")?.textContent ?? card().querySelector("details")!.textContent!, /执行步骤/);
  act(() => button("2026-12-19 · 对话 #17").click());
  assert.deepEqual(located, [17]);
  await act(async () => button("采纳").click());
  assert.deepEqual(resolved, ["skill-1", "accept"]);

  const briefing = { ...common, cards: [{ ...proposal, ...skill }], visit: () => {}, locate: view.locate };
  act(() => root.render(createElement(BriefingDetails, {
    ...briefing, resolving: { id: "skill-1", action: "dismiss" },
  })));
  assert.equal(button("处理中…").disabled, true);
  assert.equal(button("采纳").disabled, true);
  act(() => root.render(createElement(BriefingDetails, briefing)));
  act(() => button("2026-12-19 · 对话 #17").click());
  assert.deepEqual(located, [17, 17]);
  act(() => button("展开全部 4 步").click());
  assert.equal(stepList().lastElementChild?.textContent, "记录验收结果");
  await act(async () => button("先不用").click());
  assert.deepEqual(resolved, ["skill-1", "accept", "skill-1", "dismiss"]);

  act(() => root.render(createElement(BriefingDetails, {
    ...briefing, cards: [{ ...proposal, ...skill, steps: ["", "  "] }],
  })));
  assert.equal(card().querySelector(".skill-briefing-fallback")?.textContent, proposal.text);
  assert.equal(Boolean(card().querySelector(".skill-briefing-steps")), false);
});
