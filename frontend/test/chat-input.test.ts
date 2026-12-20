// @ts-nocheck — executed directly by Node's test runner.
import { deepEqual, equal } from "node:assert/strict";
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


test("event transitions keep merged user bubbles and deduplicate deltas across reconnect", async () => {
  const { applyChatDelta, reconcileChatHistory, showsChatReply, startChatTurn, upsertChatTurn } =
    await import("../src/lib/chat-queue.ts");
  const first = { id: 1, content: "前一条", reply: "", queue_state: "queued" };
  const anchor = { id: 2, content: "后一条", reply: "", queue_state: "running" };
  const withdrawn = { id: 3, reply: "", queue_state: "queued" };
  let turns = upsertChatTurn([first, withdrawn], first);
  turns = startChatTurn(turns, anchor, [1]);
  equal(turns[0].merged_into_id, 2);
  equal(showsChatReply(turns[0]), false);
  equal(showsChatReply(turns[1]), true);
  turns = applyChatDelta(turns, 2, 0, "😀文字");
  turns = reconcileChatHistory(turns, [turns[0], anchor], [], { id: 2, text: "😀文字" });
  turns = applyChatDelta(turns, 2, 2, "文字続");
  deepEqual(turns.map((turn) => [turn.id, turn.reply]), [[1, ""], [2, "😀文字続"]]);
  turns = upsertChatTurn(turns, { ...anchor, reply: "最终答复", queue_state: "done" });
  deepEqual(applyChatDelta(turns, 2, 4, "迟到"), turns);
});
