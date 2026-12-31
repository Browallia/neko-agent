import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, test } from "vitest";
import { ContinuationSources, ScheduledContinuation } from "../../src/chat/ContinuationSources";
import { setLanguages } from "../../src/i18n/index.ts";
import { DecisionList, useDecisionList } from "../../src/chat/DecisionList";
import { PlanChain, aggregatePlans, drawerDeliveries, livePipelineCards, livePipelines } from "../../src/chat/PlanChain";
import { OpenTask, PreviousConclusion } from "../../src/components/task-lineage";
import type { Subtask } from "../../src/components/subtasks";
import type { Turn } from "../../src/lib/chat-types";

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

test("double clicks are idempotent; a shared repo allows submission but a shared plan waits", () => {
  const turns = [
    { resource_key: "repo:a:main", plan_id: 1 },
    { resource_key: "repo:a:main", plan_id: 2 },
    { resource_key: "repo:b:main", plan_id: 1 },
  ].map((scope, id) => ({ id, decision: { status: "pending", ...scope }} as Turn));
  const accepted: number[] = [];
  function Cards() {
    const actions = useDecisionList();
    return turns.map(turn => <DecisionList key={turn.id} id={turn.id} card={turn.decision!} turns={turns} states={actions.states}>
      {busy => <button disabled={busy} onClick={() => { if (actions.start(turn.id)) accepted.push(turn.id); }} />}
    </DecisionList>);
  }
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => root.render(<Cards />));
  const [first, sameRepo, samePlan] = container.querySelectorAll("button");
  act(() => { first.click(); first.click(); });
  expect(samePlan.disabled).toBe(true);
  expect(sameRepo.disabled).toBe(false);
  act(() => sameRepo.click());
  expect(accepted).toEqual([0, 1]);
  act(() => root.unmount());
});

test("one chain summary retains pending gates and hides historical callbacks", () => {
  const turn = { id: 3, continuation_meta: { plan_id: 5, completed_at: "now", subtasks: [{id: 1}] }} as Turn;
  const old = { id: 1, callback_subtask_id: 1 } as Turn;
  const gate = { ...old, id: 2, decision: { status: "pending" } } as Turn;
  expect(aggregatePlans([old,gate,turn]).visible).toEqual([gate,turn]);
  const container = document.createElement("div");
  const root = createRoot(container);
  const opened: number[] = [];
  act(() => root.render(<OpenTask.Provider value={id => opened.push(id)}>
    <ContinuationSources tasks={turn.continuation_meta!.subtasks} />
  </OpenTask.Provider>));
  expect(container.querySelector("details, .callback-delivery")).toBeNull();
  expect(container.textContent).toBe("汇总自 #1");
  act(() => container.querySelector("button")!.click());
  expect(opened).toEqual([1]);
  act(() => root.unmount());
});

test("relay groups plan hops once, keeps role sessions separate and drafts actions", () => {
  const tasks = [1, 2, 3, 4].map(id => ({
    id, status: "done", task_mode: id % 2 ? "execute" : "review", target_provider: "provider",
    target_model: id % 2 ? "model-a" : "model-b", resumed_from_subtask_id: id > 2 ? id - 2 : null,
    handoff: `delivery-${id}`,
  }));
  const turns = [0, 1].map(i => ({ id: i + 5, continuation_meta: {
    plan_id: i + 1, root_plan_id: 1, completed_at: "now", subtasks: tasks.slice(i * 2, i * 2 + 2).reverse(),
  } } as Turn));
  const { timelines } = aggregatePlans(turns);
  expect([...timelines.keys()]).toEqual([6]);
  const drafts: string[] = [];
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => root.render(<PlanChain nodes={timelines.get(6)} onDraft={text => drafts.push(text)}>
    details
  </PlanChain>));
  const items = [...container.querySelectorAll("li")].map(li => li.textContent);
  expect(items).toHaveLength(4);
  expect(items[0]).toContain("model-a");
  expect(items[1]).toContain("评审");
  expect(items[1]).toContain("独立会话");
  expect(items[2]).toContain("续接自 #1");
  expect(items[3]).toContain("续接自 #2");
  expect(items[3]).toContain("delivery-4");
  act(() => container.querySelectorAll("button").forEach(button => button.click()));
  expect(drafts[0]).toContain("#3");
  expect(drafts[1]).toContain("#4");
  expect(drafts[1]).toContain("新开独立会话");
  expect(drafts[1]).not.toMatch(/fresh_session|task_mode|工作树/);
  act(() => root.unmount());
});


