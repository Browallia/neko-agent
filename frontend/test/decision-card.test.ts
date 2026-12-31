import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";
import type { DecisionData, DecisionQuestion, DecisionReplyPayload } from "../src/components/decision-card.tsx";
import type { Turn } from "../src/lib/chat-types.ts";
import { postChat } from "../src/lib/chat-input.ts";
import { dismissDecision, type DismissMode } from "../src/lib/decision-ui.ts";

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
    if (specifier === "../lib/decision-ui" || specifier === "../lib/pending-inbox" ||
        specifier === "../lib/markdown-artifacts" || specifier === "../lib/markdown-links") {
      return nextResolve(specifier + ".ts", context);
    }
    if (["./decision-checklist", "./markdown", "./artifact-links"].includes(specifier)) return nextResolve(specifier + ".tsx", context);
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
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
const { PendingInboxTrigger } = await import("../src/components/pending-inbox-trigger.tsx");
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

test("compact reminders keep labels inert and expose only safe web links", () => {
  const html = renderToStaticMarkup(createElement(AttentionCards, {
    timestamp: "12:44",
    cards: [{ source_label: "产品上线", status_label: "等待验收", title: "[访谈完成](https://example.org/title)",
      summary: "[纪要](https://example.org/report) `v2` [本地](file.md) [私有](https://u:p@example.org/) <img src=x>",
      receipts: [] }],
  }));
  assert.match(html, /产品上线.*12:44.*访谈完成.*纪要.*<code[^>]*>v2<\/code>.*等待验收/s);
  assert.equal(html.match(/<a /g)?.length, 1);
  assert.match(html, /href="https:\/\/example.org\/report".*rel="noopener noreferrer"/);
  assert.doesNotMatch(html, /<img|#artifact|u:p@/);
});

const scope: DecisionQuestion = {
  id: "scope", prompt: "先修哪项？", options: [
    { id: "both", label: "一起修", recommended: true },
    { id: "first", label: "先修第一项" },
  ],
};

test("exact preference entries are visible as inert text in the inbox too", () => {
  const entry = "`literal` <tag> " + "完整文本".repeat(90);
  const html = renderToStaticMarkup(createElement(DecisionCard, {
    turnId: 42,
    inbox: true,
    decision: {
      title: "请确认", status: "pending", preference_conflict: "简述",
      preference_write: { tool: "manage_behavior", action: "add", content: entry },
      questions: [{ ...scope, prompt: `拟新增交互行为规则：\n${entry}` }],
    },
  }));
  assert.match(html, /class="dc-exact-preference"/);
  assert.ok(html.includes("\n" + entry.replace("<tag>", "&lt;tag&gt;")));
  assert.doesNotMatch(html, /<tag>|<code>|简述/);
});

test("a single question uses compact choices and keeps recommendation and custom reply", () => {
  function render(questions: DecisionQuestion[], deep_link?: string) {
    return renderToStaticMarkup(createElement(DecisionCard, {
      turnId: 42,
      decision: { title: "行动方案", status: "pending", questions, attention_source: { plugin_id: "demo", deep_link } },
      onSubmit: () => {},
    }));
  }

  assert.match(render([scope], "#inbox/item_1"), /href="#inbox\/item_1">查看详情/);
  assert.doesNotMatch(render([scope], "https://example.org"), /href=/);
  const compact = render([scope]);
  assert.match(compact, /class="dc-card dc-single pending"/);
  assert.match(compact, /class="dc-rec-badge">推荐/);
  assert.match(compact, /自定义回复/);
  assert.match(compact, /待确认/);
  assert.doesNotMatch(compact, /确认提交/);

  const multi = render([scope, { ...scope, id: "timing", prompt: "何时开始？" }]);
  assert.doesNotMatch(multi, /dc-single/);
  assert.match(multi, /确认提交 \(0\/2\)/);
});

function mountCard(t: TestContext, questions: DecisionQuestion[]) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const replies: [string, DecisionReplyPayload][] = [];
  const closures: DismissMode[] = [];
  const decision: DecisionData = { title: "行动方案", status: "pending", questions };
  function render(overrides: Partial<Parameters<typeof DecisionCard>[0]> = {}) {
    act(() => root.render(createElement(DecisionCard, {
      turnId: 42, decision,
      onSubmit: (text, reply) => replies.push([text, reply]),
      onDismiss: mode => closures.push(mode),
      ...overrides,
    })));
  }
  const button = (selector: string) => {
    const node = container.querySelector<HTMLButtonElement>(selector);
    assert.ok(node, selector);
    return node;
  };
  render();
  return { container, replies, closures, render, button, click: (selector: string) => act(() => button(selector).click()) };
}

