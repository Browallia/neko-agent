import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import { queueTopicChange, topicStatusLabels } from "../src/lib/dream-types.ts";
import { clearWikiCurationFromBriefings, mergeMessageUpdate, removeProposalFromBriefings, removeWikiFromBriefings } from "../src/lib/message-update.ts";
import type { ProposalResolution } from "../src/lib/dream-types.ts";
import type { MorningBriefing, Turn } from "../src/lib/chat-types.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  localStorage: window.localStorage,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && context.parentURL?.includes("/src/") && !/\.[a-z]+$/.test(specifier)) {
      for (const extension of [".ts", ".tsx"]) {
        const candidate = specifier + extension;
        if (existsSync(new URL(candidate, context.parentURL))) return nextResolve(candidate, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".svg")) return { format: "module", source: `export default ${JSON.stringify(url)}`, shortCircuit: true };
    if (url.endsWith(".css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
    if (!url.endsWith(".tsx")) {
      return nextLoad(url, context);
    }
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { MorningBriefingCard } = await import("../src/components/morning-briefing-card.tsx");
const { ScheduleTimeEditor } = await import("../src/components/schedule-time-editor.tsx");
const { DreamReportView } = await import("../src/components/dream-report.tsx");
const { useSystemHealth } = await import("../src/components/system-health.tsx");
loader.deregister();

const empty: MorningBriefing = { date: "2026-12-19", sections: [] };
const noop = () => {};
const actions = {
  scheduledAt: "08:30", editSchedule: noop, finishTodo: async () => true,
  openSpace: noop, openEcho: noop, openDreaming: noop, openProposals: noop,
};

function mount(t: Parameters<Parameters<typeof test>[1]>[0]) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.clear();
  });
  return { container, render: (element: ReturnType<typeof createElement>) => act(() => root.render(element)) };
}

test("briefing is rendered only within the main message feed", () => {
  const app = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  const [top, feed] = app.split("<main ref={feed}");
  assert.doesNotMatch(top, /<MorningBriefingCard/);
  assert.match(feed, /visible\.map[\s\S]+?if \(t\.morning_briefing\)[\s\S]+?data-turn-id=\{t\.id\}[\s\S]+?<MorningBriefingCard/);
});

test("an empty sections array shows the all-clear capsule", (t) => {
  const { container, render } = mount(t);
  render(createElement(MorningBriefingCard, { ...actions, briefing: empty }));
  assert.equal(container.querySelector(".morning-all-clear")?.textContent, "今早暂无需要立刻处理的事");
});

test("filtered sections show the all-clear capsule and the footer holds the only time adjustment", (t) => {
  const { container, render } = mount(t);
  let opened = 0;
  render(createElement(MorningBriefingCard, {
    ...actions, editSchedule: () => opened++,
    briefing: {
      ...empty,
      sections: [
        { kind: "todos", items: [] },
        { kind: "topics", items: [] },
        { kind: "echoes", items: [] },
        { kind: "proposals", count: 0 },
      ],
    },
  }));
  assert.match(container.querySelector("h2")!.textContent!, /晨间简报 · 12月19日 周六/);
  assert.equal(container.querySelector(".morning-section, .morning-reminder"), null);
  assert.equal(container.querySelector(".morning-all-clear")?.textContent, "今早暂无需要立刻处理的事");
  const schedule = container.querySelectorAll<HTMLButtonElement>(".morning-footer button");
  assert.deepEqual(Array.from(schedule, (button) => button.textContent), [
    "查看完整 Dreaming", "每日 08:30 推送 · 调整",
  ]);
  assert.equal(container.querySelectorAll("button").length, 2);
  act(() => schedule[1].click());
  assert.equal(opened, 1);
});

test("populated briefing sections link to their destinations", (t) => {
  const { container, render } = mount(t);
  const calls: (string | number)[] = [];
  render(createElement(MorningBriefingCard, {
    ...actions,
    briefing: {
      ...empty,
      sections: [
        { kind: "topics", items: [{ topic_id: 1, space_slug: "work", space_label: "工作", title: "发布", summary: "待复核" }] },
        { kind: "echoes", items: [{ id: 7 }] },
        { kind: "proposals", count: 2 },
      ],
    },
    openSpace: (slug) => calls.push(slug),
    openEcho: (id) => calls.push(id),
    openProposals: () => calls.push("proposals"),
  }));
  assert.equal(container.querySelector(".morning-empty"), null);
  assert.match(container.querySelector(".morning-echoes h3")?.textContent ?? "", /回看 Echo.*1 条到期/);
  const buttons = [...container.querySelectorAll<HTMLButtonElement>(".morning-topic, .morning-reminder")];
  assert.deepEqual(buttons.map((button) => button.textContent?.trim()), ["去复盘", "2 条提案待确认", "工作 发布"]);
  act(() => buttons.forEach((button) => button.click()));
  assert.deepEqual(calls, [7, "proposals", "work"]);
});