test("fan-in joins plan and callback timelines without duplicating the outer delivery", () => {
  const first = { id: 1, continuation_meta: { plan_id: 9, subtasks: [{ id: 3 }] } } as Turn;
  const second = { id: 2, callback_subtask_id: 4, pipeline_nodes: { 1: { id: 1 }, 4: { id: 4 } } } as Turn;
  const last = { id: 3, callback_subtask_id: 5, pipeline_nodes: {
    3: { id: 3 }, 4: { id: 4 }, 5: { id: 5 },
  } } as Turn;
  const { timelines } = aggregatePlans([first, second, last]);
  expect([...timelines.keys()]).toEqual([3]);
  expect(timelines.get(3)!.map(node => node.id)).toEqual([1, 3, 4, 5]);
  expect(drawerDeliveries(last, timelines.get(3)).map(node => node.id)).toEqual([1, 3, 4]);
});


test("live pipelines mount once at their anchor without moving independent tasks", () => {
  const first = { id: 1, message_id: 41, pipeline_key: "shared", status: "done" } as Subtask;
  const next = { id: 2, message_id: 42, pipeline_key: "shared", status: "running", dependency_mode: "pipeline" } as Subtask;
  const independent = { id: 3, message_id: 41, status: "running" } as Subtask;
  const cards = livePipelineCards([first, next, independent]);
  expect(cards(41, [first, independent])).toEqual([independent]);
  expect(cards(42, [next]).map(task => task.id).sort()).toEqual([1, 2]);
});

test("live stages distinguish requested and confirmed sessions and open the previous task", () => {
  const tasks = [3, 1, 2].map(id => ({ id, message_id: 42, pipeline_key: "chain:42", dependency_mode: "pipeline",
    title: `stage ${id}`, task_mode: "execute", status: id === 1 ? "done" : id === 2 ? "running" : "queued",
    resumed_from_subtask_id: id === 2 ? 1 : null, resume_from_subtask_id: id === 3 ? 2 : null,
  } as Subtask));
  const [group] = livePipelines(tasks).get(42)!;
  expect(group.map(t => t.id)).toEqual([1, 2, 3]);
  const host = document.createElement("div");
  const root = createRoot(host);
  const opened: number[] = [];
  act(() => root.render(<OpenTask.Provider value={id => opened.push(id)}>
    <PlanChain nodes={group} />
    <PreviousConclusion task={{ ...group[1], resumed_from_summary: {
      id: 1, title: "初版结论", summary: "细节", status: "done", finished_at: null,
    } }} />
  </OpenTask.Provider>));
  expect(host.querySelectorAll(".resume-link")).toHaveLength(1);
  expect(host.querySelector(".relay-flow")!.textContent).toMatch(/阶段 2\/3.*进行中.*续接自 #1.*排队中/);
  const previous = host.querySelector<HTMLDetailsElement>(".previous-conclusion")!;
  expect(previous.open).toBe(false);
  expect(previous.querySelector("summary")!.textContent).toContain("初版结论");
  act(() => { host.querySelector<HTMLButtonElement>(".resume-link")!.click(); previous.querySelector("summary")!.click(); });
  expect(previous.open).toBe(true);
  expect(previous.querySelector("p")!.textContent).toBe("细节");
  act(() => previous.querySelector("button")!.click());
  expect(opened).toEqual([1, 1]);
  act(() => root.unmount());
});

test("scheduled plan header reflects server status and source links are localized", async () => {
  const host = document.createElement("div");
  const root = createRoot(host);
  for (const [status, completed_at, label] of [
    ["pending", null, "等待触发"], ["triggered", null, "计划执行中"],
    ["triggered", "now", "已完成"], ["completed", null, "已完成"],
    ["cancelled", null, "已停止"], ["failed", "now", "未完成"],
  ] as const) {
    act(() => root.render(<ScheduledContinuation plan={{ plan_id: 113, status, completed_at }} />));
    expect(host.textContent).toBe(`自动续跑计划 #113 · ${label}`);
  }
  try {
    await setLanguages({ ui_locale: "en", reply_language: "en" }, false);
    act(() => root.render(<ContinuationSources tasks={[1000, 1001, 1000].map(id => ({
      id, title: "Example", status: "done", callback_status: "done",
    }))} />));
    expect(host.textContent).toBe("Summarized from #1000, #1001");
  } finally {
    await setLanguages({ ui_locale: "zh-CN", reply_language: "zh-CN" }, false);
    act(() => root.unmount());
  }
});
