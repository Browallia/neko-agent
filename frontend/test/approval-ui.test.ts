import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import { inboxTone } from "../src/lib/pending-inbox.ts";
import {
  approvalSource,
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
  assert.equal(categoryLabel("unknown_cat"), "需要确认");
  assert.equal(categoryLabel("safe"), "需要确认");
  assert.equal(categoryLabel("tool_action"), "调用工具");
});

test("project approvals retain their source and only elevated risks trigger a warning", () => {
  const approval = makeItem({ adapter: "project", scope_type: "subtask", risk_level: "L1",
    session_key: "lead:demo/p", impact_scope: { session_title: "项目甲" } });
  assert.equal(approvalSource(approval), "项目会话 · 项目甲");
  assert.equal(approvalSource({ ...approval, impact_scope: null }), "项目会话");
  assert.equal(approvalSource(makeItem()), "主会话");
  assert.equal(approvalSource(makeItem({ scope_type: "subtask", subtask_id: 51 })), "子任务 #51");
  const item = { kind: "approval", approval, item_uid: "a", state_version: 1, created_at: "" } as const;
  assert.equal(inboxTone([item]), "ordinary");
  assert.equal(inboxTone([item, { ...item, approval: makeItem() }]), "warning");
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

test("ApprovalCard shows the permanent rule scope before approval and while saving", async (t) => {
  const win = new Window({ settings: { disableCSSFileLoading: true } });
  Object.assign(globalThis, { window: win, document: win.document, IS_REACT_ACT_ENVIRONMENT: true });
  const { createRoot } = await import("react-dom/client");
  const loader = registerHooks({
    resolve(specifier, context, nextResolve) {
      return nextResolve(specifier === "../lib/approval-types" ? `${specifier}.ts` : specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
      if (!url.endsWith(".tsx")) return nextLoad(url, context);
      return {
        format: "module",
        source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
          compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
        }).outputText,
        shortCircuit: true,
      };
    },
  });
  const { ApprovalCard } = await import("../src/components/approval-card.tsx").finally(() => loader.deregister());
  const style = document.createElement("style");
  style.textContent = readFileSync(new URL("../src/components/approval-card.css", import.meta.url), "utf8");
  document.head.append(style);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(async () => {
    await act(async () => root.unmount());
    await win.happyDOM.close();
  });

  const label = "允许写入目录 /workspace/shared";
  const item = makeItem({
    risk_level: "L1",
    category: "out_of_workspace",
    action_summary: "写入 /workspace/shared/notes.txt",
    command_preview: null,
    impact_scope: { paths: ["/workspace/shared/notes.txt"] },
    suggested_rule: { kind: "path_prefix", pattern: "/workspace/shared", label },
    expires_at: new Date(Date.now() + 60_000).toISOString(),
  });
  const saving = Promise.withResolvers<void>();
  const onResolve = t.mock.fn((_id: string, _payload: ReturnType<typeof buildResolvePayload>) => saving.promise);
  const strong = makeItem({ ...item, risk_level: "L2" });
  await act(async () => root.render(createElement(ApprovalCard, { item: strong, onResolve })));
  assert.doesNotMatch(container.textContent, /本会话放行|以后同类操作不再询问/);
  const native = { ...item, tool_name: "native_command" };
  await act(async () => root.render(createElement(ApprovalCard, { item: native, onResolve })));
  assert.match(container.textContent, /批准一次/);
  assert.match(container.textContent, /拒绝/);
  assert.match(container.textContent, /沙箱外执行命令/);
  assert.doesNotMatch(container.textContent, /本会话放行|以后同类操作不再询问|记住后|可撤销/);
  await act(async () => root.render(createElement(ApprovalCard, { item, onResolve })));
  assert.match(container.textContent, /本会话放行/);
  assert.doesNotMatch(container.textContent, /高危操作|可撤销/);

  const hint = container.querySelector<HTMLParagraphElement>(".ac-rule-hint");
  assert.ok(hint);
  assert.ok(hint.innerText.includes(label), "the scope must be visible without hovering");
  assert.notEqual(window.getComputedStyle(hint).display, "none");
  assert.doesNotMatch(window.getComputedStyle(hint).visibility, /^(hidden|collapse)$/);
  const button = [...container.querySelectorAll("button")].find(
    (node) => node.textContent === "以后同类操作不再询问",
  );
  assert.ok(button);
  assert.equal(document.getElementById(button.getAttribute("aria-describedby") ?? ""), hint);
  assert.equal(onResolve.mock.callCount(), 0);

  await act(async () => button.click());
  assert.equal(onResolve.mock.callCount(), 1);
  assert.deepEqual(onResolve.mock.calls[0].arguments, [item.id, { decision: "rule", reason: "" }]);
  assert.equal(button.textContent, "保存中…");
  assert.equal(button.disabled, true);
  assert.ok(hint.isConnected && hint.innerText.includes(label));
  await act(async () => saving.resolve());
  assert.equal(button.disabled, false);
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