test("morning proposals show two previews, expand, and share Dreaming resolution actions", async (t) => {
  const { container, render } = mount(t);
  const items = [
    { id: "skill", kind: "skill", title: "核对发布", text: "准备发布时核对变更" },
    { id: "route", kind: "route", text: "将发布记录归入工作空间" },
    { id: "memory", kind: "memory", text: "合并两条重复偏好" },
  ];
  let turns = [{ morning_briefing: { ...empty, sections: [{ kind: "proposals", count: items.length, items }] } }] as Turn[];
  const calls: ProposalResolution[] = [];
  let opened = 0;
  const show = (resolvingProposal: ProposalResolution | null = null) => render(createElement(MorningBriefingCard, {
    ...actions, briefing: turns[0].morning_briefing!, resolvingProposal,
    openProposals: () => { opened++; },
    resolveProposal: async (id, action) => {
      calls.push({ id, action });
      return true;
    },
  }));
  const rows = () => [...container.querySelectorAll(".morning-proposal")];
  show();
  assert.equal(rows().length, 2);
  assert.match(rows()[0].textContent!, /Skill 建议.*核对发布.*准备发布时核对变更/);
  assert.match(rows()[1].textContent!, /归类规则.*将发布记录归入工作空间/);
  const expand = container.querySelector<HTMLButtonElement>(".morning-wiki-toggle")!;
  assert.equal(expand.textContent?.trim(), "展开其余 1 条");
  act(() => expand.click());
  assert.match(rows()[2].textContent!, /记忆合并/);
  act(() => expand.click());
  assert.equal(rows().length, 2);
  act(() => container.querySelector<HTMLButtonElement>(".morning-proposals-open")!.click());
  assert.equal(opened, 1);
  await act(async () => {
    rows()[0].querySelectorAll("button")[1].click();
    rows()[1].querySelectorAll("button")[0].click();
  });
  assert.deepEqual(calls, [{ id: "skill", action: "dismiss" }, { id: "route", action: "accept" }]);
  show(calls[1]);
  assert.equal(container.querySelectorAll(".morning-proposal button:disabled").length, 4);
  assert.equal(rows()[1].querySelector("button")?.textContent?.trim(), "采纳中…");

  const countOnly = { morning_briefing: { ...empty, sections: [{ kind: "proposals", count: 2 }] } } as Turn;
  turns = removeProposalFromBriefings([...turns, countOnly], "route");
  show();
  assert.equal(turns[1], countOnly);
  assert.match(container.querySelector(".morning-proposals h3")!.textContent!, /2 条/);
  assert.match(rows()[1].textContent!, /记忆合并/);
  turns = removeProposalFromBriefings(removeProposalFromBriefings(turns, "skill"), "memory");
  show();
  assert.equal(container.querySelector(".morning-proposals, .morning-reminder"), null);
});

test("overdue todos show their date and a failed save restores the checkbox and count", async (t) => {
  const { container, render } = mount(t);
  let complete!: (result: boolean) => void;
  const ids: number[] = [];
  const items = [
    { id: 42, content: "提交发布说明", done: false, due_at: "2026-12-18 18:00:00" },
    { id: 43, content: "发布", done: false, due_at: "2026-12-19 14:00:00" },
  ];
  const finishTodo = (id: number) => {
    ids.push(id);
    return new Promise<boolean>((resolve) => { complete = resolve; });
  };
  const show = (current = items) => render(createElement(MorningBriefingCard, {
    ...actions,
    briefing: { ...empty, sections: [{ kind: "todos", items: current }] },
    finishTodo,
  }));
  show();
  const times = Array.from(container.querySelectorAll(".morning-todo time"));
  assert.deepEqual(times.map((time) => time.textContent), ["12-18 18:00", "14:00"]);
  assert.equal(times[0].classList.contains("morning-todo-overdue"), true);
  assert.equal(times[1].classList.contains("morning-todo-overdue"), false);

  const input = container.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
  const count = () => container.querySelector(".morning-todo-count")?.textContent?.trim();
  assert.equal(count(), "0 / 2 已完成");
  act(() => input.click());
  assert.deepEqual(ids, [42]);
  assert.equal(input.checked, true);
  assert.equal(input.disabled, true);
  assert.equal(count(), "1 / 2 已完成");
  await act(async () => complete(false));
  assert.equal(input.checked, false);
  assert.equal(input.disabled, false);
  assert.equal(count(), "0 / 2 已完成");
  assert.match(container.querySelector('[role="alert"]')!.textContent!, /请重试/);

  act(() => input.click());
  show([{ ...items[0], done: true }, items[1]]);
  await act(async () => complete(true));
  assert.equal(input.checked, true);
  assert.equal(count(), "1 / 2 已完成");
  assert.equal(container.querySelector('[role="alert"]'), null);
  show();
  assert.equal(input.checked, false);
  assert.equal(count(), "0 / 2 已完成");
});

