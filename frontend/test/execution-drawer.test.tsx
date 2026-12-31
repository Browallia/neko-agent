import { act } from "react";
import { expect, test, vi } from "vitest";
import { ExecutionDrawer } from "../src/components/subtasks";
import type { SubtaskMessage } from "../src/lib/subtask-ui";
import { button, click, mount } from "./batch-a/dom";

async function openDrawer(prompt: string, messages: SubtaskMessage[] = []) {
  const timestamp = "2026-12-24T09:30:00Z";
  const task = {
    id: 1, title: "检查布局", prompt, status: "done" as const, attempt: 1, message_id: null,
    target_provider: "codex", target_model: "default", created_at: timestamp, finished_at: timestamp,
    result: null, error: null, tokens: 0, estimated: 0,
    waiting_auth: false, steps: [], messages, live_output: "",
  };
  const { el } = mount(<ExecutionDrawer id={1} json={async () => task}
    act={vi.fn()} routes={{}} blocked={false} close={vi.fn()} />);
  await act(async () => {});
  return el;
}

test("places the original request before progress and preserves even identical later follow-ups", async () => {
  // Happy DOM has no layout; supply overflowing dimensions for the preview.
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(120);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(96);
  const prompt = "核对布局\n保留 <b>原始文本</b>";
  const dispatch: SubtaskMessage = {
    id: 1, subtask_id: 1, turn_seq: 1, role: "user", source: "main_chat",
    mode: "queue", content: prompt, status: "done", created_at: "2026-12-24T09:30:00Z",
  };
  const el = await openDrawer(prompt, [dispatch, { ...dispatch, id: 2, turn_seq: 2 }]);
  const request = el.querySelector(".execution-blocks > :first-child")!;
  expect(request.querySelector("h2")?.textContent).toBe("派发给子任务的请求");
  expect(request.nextElementSibling?.querySelector("h2")?.textContent).toBe("阶段进展");
  expect(request.querySelector(".content-fold-inner")?.textContent).toBe(prompt);
  expect(request.querySelector("b")).toBeNull();
  expect([...el.querySelectorAll(".exec-msg-body")].map(node => node.textContent)).toEqual([prompt]);
  const expand = button(request, "展开全部");
  expect(expand?.getAttribute("aria-expanded")).toBe("false");
  expect(request.querySelector(".content-fold-viewport")?.id).toBe(expand?.getAttribute("aria-controls"));
  click(expand);
  const collapse = button(request, "收起");
  expect(collapse?.getAttribute("aria-expanded")).toBe("true");
  click(collapse);
  expect(button(request, "展开全部")?.getAttribute("aria-expanded")).toBe("false");
});

test("renders a short request without a disclosure button", async () => {
  const el = await openDrawer("检查窄屏。");
  expect(el.querySelector(".execution-request .content-fold-inner")?.textContent).toBe("检查窄屏。");
  expect(el.querySelector(".execution-request button")).toBeNull();
});

test("omits the request section for a blank request", async () => {
  const el = await openDrawer(" \n ");
  expect(el.querySelector(".execution-request")).toBeNull();
});