test("preference confirmation shows the exact preview and directly submits the selected option", async t => {
  const { setLanguages } = await import("../src/i18n/index.ts");
  await setLanguages({ ui_locale: "en", reply_language: "auto" }, false);
  t.after(() => setLanguages({ ui_locale: "zh", reply_language: "auto" }, false));
  const preview = "Add preference: keep <literal> text";
  const choices = [
    ["remember", "Save preference (recommended)"],
    ["once", "Apply this time only"],
    ["keep", "Don’t save"],
  ] as const;
  const question: DecisionQuestion = {
    id: "q1", prompt: preview, options: choices.map(([id]) => ({ id, label: `wire label ${id}` })),
  };
  const { container, replies, render, click } = mountCard(t, [question]);
  render({ inbox: true, decision: {
    title: "wire title", status: "pending", preference_confirm: true,
    preference_write: { tool: "manage_behavior", action: "add", content: "keep <literal> text" },
    questions: [question],
  } });
  assert.equal(container.querySelector(".dc-card")?.getAttribute("aria-label"), "Confirm long-term preference update");
  const group = container.querySelector(".dc-options[role='group']");
  assert.equal(group?.getAttribute("aria-label"), preview);
  assert.ok(container.textContent?.includes(preview));
  assert.equal(container.querySelector("literal"), null);
  assert.equal(container.querySelector("[role='radio']"), null);
  assert.equal(replies.length, 0);
  for (const [index, [id, label]] of choices.entries()) {
    const selector = `.dc-option-row:nth-child(${index + 1}) .dc-option`;
    assert.equal(container.querySelector(`${selector} .dc-option-label`)?.textContent, label);
    click(selector);
    assert.equal(container.querySelector(".dc-inline-confirm"), null);
    assert.equal(replies.length, index + 1);
    assert.deepEqual(replies[index][1], { message_id: 42, mode: "option", answers: [
      { question_id: "q1", mode: "option", option_id: id, label: `wire label ${id}`, custom_text: "" },
    ] });
  }
});

test("single options only select, move the inline confirmation, and submit the current choice once while pending", t => {
  const { container, replies, render, button, click } = mountCard(t, [scope]);
  const first = ".dc-option-row:first-child";
  const second = ".dc-option-row:last-child";
  const confirm = ".dc-inline-confirm";
  assert.equal(container.querySelector(confirm), null);
  render({ disabled: true });
  assert.equal(button(`${first} .dc-option`).disabled, true);
  click(`${first} .dc-option`);
  assert.equal(container.querySelector(confirm), null);

  render();
  click(`${first} .dc-option`);
  assert.equal(button(`${first} .dc-option`).getAttribute("aria-checked"), "true");
  assert.equal(button(`${first} ${confirm}`).getAttribute("aria-label"), "确认选择：一起修");
  click(`${second} .dc-option`);
  assert.equal(button(`${first} .dc-option`).getAttribute("aria-checked"), "false");
  assert.equal(button(`${second} .dc-option`).getAttribute("aria-checked"), "true");
  assert.equal(container.querySelector(`${first} ${confirm}`), null);
  assert.equal(container.querySelectorAll(confirm).length, 1);
  assert.equal(replies.length, 0);

  act(() => button(confirm).dispatchEvent(new window.MouseEvent("click", { bubbles: true, detail: 2 })));
  assert.equal(replies.length, 0, "a repeat click landing on the new button must not submit");
  click(`${second} ${confirm}`);
  assert.deepEqual(replies, [["选择：先修第一项", {
    message_id: 42, mode: "option", answers: [{
      question_id: "scope", mode: "option", option_id: "first", label: "先修第一项", custom_text: "",
    }],
  }]]);
  render({ submitting: true });
  assert.equal(button(confirm).disabled, true);
  click(confirm);
  click(`${first} .dc-option`);
  assert.equal(replies.length, 1);
  assert.equal(button(`${second} .dc-option`).getAttribute("aria-checked"), "true");

  render({ readOnly: true });
  assert.equal(container.querySelector(confirm), null);
  assert.equal(button(`${second} .dc-option`).disabled, true);
});