test("an archived briefing todo is checked, struck through and cannot submit", (t) => {
  const { container, render } = mount(t);
  const css = readFileSync(new URL("../src/components/morning-briefing-card.css", import.meta.url), "utf8");
  assert.match(css, /input:checked \+ span \.morning-todo-content\s*\{[^}]*text-decoration: line-through/);
  let requests = 0;
  render(createElement(MorningBriefingCard, {
    ...actions,
    briefing: {
      ...empty,
      sections: [{ kind: "todos", items: [
        { id: 208, content: "已清理的待办", done: true, archived: true, due_at: "2026-12-18 14:00:00" },
        { id: 209, content: "仍可勾选", done: false, due_at: null },
      ] }],
    },
    finishTodo: async () => { requests++; return true; },
  }));
  const row = container.querySelector<HTMLLabelElement>(".morning-todo-archived")!;
  const input = row.querySelector<HTMLInputElement>("input")!;
  assert.equal(input.checked, true);
  assert.equal(input.disabled, true);
  assert.equal(row.querySelector(".morning-todo-content")?.textContent, "已清理的待办");
  assert.equal(row.querySelector("small")?.textContent, "已归档");
  assert.equal(container.querySelector(".morning-todo-count")?.textContent?.trim(), "0 / 1 已完成");
  act(() => { row.click(); input.click(); });
  assert.equal(requests, 0);
});

test("DreamReportView renders an archived TopicTodoRow even with a stale live state", (t) => {
  const { container, render } = mount(t);
  const css = readFileSync(new URL("../src/styles/space-topics.css", import.meta.url), "utf8");
  assert.match(css, /input:checked \+ span \.topic-todo-content\s*\{[^}]*text-decoration: line-through/);
  let requests = 0;
  render(createElement(DreamReportView, {
    entries: [{
      day: empty.date, memory: "", report: {
        version: 2, day: empty.date, headline: "每日摘要",
        stats: { active_topics: 0, open_todos: 0, proposals: 0, reclassified_turns: 0 },
        todos: [{
          message_id: 208, content: "已清理的待办", status: "done", archived: true,
          created_at: empty.date, space_slug: "daily", space_name: "日常", topic_id: null, topic_title: "",
        }],
        topics: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
      },
    }],
    select: noop, space: "daily", clearSpace: noop, expanded: true, toggleExpanded: noop,
    locate: noop, enter: noop, toggle: async () => { requests++; return true; },
    updateTopic: async () => true, dismissTopicAction: async () => true,
    todoStates: new Map([[208, false]]), resolving: null, resolveProposal: async () => true,
  }));
  const row = container.querySelector<HTMLLabelElement>(".topic-todo")!;
  const input = row.querySelector<HTMLInputElement>("input")!;
  assert.equal(input.checked, true);
  assert.equal(input.disabled, true);
  assert.equal(row.querySelector(".topic-todo-content")?.textContent, "已清理的待办");
  assert.equal(row.querySelector("small")?.textContent, "日常 · 已归档");
  assert.equal(container.querySelector(".topic-metrics")?.textContent, "daily");
  act(() => { row.click(); input.click(); });
  assert.equal(requests, 0);
});

