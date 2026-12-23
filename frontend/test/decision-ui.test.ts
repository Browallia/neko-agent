import assert from "node:assert/strict";
import test from "node:test";
import type { Turn } from "../src/lib/chat-types";
import { continuationTakeovers, decisionDismissMode, decisionForTurn, dismissDecision, latestPendingDecision } from "../src/lib/decision-ui.ts";

test("the shortcut targets the latest pending main-chat decision and falls back on close", async () => {
  const turns = [
    { id: 1, decision: { status: "pending" } },
    { id: 2, decision: { status: "pending" } },
    { id: 3, filed: true, decision: { status: "pending" } },
  ] as Turn[];
  const latest = latestPendingDecision(turns);
  assert.equal(latest?.id, 2);

  const calls: string[] = [];
  const updated = await dismissDecision(async (path, options) => {
    calls.push(path);
    assert.equal(options?.method, "POST");
    assert.deepEqual(JSON.parse(String(options?.body)), { mode: "cancel" });
    return Response.json({ id: 2, decision: { status: "resolved" } });
  }, latest!.id, "cancel");

  assert.deepEqual(calls, ["messages/2/decision/dismiss"]);
  turns[1] = updated;
  assert.equal(latestPendingDecision(turns)?.id, 1);
  assert.equal(latestPendingDecision(turns.slice(1)), undefined);
});

test("dismiss and cancel options take the lightweight action", () => {
  assert.equal(decisionDismissMode({ label: "完成", action: "dismiss" }), "dismiss");
  for (const label of ["暂不处理", "先收尾", "知道了。", "先保持现状"]) {
    assert.equal(decisionDismissMode({ label }), "dismiss");
  }
  assert.equal(decisionDismissMode({ label: "取消确认" }), "cancel");
  assert.equal(decisionDismissMode({ label: "取消部署并回滚" }), undefined);
  assert.equal(decisionDismissMode({ label: "继续执行" }), undefined);
});

test("business options named 关闭 or 取消 remain selectable", () => {
  assert.equal(decisionDismissMode({ label: "关闭" }), undefined);
  assert.equal(decisionDismissMode({ label: "取消" }), undefined);
  assert.equal(decisionDismissMode({ label: "关闭", action: "cancel" }), "cancel");
});

test("running, failed and stopped continuations preserve interaction with prior callback decisions", () => {
  const old = { id: 1, callback_subtask_id: 81, decision: { status: "pending" } } as Turn;
  for (const [status, completed_at, halt_reason] of [
    ["triggered", null, undefined],
    ["failed", "2026-01-01", undefined],
    ["cancelled", "2026-01-01", undefined],
    ["cancelled", "2026-01-01", "chain_circuit_broken"],
  ] as const) {
    const current = {
      id: 2, reply: "续跑状态信息",
      continuation_meta: { status, completed_at, halt_reason, hop_count: 1, subtasks: [{ id: 81 }] },
    } as Turn;
    const turns = [old, current];
    assert.equal(decisionForTurn(old, continuationTakeovers(turns)), old.decision);
    assert.equal(latestPendingDecision(turns), old);
  }
});

test("breaker takeover affects only older linked pending callbacks and preserves persisted resolutions", () => {
  const pending = { status: "pending" } as Turn["decision"];
  const callback = { id: 2, callback_subtask_id: 81, decision: pending } as Turn;
  const completed = {
    id: 3, continuation_meta: { status: "triggered", completed_at: "2026-01-01", hop_count: 1, subtasks: [{ id: 81 }] },
  } as Turn;
  const breaker = {
    id: 4,
    decision: {
      status: "resolved", resolution: { mode: "dismiss", answers: [] },
      circuit_break: { plan_id: 6, root_message_id: 1, blocker_kind: null, streak: 2 },
    },
    continuation_meta: {
      status: "failed", completed_at: "2026-01-01", hop_count: 1,
      halt_reason: "zero_progress_circuit_break", subtasks: [{ id: 81 }],
    },
  } as Turn;
  const takeovers = continuationTakeovers([breaker, completed]);
  const closed = decisionForTurn(callback, takeovers);
  assert.equal(closed?.status, "resolved");
  assert.deepEqual(closed?.resolution, {
    mode: "dismiss", answers: [], summary: "已收束至熔断确认卡", reply_message_id: 4,
  });
  assert.equal(decisionForTurn({ ...callback, callback_subtask_id: 82 }, takeovers), pending);
  assert.equal(decisionForTurn({ ...callback, id: 5 }, takeovers), pending);
  const persisted = { ...closed!, resolution: { ...closed!.resolution!, resolved_at: "2026-01-01" } };
  assert.equal(decisionForTurn({ ...callback, decision: persisted }, takeovers), persisted);
});
