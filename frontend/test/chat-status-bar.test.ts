import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import { todoDisplayDetail, todoDisplaySummary, todoShortDueLabel } from "../src/lib/todo-display.ts";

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
    if (specifier.startsWith(".") && specifier.endsWith(".css")) {
      return { url: new URL(specifier, context.parentURL).href, shortCircuit: true };
    }
    if (specifier.startsWith(".") && !specifier.endsWith(".ts") && !specifier.endsWith(".tsx")) {
      for (const extension of [".tsx", ".ts"]) {
        const candidate = new URL(specifier + extension, context.parentURL);
        if (existsSync(candidate)) return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (url.endsWith(".tsx")) {
      const source = ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ESNext },
        fileName: url,
      }).outputText;
      return { format: "module", source, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const { ChatStatusBar } = await import("../src/components/chat-status-bar.tsx");

const { BriefingTopButton } = await import("../src/components/briefing-top-button.tsx");

function mount(t: test.TestContext) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return {
    container,
    render(element: ReturnType<typeof createElement>) {
      act(() => root.render(element));
    },
  };
}

test.after(() => loader.deregister());

test("todo display helpers prefer explicit summary, clean conversational fillers, and expose detail when condensed", () => {
  assert.equal(
    todoDisplaySummary({
      content: "明天记得帮我把苹果健康同步方案拍板一下谢谢",
      summary: "拍板苹果健康同步方案",
    }),
    "拍板苹果健康同步方案",
  );
  assert.equal(
    todoDisplaySummary({
      content: "提醒我明天下午三点帮我取顺丰快递谢谢！",
      summary: null,
    }),
    "明天下午三点帮我取顺丰快递",
  );
  assert.equal(
    todoDisplayDetail({
      content: "提醒我明天下午三点去前台取顺丰快递并核对清单，顺便签收",
      summary: "取顺丰快递并核对清单",
    }),
    "提醒我明天下午三点去前台取顺丰快递并核对清单，顺便签收",
  );
  assert.equal(
    todoDisplayDetail({ content: "买牛奶", summary: "买牛奶" }),
    null,
  );
  assert.deepEqual(todoShortDueLabel("2026-12-20T14:30:00", "2026-12-20"), {
    label: "今天 14:30",
    overdue: false,
  });
  assert.deepEqual(todoShortDueLabel("2026-12-19T10:00:00", "2026-12-20"), {
    label: "12-19 10:00",
    overdue: true,
  });
});

test("ChatStatusBar hides when there are no open todos", (t) => {
  const { container, render } = mount(t);
  render(createElement(ChatStatusBar, {
    todos: [],
    spaceNames: { daily: "日常" },
    todayIso: "2026-12-20",
    onCompleteTodo: async () => true,
  }));
  assert.equal(container.innerHTML, "");
});

test("ChatStatusBar renders summaries and completes or locates todos from the popover", async (t) => {
  const { container, render } = mount(t);
  let todos = [
    {
      id: 101,
      content: "麻烦帮我整理下周团队周报并同步给老板，顺便把风险项标出来谢谢",
      summary: "整理下周团队周报并标注风险",
      domain: "work",
      status: "todo" as const,
      due_at: "2026-12-20T17:00:00",
    },
    {
      id: 102,
      content: "取快递",
      summary: "去菜鸟驿站取快递",
      domain: "daily",
      status: "todo" as const,
      due_at: null,
    },
  ];
  const completedIds: number[] = [];
  let locatedId: number | null = null;

  function renderBar() {
    render(createElement(ChatStatusBar, {
      todos,
      spaceNames: { work: "工作", daily: "日常" },
      todayIso: "2026-12-20",
      onCompleteTodo: async (id: number) => {
        completedIds.push(id);
        todos = todos.map((item) => item.id === id ? { ...item, status: "done" as const } : item);
        renderBar();
        return true;
      },
      onLocateTodo: (id: number) => { locatedId = id; },
    }));
  }

  renderBar();

  const todoBtn = container.querySelector<HTMLButtonElement>(".chat-status-todo-btn");
  assert.ok(todoBtn);
  assert.match(todoBtn.textContent!, /2 项待办/);
  assert.match(todoBtn.textContent!, /下一项：整理下周团队周报并标注风险/);

  // Expand popover and inspect summaries + space tags + due label
  act(() => todoBtn.click());
  const popover = container.querySelector("#chat-status-todo-popover");
  assert.ok(popover);
  assert.equal(popover.querySelectorAll(".chat-status-todo-item").length, 2);
  assert.match(popover.textContent!, /工作/);
  assert.match(popover.textContent!, /今天 17:00/);

  // Complete first todo directly from popover
  const checkboxes = popover.querySelectorAll<HTMLButtonElement>(".chat-status-todo-checkbox");
  assert.equal(checkboxes.length, 2);
  await act(async () => { checkboxes[0].click(); });
  assert.deepEqual(completedIds, [101]);

  // Top bar count & next summary refresh immediately
  assert.match(container.querySelector(".chat-status-todo-btn")!.textContent!, /1 项待办/);
  assert.match(container.querySelector(".chat-status-todo-btn")!.textContent!, /下一项：去菜鸟驿站取快递/);

  // Locate original message from popover closes popover and calls onLocateTodo
  const locateBtn = container.querySelector<HTMLButtonElement>(".chat-status-locate-btn");
  assert.ok(locateBtn);
  act(() => locateBtn.click());
  assert.equal(locatedId, 102);
  assert.equal(container.querySelector("#chat-status-todo-popover"), null);

  act(() => todoBtn.click());
  await act(async () => {
    container.querySelector<HTMLButtonElement>(".chat-status-todo-checkbox")!.click();
  });
  assert.deepEqual(completedIds, [101, 102]);
  assert.equal(container.innerHTML, "");
});