test("time editor submits a changed time and supports one-click creation", async (t) => {
  const { container, render } = mount(t);
  const calls: string[] = [];
  const props = {
    label: "早报时间", action: "保存时间", initialTime: "09:00",
    save: async (at: string) => { calls.push(at); return true; },
  };
  render(createElement(ScheduleTimeEditor, props));
  const input = container.querySelector<HTMLInputElement>("input")!;
  const form = container.querySelector("form")!;
  const submit = () => form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  assert.equal(container.querySelector("button")!.disabled, true);
  act(() => {
    // React tracks assignments through the element setter, just as it does in Chromium.
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!.call(input, "07:35");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
    input.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  assert.equal(container.querySelector("button")!.disabled, false);
  await act(async () => submit());
  assert.deepEqual(calls, ["07:35"]);
  render(createElement(ScheduleTimeEditor, { ...props, creating: true }));
  assert.equal(container.querySelector("button")!.disabled, false);
  await act(async () => submit());
  assert.deepEqual(calls, ["07:35", "09:00"]);
});


test("an SSE message update syncs the same todo across briefing cards", () => {
  const app = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  assert.match(app, /if \(type === "message" && typeof id === "number"\) refreshMessage\(id\)/);
  assert.match(app, /const refreshMessage[\s\S]+?json\("messages\/" \+ id\)[\s\S]+?mergeMessageUpdate\(current, updated/);
  const todo = { id: 42, content: "发布", due_at: null, done: false };
  const card = (id: number, todoId: number): Turn => ({
    id, morning_briefing: { ...empty, sections: [{ kind: "todos", items: [{ ...todo, id: todoId }] }] },
  }) as Turn;
  const original = [card(100, 42), card(101, 42), card(102, 43)];
  // The source message may be filed and therefore absent from the active feed.
  const settled = mergeMessageUpdate(original, { id: 42, task_status: "done" } as Turn);
  const done = (turn: Turn) => {
    const section = turn.morning_briefing?.sections[0];
    assert.equal(section?.kind, "todos");
    return section.items[0].done;
  };
  assert.deepEqual(settled.map(done), [true, true, false]);
  assert.deepEqual(original.map(done), [false, false, false]);
  assert.equal(settled[2], original[2]);
  assert.deepEqual(mergeMessageUpdate(settled, { id: 42, task_status: "todo" } as Turn).map(done),
    [false, false, false]);
  const archived = mergeMessageUpdate(settled, { id: 42, task_status: null } as Turn);
  assert.deepEqual(archived.map(done), [true, true, false]);
  for (const turn of archived.slice(0, 2)) {
    const section = turn.morning_briefing?.sections[0];
    assert.equal(section?.kind, "todos");
    assert.equal(section.items[0].archived, true);
  }
  assert.equal(archived[2], settled[2]);
});

test("a briefing completion refreshes the library without global loading or errors", async () => {
  const app = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  const mutateSource = app.slice(app.indexOf("  async function mutate("), app.indexOf("\n  async function change("));
  const { outputText } = ts.transpileModule(mutateSource, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  });
  // Execute the App handler with controlled request and state dependencies.
  const setup = new Function("mergeMessageUpdate", `
    let refreshes = 0;
    let changing = [];
    let errors = [];
    let todos = [{ id: 42, status: "todo" }];
    const authGeneration = { current: 0 };
    const liveChatRef = { current: {} };
    const setChanging = (value) => changing.push(value);
    const setError = (value) => errors.push(value);
    const setTodos = (update) => todos = update(todos);
    const detailResource = { update: () => {} };
    const setTurns = (update) => update([]);
    const api = async (path, request) => {
      if (path !== "tasks/42" || request.method !== "PATCH") throw new Error("Rejected");
      return { json: async () => ({ id: 42, status: "done", turn: { id: 42, task_status: "done" } }) };
    };
    const refreshLibrary = async () => { refreshes++; throw new Error("Library unavailable"); };
    ${outputText}
    return { mutate, state: () => ({ refreshes, changing, errors, todos }) };
  `);
  const { mutate, state } = setup(mergeMessageUpdate);
  assert.equal(await mutate("tasks/42", { done: true }, "PATCH", true), true);
  assert.equal(await mutate("tasks/404", { done: true }, "PATCH", true), false);
  assert.deepEqual(state(), {
    refreshes: 1, changing: [], errors: [], todos: [{ id: 42, status: "done" }],
  });
});


test("wiki section shows the first two pages and expands or collapses the remaining pages", (t) => {
  const { container, render } = mount(t);
  const items = [1, 2, 3, 4].map((id) => ({
    id, title: `Wiki ${id}`, summary: "摘要", space_slug: "work", space_name: "工作",
    source: "manual", updated_at: empty.date,
  }));
  render(createElement(MorningBriefingCard, {
    ...actions,
    briefing: { ...empty, sections: [{ kind: "wiki", items }] },
  }));
  const toggle = container.querySelector<HTMLButtonElement>(".morning-wiki-toggle")!;
  const list = container.querySelector(".morning-wiki-list")!;
  const titles = () => Array.from(list.querySelectorAll(".morning-wiki-title"), (item) => item.textContent);

  assert.deepEqual(titles(), ["Wiki 1", "Wiki 2"]);
  assert.equal(toggle.querySelector(".morning-wiki-more-desktop")?.textContent, "查看其余 2 篇");
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.equal(toggle.getAttribute("aria-controls"), list.id);
  act(() => toggle.click());
  assert.deepEqual(titles(), ["Wiki 1", "Wiki 2", "Wiki 3", "Wiki 4"]);
  assert.equal(toggle.textContent, "收起");
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  act(() => toggle.click());
  assert.deepEqual(titles(), ["Wiki 1", "Wiki 2"]);
  assert.equal(toggle.querySelector(".morning-wiki-more-desktop")?.textContent, "查看其余 2 篇");
});

test("wiki section renders pages, opens page detail, deletes with two-step confirm, and supports Dreaming curation rollback", async (t) => {
  const { container, render } = mount(t);
  const openedPages: number[] = [];
  const deletedPages: number[] = [];
  const rolledBackShas: string[] = [];

  const briefing: MorningBriefing = {
    date: "2026-12-20",
    sections: [
      {
        kind: "wiki",
        items: [
          {
            id: 11,
            title: "LLM Wiki 准入架构",
            summary: "先判准入、默认拒绝，仅沉淀高信噪比长期知识。",
            space_slug: "work",
            space_name: "工作",
            source: "subtask",
            updated_at: "2026-12-20T01:00:00+08:00",
          },
          {
            id: 12,
            title: "美债收益率框架",
            summary: "实际利率与期限利差拆解方法。",
            space_slug: "stock",
            space_name: "投资",
            source: "manual",
            updated_at: "2026-12-20T00:30:00+08:00",
          },
        ],
        curation: {
          date: "2026-12-20",
          rollback_sha: "abc1234",
          merged_count: 2,
          pruned_count: 3,
          merged: [{ source_title: "旧调研", target_id: 11, target_title: "LLM Wiki 准入架构" }],
          pruned: [{ title: "修按钮样式", reason: "单点 UI 微调" }],
        },
      },
    ],
  };

  render(createElement(MorningBriefingCard, {
    ...actions,
    briefing,
    openWiki: (id: number) => openedPages.push(id),
    deleteWiki: async (id: number) => {
      deletedPages.push(id);
      return true;
    },
    rollbackWiki: async (sha: string) => {
      rolledBackShas.push(sha);
      return true;
    },
  }));

  // Header + pill + curation summary
  assert.match(container.querySelector(".morning-wiki-header h3")!.textContent!, /昨夜 Dreaming\s*更新 2 篇笔记/);
  assert.match(
    container.querySelector(".morning-wiki-curation-text")!.textContent!,
    /昨夜 Dreaming 合并 2 篇 · 清理 3 篇/,
  );

  // Clicking a wiki item opens page detail
  const openButtons = container.querySelectorAll<HTMLButtonElement>(".morning-wiki-open");
  assert.equal(openButtons.length, 2);
  assert.equal(container.querySelector(".morning-wiki-more")?.getAttribute("data-mobile-only"), "true");
  act(() => openButtons[0].click());
  assert.deepEqual(openedPages, [11]);

  // Two-step delete confirmation removes the item smoothly without refreshing the whole page
  const deleteButtons = container.querySelectorAll<HTMLButtonElement>(".morning-wiki-menu");
  assert.equal(deleteButtons.length, 2);
  act(() => deleteButtons[0].click());
  act(() => container.querySelector<HTMLButtonElement>(".morning-wiki-confirm-delete")?.click());
  const confirmDel = container.querySelector<HTMLButtonElement>(".morning-wiki-confirm-delete");
  assert.equal(confirmDel?.textContent, "确认删除");
  await act(async () => { confirmDel!.click(); });
  assert.deepEqual(deletedPages, [11]);
  assert.equal(container.querySelectorAll(".morning-wiki-item").length, 1);
  assert.match(container.querySelector(".morning-wiki-header h3")!.textContent!, /昨夜 Dreaming\s*更新 1 篇笔记/);

  // Two-step rollback confirmation invokes rollbackWiki with rollback_sha
  const rollbackBtn = container.querySelector<HTMLButtonElement>(".morning-wiki-rollback-btn");
  assert.ok(rollbackBtn);
  act(() => rollbackBtn!.click());
  const confirmRb = container.querySelector<HTMLButtonElement>(".morning-wiki-confirm-btn");
  assert.equal(confirmRb?.textContent, "确认撤销");
  await act(async () => { confirmRb!.click(); });
  assert.deepEqual(rolledBackShas, ["abc1234"]);
  assert.equal(container.querySelector(".morning-wiki-done-tag")?.textContent, "已撤销");

  // A cached v2 snapshot can arrive before the deleted page is removed server-side.
  render(createElement(MorningBriefingCard, {...actions, briefing: {...briefing, layout_version: 2}}));
  assert.doesNotMatch(container.textContent!, /LLM Wiki 准入架构/);
  assert.match(container.textContent!, /美债收益率框架/);

});

test("removeWikiFromBriefings and clearWikiCurationFromBriefings sync local turn state cleanly", () => {
  const turns: Turn[] = [
    {
      id: 200,
      morning_briefing: {
        date: "2026-12-20",
        sections: [
          {
            kind: "wiki",
            items: [
              { id: 11, title: "A", summary: "s", space_slug: "work", space_name: "工作" },
              { id: 12, title: "B", summary: "s", space_slug: "work", space_name: "工作" },
            ],
            curation: { merged_count: 1, pruned_count: 0, rollback_sha: "deadbee" },
          },
        ],
      },
    } as Turn,
  ];
  const afterDel1 = removeWikiFromBriefings(turns, 11);
  const sec1 = afterDel1[0].morning_briefing!.sections[0];
  assert.equal(sec1.kind, "wiki");
  assert.deepEqual(sec1.items.map((i) => i.id), [12]);

  const afterDel2 = removeWikiFromBriefings(afterDel1, 12);
  // Still kept because curation exists
  assert.equal(afterDel2[0].morning_briefing!.sections.length, 1);

  const afterRb = clearWikiCurationFromBriefings(afterDel2, "deadbee");
  // Empty wiki section without items or curation is pruned cleanly
  assert.equal(afterRb[0].morning_briefing!.sections.length, 0);
});


test("morning briefing todo list displays concise summary and soft original detail", (t) => {
  const { container, render } = mount(t);
  const briefing: MorningBriefing = {
    date: "2026-12-20",
    sections: [
      {
        kind: "todos",
        items: [
          {
            id: 7,
            content: "麻烦明天上午帮我核对一下季度预算明细并把异常项标红谢谢",
            summary: "核对季度预算明细并标红异常项",
            due_at: "2026-12-20 10:00:00",
            done: false,
          },
        ],
      },
    ],
  };
  render(createElement(MorningBriefingCard, { ...actions, briefing }));
  assert.equal(
    container.querySelector(".morning-todo-content")?.textContent,
    "核对季度预算明细并标红异常项",
  );
  assert.match(
    container.querySelector(".morning-todo-detail")?.textContent || "",
    /季度预算明细/,
  );
});

test("briefing topic controls save once and render the reconciled status", async (t) => {
  const { container, render } = mount(t);
  const calls: unknown[] = [];
  let finish!: (ok: boolean) => void;
  const pending = new Promise<boolean>((resolve) => { finish = resolve; });
  const topic = {
    topic_id: 7, space_slug: "work", space_label: "工作", title: "上线复盘", summary: "已过评审",
    wait_state: "waiting_external" as const, wait_note: "等待供应商", next_actions: ["提醒供应商"],
  };
  const updateTopic = (id: number, patch: object) => {
    calls.push([id, patch]);
    return pending;
  };
  const card = (done = false) => createElement(MorningBriefingCard, {
    ...actions, updateTopic, dismissTopicAction: async () => true,
    briefing: { ...empty, sections: [{ kind: "topics", items: [{ ...topic, done, status: done ? "done" : "active" }] }] },
  });
  render(card());
  assert.match(container.textContent!, /等待外部 · 等待供应商/);
  assert.match(container.textContent!, /提醒供应商/);
  const complete = Array.from(container.querySelectorAll("button")).find((button) => button.textContent?.includes("标记完成"))!;
  act(() => { complete.click(); complete.click(); });
  assert.deepEqual(calls, [[7, { status: "done", status_locked: true }]]);
  assert.equal(complete.disabled, true);
  await act(async () => { finish(true); await pending; });
  render(card(true));
  assert.equal(container.querySelector(".morning-topic-inactive .topic-status")?.textContent, "已完成");
});

test("Dreaming renders structured actions and legacy text, and sends dismiss and pause", async (t) => {
  const { container, render } = mount(t);
  const calls: unknown[] = [];
  const base = {
    space_slug: "work", space_name: "工作", status: "active" as const, summary: "",
    key_conclusions: [], latest_message_id: null, turn_count: 1, subtask_count: 0,
    open_todo_count: 0, last_activity_at: new Date().toISOString(),
  };
  render(createElement(DreamReportView, {
    entries: [{ day: empty.date, memory: "", report: {
      version: 2, day: empty.date, headline: "每日摘要",
      stats: { active_topics: 2, open_todos: 0, proposals: 0, reclassified_turns: 0 },
      topics: [
        { ...base, topic_id: 1, title: "更新接口", wait_state: "waiting_external", wait_note: "等待提交修订",
          last_activity_at: new Date(Date.now() - 6 * 86_400_000).toISOString(),
          next_actions: ["旧兼容值"], next_action_items: [
          { text: "等待复审", evidence_kind: "external_wait", source_message_id: 25 },
        ] },
        { ...base, topic_id: 2, title: "历史主题", next_actions: ["历史待跟进"] },
      ],
      todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    } }],
    select: noop, space: "", clearSpace: noop, expanded: true, toggleExpanded: noop,
    locate: noop, enter: noop, toggle: async () => true, todoStates: new Map(),
    resolving: null, resolveProposal: async () => true,
    updateTopic: async (id, patch) => { calls.push([id, patch]); return true; },
    dismissTopicAction: async (id, text) => { calls.push([id, text]); return true; },
  }));
  assert.doesNotMatch(container.textContent!, /旧兼容值/);
  assert.match(container.textContent!, /等待外部 · 等待提交修订/);
  assert.match(container.textContent!, /历史待跟进/);
  await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="忽略待跟进：等待复审"]')!.click(); });
  const pause = Array.from(container.querySelectorAll(".dream-topic button")).find((button) => button.textContent?.trim() === "暂停") as HTMLButtonElement;
  await act(async () => { pause.click(); });
  assert.deepEqual(calls, [[1, "等待复审"], [1, { status: "paused", status_locked: true }]]);
});

test("App sends immediate Toast undo after the original topic change", async () => {
  const app = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  const source = app.slice(app.indexOf("  function writeTopicChange("), app.indexOf("  const dismissTopicAction:"));
  const { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022 } });
  const setup = new Function("queueTopicChange", "topicStatusLabels", `
    const calls = [];
    const pending = new Map();
    const topicRequests = { current: pending };
    const authGeneration = { current: 0 };
    const panelRef = { current: "" };
    const spaceResource = { update: () => {} };
    const detailResource = { update: () => {} };
    const setTurns = () => {};
    const setTopicDataRevision = () => {};
    const updateTopicsInDreams = () => {};
    const setToast = (toast) => toast?.undo?.();
    const api = async (path, options) => {
      const patch = JSON.parse(options.body);
      calls.push([path, patch]);
      return { json: async () => patch };
    };
    ${outputText}
    return { updateTopic, pending, calls };
  `);
  const { updateTopic, pending, calls } = setup(queueTopicChange, topicStatusLabels);
  assert.equal(await updateTopic(7, { status: "paused", status_locked: true }), true);
  assert.equal(await pending.get(7), true);
  assert.deepEqual(calls, [
    ["topics/7", { status: "paused", status_locked: true }],
    ["topics/7", { status: "active", status_locked: false }],
  ]);
  assert.equal(pending.size, 0);
});

