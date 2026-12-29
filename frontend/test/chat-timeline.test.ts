import assert from "node:assert/strict";
import test from "node:test";
import type { ReplyMedia, Turn } from "../src/lib/chat-types.ts";
import { applyChatEvent, hasUserBubbleContent, mergeHistoryTurns, showsReply } from "../src/lib/chat-timeline.ts";
import { mergeMessageUpdate, mergeTurn } from "../src/lib/message-update.ts";

const item = (id: string): ReplyMedia => ({
  id, name: id + ".png", mime: "image/png", size_bytes: 68, width: 1, height: 1,
});
const turn = (id: number, status: Turn["steer_status"]) => ({
  id, content: "预览图", reply: "", steer_status: status, created_at: "", archived: 0, filed: 0,
}) as Turn;

test("an empty system record has no user bubble, but attachment-only user turns do", () => {
  const empty = { ...turn(1, undefined), content: "", attachment: null };
  assert.equal(hasUserBubbleContent({ ...empty, system_record: 1 }), false);
  assert.equal(hasUserBubbleContent({ ...empty, content: " \n " }), false);
  assert.equal(hasUserBubbleContent({ ...empty, attachment: "legacy.txt", system_record: 1 }), false);
  assert.equal(hasUserBubbleContent({ ...empty, attachment: "legacy.txt" }), true);
  assert.equal(hasUserBubbleContent({ ...empty, attachments: [{ name: "notes.txt", mime: "text/plain" }] }), true);
  assert.equal(hasUserBubbleContent(turn(2, undefined)), true);
});

test("historical merged turns keep their user bubble without an empty reply", () => {
  const earlier = { ...turn(1, "merged"), merged_into_id: 2 };
  const anchor = { ...turn(2, "done"), reply: "原有回复" };
  const timeline = mergeHistoryTurns([], [earlier, anchor]);
  assert.deepEqual(timeline.filter(hasUserBubbleContent), [earlier, anchor]);
  assert.deepEqual(timeline.filter(showsReply), [anchor]);
});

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

test("steer snapshots preserve concurrent images on both sides up to the gallery limit", () => {
  const [a, b, c, d, e] = ["a", "b", "c", "d", "e"].map(item);
  const timeline = [
    { ...turn(1, "running"), reply_media: [b, d, e] },
    { ...turn(2, "queued"), reply_media: [c] },
  ];
  for (const cursorId of [1, 2]) {
    const steered = applyChatEvent(timeline, { id: cursorId, seq: 0, status: "" }, {
      type: "chat_steered", id: 2, from_id: 1, turn: { ...turn(2, "running"), reply_media: [a, b] },
    });
    assert.equal(steered[0].reply_media, undefined);
    assert.deepEqual(steered[1].reply_media, [a, b, c, d]);
  }
});

test("a fetching refresh preserves realtime streaming media and completed snapshots replace it", () => {
  const previous = { ...turn(1, "running"), reply_media: [item("a"), item("b")] };
  const incoming = { ...turn(1, "running"), reply_media: [item("a"), item("c")] };
  assert.deepEqual(mergeTurn(previous, incoming, 1).reply_media, [item("a"), item("b"), item("c")]);
  const completed = { ...incoming, steer_status: "done" } as Turn;
  assert.deepEqual(mergeTurn(previous, completed).reply_media, [item("a"), item("c")]);
});

test("live Wiki save results add the created page to a pending tool trace", () => {
  const cursor = { id: 1, seq: 0, status: "" };
  const call = { id: "save", name: "save_to_wiki", arguments: { content: "笔记正文" } };
  const started = applyChatEvent([turn(1, "running")], cursor, {
    type: "chat_meta", id: 1, tool_call: call,
  });
  const wikiPage = { id: 71, title: "缓存核验手记" };
  const done = applyChatEvent(started, cursor, {
    type: "chat_meta", id: 1,
    tool_result: { id: call.id, name: call.name, ok: true, summary: "已写入 Wiki", wiki_page: wikiPage },
  });
  assert.equal(started[0].tool_calls?.[0].pending, true);
  assert.equal(done[0].tool_calls?.[0].pending, false);
  assert.deepEqual(done[0].tool_calls?.[0].wiki_page, wikiPage);
});

test("indexing places an SSE-updated historical decision in order and keeps its newer state", () => {
  const pending = { ...turn(4, undefined), decision: { status: "pending", state_version: 1 } } as Turn;
  const resolved = { ...pending, decision: { ...pending.decision!, status: "resolved", state_version: 2 } } as Turn;
  const earlier = [turn(1, undefined), turn(3, undefined), pending, turn(99, undefined)];
  const indexed = [turn(100, undefined), turn(101, undefined)];
  const duringIndexing = mergeMessageUpdate(indexed, resolved);
  assert.deepEqual(duringIndexing.map(item => item.id), [4, 100, 101]);

  const merged = mergeHistoryTurns(duringIndexing, earlier);
  assert.deepEqual(merged.map(item => item.id), [1, 3, 4, 99, 100, 101]);
  assert.equal(merged[2], resolved);
});

test("two projects keep their own cards when a progress update arrives", () => {
  let timeline = [turn(1, "running")];
  for (const [id, title] of [["a", "first"], ["b", "second"], ["a", "updated"]]) {
    timeline = applyChatEvent(timeline, { id: 1, seq: 0, status: "" }, {
      type: "chat_meta", id: 1,
      ui_card: { plugin_id: "demo", view_id: "progress", mode: "declarative", title, deep_link: "#projects/" + id },
    });
  }
  assert.deepEqual(timeline[0].ui_cards?.map(card => card.title), ["updated", "second"]);
});

test("a quiet plugin turn leaves no empty reply or duplicate tool chips", () => {
  const previous = turn(1, "done");
  const current = { ...turn(2, "running"), system_record: 1, content: "" };
  const done = { ...current, steer_status: "done" as const, context_kind: "silent_event" };
  const event = { type: "chat_done" as const, id: 2, turn: done };
  assert.deepEqual(applyChatEvent([previous, current], { id: 2, status: "" }, event), [previous]);
});

test("steering a background event removes its empty row and keeps the user's reply", () => {
  const cursor = { id: 1, seq: 0, status: "" };
  const event = { ...turn(1, "running"), system_record: 1, content: "", context_kind: "plugin_event" };
  const result = applyChatEvent([event, turn(2, "queued")], cursor, {
    type: "chat_steered", id: 2, from_id: 1, turn: turn(2, "running"),
  });
  assert.deepEqual(result.map(t => t.id), [2]);
  const done = applyChatEvent(result, { ...cursor, id: 2 }, {
    type: "chat_done", id: 2, turn: { ...turn(2, "done"), reply: "收到" },
  });
  assert.equal(done[0].reply, "收到");
});
