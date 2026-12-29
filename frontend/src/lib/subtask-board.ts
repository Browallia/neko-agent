import { tr } from "../i18n/index.ts";
import { groupSubtaskDependencies, type TaskDependencies } from "./subtask-dependencies.ts";
import { statusLabels } from "./subtask-ui.ts";

export type BoardStatus = "queued" | "running" | "waiting_approval" | "paused_budget" | "done" | "failed" | "cancelled";
export type BoardFilter = "all" | "active" | "done" | "error";

export const boardStatusLabels: Record<BoardStatus, string> = {
  get queued() { return statusLabels.queued; },
  get running() { return tr("进行中"); },
  get waiting_approval() { return statusLabels.waiting_approval; },
  get paused_budget() { return statusLabels.paused_budget; },
  get done() { return statusLabels.done; },
  get failed() { return tr("失败"); },
  get cancelled() { return statusLabels.cancelled; },
};

type BoardTask = TaskDependencies & {
  pipeline_key?: string | null;
  owner?: string;
  dependency_mode?: string | null;
  status: BoardStatus;
};

export type BoardGroup<T> = {
  id: number;
  kind: "single" | "pipeline" | "dependency";
  tasks: { task: T; dependencies: number[]; isRoot: boolean }[];
  rootCount: number;
  titleTask: T;
};

export function groupBoardTasks<T extends BoardTask>(tasks: readonly T[]): BoardGroup<T>[] {
  return groupSubtaskDependencies(tasks, task => task.pipeline_key && `${task.owner ?? "main"}:${task.pipeline_key}`)
    .sort((a, b) => b.newestId - a.newestId)
    .map(({ id, rows }) => {
      const roots = rows.filter(row => row.isRoot);
      const downstream = rows.filter(row => !row.isRoot);
      const kind = rows.length === 1 ? "single"
        : !downstream.length || downstream.some(({ task }) => task.dependency_mode === "pipeline") ? "pipeline" : "dependency";
      // A flow with several starting tasks takes its title from the newest downstream task.
      const titleTask = roots.length > 1 && downstream.length
        ? downstream.reduce((latest, row) => row.task.id > latest.task.id ? row : latest).task
        : (roots[0] ?? rows[0]).task;
      return { id, kind, tasks: rows, rootCount: roots.length, titleTask };
    });
}

export function boardGroupProgress<T extends BoardTask>(group: BoardGroup<T>) {
  const counts: Record<BoardStatus, number> = {
    running: 0, queued: 0, waiting_approval: 0, paused_budget: 0, done: 0, failed: 0, cancelled: 0,
  };
  for (const { task } of group.tasks) counts[task.status]++;
  return { counts, completedFraction: counts.done / group.tasks.length };
}

export function matchesBoardFilter(status: BoardStatus, filter: BoardFilter) {
  if (filter === "active") return status === "queued" || status === "running" || status === "waiting_approval" || status === "paused_budget";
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
