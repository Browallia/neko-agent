import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, test } from "vitest";
import { DecisionList, useDecisionList } from "../../src/chat/DecisionList";
import { PlanChain, aggregatePlans, drawerDeliveries } from "../../src/chat/PlanChain";
import type { Turn } from "../../src/lib/chat-types";

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

test("double clicks are idempotent; same resource waits but another card remains usable", () => {
  const turns = ["a", "a", "b"].map((key, id) => ({ id, decision: {
    status: "pending", resource_key: `repo:${key}:main`,
  }} as Turn));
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
  const [first, same, other] = container.querySelectorAll("button");
  act(() => { first.click(); first.click(); });
  expect(same.disabled).toBe(true);
  expect(other.disabled).toBe(false);
  act(() => other.click());
  expect(accepted).toEqual([0, 2]);
  act(() => root.unmount());
});

test("one chain summary retains pending gates and hides historical callbacks", () => {
  const turn = { id: 3, continuation_meta: { plan_id: 5, completed_at: "now", subtasks: [{id: 1}] }} as Turn;
  const old = { id: 1, callback_subtask_id: 1 } as Turn;
  const gate = { ...old, id: 2, decision: { status: "pending" } } as Turn;
  expect(aggregatePlans([old,gate,turn]).visible).toEqual([gate,turn]);
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => root.render(<PlanChain turn={turn}>details</PlanChain>));
  expect(container.querySelectorAll("summary")).toHaveLength(1);
  expect(container.querySelector("details")!.open).toBe(false);
  act(() => root.unmount());
});

test("relay groups plan hops once, keeps role sessions separate and drafts actions", () => {
  const tasks = [1, 2, 3, 4].map(id => ({
    id, status: "done", task_mode: id % 2 ? "execute" : "review", target_provider: "provider",
    target_model: id % 2 ? "model-a" : "model-b", resume_from_subtask_id: id > 2 ? id - 2 : null,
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
  act(() => root.render(<PlanChain turn={turns[1]} nodes={timelines.get(6)} onDraft={text => drafts.push(text)}>
    details
  </PlanChain>));
  const items = [...container.querySelectorAll("li")].map(li => li.textContent);
  expect(items).toHaveLength(4);
  expect(items[0]).toContain("model-a");
  expect(items[1]).toContain("评审");
  expect(items[1]).toContain("独立会话");
  expect(items[2]).toContain("续接 #1");
  expect(items[3]).toContain("续接 #2");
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