test("the daily spread orders sections independent of API order and anchors the sleep chart to its issue date", t => {
  const { container, render } = mount(t);
  const plugin = {
    plugin_id: "health", section_id: "sleep", title: "健康与运动",
    metrics: [{ label: "昨夜睡眠", value: "7时42分" }, { label: "昨日步数", value: "8,426步" }, { label: "运动时长", value: "36分钟" }],
    sparkline: { label: "近 7 天睡眠", unit: "小时", values: [6.6, 7.3, 6.9, 8.1, 7.4, 7.1, 7.7] },
    detail_view: { view_id: "health" }, ask_prompt: "看看睡眠",
  };
  const detail = t.mock.fn(), ask = t.mock.fn();
  const briefing: MorningBriefing = { date: "2026-12-24", sections: [
    { kind: "topics", items: [{ topic_id: 1, space_slug: "work", space_label: "工作", title: "周报", summary: "" }] },
    { kind: "echoes", items: [{ id: 7, decision_quote: "晨跑一周" }] },
    { kind: "wiki", items: [{ id: 8, title: "日记", space_name: "生活", space_slug: "life" }] },
    { kind: "plugin_sections", items: [plugin] },
  ] };
  render(createElement(MorningBriefingCard, { ...actions, briefing, askPrompt: ask, openPluginDetail: detail }));
  assert.equal(container.querySelector(".morning-columns > div:first-child > :first-child blockquote")?.textContent, "晨跑一周");
  const right = container.querySelector(".morning-columns > div:last-child > .morning-plugin-section")!;
  assert.equal(right.querySelectorAll(".briefing-plugin-metric").length, 3);
  assert.equal(right.querySelectorAll(".briefing-trend circle").length, 7);
  assert.equal(right.querySelector(".briefing-trend-axis")?.textContent, "五六日一二三四");
  assert.match(right.textContent!, /平均 7.3 小时/);
  assert.match(right.querySelector('.briefing-trend path[fill="none"]')!.getAttribute("d")!, /C/);
  assert.ok(right.querySelector(".briefing-trend line[stroke-dasharray]"));
  const buttons = right.querySelectorAll<HTMLButtonElement>(".briefing-plugin-action");
  act(() => buttons.forEach(button => button.click()));
  assert.equal(detail.mock.calls[0].arguments[0], plugin);
  assert.equal(ask.mock.calls[0].arguments[0], "看看睡眠");
});

