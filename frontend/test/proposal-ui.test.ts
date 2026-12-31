import assert from "node:assert/strict";
import test from "node:test";
import { conflicts, guardKey, guardFor, submissionFor } from "../src/lib/proposal-ui.ts";
import { reconcile, upsertChatTurn } from "../src/chat/ChatStore.ts";
import type { Turn } from "../src/lib/chat-types";

const turn = { id: 4, steer_status: "done", decision: { state_version: 2, status: "resolved" } } as Turn;
test("late POST, snapshot and SSE cannot reopen a settled card", () => {
  const stale = { ...turn, decision: { state_version: 1, status: "pending" }} as Turn;
  assert.equal(upsertChatTurn([turn], stale)[0].decision?.state_version, 2);
  const result = reconcile({ messages: [stale] }, [{ type: "chat_started", id: 4 }]);
  assert.equal(result.cursor.id, undefined);
  assert.equal(result.apply([turn])[0].decision?.state_version, 2);
});
test("shared inbox identity, independent submission phases and resource scope", () => {
  const item = { item_uid: "decision:4:a", state_version: 2 };
  assert.equal(guardFor(item, "key").expected_version, 2);
  assert.notEqual(guardKey(item, 1), guardKey({...item, state_version: 3}, 1));
  const a = { ...turn.decision!, status: "pending" as const, resource_key: "repo:a:main" };
  assert.ok(!conflicts(a, {...a}));
  assert.ok(!conflicts(a, {...a, resource_key: "repo:b:main"}));
  assert.ok(conflicts({...a, plan_id: "1"}, {...a, plan_id: 1, resource_key: "repo:b:main"}));
  const deploy = { ...a, resource_key: "deploy:example" };
  assert.ok(conflicts(deploy, {...deploy}));
  assert.equal(submissionFor(a, {phase: "accepting"}).phase, "accepting");
  assert.equal(submissionFor(a, undefined).phase, "idle");
});
