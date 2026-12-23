import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, Fragment, useState } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";
import type { DecisionData, DecisionQuestion, DecisionReplyPayload } from "../src/components/decision-card.tsx";
import type { Turn } from "../src/lib/chat-types.ts";
import { postChat } from "../src/lib/chat-input.ts";
import { dismissDecision, latestPendingDecision, type DismissMode } from "../src/lib/decision-ui.ts";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  requestAnimationFrame: window.requestAnimationFrame.bind(window),
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "../lib/decision-ui") {
      return nextResolve(specifier + ".ts", context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (!url.endsWith("/attention-cards.tsx") && !url.endsWith("/decision-card.tsx") && !url.endsWith("/pending-decision.tsx")) {
      return nextLoad(url, context);
    }
    const source = readFileSync(new URL(url), "utf8");
    return {
      format: "module",
      source: ts.transpileModule(source, {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { DecisionCard } = await import("../src/components/decision-card.tsx");
const { PendingDecision } = await import("../src/components/pending-decision.tsx");
const { AttentionCards } = await import("../src/components/attention-cards.tsx");
loader.deregister();

test("project reminders render links and collapsed, escaped receipts", () => {
  const html = renderToStaticMarkup(createElement(AttentionCards, {
    cards: [{ title: "#279", summary: "web", deep_link: "#projects/p", receipts: ["<script>"] }],
  }));
  assert.match(html, /href="#projects\/p"/);
  assert.match(html, /查看项目/);
  const unsafe = renderToStaticMarkup(createElement(AttentionCards, {
    cards: [{ title: "demo", summary: "", deep_link: "javascript:alert(1)", receipts: [] }],
  }));
  assert.doesNotMatch(unsafe, /href=|<details>/);
  assert.match(html, /<details><summary>查看回执/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test("a single question uses compact choices and keeps recommendation and custom reply", () => {
  const first = {
    id: "scope",
    prompt: "先修哪项？",
    options: [
      { id: "both", label: "一起修", recommended: true },
      { id: "first", label: "先修第一项" },
    ],
  };
  function render(questions: typeof first[], deep_link?: string) {
    return renderToStaticMarkup(createElement(DecisionCard, {
      turnId: 42,
      decision: { title: "行动方案", status: "pending", questions, attention_source: { plugin_id: "demo", deep_link } },
      onSubmit: () => {},
    }));
  }

  assert.match(render([first], "#inbox/item_1"), /href="#inbox\/item_1">查看详情/);
  assert.doesNotMatch(render([first], "https://example.org"), /href=/);
  const compact = render([first]);
  assert.match(compact, /class="dc-card dc-single pending"/);
  assert.match(compact, /class="dc-rec-badge">推荐/);
  assert.match(compact, /自定义回复/);
  assert.doesNotMatch(compact, /待确认|确认提交/);

  const multi = render([first, { ...first, id: "timing", prompt: "何时开始？" }]);
  assert.doesNotMatch(multi, /dc-single/);
  assert.match(multi, /确认提交 \(0\/2\)/);
});

const closeCases = [
  { source: "Knock", closeMode: "cancel", replyMode: "option" },
  { source: "取消确认", closeMode: "cancel", replyMode: "custom" },
  { source: "暂不处理", closeMode: "dismiss", replyMode: "delegate" },
] as const;

for (const { source, closeMode, replyMode } of closeCases) {
  test(`closing through ${source} allows reopening and submitting ${replyMode}`, (t) => {
    const container = window.document.createElement("div");
    window.document.body.append(container);
    const root = createRoot(container);
    t.after(() => {
      act(() => root.unmount());
      container.remove();
    });
    const submitted: DecisionReplyPayload[] = [];
    const question: DecisionQuestion = {
      id: "q1",
      prompt: "现在部署吗？",
      options: [{ id: "deploy", label: "部署" }],
    };
    if (closeMode === "dismiss") {
      question.options.push({ id: "skip", label: "暂不处理", action: "dismiss" });
    }

    function Harness() {
      const [decision, setDecision] = useState<DecisionData>({
        title: "部署确认",
        status: "pending",
        questions: [question],
      });
      const pending = latestPendingDecision([{ id: 42, filed: 0, decision } as Turn]);

      function dismiss(mode: DismissMode) {
        setDecision({ ...decision, status: "resolved", resolution: { mode, answers: [] } });
      }

      return createElement(Fragment, null,
        pending && createElement(PendingDecision, {
          summary: question.prompt,
          disabled: false,
          onLocate: () => {},
          onCancel: () => dismiss("cancel"),
        }),
        createElement(DecisionCard, {
          turnId: 42,
          decision,
          onDismiss: dismiss,
          onSubmit: (_: string, reply: DecisionReplyPayload) => {
            submitted.push(reply);
            setDecision({ ...decision, status: "resolved", resolution: reply });
          },
        }),
      );
    }

    function click(label: string) {
      const button = [...container.querySelectorAll("button")].find(
        (node) => node.getAttribute("aria-label") === label || node.textContent?.trim() === label,
      );
      assert.ok(button, label);
      assert.equal(button.disabled, false, label);
      act(() => button.click());
    }

    act(() => root.render(createElement(Harness)));
    assert.equal(container.querySelector(".pending-decision strong")?.textContent, "Knock");
    click(source === "Knock" ? "关闭 Knock" : source);
    assert.equal(container.querySelector(".pending-decision"), null);
    assert.equal(container.querySelector(".dc-card"), null);
    const closedLabel = closeMode === "cancel" ? "已取消确认" : "已关闭确认";
    assert.equal(container.querySelector(".dc-closed > span")?.textContent, closedLabel);
    click("展开查看");
    assert.ok(container.querySelector("#decision-42.dc-card"));
    assert.equal(container.querySelector(".pending-decision"), null);
    click("收起");
    assert.equal(container.querySelector(".dc-card"), null);
    click("展开查看");

    if (replyMode === "option") {
      click("部署");
    } else if (replyMode === "custom") {
      click("自定义回复");
      const textarea = container.querySelector("textarea");
      assert.ok(textarea);
      act(() => {
        const setValue = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set;
        assert.ok(setValue);
        setValue.call(textarea, "今晚再部署");
        textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
      });
      click("发送回复");
      assert.equal(submitted[0]?.answers[0]?.custom_text, "今晚再部署");
    } else {
      click("交给助手自主决策");
    }
    assert.equal(submitted.length, 1);
    assert.equal(submitted[0].mode, replyMode);
    assert.equal(container.querySelector(".dc-closed"), null);
    assert.equal(container.querySelector(".dc-card.resolved button")?.hasAttribute("disabled"), true);
  });
}

test("the breaker card submits choices and custom replies to chat, but stop only dismisses", async (t) => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  const decision: DecisionData = {
    title: "自动续跑已熔断", status: "pending", allow_custom: true, allow_delegate: false,
    circuit_break: { plan_id: 6, root_message_id: 20, blocker_kind: "human_gate", streak: 2 },
    questions: [{ id: "q1", prompt: "接下来如何处理这条续跑链？", options: [
      { id: "resume", label: "我已完成授权/前置操作，恢复继续", recommended: true },
      { id: "wrap", label: "跳过受阻项并汇总已完成部分" },
      { id: "stop", label: "终止本条续跑链", action: "dismiss" },
    ] }],
  };
  const requests: { path: string; body: Record<string, unknown> }[] = [];
  async function api(path: string, options?: RequestInit) {
    assert.equal(options?.method, "POST");
    requests.push({ path, body: JSON.parse(String(options?.body)) });
    return path === "chat/send" ? Response.json({ turn: { id: 43 } }) : Response.json({
      id: 42, decision: { ...decision, status: "resolved", resolution: { mode: "dismiss", answers: [] } },
    });
  }
  function Harness() {
    const [card, setCard] = useState(decision);
    return createElement(DecisionCard, {
      turnId: 42, decision: card,
      onSubmit: async (text, decisionReply) => {
        await postChat(api, { text, selected: "auto", attachments: [], decisionReply });
      },
      onDismiss: async (mode) => { setCard((await dismissDecision(api, 42, mode)).decision!); },
    });
  }
  async function click(selector: string) {
    const button = container.querySelector<HTMLButtonElement>(selector);
    assert.ok(button && !button.disabled, selector);
    await act(() => button.click());
  }

  await act(() => root.render(createElement(Harness)));
  assert.equal(container.querySelector(".dc-action-btn.delegate"), null);
  await click(".dc-option.recommended");
  await click(".dc-action-btn[aria-expanded='false']");
  const textarea = container.querySelector("textarea")!;
  await act(() => {
    const setValue = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!;
    setValue.call(textarea, "改用已授权环境");
    textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await click(".dc-send-btn");
  await click(".dc-option:last-child");
  const [resume, custom, stop] = requests;
  assert.equal(requests.length, 3);
  assert.equal(resume.path, "chat/send");
  assert.equal(resume.body.text, "选择：我已完成授权/前置操作，恢复继续");
  assert.deepEqual(resume.body.decision_reply, {
    message_id: 42, mode: "option", answers: [{ question_id: "q1", mode: "option", option_id: "resume",
      label: "我已完成授权/前置操作，恢复继续", custom_text: "" }],
  });
  assert.equal(custom.path, "chat/send");
  assert.equal(custom.body.text, "改用已授权环境");
  assert.deepEqual(custom.body.decision_reply, {
    message_id: 42, mode: "custom", answers: [{ question_id: "q1", mode: "custom", option_id: null,
      label: "自定义回复", custom_text: "改用已授权环境" }],
  });
  assert.deepEqual(stop, { path: "messages/42/decision/dismiss", body: { mode: "dismiss" } });
  assert.equal(container.querySelector(".dc-closed > span")?.textContent, "已关闭确认");
});
