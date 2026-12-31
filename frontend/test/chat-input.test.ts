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

test("only selection quotes include quoted_text in JSON and multipart requests", async () => {
  const { postChat } = await import("../src/lib/chat-input.ts");
  const quote = { reply_to: 2, quoted_role: "assistant", quoted_text: "摘录" };
  const file = new File(["attachment"], "note.txt");
  for (const attachments of [[], [file]]) {
    for (const is_excerpt of [undefined, true]) {
      await postChat(async (path, { body }) => {
        deepEqual(path, attachments.length ? "chat/upload" : "chat/send");
        const fields = body instanceof FormData ? Object.fromEntries(body) : JSON.parse(body);
        deepEqual(Number(fields.reply_to), quote.reply_to);
        deepEqual(fields.quoted_role, quote.quoted_role);
        deepEqual(fields.quoted_text, is_excerpt ? quote.quoted_text : undefined);
        return Response.json({ turn: {} });
      }, { text: "继续", selected: "local", attachments, reference: { ...quote, is_excerpt } });
    }
  }
});
