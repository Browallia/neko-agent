export type TaskDependencies = {
  id: number;
  depends_on?: readonly number[] | null;
  depends_on_json?: string | null;
};

export function readDependencies(task: TaskDependencies): number[] {
  let ids: unknown = task.depends_on;
  // The list/event API exposes the stored JSON; execution uses the decoded array.
  if (ids == null && task.depends_on_json) {
    try { ids = JSON.parse(task.depends_on_json); } catch { return []; }
  }
  if (!Array.isArray(ids)) return [];
  return [...new Set(ids.map(id => typeof id === "string" && /^\d+$/.test(id) ? Number(id) : id)
    .filter((id): id is number => typeof id === "number" && Number.isSafeInteger(id) && id > 0 && id !== task.id))]
    .sort((a, b) => a - b);
}

export type TaskPipeline = { pipeline_key?: string | null; owner?: string };

export function taskPipelineKey(task: TaskPipeline) {
  return task.pipeline_key ? JSON.stringify([task.owner ?? "main", task.pipeline_key]) : null;
}

/** Group and order the supplied tasks, keeping external references on their rows. */
export function groupSubtaskDependencies<T extends TaskDependencies>(tasks: readonly T[], groupKey?: (task: T) => string | null | undefined) {
  const byId = new Map(tasks.map(task => [task.id, { task, dependencies: readDependencies(task) }]));
  const upstream = new Map<number, number[]>();
  const downstream = new Map<number, number[]>();
  for (const [id, { dependencies }] of byId) {
    const deps = dependencies.filter(dep => byId.has(dep));
    upstream.set(id, deps);
    for (const dep of deps) {
      let children = downstream.get(dep);
      if (!children) downstream.set(dep, children = []);
      children.push(id);
    }
  }

  // A shared pipeline groups rows visually without inventing dependency edges.
  const peers = new Map<string, number[]>();
  for (const task of tasks) {
    const key = groupKey?.(task);
    if (key) {
      if (!peers.has(key)) peers.set(key, []);
      peers.get(key)!.push(task.id);
    }
  }
  const seen = new Set<number>();
  const groups = [];
  // The first encountered member is the component's minimum ID, not necessarily its root task.
  for (const id of [...byId.keys()].sort((a, b) => a - b)) {
    if (seen.has(id)) continue;
    const members = [id];
    seen.add(id);
    for (const node of members) {
      const key = groupKey?.(byId.get(node)!.task);
      const related = key && peers.get(key);
      if (key) peers.delete(key);
      for (const neighbor of [...upstream.get(node)!, ...(downstream.get(node) ?? []), ...(related || [])]) {
        if (seen.has(neighbor)) continue;
        seen.add(neighbor);
        members.push(neighbor);
      }
    }
    members.sort((a, b) => a - b);

    const indegree = new Map(members.map(node => [node, upstream.get(node)!.length]));
    const ready = members.filter(node => indegree.get(node) === 0);
    const ordered: number[] = [];
    while (ready.length) {
      const node = ready.shift()!;
      ordered.push(node);
      for (const child of downstream.get(node) ?? []) {
        const remaining = indegree.get(child)! - 1;
        indegree.set(child, remaining);
        if (remaining === 0) {
          const next = ready.findIndex(other => other > child);
          ready.splice(next === -1 ? ready.length : next, 0, child);
        }
      }
    }
    // Malformed cycles have no topological order. Keep unresolved cards visible in ID order.
    for (const node of members) if (indegree.get(node)! > 0) ordered.push(node);
    groups.push({
      id,
      newestId: members[members.length - 1],
      rows: ordered.map(node => ({ ...byId.get(node)!, isRoot: upstream.get(node)!.length === 0 })),
    });
  }
  return groups;
}

/** Group only the tasks mounted on this message, including cross-turn pipeline peers. */
export function groupMessageSubtasks<T extends TaskDependencies & TaskPipeline>(tasks: readonly T[]): { id: number; tasks: T[] }[] {
  return groupSubtaskDependencies(tasks, taskPipelineKey).map(({ id, rows }) => ({ id, tasks: rows.map(({ task }) => task) }));
}
