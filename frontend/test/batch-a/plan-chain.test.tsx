import { expect, test } from "vitest";
import { PlanChain } from "../../src/chat/PlanChain";
import { setLanguages } from "../../src/i18n/index";
import type { Turn } from "../../src/lib/chat-types";
import { mount } from "./dom";

test("a completed timeline without a plan has a count and a disclosure icon in both languages", async () => {
  const turn = { id: 1, content: "", reply: "Done" } as Turn;
  const nodes = [
    { id: 1, title: "Prepare", task_mode: "execute", status: "done" },
    { id: 2, title: "Review", task_mode: "review", status: "done" },
  ] as const;
  const timeline = () => <PlanChain turn={turn} nodes={[...nodes]} />;
  const { el, render } = mount(timeline());
  const summary = el.querySelector("summary")!;
  expect(summary.textContent).toBe("协作时间线 · 2 步");
  expect(summary.querySelector("svg.plan-chain-chevron")?.getAttribute("aria-hidden")).toBe("true");
  expect(el.querySelector("details")?.open).toBe(false);
  try {
    await setLanguages({ ui_locale: "en", reply_language: "zh-CN" }, false);
    render(timeline());
    expect(summary.textContent).toBe("Collaboration timeline · 2 steps");
  } finally {
    await setLanguages({ ui_locale: "zh-CN", reply_language: "zh-CN" }, false);
  }
});
