import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import type { Destination, Visit } from "../src/components/library.tsx";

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
  ["./proposal-actions", ".tsx"],
  ["./space-topics", ".tsx"],
  ["./topic-followups", ".tsx"],
  ["./subtasks", ".tsx"],
  ["./model-brand", ".tsx"],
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
  ["../lib/markdown-artifacts", ".ts"], ["../lib/markdown-links", ".ts"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (extensions.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".svg")) return { format: "module", source: `export default ${JSON.stringify(url)}`, shortCircuit: true };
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
loader.deregister();

test("Dreaming tabs omit Wiki and decision reviews still emit a direct page destination", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const destinations: Parameters<Visit>[0][] = [];
  function Harness() {
    const [dest, setDest] = useState<Destination>({ tab: "记忆" });
    const visit: Visit = (next) => {
      if ("wikiPage" in next) destinations.push(next);
      else setDest(next);
    };
    return createElement(Library, {
      dest, visit, request: async (path) => {
        assert.equal(path, "echoes");
        return [{ id: 1, space_slug: "work", status: "resolved", wiki_page_id: 40 }];
      },
      spaces: [{ slug: "work", name: "工作", archived: 0, keywords: "", description: "",
        sort_order: 0, message_count: 0, page_count: 1, topic_count: 0 }],
      children: () => "记忆内容",
    });
  }
  act(() => root.render(createElement(Harness)));
  assert.match(container.textContent!, /记忆内容/);
  const tabs = [...container.querySelectorAll(".tabs button")];
  assert.deepEqual(tabs.map((tab) => tab.textContent), ["记忆", "决策复盘", "空间"]);
  await act(async () => tabs[1].click());
  const link = [...container.querySelectorAll("button")].find((button) => button.textContent?.trim() === "查看 Wiki ↗")!;
  act(() => link.click());
  assert.deepEqual(destinations, [{ wikiPage: 40 }]);
  assert.equal(tabs[1].getAttribute("aria-pressed"), "true");
});

test("Dreaming cards keep the report and proposal actions without a redundant title", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const destinations: Parameters<Visit>[0][] = [];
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
  assert.equal(card().querySelector(".skill-briefing-executor")?.textContent?.trim(), "由谁执行 · Claude");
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
