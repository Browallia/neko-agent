import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, test } from "vitest";
import { DecisionList, useDecisionList } from "../../src/chat/DecisionList";
import { PlanChain, aggregatePlans } from "../../src/chat/PlanChain";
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
