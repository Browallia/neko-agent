import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import "react-dom";
import { createRoot } from "react-dom/client";
import "react/jsx-runtime";
import ts from "typescript";
import type { CallbackMeta, Turn } from "../src/lib/chat-types.ts";
import { continuationTakeovers, decisionForTurn, latestPendingDecision } from "../src/lib/decision-ui.ts";
import { mergeMessageUpdate, mergeTurn } from "../src/lib/message-update.ts";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (!specifier.startsWith(".")) return nextResolve(specifier, context);
    if (/\.(?:ts|tsx|css|svg)$/.test(specifier)) {
      return nextResolve(specifier, context);
    }
    for (const extension of [".ts", ".tsx"]) {
      try {
        return nextResolve(specifier + extension, context);
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ERR_MODULE_NOT_FOUND") throw error;
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".svg")) return { format: "module", source: `export default ${JSON.stringify(url)}`, shortCircuit: true };
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.startsWith("file:") || !url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { CallbackBanner, CallbackDelivery, ContinuationBanner, ExecutionDrawer, isContinuationTurn } =
  await import("../src/components/subtasks.tsx");
const { DecisionCard } = await import("../src/components/decision-card.tsx");
loader.deregister();

test("callback banner uses semantic statuses and keeps failures off the success icon", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  for (const [status, text] of [
    ["done", "已完成"],
    ["partial", "部分完成 · 待收尾"],
    ["failed", "未完成"],
    ["blocked", "受阻"],
    ["waiting_auth", "等待授权"],
  ] as const) {
    await act(() => root.render(createElement(CallbackBanner, {
      status, meta: { subtask_id: 81, title: "核验缓存", pending_wrapup: status === "partial" },
    })));
    const banner = container.querySelector(".callback-banner");
    assert.ok(banner?.classList.contains(status));
    assert.equal(banner.textContent, text + " · 核验缓存");
    assert.equal(Boolean(banner.querySelector(".lucide-circle-check, .lucide-circle-check-big")), status === "done");
    if (status === "waiting_auth") assert.ok(banner.querySelector(".lucide-clock-3"));
  }
});

test("callback banners append a label only for actionable blocker kinds", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  for (const [kind, label] of [
    ["code", " · 代码可修"], ["human_gate", " · 需人工确认"], ["env_sandbox", " · 环境受限"],
    ["none", ""], [null, ""], [undefined, ""],
  ] as const) {
    const meta: CallbackMeta = { subtask_id: 81, title: "核验缓存" };
    if (kind !== undefined) meta.blocker_kind = kind;
    await act(() => root.render(createElement(CallbackBanner, { status: "blocked", meta })));
    assert.equal(container.querySelector(".callback-banner.blocked")?.textContent, `受阻${label} · 核验缓存`);
  }
});

test("callback details fold, open the linked execution drawer, and show a readable report label", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const calls: string[] = [];
  const filename = "subtask-81-attempt-1-report.md";
  await act(() => root.render(createElement(CallbackDelivery, {
    id: 81,
    meta: {
      subtask_id: 81,
      executor: "codex",
      elapsed_ms: 217000,
      artifacts: ["cache.py"],
      verified: ["pytest 12 passed"],
      verification_summary: "验证通过",
    },
    reportPath: filename,
    reportChars: 9857,
    blocked: false,
    routes: {},
    act: () => {},
    json: async (path: string) => {
      calls.push(path);
      if (path.endsWith("/execution")) {
        return { id: 81, title: "缓存核验", status: "done", target_provider: "codex", steps: [] };
      }
      return { title: "缓存报告", filename, chars: 9857, content: "已核验缓存。" };
    },
  })));

  const details = container.querySelector("details")!;
  assert.equal(details.hasAttribute("open"), false);
  assert.match(details.querySelector("summary")!.textContent, /Codex · 3 分 37 秒 · 1 项产物 · 验证通过/);
  details.setAttribute("open", "");
  assert.deepEqual(Array.from(details.querySelectorAll("li"), (item) => item.textContent), ["cache.py", "pytest 12 passed"]);

  const reportButton = container.querySelector(".subtask-report-chip")!;
  assert.equal(reportButton.textContent, "阅读完整报告· 约 9.9k 字");
  assert.equal(reportButton.getAttribute("title"), filename);
  assert.doesNotMatch(reportButton.textContent, /attempt/);

  await act(async () => container.querySelector<HTMLButtonElement>(".callback-execution")!.click());
  assert.equal(calls[0], "subtasks/81/execution");
  assert.match(window.document.querySelector(".execution-title")!.textContent, /缓存核验/);
  await act(async () => window.document.querySelector<HTMLButtonElement>('[aria-label="关闭执行记录"]')!.click());
  await act(async () => reportButton.click());
  assert.equal(calls[1], "subtasks/81/report?file=" + filename);
  assert.match(window.document.querySelector(".subtask-report-viewer header")!.textContent, /subtask-81-attempt-1-report\.md/);
});

