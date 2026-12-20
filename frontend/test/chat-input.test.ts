// @ts-nocheck — executed directly by Node's test runner.
import { deepEqual, equal } from "node:assert/strict";
import { test } from "node:test";
import { ChatQueue, clipboardImages } from "../src/lib/chat-input.ts";

test("clipboard selects an image item, falls back to files and ignores plain text", () => {
  const image = new File(["image"], "screenshot.png", { type: "image/png" });
  const text = { kind: "string", type: "text/plain" };
  const item = { kind: "file", type: "image/png", getAsFile: () => image };
  deepEqual(clipboardImages({ items: [text, item], files: [] }), [image]);
  deepEqual(clipboardImages({ items: [text, { ...item, getAsFile: () => null }], files: [image] }), [image]);
  deepEqual(clipboardImages({ items: [text], files: [] }), []);
});

test("busy chat queues follow-ups in order and allows removing pending inputs", async () => {
  let visible = [];
  const queue = new ChatQueue((items) => { visible = items; });
  const recorded = [];
  const { promise, resolve } = Promise.withResolvers();
  queue.enqueue("active", async (value) => { recorded.push(value); await promise; });
  queue.enqueue("remove", async (value) => { recorded.push(value); });
  const picture = new File(["image"], "follow-up.png", { type: "image/png" });
  queue.enqueue(picture, async (value) => { recorded.push(value); });
  const completed = Promise.withResolvers();
  queue.enqueue("last", async (value) => { recorded.push(value); completed.resolve(); });
  deepEqual(visible.map(({ value }) => value), ["remove", picture, "last"]);
  queue.remove(visible[0].id);
  deepEqual(recorded, ["active"]);
  resolve();
  await completed.promise;
  deepEqual(recorded, ["active", picture, "last"]);
  deepEqual(visible, []);
});

test("SSE parser handles split JSON, multiline payloads, heartbeats and CRLF", async () => {
  const { readEvents } = await import("../src/lib/event-stream.ts");
  const encoder = new TextEncoder();
  const chunks = [": heartbeat\r\n\r\ndata: {\"delta\":", "\"截图\"}\r\n\r\n", "data: {\n", "data: \"done\":true}\n\n"];
  const stream = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  const result = [];
  for await (const event of readEvents(new Response(stream))) result.push(event);
  deepEqual(result, [{ delta: "截图" }, { done: true }]);
});


test("pausing on stop retains queued follow-ups without auto-sending until resumed", async () => {
  let visible = [];
  let state = { running: false, paused: false };
  const queue = new ChatQueue((items, nextState) => {
    visible = items;
    state = nextState;
  });
  const recorded = [];
  const first = Promise.withResolvers();
  const thirdDone = Promise.withResolvers();
  queue.enqueue("first", async (value) => {
    recorded.push(value);
    return await first.promise;
  });
  queue.enqueue("second", async (value) => {
    recorded.push(value);
    return true;
  });
  queue.enqueue("third", async (value) => {
    recorded.push(value);
    thirdDone.resolve();
    return true;
  });

  // Simulate user clicking stop while first is running
  queue.pause();
  first.resolve(false);
  await new Promise((r) => setTimeout(r, 10));

  deepEqual(recorded, ["first"]);
  deepEqual(visible.map(({ value }) => value), ["second", "third"]);
  equal(state.running, false);
  equal(state.paused, true);

  // Resume sends remaining items in order
  queue.resume();
  await thirdDone.promise;
  await new Promise((r) => setTimeout(r, 10));
  deepEqual(recorded, ["first", "second", "third"]);
  deepEqual(visible, []);
  equal(state.running, false);
  equal(state.paused, false);
});

test("network failure or 401 pauses queue, keeps pending items, and keeps busy steady between successes", async () => {
  const runningHistory = [];
  let visible = [];
  let state = { running: false, paused: false };
  const queue = new ChatQueue((items, nextState) => {
    visible = items;
    state = nextState;
    runningHistory.push(nextState.running);
  });
  const recorded = [];
  const first = Promise.withResolvers();
  queue.enqueue("ok1", async (v) => {
    recorded.push(v);
    await first.promise;
    return true;
  });
  queue.enqueue("fail401", async (v) => {
    recorded.push(v);
    return false;
  });
  queue.enqueue("held", async (v) => {
    recorded.push(v);
    return true;
  });
  first.resolve();
  await new Promise((r) => setTimeout(r, 15));

  deepEqual(recorded, ["ok1", "fail401"]);
  deepEqual(visible.map(({ value }) => value), ["held"]);
  equal(state.running, false);
  equal(state.paused, true);
  // running turned true once and stayed true across ok1 -> fail401 without flickering false in between
  equal(runningHistory.filter((v, i) => i > 0 && v === false && runningHistory[i - 1] === true).length, 1);
});

test("uncaught exception in queue runner does not leave queue stuck running or leak empty pending", async () => {
  let visible = [];
  let state = { running: false, paused: false };
  const queue = new ChatQueue((items, nextState) => {
    visible = items;
    state = nextState;
  });
  queue.enqueue("boom", async () => {
    throw new Error("unexpected");
  });
  await new Promise((r) => setTimeout(r, 15));
  deepEqual(visible, []);
  equal(state.running, false);
  equal(state.paused, false);

  // Subsequent enqueue still works cleanly
  const done = Promise.withResolvers();
  queue.enqueue("recovered", async () => {
    done.resolve();
    return true;
  });
  await done.promise;
  await new Promise((r) => setTimeout(r, 10));
  deepEqual(visible, []);
  equal(state.running, false);
});


test("enqueue while running and paused never deadlocks pending queue", async () => {
  let visible = [];
  let state = { running: false, paused: false };
  const queue = new ChatQueue((items, nextState) => {
    visible = items;
    state = nextState;
  });
  const recorded = [];
  const first = Promise.withResolvers();
  const secondDone = Promise.withResolvers();

  queue.enqueue("first", async (v) => {
    recorded.push(v);
    await first.promise;
    return true;
  });
  queue.pause();
  // User sends a fresh message while previous request is still winding down after pause()
  queue.enqueue("second", async (v) => {
    recorded.push(v);
    secondDone.resolve();
    return true;
  });
  first.resolve();
  await secondDone.promise;
  await new Promise((r) => setTimeout(r, 15));

  deepEqual(recorded, ["first", "second"]);
  deepEqual(visible, []);
  equal(state.running, false);
  equal(state.paused, false);
});