test("legacy watch digests retain safe links, merged counts and an overnight disclosure", (t) => {
  const { container, render } = mount(t);
  const prompts: string[] = [];
  render(createElement(MorningBriefingCard, {
    ...actions, askWatch: prompt => prompts.push(prompt),
    briefing: { ...empty, sections: [{ kind: "watch_digest", overflow_count: 2, items: [
      { id: 1, source_kind: "custom_watch", title: "新书到馆", occurrence_count: 3, summary: "增加了三本书", url: "https://example.com/books" },
      { id: 2, source_kind: "local_trigger", title: "本机记录", url: "javascript:alert(1)" },
      { id: 3, source_kind: "plugin", title: "其他提醒" },
      { id: 4, source_kind: "custom_watch", title: "第四条" },
    ] }] },
  }));
  const section = container.querySelector(".morning-watch")!;
  assert.match(section.querySelector("h3")?.textContent ?? "", /盯梢与昨夜动态.*2 条新动态/);
  assert.match(section.textContent!, /合并 3 次/);
  assert.match(section.textContent!, /另有 2 条未列出/);
  assert.equal(section.querySelector("details")?.open, false);
  assert.match(section.querySelector("details")?.textContent ?? "", /昨夜后台完成 1 项.*本机记录/);
  assert.equal(section.querySelectorAll("a").length, 1);
  assert.equal(section.querySelector("a")?.href, "https://example.com/books");
  act(() => section.querySelector("button")?.click());
  assert.deepEqual(prompts, ["聊聊早报里的「新书到馆」这条变化。"]);
});