for (const mode of ["option", "dismiss", "cancel"] as const) {
  test(`inbox single choice (${mode}) only acts after inline confirmation`, t => {
    const question = mode === "option" ? scope : {
      ...scope, options: [...scope.options, { id: "close", label: "关闭确认", action: mode }],
    };
    const { container, replies, closures, render, button, click } = mountCard(t, [question]);
    const option = mode === "option" ? ".dc-option.recommended" : ".dc-option-row:last-child .dc-option";
    const confirm = ".dc-inline-confirm";
    render({ inbox: true });
    assert.equal(container.querySelector(confirm), null);

    click(option);
    assert.equal(button(option).getAttribute("aria-checked"), "true");
    assert.equal(button(confirm).getAttribute("aria-label"), mode === "option" ? "确认选择：一起修" : "确认关闭：关闭确认");
    assert.deepEqual(replies, []);
    assert.deepEqual(closures, []);

    act(() => button(confirm).dispatchEvent(new window.MouseEvent("click", { bubbles: true, detail: 2 })));
    assert.deepEqual(replies, []);
    assert.deepEqual(closures, []);

    click(confirm);
    assert.deepEqual(closures, mode === "option" ? [] : [mode]);
    assert.deepEqual(replies, mode === "option" ? [["选择：一起修", {
      message_id: 42, mode: "option", answers: [{
        question_id: "scope", mode: "option", option_id: "both", label: "一起修", custom_text: "",
      }],
    }]] : []);
  });
}

test("multi-question options and custom drafts wait for the final submit button", t => {
  const { container, replies, button, click } = mountCard(t, [scope, { ...scope, id: "time", prompt: "何时开始？" }]);
  const first = ".dc-question:first-child";
  const second = ".dc-question:last-child";
  click(`${first} .dc-option-row:first-child .dc-option`);
  click(`${first} .dc-option-row:last-child .dc-option`);
  assert.equal(button(".dc-submit-btn").disabled, true);
  assert.match(button(".dc-submit-btn").textContent, /1\/2/);
  click(`${second} .dc-inline-link`);
  assert.equal(button(".dc-submit-btn").disabled, true);
  const textarea = container.querySelector("textarea")!;
  act(() => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "  明天  ");
    textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  assert.equal(container.querySelector(".dc-inline-confirm"), null);
  assert.equal(replies.length, 0);
  assert.equal(button(".dc-submit-btn").disabled, false);
  click(".dc-submit-btn");
  assert.deepEqual(replies, [["确认以下选择：\n- 先修哪项？：先修第一项\n- 何时开始？：明天", {
    message_id: 42, mode: "option", answers: [
      { question_id: "scope", mode: "option", option_id: "first", label: "先修第一项", custom_text: "" },
      { question_id: "time", mode: "custom", option_id: null, label: "自定义回复", custom_text: "明天" },
    ],
  }]]);
});

test("a multi-question cancel row needs confirmation and never counts as an answer", t => {
  const { replies, closures, button, click } = mountCard(t, [scope, {
    id: "time", prompt: "何时开始？", options: [{ id: "cancel", label: "暂时关闭", action: "cancel" }],
  }]);
  click(".dc-question:first-child .dc-option");
  click(".dc-question:last-child .dc-option");
  assert.equal(closures.length, 0);
  assert.equal(button(".dc-submit-btn").disabled, true);
  assert.match(button(".dc-submit-btn").textContent, /1\/2/);
  click(".dc-inline-confirm");
  assert.deepEqual(closures, ["cancel"]);
  assert.equal(replies.length, 0);
});

test("the old composer shortcut is removed and the global trigger has three states", () => {
  const main = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(main, /PendingDecision|Knock/);
  const ordinary = { kind: "decision", item_uid: "decision:42", message_id: 42, state_version: 1,
    created_at: "", decision: { status: "pending", title: "继续吗？", questions: [] } } as const;
  const approval = { kind: "approval", approval: { risk_level: "L2" } } as Parameters<typeof PendingInboxTrigger>[0]["items"][number];
  const light = { kind: "approval", approval: { risk_level: "L1" } } as Parameters<typeof PendingInboxTrigger>[0]["items"][number];
  const render = (items: Parameters<typeof PendingInboxTrigger>[0]["items"]) =>
    renderToStaticMarkup(createElement(PendingInboxTrigger, { items, onOpen() {} }));

  assert.equal(render([]), "");
  assert.match(render([ordinary]), /decision-inbox-trigger ordinary/);
  assert.match(render([light]), /decision-inbox-trigger ordinary/);
  assert.doesNotMatch(render([light]), /高危/);
  assert.match(render([light, approval]), /含 1 项高危操作待确认/);
  assert.match(render([ordinary, approval]), /decision-inbox-trigger warning/);
  assert.match(render([ordinary, approval]), /待拍板，2 项/);
});

