export type BoardStatus = "queued" | "running" | "waiting_approval" | "done" | "failed" | "cancelled";
export type BoardFilter = "all" | "active" | "done" | "error";

type BoardTask = {
  id: number;
  message_id?: number | null;
  source_message_id?: number | null;
  depends_on?: readonly number[] | null;
  depends_on_json?: string | null;
  dependency_mode?: string | null;
  status: BoardStatus;
};

export type BoardGroup<T> = {
  id: number;
  kind: "single" | "pipeline" | "dependency" | "dispatch";
  tasks: { task: T; dependencies: number[] }[];
};

function validId(id: unknown): id is number {
  return typeof id === "number" && Number.isSafeInteger(id) && id > 0;
}

function readDependencies(task: BoardTask): number[] {
  let ids: unknown = task.depends_on;
  // The list/event API exposes the stored JSON; execution uses the decoded array.
  if (ids == null && task.depends_on_json) {
    try { ids = JSON.parse(task.depends_on_json); } catch { return []; }
  }
  if (!Array.isArray(ids)) return [];
  return [...new Set(ids.map(id => typeof id === "string" && /^\d+$/.test(id) ? Number(id) : id)
    .filter((id): id is number => validId(id) && id !== task.id))].sort((a, b) => a - b);
}

export function groupBoardTasks<T extends BoardTask>(tasks: readonly T[]): BoardGroup<T>[] {
  const byId = new Map(tasks.map(task => [task.id, { task, dependencies: readDependencies(task) }]));
  const parents = new Map(tasks.map(({ id }) => [id, id]));
  function root(id: number): number {
    while (parents.get(id) !== id) {
      const parent = parents.get(id)!;
      parents.set(id, parents.get(parent)!);
      id = parents.get(id)!;
    }
    return id;
  }
  function join(a: number, b: number) {
    a = root(a);
    b = root(b);
    if (a !== b) parents.set(Math.max(a, b), Math.min(a, b));
  }

  const dispatches = new Map<number, number>();
  const downstream = new Map<number, number[]>();
  const indegree = new Map<number, number>();
  for (const { task, dependencies } of byId.values()) {
    const { id, message_id, source_message_id } = task;
    const message = validId(message_id) ? message_id : source_message_id;
    if (validId(message)) {
      const first = dispatches.get(message);
      if (first === undefined) dispatches.set(message, id);
      else join(id, first);
    }
    let degree = 0;
    for (const dep of dependencies) {
      if (!byId.has(dep)) continue; // Still display the reference, but don't invent a node.
      join(id, dep);
      const next = downstream.get(dep) ?? [];
      next.push(id);
      downstream.set(dep, next);
      degree++;
    }
    indegree.set(id, degree);
  }

  const components = new Map<number, number[]>();
  // Inserting largest IDs first also orders groups by their newest task.
  for (const id of [...byId.keys()].sort((a, b) => b - a)) {
    const key = root(id);
    const members = components.get(key) ?? [];
    members.push(id);
    components.set(key, members);
  }
  for (const next of downstream.values()) next.sort((a, b) => a - b);
  return Array.from(components, ([id, ids]) => {
    ids.reverse();
    const ordered = ids.filter(node => indegree.get(node) === 0);
    // Stable Kahn traversal: roots and newly ready siblings enter in ID order.
    for (let i = 0; i < ordered.length; i++) {
      for (const child of downstream.get(ordered[i]) ?? []) {
        const degree = indegree.get(child)! - 1;
        indegree.set(child, degree);
        if (degree === 0) ordered.push(child);
      }
    }
    // If malformed cyclic data stalls traversal, keep every unresolved node visible.
    for (const node of ids) if (indegree.get(node)! > 0) ordered.push(node);
    const rows = ordered.map(node => byId.get(node)!);
    const hasEdge = (node: typeof rows[number]) => node.dependencies.some(dep => byId.has(dep));
    const kind = rows.length === 1 ? "single" : rows.some(node => hasEdge(node) && node.task.dependency_mode === "pipeline")
      ? "pipeline" : rows.some(hasEdge) ? "dependency" : "dispatch";
    return { id, kind, tasks: rows };
  });
}

export function matchesBoardFilter(status: BoardStatus, filter: BoardFilter) {
  if (filter === "active") return status === "queued" || status === "running" || status === "waiting_approval";
  if (filter === "done") return status === "done";
  if (filter === "error") return status === "failed" || status === "cancelled";
  return true;
}

export function boardGroupView<T extends BoardTask>(group: BoardGroup<T>, filter: BoardFilter, contextOpen = false) {
  const nodes = group.tasks.map(node => ({ ...node, matches: matchesBoardFilter(node.task.status, filter) }));
  const context = nodes.filter(node => !node.matches);
  return {
    matched: nodes.length - context.length,
    context,
    rows: nodes.filter(node => node.matches || contextOpen),
    contextIndex: nodes.findIndex(node => !node.matches),
  };
}
