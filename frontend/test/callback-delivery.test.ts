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
import type { Turn } from "../src/lib/chat-types.ts";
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
const { CallbackBanner, CallbackDelivery } = await import("../src/components/subtasks.tsx");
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