test("BriefingTopButton distinguishes today, history, and a schedule without a report", (t) => {
  t.after(() => localStorage.clear());
  const { container, render } = mount(t);
  const jumps: number[] = [];
  let openedSettings = 0;
  function show(briefing: Parameters<typeof BriefingTopButton>[0]["briefing"]) {
    render(createElement(BriefingTopButton, {
      briefing,
      onJump: (id: number) => jumps.push(id),
      onOpenSettings: () => { openedSettings++; },
    }));
    return container.querySelector<HTMLButtonElement>(".briefing-trigger");
  }

  assert.equal(show(null), null);
  const scheduled = show({ turnId: null, isToday: false, hasAttention: false, date: null })!;
  assert.match(scheduled.title, /定时设置/);
  act(() => scheduled.click());
  assert.equal(openedSettings, 1);

  const historical = show({ turnId: 87, isToday: false, hasAttention: false, date: "2026-12-19" })!;
  assert.equal(historical.textContent, "早报");
  assert.match(historical.title, /2026-12-19/);
  assert.equal(historical.querySelector(".briefing-dot"), null);
  act(() => historical.click());

  const today = show({ turnId: 88, isToday: true, hasAttention: true, date: "2026-12-20" })!;
  assert.equal(today.textContent, "今日早报");
  assert.ok(today.classList.contains("is-today"));
  assert.equal(today.querySelector(".briefing-dot"), null);
  assert.match(today.getAttribute("aria-label")!, /待处理提案/);
  act(() => today.click());
  assert.deepEqual(jumps, [87, 88]);
});

test("clicking the briefing shortcut clears the accessible attention hint and remembers the issue across mounts", (t) => {
  t.after(() => localStorage.clear());
  const { container, render } = mount(t);
  const briefing = { turnId: 88, isToday: true, hasAttention: true, date: "2026-12-20" };
  const jumps: number[] = [];
  function show(issue = briefing, key = "before-reload") {
    render(createElement(BriefingTopButton, {
      key,
      briefing: issue,
      onJump: (id: number) => jumps.push(id),
      onOpenSettings: () => assert.fail("the shortcut should jump to the briefing"),
    }));
    return container.querySelector<HTMLButtonElement>(".briefing-trigger")!;
  }
  const attention = () => container.querySelector(".briefing-trigger")?.getAttribute("aria-label")?.includes("待处理提案");

  const button = show();
  assert.ok(attention());
  act(() => button.click());
  assert.equal(attention(), false);
  assert.equal(button.getAttribute("aria-label"), "定位到今日早报");
  assert.deepEqual(jumps, [88]);

  show(briefing, "after-reload");
  assert.equal(attention(), false);
  const nextButton = show({ ...briefing, turnId: 89 }, "after-reload");
  assert.ok(attention());
  act(() => nextButton.click());
  assert.equal(attention(), false);
  assert.deepEqual(jumps, [88, 89]);
  show({ ...briefing, turnId: 89, date: "2026-12-21" }, "after-reload");
  assert.ok(attention());
});
