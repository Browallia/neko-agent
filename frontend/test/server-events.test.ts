import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useEffect } from "react";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  localStorage: window.localStorage,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(["../lib/event-stream", "../lib/agent-token"].includes(specifier) ? specifier + ".ts" : specifier, context);
  },
});
const { useEvents } = await import("../src/hooks/use-events.ts");
loader.deregister();

function setup(t: TestContext, failures: Set<number>) {
  const root = createRoot(window.document.createElement("div"));
  t.after(() => act(() => root.unmount()));
  const publish: string[] = [];
  const timers = new Map<number, { run: () => void; delay: number }>();
  let nextTimer = 0;
  t.mock.method(window, "setTimeout", (run: () => void, delay: number) => {
    const id = ++nextTimer;
    timers.set(id, { run, delay });
    return id;
  });
  t.mock.method(window, "clearTimeout", (id: number) => { timers.delete(id); });
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  let attempt = 0;
  const api = async () => {
    if (failures.has(++attempt)) throw new Error("backend is restarting");
    return new Response(new ReadableStream<Uint8Array>({ start(controller) { stream = controller; } }));
  };
  function View() {
    const subscribe = useEvents(true, api);
    useEffect(() => subscribe((event) => { publish.push(event.type); }), [subscribe]);
    return null;
  }
  const frame = (type: string) => stream.enqueue(
    new TextEncoder().encode("data: " + JSON.stringify({ type }) + "\n\n"),
  );
  const flush = () => new Promise<void>((resolve) => setImmediate(resolve));
  const runTimer = (delay: number) => {
    const timer = [...timers].find(([, timer]) => timer.delay === delay);
    assert.ok(timer, `expected timer for ${delay}ms`);
    timers.delete(timer[0]);
    timer[1].run();
  };
  return {
    render: () => act(async () => { root.render(createElement(View)); }),
    publish, timers, frame, flush, runTimer, closeStream: () => stream.close(),
  };
}

test("planned restart reconnects quickly and a new sync restores the normal retry delay", async (t) => {
  const { render, publish, timers, frame, flush, runTimer, closeStream } = setup(t, new Set([2]));
  await render();
  frame("sync");
  frame("server_restarting");
  await flush();
  assert.deepEqual(publish, ["sync", "server_restarting"]);
  runTimer(500);
  await flush();
  assert.equal(publish.at(-1), "server_restarting");

  runTimer(1000);
  await flush();
  frame("sync");
  closeStream();
  await flush();
  assert.deepEqual(publish, ["sync", "server_restarting", "sync", "offline"]);
  assert.deepEqual([...timers.values()].map(({ delay }) => delay), [1000]);
});

test("restart times out even while a reconnect is pending and recovers on sync", async (t) => {
  const { render, publish, timers, frame, flush, runTimer, closeStream } = setup(t, new Set([2]));
  await render();
  frame("sync");
  frame("server_restarting");
  await flush();
  runTimer(500);
  await flush();
  runTimer(1000);
  await flush();
  frame("server_restarting");
  await flush();
  assert.deepEqual(publish, ["sync", "server_restarting"]);
  assert.equal([...timers.values()].filter(({ delay }) => delay === 30_000).length, 1);
  runTimer(2000);
  await flush();
  runTimer(30_000);
  assert.deepEqual(publish, ["sync", "server_restarting", "offline"]);

  frame("server_restarting");
  await flush();
  assert.ok(!publish.slice(2).includes("server_restarting"));
  runTimer(4000);
  await flush();
  frame("sync");
  closeStream();
  await flush();
  assert.deepEqual(publish.slice(-2), ["sync", "offline"]);
  assert.deepEqual([...timers.values()].map(({ delay }) => delay), [1000]);
});
