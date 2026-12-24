import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import type { Turn } from "../src/lib/chat-types.ts";
import type { AppEvent } from "../src/hooks/use-events.ts";
import { isTopicRefreshEvent, parseTopicHash, topicHash } from "../src/lib/topic-navigation.ts";

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && context.parentURL?.includes("/src/")) {
      for (const ext of [".ts", ".tsx"]) {
        if (existsSync(new URL(specifier + ext, context.parentURL))) return nextResolve(specifier + ext, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { TurnTopicEntry } = await import("../src/components/chat-blocks.tsx");
const { useTopicResource } = await import("../src/hooks/use-topic-resource.ts");
loader.deregister();

const topic = {
  id: 25, space_slug: "pa", title: "版本交接", status: "active" as const, pinned: false, locked: false,
  summary: "", progress: "", conclusion: "", last_activity_at: "2026-12-23",
  subtask_count: 0, turn_count: 1, todo_count: 0, open_todo_count: 0,
};

function mount(t: TestContext) {
  const box = window.document.createElement("div");
  window.document.body.append(box);
  const root = createRoot(box);
  t.after(() => { act(() => root.unmount()); box.remove(); });
  return { box, root, click() {
    const button = box.querySelector("button:last-of-type");
    assert.ok(button);
    return act(async () => button.click());
  } };
}

test("topic hashes preserve chat and space origins; progress does not invalidate the list", () => {
  assert.deepEqual(parseTopicHash(topicHash(25, { message: 72 })), { id: 25, source: { message: 72 } });
  assert.deepEqual(parseTopicHash(topicHash(25, { space: "pa&work" })), { id: 25, source: { space: "pa&work" } });
  assert.equal(parseTopicHash("#topic/0"), undefined);
  assert.equal(parseTopicHash("#topic/9007199254740993"), undefined);
  for (const event of ["subtasks", "subtask_progress", "subtask_delta", "message", "briefing"]) assert.equal(isTopicRefreshEvent(event), false);
  for (const event of ["topics", "sync"]) assert.equal(isTopicRefreshEvent(event), true);
});

test("footer shows a compact topic action, lazily loads the picker, and leaves pure chat alone", async (t) => {
  const { box, root, click } = mount(t);
  const turn = { id: 72, domain: "pa", archived: 1, topic_id: 25, topic_title: "版本交接", topic_status: "active" } as Turn;
  const reopened: number[] = [], assigned: number[] = [], loaded: string[] = [];
  const props = {
    open: (id: number) => { reopened.push(id); },
    load: async (space: string) => { loaded.push(space); return [topic]; },
    assign: async (id: number) => { assigned.push(id); return true; },
  };
  const render = (value: Turn) => act(() => root.render(createElement(TurnTopicEntry, { ...props, turn: value })));
  render(turn);
  const link = box.querySelector("button.turn-topic-link")!;
  assert.equal(box.textContent?.trim(), "话题");
  assert.equal(link.getAttribute("title"), turn.topic_title);
  assert.equal(link.getAttribute("aria-label"), `进入话题：${turn.topic_title}`);
  assert.ok(link.querySelector('svg.lucide-hash[aria-hidden="true"]'));
  await click();
  assert.deepEqual(reopened, [25]);
  assert.deepEqual(loaded, []);
  render({ ...turn, topic_id: null, topic_title: null });
  const picker = box.querySelector("button.turn-topic-add")!;
  assert.equal(box.textContent?.trim(), "话题");
  assert.equal(picker.getAttribute("title"), "归入话题");
  assert.equal(picker.getAttribute("aria-label"), "归入话题");
  assert.equal(picker.getAttribute("aria-expanded"), "false");
  assert.ok(picker.querySelector('svg.lucide-hash[aria-hidden="true"]'));
  assert.deepEqual(loaded, []);
  await click();
  const option = box.querySelector<HTMLButtonElement>(".turn-topic-picker button");
  assert.ok(option);
  await act(async () => option.click());
  assert.deepEqual(loaded, ["pa"]);
  assert.deepEqual(assigned, [25]);
  render({ ...turn, domain: null, archived: 0 });
  assert.equal(box.querySelector("button"), null);
});

test("subtask callbacks have neither a topic picker nor a direct topic link", (t) => {
  const { box, root } = mount(t);
  const turn = { id: 73, domain: "pa", archived: 1, content: "", reply: "已完成", callback_subtask_id: 8 } as Turn;
  const props = { open: () => {}, load: async () => [topic], assign: async () => true };
  for (const value of [turn, { ...turn, topic_id: 25, topic_title: topic.title }]) {
    act(() => root.render(createElement(TurnTopicEntry, { ...props, turn: value })));
    assert.equal(box.querySelector(".turn-topic-entry"), null);
  }
});

test("picker ignores internal pointerdown and focus loss without a target, but closes outside or on Escape", async (t) => {
  const { box, root, click } = mount(t);
  const turn = { id: 72, domain: "pa", archived: 1, callback_subtask_id: null } as Turn;
  const assigned: number[] = [];
  act(() => root.render(createElement(TurnTopicEntry, {
    turn, open: () => {}, load: async () => [topic], assign: async (id) => { assigned.push(id); return true; },
  })));
  const pointerDown = (node: typeof box | ReturnType<typeof box.querySelector>) => {
    assert.ok(node);
    act(() => { node.dispatchEvent(new window.PointerEvent("pointerdown", { bubbles: true })); });
  };
  const trigger = box.querySelector<HTMLButtonElement>(".turn-topic-add")!;
  const popup = () => box.querySelector(".turn-topic-picker");
  await click();
  pointerDown(popup()); // padding/scrollbar interaction
  act(() => { trigger.dispatchEvent(new window.FocusEvent("focusout", { bubbles: true, relatedTarget: null })); });
  assert.ok(popup());
  pointerDown(popup()!.querySelector("input"));
  assert.ok(popup());
  const option = popup()!.querySelector("button")!;
  pointerDown(option);
  assert.ok(popup());
  await act(async () => option.click());
  assert.deepEqual(assigned, [25]);
  assert.equal(popup(), null);

  await click();
  pointerDown(box); // outside the picker root, without needing any focus change
  assert.equal(popup(), null);
  await click();
  act(() => { box.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  assert.equal(popup(), null);
  assert.equal(window.document.activeElement, trigger);
});

test("unmounting an open picker removes both capture listeners and aborts the load", async (t) => {
  const { box, root, click } = mount(t);
  const add = t.mock.method(window.document, "addEventListener");
  const remove = t.mock.method(window.document, "removeEventListener");
  const turn = { id: 72, domain: "pa", archived: 1 } as Turn;
  let request: AbortSignal | undefined;
  act(() => root.render(createElement(TurnTopicEntry, {
    turn, open: () => {}, load: async (_, signal) => { request = signal; return [topic]; }, assign: async () => true,
  })));
  await click();
  assert.ok(box.querySelector(".turn-topic-picker"));
  act(() => root.render(null));
  assert.equal(request?.aborted, true);
  for (const type of ["pointerdown", "keydown"]) {
    const listener = add.mock.calls.find(({ arguments: args }) => args[0] === type && args[2] === true);
    assert.ok(listener, `${type} capture listener registered`);
    assert.ok(remove.mock.calls.some(({ arguments: args }) => args[0] === type && args[1] === listener.arguments[1] && args[2] === true),
      `${type} capture listener removed`);
  }
});

test("resource opens immediately and coalesces topic invalidations without aborting the in-flight request", async (t) => {
  const { box, root } = mount(t);
  const timers: (() => void)[] = [];
  const originalTimer = window.setTimeout;
  window.setTimeout = ((callback: () => void) => { timers.push(callback); return timers.length; }) as typeof window.setTimeout;
  t.after(() => { window.setTimeout = originalTimer; });
  let notify: (event: AppEvent) => void = () => {};
  const requests: { path: string; signal: AbortSignal; finish: (text: string) => void }[] = [];
  const api = (path: string, init?: RequestInit) => new Promise<Response>((resolve) => {
    requests.push({ path, signal: init!.signal!, finish: (value) => resolve(Response.json(value)) });
  });
  const subscribe = (listener: typeof notify) => { notify = listener; return () => { notify = () => {}; }; };
  function Fixture({ path }: { path: string }) {
    const { data } = useTopicResource<string>(path, api, subscribe, 0);
    return createElement("output", null, data ?? "loading");
  }
  act(() => root.render(createElement(Fixture, { path: "pa" })));
  assert.equal(requests.length, 1);
  assert.equal(timers.length, 0);
  for (let i = 0; i < 10; i++) notify({ type: "subtasks" });
  assert.equal(timers.length, 0);
  notify({ type: "topics" });
  notify({ type: "sync" });
  assert.equal(requests[0].signal.aborted, false);
  assert.equal(timers.length, 0);
  await act(async () => requests[0].finish("first"));
  assert.equal(box.textContent, "first");
  assert.equal(timers.length, 1);
  act(() => timers.shift()!());
  assert.equal(requests.length, 2);
  assert.equal(box.textContent, "first");
  act(() => root.render(createElement(Fixture, { path: "work" })));
  assert.equal(requests[1].signal.aborted, true);
  assert.equal(requests[2].path, "work");
  assert.equal(box.textContent, "loading");
  await act(async () => { requests[2].finish("new space"); requests[1].finish("old space"); });
  assert.equal(box.textContent, "new space");
});