test("a budget-paused execution drawer directs the user to the confirmation card", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  await act(() => root.render(createElement(CallbackDelivery, {
    id: 81,
    meta: { subtask_id: 81 },
    blocked: false,
    routes: {},
    act: () => {},
    json: async () => ({
      id: 81, title: "缓存核验", status: "paused_budget", target_provider: "codex", steps: [],
    }),
  })));
  await act(async () => container.querySelector<HTMLButtonElement>(".callback-execution")!.click());
  const composer = window.document.querySelector(".execution-composer")!;
  assert.match(composer.querySelector('[role="status"]')!.textContent, /主聊天的确认卡中选择继续或停下/);
  assert.equal(composer.querySelector("textarea, button"), null);
});

test("open execution drawers have independent delivery modes and cleared history needs no report", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => { act(() => root.unmount()); container.remove(); });
  const props = (id: number, status: string) => ({ id, blocked: false, routes: {}, act: () => {}, close: () => {},
    json: async () => ({ id, status, title: `Task ${id}`, target_provider: "codex", steps: [], details_pruned: status === "done" }),
  });
  await act(async () => root.render([
    createElement(ExecutionDrawer, { ...props(82, "running"), key: 82 }),
    createElement(ExecutionDrawer, { ...props(83, "running"), key: 83 }),
    createElement(ExecutionDrawer, { ...props(84, "done"), key: 84 }),
  ]));
  const [outer, inner, cleared] = container.querySelectorAll("dialog.execution");
  const radios = (dialog: Element) => Array.from(dialog.querySelectorAll<HTMLInputElement>('input[type="radio"]'));
  const [outerQueue, outerSteer] = radios(outer);
  const [innerQueue, innerSteer] = radios(inner);
  assert.equal(outerQueue.name, outerSteer.name);
  assert.equal(innerQueue.name, innerSteer.name);
  assert.notEqual(outerQueue.name, innerQueue.name);
  await act(() => innerSteer.click());
  assert.equal(outerQueue.checked, true);
  assert.equal(innerSteer.checked, true);
  assert.equal(cleared.querySelector(".exec-muted-hint")!.textContent, "阶段进展已清理。");
  assert.equal(cleared.querySelector(".subtask-report-chip"), null);
});

test("new and historical continuations render as a folded system event", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  const content = "【自动续跑 #18】\n核查报告。\n确认交付。";
  const continuation_meta = {
    plan_id: 18, trigger_mode: "all_done", status: "triggered",
    hop_count: 1, max_hops: 5,
    subtasks: [{ id: 81, title: "核验缓存", status: "done", callback_status: "done" }],
  } satisfies NonNullable<Turn["continuation_meta"]>;
  for (const current of [undefined, continuation_meta]) {
    const turn = { content, continuation_meta: current };
    assert.equal(isContinuationTurn(turn), true);
    await act(() => root.render(createElement(ContinuationBanner, { key: String(Boolean(current)), turn })));
    const details = container.querySelector<HTMLDetailsElement>("details.continuation-banner")!;
    assert.equal(details.open, false);
    assert.match(details.querySelector("summary")!.textContent, /自动续跑 #18/);
    assert.doesNotMatch(details.querySelector("summary")!.textContent, /核查报告/);
    if (current) assert.match(details.querySelector("summary")!.textContent, /#81（已完成）/);
    details.querySelector("summary")!.click();
    assert.equal(details.open, true);
    assert.equal(details.querySelector(".continuation-instruction")!.textContent, "核查报告。\n确认交付。");
    assert.equal(container.querySelector(".mine-row, [aria-label='引用我的消息']"), null);
  }
  assert.equal(isContinuationTurn({ content: "用户发起的新请求" }), false);
  const main = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  assert.match(main, /isContinuation && <ContinuationBanner turn=\{t\}/);
  assert.match(main, /!isContinuation && !isCallback && !isUiCardOnly/);
  assert.match(main, /<CallbackDelivery key=\{task\.id\} id=\{task\.id\} meta=\{task\.callback_meta\}/);
  assert.match(main, /reportPath=\{task\.report_path\} reportChars=\{task\.report_chars\}/);

  const { plan_id: _missingId, ...incompleteMeta } = continuation_meta;
  const incompleteTurn = { content: "续跑指令", continuation_meta: incompleteMeta } as Turn;
  await act(() => root.render(createElement(ContinuationBanner, { turn: incompleteTurn })));
  assert.equal(container.querySelector("summary span")?.textContent, "自动续跑 · #81（已完成）");
});

test("a continuation banner distinguishes a circuit break from an ordinary failure or stop", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  for (const [status, halt_reason, label] of [
    ["failed", "repeated_env_sandbox", "已自动暂停"],
    ["cancelled", "chain_circuit_broken", "已自动暂停"],
    ["failed", null, "未完成"],
    ["cancelled", undefined, "已停止"],
  ] as const) {
    const turn = {
      content: "", continuation_meta: { plan_id: 18, trigger_mode: "all_done", hop_count: 1, max_hops: 5,
        status, halt_reason, subtasks: [] },
    } satisfies Pick<Turn, "content" | "continuation_meta">;
    assert.equal(isContinuationTurn(turn), true);
    await act(() => root.render(createElement(ContinuationBanner, { turn })));
    assert.equal(container.querySelector(".continuation-banner span")?.textContent, `自动续跑 #18 · ${label}`);
  }
});

