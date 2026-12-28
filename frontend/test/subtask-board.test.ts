import assert from "node:assert/strict";
import test from "node:test";
import { boardGroupProgress, boardGroupView, boardStatusLabels, groupBoardTasks, matchesBoardFilter, type BoardStatus } from "../src/lib/subtask-board.ts";
import { groupMessageSubtasks } from "../src/lib/subtask-dependencies.ts";

const task = (id: number, message_id?: number, depends_on?: number[], status: BoardStatus = "done") => ({
  id, message_id, depends_on, status,
});
const ids = (rows: { task: { id: number } }[]) => rows.map(({ task }) => task.id);

test("cross-round dependency chains stay separate from other chains and peers dispatched in the same round", () => {
  const tasks = [
    task(10, 30, [6]), task(9, 30, [5]), task(8, 30),
    { ...task(6, 20, [3]), dependency_mode: "pipeline" }, task(5, 20, [2]), task(4, 20),
    task(3, 10), task(2, 10),
  ];
  const groups = groupBoardTasks(tasks);
  assert.deepEqual(groups.map(group => [group.id, group.kind, ids(group.tasks)]), [
    [3, "pipeline", [3, 6, 10]], [2, "dependency", [2, 5, 9]], [8, "single", [8]], [4, "single", [4]],
  ]);
  assert.equal(groups[0].titleTask.id, 3);
  assert.deepEqual(groupBoardTasks(tasks.toReversed()), groups);
  assert.deepEqual(groups.toSorted((a, b) => a.id - b.id).map(group => [group.id, ids(group.tasks)]),
    groupMessageSubtasks(tasks).map(group => [group.id, group.tasks.map(task => task.id)]));
});

test("the historical 19-task case in #619 splits into four flows and one independent task", () => {
  const tasks = [
    task(594, 1340), task(597, 1350), task(598, 1350), task(599, 1350),
    task(600, 1352, [594]), task(601, 1356, [599]),
    task(604, 1364, [597]), task(605, 1364, [598]), task(606, 1364, [600]), task(607, 1364, [601]),
    task(608, 1364, [604]), task(609, 1364, [605]), task(610, 1364, [607]),
    task(612, 1369), task(613, 1369, [597]), task(614, 1369, [598]), task(615, 1369, [600]),
    task(616, 1369, [613]), task(617, 1369, [614]),
  ];
  assert.deepEqual(groupBoardTasks(tasks).map(group => ids(group.tasks)), [
    [598, 605, 609, 614, 617], [597, 604, 608, 613, 616], [594, 600, 606, 615], [612], [599, 601, 607, 610],
  ]);
});

test("same-round tasks without dependencies stay independent, including legacy source message IDs", () => {
  const groups = groupBoardTasks([
    task(2, 10), task(10, 10), task(3, 10),
    { ...task(9), source_message_id: 10 }, { ...task(1), source_message_id: 10 },
  ]);
  assert.deepEqual(groups.map(group => [group.kind, ids(group.tasks)]), [
    ["single", [10]], ["single", [9]], ["single", [3]], ["single", [2]], ["single", [1]],
  ]);
});

test("legacy JSON dependencies group loaded tasks and retain missing references without joining peers", () => {
  const groups = groupBoardTasks([
    task(2), { ...task(5), depends_on_json: '["2",2,true,5,123,-1]' },
    { ...task(6), depends_on_json: "invalid" },
    { ...task(7), depends_on_json: "[123]" }, { ...task(8), depends_on_json: "[123]" },
  ]);
  assert.deepEqual(groups.map(group => ids(group.tasks)), [[8], [7], [6], [2, 5]]);
  assert.deepEqual(groups[3].tasks[1].dependencies, [2, 123]);
  assert.equal(groups[3].kind, "dependency");
});

test("converging tasks expose parallel starts and use the downstream title", () => {
  const [group] = groupBoardTasks([task(10, 10, [123]), task(2, 30, [10, 8]), task(8, 20)]);
  assert.equal(group.rootCount, 2);
  assert.deepEqual(ids(group.tasks.filter(row => row.isRoot)), [8, 10]);
  assert.deepEqual(group.tasks[1].dependencies, [123]);
  assert.equal(group.titleTask.id, 2);
});

test("topological order has upstream first even when IDs are reversed and parents converge", () => {
  const [group] = groupBoardTasks([task(1, 30, [9, 4]), task(9, 2, [4]), task(4, 8)]);
  assert.deepEqual(ids(group.tasks), [4, 9, 1]);
});

test("cycles, self-dependencies and duplicates cannot remove rows or cause loops", () => {
  const tasks = [task(3, 10, [3, 2, 2]), task(1, 10), task(2, 20, [3]), task(4, undefined, [4])];
  const groups = groupBoardTasks(tasks);
  assert.deepEqual(groups.map(group => ids(group.tasks)), [[4], [2, 3], [1]]);
  assert.deepEqual(groups[1].tasks[1].dependencies, [2]);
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

test("progress counts paused budget, done, failed and cancelled separately for the whole group", () => {
  const [group] = groupBoardTasks([
    task(1, 10), task(2, 20, [1]), task(3, 30, [2], "failed"), task(4, 40, [3], "cancelled"),
    task(5, 50, [2], "paused_budget"),
  ]);
  const active = boardGroupView(group, "active");
  assert.equal(active.matched, 1);
  assert.deepEqual(ids(active.rows), [5]);
  assert.equal(boardGroupView(group, "done").matched, 2);
  assert.equal(boardGroupView(group, "error").matched, 2);
  assert.deepEqual(boardGroupProgress(group), {
    counts: { running: 0, queued: 0, waiting_approval: 0, paused_budget: 1, done: 2, failed: 1, cancelled: 1 },
    completedFraction: 2 / 5,
  });
  assert.equal(boardStatusLabels[active.rows[0].task.status], "已达到 Token 消耗保护上限");
});


test("pipeline groups keep stage order without fabricating dependencies or crossing owners", () => {
  const shared = [3, 1, 2].map(id => ({ ...task(id), pipeline_key: "chain:4" }));
  const groups = groupBoardTasks([...shared, { ...task(4), owner: "plugin", pipeline_key: "chain:4" }]);
  assert.equal(groups.length, 2);
  assert.equal(groups[1].kind, "pipeline");
  assert.deepEqual(ids(groups[1].tasks), [1, 2, 3]);
  assert.ok(groups[1].tasks.every(row => !row.dependencies.length));
});
