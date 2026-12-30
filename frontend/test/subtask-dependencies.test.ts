import assert from "node:assert/strict";
import test from "node:test";
import { groupMessageSubtasks } from "../src/lib/subtask-dependencies.ts";

type Task = Parameters<typeof groupMessageSubtasks>[0][number];
const groupIds = (tasks: readonly Task[]) => groupMessageSubtasks(tasks).map(group => [
  group.id, group.tasks.map(task => task.id),
]);

test("empty and single-task messages never need a dependency track", () => {
  assert.deepEqual(groupIds([]), []);
  assert.deepEqual(groupIds([{ id: 8 }]), [[8, [8]]]);
});

test("parallel dispatch peers stay independent, even in pipeline mode", () => {
  const tasks = [4, 2, 9].map(id => ({ id, message_id: 100, dependency_mode: "pipeline" }));
  assert.deepEqual(groupIds(tasks), [[2, [2]], [4, [4]], [9, [9]]]);
});

test("two-step dependencies take precedence over task ID order", () => {
  assert.deepEqual(groupIds([{ id: 2, depends_on: [9] }, { id: 9 }]), [[2, [9, 2]]]);
});

test("a multi-step dependency chain forms one transitive component", () => {
  const tasks = [{ id: 5, depends_on: [3] }, { id: 1, depends_on: [5] }, { id: 3 }, { id: 8, depends_on: [1] }];
  assert.deepEqual(groupIds(tasks), [[1, [3, 5, 1, 8]]]);
});

test("branching and converging DAGs choose the lowest currently ready ID", () => {
  const tasks = [
    { id: 8, depends_on: [5, 2, 9] }, { id: 5, depends_on: [1] }, { id: 9 },
    { id: 2, depends_on: [1] }, { id: 1 },
  ];
  assert.deepEqual(groupIds(tasks), [[1, [1, 2, 5, 9, 8]]]);
  assert.deepEqual(groupIds(tasks.toReversed()), groupIds(tasks));
});

test("out-of-message dependencies neither join peers nor block local topological sorting", () => {
  const external = { id: 100, depends_on: [2] };
  const tasks = [{ id: 3, depends_on: [5, external.id] }, { id: 2, depends_on: [external.id] }, { id: 5 }];
  assert.deepEqual(groupIds(tasks), [[2, [2]], [3, [5, 3]]]);
  assert.deepEqual(groupIds([external]), [[100, [100]]]);
});

test("JSON dependencies are decoded, validated and deduplicated; an explicit array wins", () => {
  const tasks = [
    { id: 5, depends_on: null, depends_on_json: '["1",1,true,5,99,-1,1.5]' }, { id: 1 },
    { id: 2, depends_on_json: "not json" }, { id: 3, depends_on_json: '{"id":1}' },
    { id: 4, depends_on: [], depends_on_json: "[1]" },
    { id: 7, depends_on: [5], depends_on_json: "[4]" },
  ];
  assert.deepEqual(groupIds(tasks), [[1, [1, 5, 7]], [2, [2]], [3, [3]], [4, [4]]]);
});

test("mixed groups and cards sort by component minimum ID without mutating input", () => {
  const tasks = Object.freeze([
    { id: 12, depends_on: Object.freeze([8, 4]) }, { id: 8 }, { id: 4 },
    { id: 3 }, { id: 9, depends_on: Object.freeze([6]) }, { id: 1, depends_on: Object.freeze([9]) },
    { id: 6 }, { id: 10 },
  ].map(task => Object.freeze(task)));
  const expected = [[1, [6, 9, 1]], [3, [3]], [4, [4, 8, 12]], [10, [10]]];
  assert.deepEqual(groupIds(tasks), expected);
  assert.deepEqual(groupIds(tasks.toReversed()), expected);
  assert.equal(groupMessageSubtasks(tasks)[2].tasks[2], tasks[0]);
});

test("cyclic data retains unresolved tasks in ID order; self-references do not create a track", () => {
  const tasks = [{ id: 7, depends_on: [4] }, { id: 4, depends_on: [7, 9] }, { id: 9 }, { id: 2, depends_on: [2] }];
  assert.deepEqual(groupIds(tasks), [[2, [2]], [4, [9, 4, 7]]]);
  assert.deepEqual(groupIds(tasks.toReversed()), groupIds(tasks));
});

test("pipeline peers merge with dependency edges but not independent or other-owner tasks", () => {
  const tasks = [
    { id: 7, pipeline_key: "review", depends_on: [9] }, { id: 2, pipeline_key: "review" },
    { id: 9, depends_on_json: "[2]" }, { id: 4 },
    { id: 6, pipeline_key: "review", owner: "sample" }, { id: 3, pipeline_key: "another" },
  ];
  assert.deepEqual(groupIds(tasks), [[2, [2, 9, 7]], [3, [3]], [4, [4]], [6, [6]]]);
  assert.deepEqual(groupIds([{ id: 2, pipeline_key: "review" }, { id: 1, pipeline_key: "review", owner: "main" }]), [[1, [1, 2]]]);
});
