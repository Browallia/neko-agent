import assert from "node:assert/strict";
import test from "node:test";
import type { Turn } from "../src/lib/chat-types";
import { decisionDismissMode, dismissDecision, latestPendingDecision } from "../src/lib/decision-ui.ts";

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