test("Dreaming and the morning card ignore legacy Wiki audit and attention", (t) => {
  const { container, render } = mount(t);
  const audit = { documents: 14, bytes: 1024, oversized: 2, page_limit_bytes: 64 * 1024, cold_candidates: 3, cold_days: 90, archived: 1 };
  const attention = [{ code: "service_log_errors" as const, errors: 4, critical: 1 }];
  render(createElement(MorningBriefingCard, {
    ...actions,
    briefing: { ...empty, sections: [
      { kind: "wiki_audit", audit },
      { kind: "dream_attention", items: attention },
      { kind: "wiki", items: [], curation: { merged_count: 0, pruned_count: 0, archived_count: 1, rollback_sha: "abc1234" } },
    ] },
    rollbackWiki: async () => true,
  }));
  assert.doesNotMatch(container.textContent!, /Wiki 体积审计/);
  assert.match(container.textContent!, /归档 1 篇/);
  assert.doesNotMatch(container.textContent!, /ERROR 4 · CRITICAL 1/);
  assert.match(container.textContent!, /撤销本次整理/);

  const report = {
    version: 2 as const, day: empty.date, headline: "最近有效报告", wiki_audit: audit, attention,
    topics: [], todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 0 },
  };
  const props = {
    select: noop, space: "", clearSpace: noop, expanded: true, toggleExpanded: noop,
    locate: noop, enter: noop, toggle: async () => true, todoStates: new Map(),
    resolveProposal: async () => true, resolving: null, updateTopic: async () => true, dismissTopicAction: async () => true,
  };
  render(createElement(DreamReportView, { ...props, entries: [{ day: empty.date, memory: "", report }] }));
  assert.match(container.textContent!, /最近有效报告/);
  assert.doesNotMatch(container.textContent!, /冷页 3 篇/);
  assert.doesNotMatch(container.textContent!, /ERROR 4 · CRITICAL 1/);
  render(createElement(DreamReportView, { ...props, entries: [{ day: empty.date, memory: "", report: { ...report, attention: [] } }] }));
  assert.doesNotMatch(container.textContent!, /需关注|CRITICAL/);
});


