import assert from "node:assert/strict";
import test from "node:test";
import { canUndoForget, contentAfterForgetting, currentMemoryEntry, isMissingMemoryRoute, memoryRefLabel, memoryRefs,
  sameMemoryVersion, type MemoryView } from "../src/lib/memory-trust.ts";
import { wikiLineDiff } from "../src/lib/wiki/wiki-diff.ts";
import { parseWikiHash, wikiHash } from "../src/lib/wiki/wiki-route.ts";

const entry = { text: "回复尽量简短", line_no: 3, source_type: "user_chat", source_message_id: 9 };
const view: MemoryView = {
  kind: "behavior", content: "# 回复习惯\r\n\r\n  * 回复尽量简短\r\n- 保留清单", entries: [entry],
  latest_snapshot_id: 20, can_undo: true,
};

test("references are bounded, keep historical Wiki versions and omit empty matches", () => {
  const note = { kind: "wiki", title: "笔记", page_id: 42, as_of: "2026-05-01" };
  const prefs = { kind: "profile", text: "常驻上海" };
  const refs = memoryRefs([null, false, { ...note, page_id: -1 }, { ...note, as_of: [] }, { ...prefs, text: " " }, note, prefs]);
  assert.deepEqual(refs, [note, prefs]);
  assert.equal(memoryRefLabel(refs), "1 条偏好 · 1 篇笔记");
  assert.equal(memoryRefLabel([]), "");
  assert.equal(memoryRefs(Array.from({ length: 12 }, () => note)).length, 8);
  assert.deepEqual(memoryRefs(null), []);
});

test("only a unique exact current entry may be edited; undo checks both the receipt and text", () => {
  assert.equal(currentMemoryEntry(view, entry.text), entry);
  assert.equal(currentMemoryEntry(view, "尽量简短"), undefined);
  assert.equal(currentMemoryEntry({ ...view, entries: [entry, { ...entry, line_no: 4 }] }, entry.text), undefined);
  const expected = contentAfterForgetting(view, entry);
  assert.equal(expected, "# 回复习惯\r\n\r\n- 保留清单");
  assert.equal(contentAfterForgetting(view, { ...entry, line_no: 2 }), undefined);
  const updated = { ...view, content: expected!, latest_snapshot_id: 21 };
  const receipt = { snapshot_id: 21, undo_snapshot_id: 20 };
  assert.equal(canUndoForget(updated, receipt, expected), true);
  assert.equal(canUndoForget({ ...updated, latest_snapshot_id: 22 }, receipt, expected), false);
  assert.equal(canUndoForget({ ...updated, content: "外部改动" }, receipt, expected), false);
  assert.equal(canUndoForget(updated, { ...receipt, undo_snapshot_id: null }, expected), false);
  assert.equal(sameMemoryVersion(view, { ...view, content: "外部改动" }), false);
});

test("only the structured unavailable-model response offers skip-and-restore", () => {
  const valid = { status: 409, detail: { invalid_routes: [{ text: "任务使用旧模型" }] } };
  assert.equal(isMissingMemoryRoute(valid), true);
  assert.equal(isMissingMemoryRoute({ ...valid, status: 500 }), false);
  assert.equal(isMissingMemoryRoute({ ...valid, detail: {} }), false);
  assert.equal(isMissingMemoryRoute(null), false);
});

test("Wiki version navigation round trips and history always takes precedence over editing", () => {
  const asOf = "2026-12-25T13:20:00+08:00";
  const route = { kind: "page" as const, id: 12, asOf };
  assert.deepEqual(parseWikiHash(wikiHash(route)), route);
  assert.deepEqual(parseWikiHash(wikiHash({ ...route, edit: true }) + "&edit=1"), route);
  assert.equal(wikiHash({ kind: "page", id: 12 }), "#wiki/page/12");
});

test("Wiki textual comparison keeps order, omits unchanged lines and handles missing fields", () => {
  assert.deepEqual(wikiLineDiff("头\n旧一\n相同\n旧二\n尾", "头\n新一\n相同\n新二\n尾"), [
    { added: ["新一"], removed: ["旧一"] }, { added: ["新二"], removed: ["旧二"] },
  ]);
  assert.deepEqual(wikiLineDiff("旧摘要", ""), [{ added: [], removed: ["旧摘要"] }]);
  assert.deepEqual(wikiLineDiff("", "新摘要"), [{ added: ["新摘要"], removed: [] }]);
  assert.deepEqual(wikiLineDiff("第一行\r\n第二行", "第一行\n第二行"), []);
  const diff = wikiLineDiff("旧\n".repeat(1000), "新\n".repeat(1000));
  assert.equal(diff[0].removed.length, 1000);
  assert.equal(diff[0].added.length, 1000);
});
