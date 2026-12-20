// @ts-nocheck — executed directly by Node's test runner.
import { deepEqual } from "node:assert/strict";
import { test } from "node:test";
import { clipboardImages } from "../src/lib/chat-input.ts";

test("clipboard selects an image item, falls back to files and ignores plain text", () => {
  const image = new File(["image"], "screenshot.png", { type: "image/png" });
  const text = { kind: "string", type: "text/plain" };
  const item = { kind: "file", type: "image/png", getAsFile: () => image };
  deepEqual(clipboardImages({ items: [text, item], files: [] }), [image]);
  deepEqual(clipboardImages({ items: [text, { ...item, getAsFile: () => null }], files: [image] }), [image]);
  deepEqual(clipboardImages({ items: [text], files: [] }), []);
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