test("closed cards can show their original choices with all actions disabled", t => {
  const container = window.document.createElement("div");
  const root = createRoot(container);
  t.after(() => act(() => root.unmount()));
  const decision: DecisionData = {
    title: "处理计划", status: "resolved", questions: [scope],
    resolution: { mode: "cancel", answers: [] },
  };
  const onSubmit = () => assert.fail("closed card submitted an option");
  act(() => root.render(createElement(DecisionCard, { turnId: 42, decision, onSubmit })));
  assert.match(container.textContent!, /已取消确认/);
  act(() => container.querySelector("button")!.click());
  assert.equal(container.querySelector<HTMLButtonElement>(".dc-option")!.disabled, true);
  assert.equal(container.querySelector(".dc-inline-confirm"), null);
});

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
  assert.equal(requests.length, 0);
  await click(".dc-inline-confirm");
  await click(".dc-action-btn[aria-expanded='false']");
  assert.equal(container.querySelector(".dc-inline-confirm"), null);
  const textarea = container.querySelector("textarea")!;
  await act(() => {
    const setValue = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!;
    setValue.call(textarea, "改用已授权环境");
    textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await click(".dc-send-btn");
  await click(".dc-option-row:last-child .dc-option");
  assert.equal(requests.length, 2);
  await click(".dc-inline-confirm");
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

test("checklist detail controls are independent, enforce bounds, and submit with a note", t => {
  const question: DecisionQuestion = {
    ...scope, selection_mode: "multiple", min_select: 2, max_select: 2, submit_label: "应用选择",
    options: [
      { ...scope.options[0], default_selected: true, description: "同时执行", detail_meta: "节省时间" },
      scope.options[1],
      { id: "last", label: "最后再修", detail_meta: "单独执行", detail_display: "inline" },
    ],
  };
  const { container, replies, button, click, render } = mountCard(t, [question]);
  const items = [...container.querySelectorAll<HTMLButtonElement>(".dc-check-select")];
  assert.equal(items.length, 3);
  assert.equal(items[0].getAttribute("aria-checked"), "true");
  assert.equal(button(".dc-submit-btn").disabled, true);
  assert.equal(container.querySelectorAll(".dc-check-detail-toggle").length, 1);
  const detail = container.querySelector<HTMLElement>(".dc-check-detail")!;
  assert.equal(detail.hidden, true);
  click(".dc-check-detail-toggle");
  assert.equal(detail.hidden, false);
  assert.equal(items[0].getAttribute("aria-checked"), "true");
  act(() => items[1].querySelector<HTMLElement>(".dc-check-label")!.click());
  assert.equal(items[0].getAttribute("aria-checked"), "true");
  assert.equal(items[2].disabled, true);
  assert.equal(button(".dc-submit-btn").disabled, false);
  assert.match(button(".dc-submit-btn").textContent, /应用选择 \(2 项\)/);
  click(".dc-check-remark button");
  const textarea = container.querySelector("textarea")!;
  act(() => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "先做验证");
    textarea.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  click(".dc-submit-btn");
  const [text, reply] = replies[0];
  assert.equal(text, "已选 2 项：一起修、先修第一项\n补充说明：先做验证");
  assert.deepEqual(reply.answers[0].option_ids, ["both", "first"]);
  assert.equal(reply.answers[0].custom_text, "先做验证");
  render({ decision: { title: "行动方案", status: "resolved", questions: [question],
    resolution: { mode: "option", answers: reply.answers } } });
  assert.match(button(".dc-check-receipt").textContent, /已选 2 项 · 含补充说明/);
  click(".dc-check-receipt");
  assert.deepEqual([...container.querySelectorAll(".dc-check-receipt-list li > span:first-of-type")]
    .map(node => node.textContent), ["一起修", "先修第一项"]);
  assert.match(container.querySelector(".dc-resolved-note")!.textContent, /先做验证/);
});

test("a checklist and a single-choice question share the same submit action", t => {
  const { replies, button, click } = mountCard(t, [scope, {
    ...scope, id: "checklist", selection_mode: "multiple", min_select: 0,
  }]);
  assert.equal(button(".dc-submit-btn").disabled, true);
  click(".dc-option-row:first-child .dc-option");
  click(".dc-submit-btn");
  assert.equal(replies[0][0], "确认以下选择：\n- 先修哪项？：一起修\n- 先修哪项？：已选 0 项");
  assert.deepEqual(replies[0][1].answers.map(answer => [answer.option_id, answer.option_ids]),
    [["both", undefined], [null, []]]);
});