test("new daily layout groups actions and caps combined progress at five, with direct Wiki links", t => {
  const {container, render} = mount(t);
  const visited: number[] = [];
  render(createElement(MorningBriefingCard, {...actions, openWiki: (id: number) => visited.push(id),
    briefing: {...empty, layout_version: 2, sections: [
      {kind: "wiki", items: Array.from({length: 6}, (_,i) => ({id:i+1, title:`Note ${i+1}`, space_slug:"work", space_name:"Work"}))},
      {kind: "todos", items: [{id:12, content:"Review plan", done:false, due_at:null}]},
      {kind: "proposals", count:1, items:[{id:"p", kind:"memory", text:"Merge rules?"}]},
    ]}}));
  const sections = Array.from(container.querySelectorAll(".morning-section"));
  assert.equal(sections.length, 2); // Empty plugin highlights do not occupy a block.
  assert.match(sections[0].textContent!, /今日需要处理.*Merge rules.*Review plan/);
  assert.equal(sections[1].querySelectorAll("li").length, 5);
  act(() => sections[1].querySelector("button")!.click());
  assert.deepEqual(visited, [1]);
  assert.match(container.querySelector("footer")?.textContent ?? "", /Dreaming/);
});

test("compact actions open echoes or ask about untargeted events; all plugin highlights survive", t => {
  const {container, render} = mount(t);
  const echo = t.mock.fn(), open = t.mock.fn(), ask = t.mock.fn();
  const briefing: MorningBriefing = {...empty, layout_version: 2, sections: [
    {kind:"watch_digest", schema_version:2, actionable:[
      {source_kind:"echo", item_kind:"echo", title:"Review choice", target:{kind:"echo",id:7}},
      {source_kind:"decision", item_kind:"decision", title:"New status"},
    ], watches:[], overnight:{completed_count:0,recovered_count:0,dismissed_stale_count:0,items:[],overflow_count:0}, overflow_count:0},
    {kind:"todos", items: Array.from({length:5}, (_,i) => ({id: i+1,content:`todo ${i+1}`,done:false,due_at:null}))},
    {kind:"wiki",items:[],curation:{rollback_sha:"abc1234",merged_count:1,pruned_count:0}},
    {kind:"plugin_sections",items:["First digest","Second digest"].map((title,i) => ({plugin_id:`demo-${i}`,section_id:"daily",title}))},
  ]};
  render(createElement(MorningBriefingCard,{...actions,briefing, openEcho:echo, openBriefingTarget:open, askWatch:ask, rollbackWiki:async()=>true}));
  const buttons = Array.from(container.querySelectorAll<HTMLButtonElement>("button"));
  assert.ok(buttons.every(b => b.type === "button"));
  assert.doesNotMatch(container.textContent!, /另有.*未列出/);
  assert.match(container.textContent!, /First digest.*Second digest/);
  act(() => buttons.find(b => b.textContent === "Review choice")!.click());
  act(() => buttons.find(b => b.textContent === "New status")!.click());
  assert.deepEqual(echo.mock.calls[0].arguments, [7]);
  assert.equal(open.mock.callCount(), 0);
  assert.match(ask.mock.calls[0].arguments[0], /New status/);
});

test("system diagnostics follow app readiness, without requiring a stored agent token", async t => {
  const {container, render} = mount(t);
  const reads: string[] = [], signals: AbortSignal[] = [];
  const read = async (path: string, signal?: AbortSignal) => {
    reads.push(path); signals.push(signal!);
    return {issues:[{code:"free_pages"}], last_deep_check:null};
  };
  function Probe({ready}: {ready:boolean}) {
    const health = useSystemHealth(read, ready, false);
    return createElement("span", null, health?.issues[0]?.code ?? "unavailable");
  }
  render(createElement(Probe,{ready:false}));
  assert.deepEqual(reads, []);
  await act(async () => { render(createElement(Probe,{ready:true})); });
  assert.deepEqual(reads, ["system/health"]);
  assert.equal(container.textContent, "free_pages");
  render(createElement(Probe,{ready:false}));
  assert.ok(signals[0].aborted);
  assert.equal(container.textContent, "unavailable");
});
