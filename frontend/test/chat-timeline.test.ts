import assert from "node:assert/strict";
import test from "node:test";
import type { ReplyMedia, Turn } from "../src/lib/chat-types.ts";
import { applyChatEvent } from "../src/lib/chat-timeline.ts";

const item = (id: string): ReplyMedia => ({
  id, name: id + ".png", mime: "image/png", size_bytes: 68, width: 1, height: 1,
});
const turn = (id: number, status: Turn["steer_status"]) => ({
  id, content: "预览图", reply: "", steer_status: status, created_at: "", archived: 0, filed: 0,
}) as Turn;

test("live reply images deduplicate, move on steer and converge with the final snapshot", () => {
  const a = item("img_a");
  const b = item("img_b");
  const cursor = { id: 1, seq: 0, status: "" };
  const mediaEvent = { type: "chat_meta" as const, id: 1, reply_media: a };
  let timeline = [turn(1, "running"), turn(2, "queued")];
  timeline = applyChatEvent(timeline, cursor, mediaEvent);
  timeline = applyChatEvent(timeline, cursor, mediaEvent);
  assert.deepEqual(timeline[0].reply_media, [a]);
  timeline = applyChatEvent(timeline, cursor, { type: "chat_steered", id: 2, from_id: 1 });
  assert.equal(timeline[0].reply_media, undefined);
  assert.deepEqual(timeline[1].reply_media, [a]);
  timeline = applyChatEvent(timeline, { ...cursor, id: 2 }, { ...mediaEvent, reply_media: b });
  assert.deepEqual(timeline[1].reply_media, [a, b]);
  timeline = applyChatEvent(timeline, { ...cursor, id: 2 }, {
    type: "chat_done", id: 2, turn: { ...turn(2, "done"), reply_media: [b] },
  });
  assert.deepEqual(timeline[1].reply_media, [b]);
});