test("a superseded callback renders as a closed card beside the new pending decision", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  const decision = {
    title: "后续操作", status: "pending" as const,
    questions: [{ id: "q", prompt: "继续吗？", options: [{ id: "yes", label: "继续" }] }],
  };
  const old = { id: 20, callback_subtask_id: 81, decision } as Turn;
  const current = {
    id: 21, decision,
    continuation_meta: { status: "triggered", completed_at: "2026-01-01", hop_count: 1, subtasks: [{ id: 81 }] },
  } as Turn;
  const unrelated = { id: 22, callback_subtask_id: 82, decision } as Turn;
  const takeovers = continuationTakeovers([old, current, unrelated]);
  assert.equal(latestPendingDecision([old], takeovers), undefined);
  assert.equal(latestPendingDecision([old, current], takeovers)?.id, 21);
  assert.equal(latestPendingDecision([old, current, unrelated], takeovers)?.id, 22);
  await act(() => root.render([old, current].map(turn => createElement(DecisionCard, {
    key: turn.id, turnId: turn.id, decision: decisionForTurn(turn, takeovers)!,
  }))));
  assert.equal(container.querySelector(".dc-closed")?.textContent, "已由自动续跑接管处理展开查看");
  assert.equal(container.querySelectorAll(".dc-card.pending").length, 1);
});

test("a breaker card folds the stale callback and leaves it read-only when expanded", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  const decision = {
    title: "继续？", status: "pending" as const,
    questions: [{ id: "q1", prompt: "继续？", options: [{ id: "yes", label: "继续" }] }],
  };
  const old = { id: 20, callback_subtask_id: 81, decision } as Turn;
  const breaker = {
    id: 21,
    decision: { ...decision, circuit_break: { plan_id: 6, root_message_id: 19, blocker_kind: "code", streak: 2 } },
    continuation_meta: {
      status: "failed", completed_at: "2026-01-01", halt_reason: "zero_progress_circuit_break", subtasks: [{ id: 81 }],
    },
  } as Turn;
  const turns = [old, breaker];
  const takeovers = continuationTakeovers(turns);
  assert.equal(latestPendingDecision(turns, takeovers), breaker);
  await act(() => root.render(turns.map(turn => createElement(DecisionCard, {
    key: turn.id, turnId: turn.id, decision: decisionForTurn(turn, takeovers)!,
    onSubmit: () => {}, onDismiss: () => {},
  }))));
  assert.equal(container.querySelector(".dc-closed > span")?.textContent, "已收束至熔断确认卡");
  assert.equal(container.querySelectorAll(".dc-card.pending").length, 1);
  await act(() => container.querySelector<HTMLButtonElement>(".dc-closed button")!.click());
  const expanded = container.querySelector("#decision-20")!;
  assert.equal(expanded.querySelector(".dc-status")?.textContent, "已收束至熔断确认卡");
  assert.equal(expanded.querySelector<HTMLButtonElement>(".dc-option")?.disabled, true);
  assert.equal(expanded.querySelector(".dc-footer"), null);
});

test("message events insert the initial callback and polish the existing turn", () => {
  const callback = { id: 7, reply: "即时回执", callback_subtask_id: 81 } as Turn;
  const polished = { ...callback, reply: "主控润色正文" };
  const turns = mergeMessageUpdate([], callback);
  assert.deepEqual(turns, [callback]);
  assert.deepEqual(mergeMessageUpdate(turns, polished), [polished]);
  assert.deepEqual(mergeMessageUpdate([], callback, undefined, false), []);
});

test("a subtask result refresh repairs a missed message event and ignores stale projections", () => {
  const initial = { id: 7, reply: "即时回执", callback_subtask_id: 81 } as Turn;
  const polished = { ...initial, callback_revision: 1, reply: "主控润色正文" };
  assert.equal(mergeTurn(initial, polished), polished);
  assert.equal(mergeTurn(polished, initial), polished);
  assert.deepEqual(mergeMessageUpdate([polished], initial), [polished]);
  const decisionOnly = { ...polished, callback_revision: 2, decision: null };
  assert.equal(mergeTurn(polished, decisionOnly), decisionOnly);
  assert.deepEqual(mergeMessageUpdate([decisionOnly], polished), [decisionOnly]);
});
