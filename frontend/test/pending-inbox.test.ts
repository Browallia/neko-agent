import assert from "node:assert/strict";
import test from "node:test";
import { mergeMessageUpdate } from "../src/lib/message-update.ts";
import { COLLAPSE_MS, RECEIPT_MS, canCollapseReceipt, receiptText, sortInbox, type PendingItem } from "../src/lib/pending-inbox.ts";
import type { Turn } from "../src/lib/chat-types.ts";

test("live plugin cards enter the message feed and stale SSE updates cannot reopen them", () => {
  const incoming = { id: 42, system_record: true, decision: {
    status: "pending", state_version: 1, attention_source: { plugin_id: "calendar" },
  } } as Turn;
  assert.deepEqual(mergeMessageUpdate([{ id: 7 } as Turn], incoming), [{ id: 7 }, incoming]);
  const resolved = { ...incoming, decision: { ...incoming.decision!, status: "resolved", state_version: 2 } } as const;
  assert.equal(mergeMessageUpdate([resolved], incoming)[0].decision, resolved.decision);
});

test("receipts label remote confirmations and reserve time before collapse", () => {
  const receipt = { item_uid: "approval:123", state_version: 2, status: "approved", client_id: "desktop" };
  assert.equal(receiptText(receipt, "mobile"), "已在另一设备确认");
  assert.equal(receiptText(receipt, "desktop"), "已确认");
  assert.equal(receiptText({ ...receipt, status: "expired" }, "mobile"), "已超时");
  assert.equal(RECEIPT_MS, 1500);
  assert.equal(COLLAPSE_MS, 200);
  assert.equal(canCollapseReceipt(false, false, false), false);
  assert.equal(canCollapseReceipt(true, true, false), false);
  assert.equal(canCollapseReceipt(true, false, true), false);
  assert.equal(canCollapseReceipt(true, false, false), true);
});


test("preference confirmations sort before ordinary choices even when older", () => {
  const decision = (id: number, preference_confirm?: boolean): PendingItem => ({
    kind: "decision", item_uid: `decision:${id}`, message_id: id, state_version: 1,
    created_at: "2026-01-01T00:00:00Z",
    decision: { title: "Confirm", status: "pending", questions: [], preference_confirm },
  });
  const pending = [decision(42), decision(41, true)];
  assert.deepEqual(sortInbox(pending).map(item => item.message_id), [41, 42]);
  assert.deepEqual(pending.map(item => item.message_id), [42, 41]);
});
