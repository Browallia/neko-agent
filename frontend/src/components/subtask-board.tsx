import { ChevronDown, ListFilter, Workflow } from "lucide-react";
import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { boardGroupView, groupBoardTasks, matchesBoardFilter, type BoardFilter, type BoardGroup, type BoardStatus } from "../lib/subtask-board";
import { safeSnapshot } from "../lib/subtask-ui";
import { boardStatusLabels, type BoardRow, type Subtask } from "./subtasks";
import "./subtask-board.css";

const filters = { all: "全部", active: "进行中", done: "已完成", error: "失败/取消" } as const;
const modes = { pipeline: "流水线", dependency: "编排", dispatch: "同轮派发" } as const;
const statuses: BoardStatus[] = ["running", "queued", "waiting_approval", "paused_budget", "done", "failed", "cancelled"];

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
  const counts = Object.fromEntries(statuses.map(status => [status, 0])) as Record<BoardStatus, number>;
  for (const { task } of group.tasks) counts[task.status]++;
  const name = safeSnapshot(group.tasks[0].task.title).split(/\r?\n/, 1)[0].trim() || `编排 #${group.id}`;
  const contextLabel = contextOpen ? `${context.length}  项其他相关任务已展开`
    : context.length === 1 ? `#${context[0].task.id} ${boardStatusLabels[context[0].task.status]} · 不符合当前筛选`
      : `${context.length}  项其他相关任务`;

  const taskRows = rows.map(({ task, dependencies, matches }) => <Fragment key={task.id}>
    {renderTask(task, {
      matched: filter === "all" ? undefined : matches,
      relationship: dependencies.length ? `依赖 ${dependencies.map(dep => `#${dep}`).join("、")}`
        : group.kind === "dispatch" ? undefined : "第一步",
    })}
  </Fragment>);
  if (contextIndex >= 0) taskRows.splice(contextIndex, 0, <Fragment key="context">
    <button type="button" className="board-context" aria-expanded={contextOpen}
      onClick={() => setContextOpen(!contextOpen)}>
      <span aria-hidden="true">···</span><span>{contextLabel}</span>
      <span>{contextOpen ? "收起其他任务" : "查看完整流程"}</span><ChevronDown aria-hidden="true" />
    </button>
  </Fragment>);

  return <div className="board-track">
    <button type="button" className="track-heading board-track-heading" aria-controls={id} aria-expanded={expanded} onClick={onToggle}>
      <Workflow aria-hidden="true" />
      <span className="board-heading-text">
        <strong title={name}>{name}</strong>
        <span className="board-meta">
          <span>{group.tasks.length} 项{group.kind !== "single" && modes[group.kind]} ·</span>
          {statuses.filter(status => counts[status]).map((status, index) => <Fragment key={status}>
            {index > 0 && <span aria-hidden="true">/</span>}
            <span data-status={status}>{counts[status]} {boardStatusLabels[status]}</span>
          </Fragment>)}
        </span>
      </span>
      <span className="track-meter" aria-hidden="true"><i style={{ transform: `scaleX(${counts.done / group.tasks.length})` }} /></span>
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
    <div className="board-filters" role="group" aria-label="子任务状态筛选">
      {(Object.keys(filters) as BoardFilter[]).map(key => <button type="button" key={key}
        aria-pressed={filter === key} onClick={() => setFilter(key)}>{filters[key]} {counts[key]}</button>)}
    </div>
    <div className="board-counts" role="status">
      {filter === "all" ? <span>{multi} 组编排 · {visible.length - multi} 项独立任务</span>
        : <><span><ListFilter aria-hidden="true" />筛选出 {counts[filter]} 项</span>{multi > 0 && <span>已保留前后相关任务，方便查看</span>}</>}
    </div>
    <div className="board-list">
      {!visible.length && <p>{tasks.length ? "没有符合筛选条件的任务" : "这里还没有后台任务"}</p>}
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
