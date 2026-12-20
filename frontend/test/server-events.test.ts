import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useEffect } from "react";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "../lib/event-stream" ? specifier + ".ts" : specifier, context);
  },
});
const { useEvents } = await import("../src/hooks/use-events.ts");
loader.deregister();

test("planned restart reconnects quickly and a new sync restores the normal retry delay", async (t) => {
  const root = createRoot(window.document.createElement("div"));
  t.after(() => act(() => root.unmount()));
  const publish: string[] = [];
  const timers: { run: () => void; delay: number }[] = [];
  t.mock.method(window, "setTimeout", (run: () => void, delay: number) => {
    timers.push({ run, delay });
    return timers.length;
  });
  t.mock.method(window, "clearTimeout", () => {});
  let stream: ReadableStreamDefaultController<Uint8Array>;
  let attempt = 0;
  const api = async () => {
    if (++attempt === 2) throw new Error("backend is restarting");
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

  await act(async () => { root.render(createElement(View)); });
  frame("sync");
  frame("server_restarting");
  await flush();
  assert.deepEqual(publish, ["sync", "server_restarting"]);
  assert.equal(timers[0].delay, 500);
  timers[0].run();
  await flush();
  assert.equal(timers[1].delay, 1000);
  assert.equal(publish.at(-1), "server_restarting");

  timers[1].run();
  await flush();
  frame("sync");
  stream.close();
  await flush();
  assert.deepEqual(publish, ["sync", "server_restarting", "sync", "offline"]);
  assert.equal(timers[2].delay, 1000);
});
