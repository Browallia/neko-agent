import { tr } from "../i18n/index.ts";
import { ChevronDown, ListFilter, Workflow } from "lucide-react";
import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { boardGroupProgress, boardGroupView, boardStatusLabels, groupBoardTasks, matchesBoardFilter, type BoardFilter, type BoardGroup, type BoardStatus } from "../lib/subtask-board";
import { safeSnapshot } from "../lib/subtask-ui";
import type { BoardRow, Subtask } from "./subtasks";
import { taskRole } from "./task-lineage";
import "./subtask-board.css";

const filters = { get all() { return tr("全部"); }, get active() { return tr("进行中"); }, get done() { return tr("已完成"); }, get error() { return tr("失败/取消"); } } as const;

type RenderTask = (task: Subtask, row: BoardRow) => ReactNode;

function GroupTrack({ group, filter, expanded, onToggle, renderTask }: {
  group: BoardGroup<Subtask>;
  filter: BoardFilter;
  expanded: boolean;
  onToggle: () => void;
  renderTask: RenderTask;
}) {
  const id = useId();
  const [contextOpen, setContextOpen] = useState(false);
  const { context, contextIndex, rows } = boardGroupView(group, filter, contextOpen);
  const { counts, completedFraction } = boardGroupProgress(group);
  const name = safeSnapshot(group.titleTask.title).split(/\r?\n/, 1)[0].trim() || tr("关联任务 #{0}", group.id);
  const contextLabel = contextOpen ? tr("{0} 项其他相关任务已展开", context.length)
    : context.length === 1 ? tr("#{0} {1} · 不符合当前筛选", context[0].task.id, boardStatusLabels[context[0].task.status])
      : tr("{0} 项其他相关任务", context.length);

  const taskRows = rows.map(({ task, dependencies, isRoot, matches }) => {
    const stage = group.kind === "pipeline" ? tr("阶段 {0}/{1}", group.tasks.findIndex(row => row.task.id === task.id) + 1, group.tasks.length) : "";
    const start = isRoot ? group.rootCount > 1 ? tr("并行起点") : tr("第一步") : "";
    const reference = dependencies.length ? tr("依赖 {0}", dependencies.map(dep => `#${dep}`).join(tr("、"))) : "";
    return <Fragment key={task.id}>
      {renderTask(task, {
        matched: filter === "all" ? undefined : matches,
        relationship: [stage, task.task_mode && taskRole(task.task_mode), start, reference].filter(Boolean).join(" · "),
      })}
    </Fragment>;
  });
  if (contextIndex >= 0) taskRows.splice(contextIndex, 0, <Fragment key="context">
    <button type="button" className="board-context" aria-expanded={contextOpen}
      onClick={() => setContextOpen(!contextOpen)}>
      <span aria-hidden="true">···</span><span>{contextLabel}</span>
      <span>{contextOpen ? tr("收起其他任务") : tr("查看完整流程")}</span><ChevronDown aria-hidden="true" />
    </button>
  </Fragment>);

  return <div className="board-track">
    <button type="button" className="track-heading board-track-heading" aria-controls={id} aria-expanded={expanded} onClick={onToggle}>
      <Workflow aria-hidden="true" />
      <span className="board-heading-text">
        <strong title={name}>{name}</strong>
        <span className="board-meta">
          <span>{group.kind === "pipeline" ? tr("{0} 项连续流程", group.tasks.length) : tr("{0} 项关联任务", group.tasks.length)} ·</span>
          {(Object.keys(counts) as BoardStatus[]).filter(status => counts[status] > 0).map((status, index) => <Fragment key={status}>
            {index > 0 && <span aria-hidden="true">/</span>}
            <span data-status={status}>{counts[status]} {boardStatusLabels[status]}</span>
          </Fragment>)}
        </span>
      </span>
      <span className="track-meter" aria-hidden="true"><i style={{ transform: `scaleX(${completedFraction})` }} /></span>
      <ChevronDown aria-hidden="true" />
    </button>
    <div id={id} hidden={!expanded}>
      {expanded && taskRows}
    </div>
  </div>;
}

export function SubtaskBoard({ tasks, filter, setFilter, expansion, setExpansion, renderTask }: {
  tasks: Subtask[];
  filter: BoardFilter;
  setFilter: (filter: BoardFilter) => void;
  expansion: Record<string, boolean>;
  setExpansion: (key: string, expanded: boolean) => void;
  renderTask: RenderTask;
}) {
  const groups = useMemo(() => groupBoardTasks(tasks), [tasks]);
  const counts = { all: tasks.length, active: 0, done: 0, error: 0 };
  for (const { status } of tasks) {
    if (matchesBoardFilter(status, "active")) counts.active++;
    else if (status === "done") counts.done++;
    else counts.error++;
  }
  const visible = groups.filter(group => group.tasks.some(({ task }) => matchesBoardFilter(task.status, filter)));
  const multi = visible.filter(group => group.kind !== "single").length;

  return <div className="subtask-board">
    <div className="board-filters" role="group" aria-label={tr("子任务状态筛选")}>
      {(Object.keys(filters) as BoardFilter[]).map(key => <button type="button" key={key}
        aria-pressed={filter === key} onClick={() => setFilter(key)}>{filters[key]} {counts[key]}</button>)}
    </div>
    <div className="board-counts" role="status">
      {filter === "all" ? <span>{tr("{0} 组关联流程 · {1} 项独立任务", multi, visible.length - multi)}</span>
        : <><span><ListFilter aria-hidden="true" />{tr("筛选出 {0} 项", counts[filter])}</span>{multi > 0 && <span>{tr("已保留前后相关任务，方便查看")}</span>}</>}
    </div>
    <div className="board-list">
      {!visible.length && <p>{tasks.length ? tr("没有符合筛选条件的任务") : tr("这里还没有后台任务")}</p>}
      {visible.map(group => {
        if (group.kind === "single") return <Fragment key={group.id}>
          {renderTask(group.tasks[0].task, { matched: filter === "all" ? undefined : true })}
        </Fragment>;
        const key = `${filter}:${group.id}`;
        const expanded = expansion[key] ?? (filter !== "all" || group.tasks.some(({ task }) =>
          matchesBoardFilter(task.status, "active") || task.status === "failed"));
        return <GroupTrack key={key} group={group} filter={filter} expanded={expanded}
          onToggle={() => setExpansion(key, !expanded)} renderTask={renderTask} />;
      })}
    </div>
  </div>;
}
