import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { Window } from "happy-dom";
import {
  buildResolvePayload,
  categoryLabel,
  formatApprovalReceipt,
  formatCountdown,
  remainingSeconds,
  upsertApproval,
  type ApprovalItem,
} from "../src/lib/approval-types.ts";

function makeItem(overrides: Partial<ApprovalItem> = {}): ApprovalItem {
  return {
    id: "app-1",
    scope_type: "main_chat",
    message_id: 42,
    subtask_id: null,
    adapter: "local",
    risk_level: "L2",
    category: "destructive_delete",
    tool_name: "run_command",
    action_summary: "递归强制删除非缓存路径：./important_dir",
    command_preview: "rm -rf ./important_dir",
    impact_scope: { paths: ["/workspace/important_dir"], reversible: false, adapter: "local" },
    rule_id: "l2.rm_recursive",
    fingerprint: "abc123",
    session_key: "main",
    suggested_rule: null,
    status: "pending",
    decision_scope: null,
    decision_reason: null,
    created_at: "2026-12-17T02:00:00+08:00",
    expires_at: "2026-12-17T02:05:00+08:00",
    ...overrides,
  };
}

test("categoryLabel maps known categories to human-readable Chinese", () => {
  assert.equal(categoryLabel("destructive_delete"), "毁灭性删除");
  assert.equal(categoryLabel("prod_deploy"), "强推 / 发布");
  assert.equal(categoryLabel("credential"), "敏感凭证");
  assert.equal(categoryLabel("space_delete"), "删除空间");
  assert.equal(categoryLabel("unknown_cat"), "unknown_cat");
});

test("countdown formats remaining mm:ss and expires cleanly", () => {
  const base = Date.parse("2026-12-17T02:00:00+08:00");
  const exp = "2026-12-17T02:05:00+08:00";
  assert.equal(remainingSeconds(exp, base), 300);
  assert.equal(formatCountdown(exp, base), "05:00");
  assert.equal(formatCountdown(exp, base + 295_000), "00:05");
  assert.equal(formatCountdown(exp, base + 305_000), "已超时");
});

test("formatApprovalReceipt renders single-line receipts for all terminal states", () => {
  const once = formatApprovalReceipt(
    makeItem({ status: "approved", decision_scope: "once" }),
  );
  assert.equal(once.icon, "approved");
  assert.equal(once.label, "已批准一次");

  const session = formatApprovalReceipt(
    makeItem({ status: "approved", decision_scope: "session" }),
  );
  assert.equal(session.label, "本会话放行");

  const rule = formatApprovalReceipt(
    makeItem({ status: "approved", decision_scope: "rule" }),
  );
  assert.equal(rule.label, "已记住规则");

  const denied = formatApprovalReceipt(
    makeItem({ status: "denied", decision_scope: "deny", decision_reason: "改用 dry-run" }),
  );
  assert.equal(denied.icon, "denied");
  assert.match(denied.detail, /原因：改用 dry-run/);

  const expired = formatApprovalReceipt(makeItem({ status: "expired" }));
  assert.equal(expired.icon, "expired");
  assert.equal(expired.label, "已超时自动拒绝");

  const cancelled = formatApprovalReceipt(makeItem({ status: "cancelled" }));
  assert.equal(cancelled.icon, "cancelled");
  assert.equal(cancelled.label, "已取消");
});

test("upsertApproval merges updates in place and buildResolvePayload trims reason", () => {
  const a1 = makeItem({ id: "a1", status: "pending" });
  const a2 = makeItem({ id: "a2", status: "pending", subtask_id: 7, scope_type: "subtask" });
  let list = upsertApproval([], a1);
  list = upsertApproval(list, a2);
  assert.deepEqual(list.map((x) => x.id), ["a2", "a1"]);

  list = upsertApproval(list, { ...a1, status: "approved", decision_scope: "once" });
  assert.equal(list.length, 2);
  assert.equal(list.find((x) => x.id === "a1")?.status, "approved");

  assert.deepEqual(buildResolvePayload("deny", "  先别删  "), {
    decision: "deny",
    reason: "先别删",
  });
});

test("only the app toast receives fixed positioning, with approval receipts in the message", async () => {
  const source = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  const css = readFileSync(new URL("../src/styles/style.css", import.meta.url), "utf8");
  const approvalCss = readFileSync(new URL("../src/components/approval-card.css", import.meta.url), "utf8");
  assert.doesNotMatch(css, /\[role\s*=\s*["']?status["']?\s*\]/);
  assert.match(source, /className="app-toast" role="status" aria-live="polite"/);

  const win = new Window({ settings: { disableCSSFileLoading: true } });
  try {
    win.document.head.innerHTML = `<style>${css}${approvalCss}</style>`;
    win.document.body.innerHTML = `
      <article>
        <div class="ac-receipt approved" role="status">已批准一次</div>
        <div class="ac-receipt approved" role="status">本会话放行</div>
        <div class="ac-receipt approved" role="status">已记住规则</div>
      </article>
      <div class="wiki-graph-empty" role="status">没有结果</div>
      <div class="app-toast" role="status">已保存</div>
    `;
    const toasts = [...win.document.querySelectorAll('[role="status"]')].filter(
      (node) => win.getComputedStyle(node).position === "fixed",
    );
    assert.deepEqual(toasts.map((node) => node.className), ["app-toast"]);
    const receipts = [...win.document.querySelectorAll('article [role="status"]')];
    assert.equal(receipts.length, 3);
    assert.ok(receipts.every((node) => win.getComputedStyle(node).display === "flex"));
  } finally {
    await win.happyDOM.close();
  }
});
