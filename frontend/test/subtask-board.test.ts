import assert from "node:assert/strict";
import test from "node:test";
import { boardGroupView, groupBoardTasks, matchesBoardFilter, type BoardStatus } from "../src/lib/subtask-board.ts";

const task = (id: number, message_id?: number, depends_on?: number[], status: BoardStatus = "done") => ({
  id, message_id, depends_on, status,
});
const ids = (rows: { task: { id: number } }[]) => rows.map(({ task }) => task.id);

test("dependency chains and dispatch peers merge transitively across rounds", () => {
  const tasks = [task(6, 30, [4]), task(5, 20), task(2, 10), task(3, 10, [2]),
    { ...task(4, 20, [3]), dependency_mode: "pipeline" }];
  const groups = groupBoardTasks(tasks);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].kind, "pipeline");
  assert.deepEqual(ids(groups[0].tasks), [2, 5, 3, 4, 6]);
  assert.deepEqual(groupBoardTasks(tasks.toReversed()), groups);
});

test("same-round parallel tasks sort by ID; singleton has no group shell", () => {
  const groups = groupBoardTasks([task(2, 10), task(10, 10), task(9), task(3, 10), task(1)]);
  assert.deepEqual(groups.map(group => [group.kind, ids(group.tasks)]), [
    ["dispatch", [2, 3, 10]], ["single", [9]], ["single", [1]],
  ]);
});

test("ignores invalid or missing dispatch IDs; reads legacy dependencies and valid source IDs", () => {
  const groups = groupBoardTasks([
    task(1, 0), { ...task(2, 0), anchor_message_id: 40 },
    { ...task(3, -20), source_message_id: 4 }, { ...task(4), source_message_id: 4 },
    { ...task(5), depends_on_json: '["2",2,true,5,123,-1]' },
    { ...task(6, NaN), depends_on_json: "invalid" },
    { ...task(7, 25), depends_on_json: "[123]" }, { ...task(8, 0), depends_on_json: "[123]" },
  ]);
  assert.deepEqual(groups.map(group => ids(group.tasks)), [[8], [7], [6], [2, 5], [3, 4], [1]]);
  assert.deepEqual(groups[3].tasks[1].dependencies, [2, 123]);
  assert.equal(groups[3].kind, "dependency");
});

test("topological order has upstream first even when IDs are reversed and parents converge", () => {
  const [group] = groupBoardTasks([task(1, 30, [9, 4]), task(9, 2, [4]), task(4, 8)]);
  assert.deepEqual(ids(group.tasks), [4, 9, 1]);
});

test("cycles, self-dependencies and duplicates cannot remove rows or cause loops", () => {
  const tasks = [task(3, 10, [3, 2, 2]), task(1, 10), task(2, 20, [3]), task(4, undefined, [4])];
  const groups = groupBoardTasks(tasks);
  assert.deepEqual(groups.map(group => ids(group.tasks)), [[4], [1, 2, 3]]);
  assert.deepEqual(groups[1].tasks[2].dependencies, [2]);
  assert.deepEqual(groupBoardTasks(tasks.toReversed()), groups);
});

test("filter collapses non-matches, expands context in place and keeps topology", () => {
  const [group] = groupBoardTasks([task(1, 10, [], "done"), task(2, 10, [1], "running"),
    task(3, 10, [2], "done"), task(4, 10, [3], "queued"), task(5, 10, [4], "waiting_approval")]);
  const collapsed = boardGroupView(group, "active");
  assert.equal(collapsed.matched, 3);
  assert.equal(collapsed.contextIndex, 0);
  assert.deepEqual(ids(collapsed.rows), [2, 4, 5]);
  assert.deepEqual(ids(collapsed.context), [1, 3]);
  const expanded = boardGroupView(group, "active", true);
  assert.deepEqual(expanded.rows.map(row => row.matches), [false, true, false, true, true]);
  assert.deepEqual(ids(expanded.rows), ids(group.tasks));
  assert.equal(boardGroupView(group, "error").matched, 0);
  assert.equal(boardGroupView(group, "all").contextIndex, -1);
  assert.equal(boardGroupView(group, "done").contextIndex, 1);
  assert.ok(matchesBoardFilter("cancelled", "error"));
  assert.ok(matchesBoardFilter("failed", "error"));
});
