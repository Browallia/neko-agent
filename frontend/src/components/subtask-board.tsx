import { getLocale, tr } from "../i18n/index.ts";
import { ChevronDown, Workflow } from "lucide-react";
import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { boardGroupProgress, boardGroupView, groupBoardTasks, matchesBoardFilter, type BoardFilter, type BoardGroup } from "../lib/subtask-board";
import { safeSnapshot } from "../lib/subtask-ui";
import type { BoardRow, Subtask } from "./subtasks";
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
  const { counts } = boardGroupProgress(group);
  const name = safeSnapshot(group.titleTask.title);
  const total = group.tasks.length;
  const taskRows = rows.map(({ task, matches }) => <Fragment key={task.id}>{renderTask(task, {
    matched: filter === "all" ? undefined : matches,
  })}</Fragment>);
  if (context.length) taskRows.splice(contextIndex, 0, <button key="context" type="button" className="board-context"
    aria-expanded={contextOpen} onClick={() => setContextOpen(!contextOpen)}>
    {contextOpen ? tr("收起其他任务") : tr("查看完整流程")}<ChevronDown aria-hidden="true" />
  </button>);

  return <div className="board-track">
    <button type="button" className="track-heading board-track-heading" aria-controls={id} aria-expanded={expanded} onClick={onToggle}>
      <Workflow aria-hidden="true" />
      <span className="track-text">
        <strong>{name}</strong>
        <span className="track-meta">
          <span>{counts.done === total ? tr("全部完成") : counts.cancelled === total ? tr("全部停止") : tr("{0}/{1} 已完成", counts.done, total)}</span>
          {counts.running > 0 && <span>{tr("进行中")}</span>}
          {counts.waiting_approval > 0 && <span className="track-waiting">{tr("待确认")}</span>}
          {counts.failed > 0 && <span className="track-failed">{tr("{0} 项失败", counts.failed)}</span>}
        </span>
      </span>
      <ChevronDown aria-hidden="true" />
    </button>
    <div className="task-rail" id={id} hidden={!expanded}>{taskRows}</div>
  </div>;
}

function currentRows(groups: BoardGroup<Subtask>[]) {
  const rows: BoardGroup<Subtask>[][] = [];
  for (const group of groups) {
    const last = rows.at(-1);
    if (group.kind === "single" && last?.length === 1 && last[0].kind === "single") last.push(group);
    else rows.push([group]);
  }
  return rows;
}

function boardDate(date: Date, today: Date, yesterday: Date) {
  if (!+date) return tr("较早");
  if (date.toDateString() === today.toDateString()) return tr("今天");
  if (date.toDateString() === yesterday.toDateString()) return tr("昨天");
  return new Intl.DateTimeFormat(getLocale(), { dateStyle: "medium" }).format(date);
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
  const visible = groups.filter(group => group.tasks.some(({ task }) => matchesBoardFilter(task.status, filter)));
  const current = filter === "all" || filter === "active"
    ? visible.filter(group => group.tasks.some(({ task }) => task.status === "waiting_approval" || task.status === "running"))
    : [];
  const today = new Date();
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const dated = new Map<string, { day: Date; groups: BoardGroup<Subtask>[] }>();
  for (const group of visible) {
    if (current.includes(group)) continue;
    const latest = Math.max(...group.tasks.map(({ task }) => Date.parse(task.created_at) || 0));
    const day = new Date(latest);
    const key = latest ? day.toDateString() : "";
    const entry = dated.get(key) ?? { day, groups: [] };
    entry.groups.push(group);
    dated.set(key, entry);
  }
  function renderGroup(group: BoardGroup<Subtask>) {
    if (group.kind === "single") return <Fragment key={group.id}>{renderTask(group.tasks[0].task, {})}</Fragment>;
    const key = `${filter}:${group.id}`;
    const expanded = expansion[key] ?? (filter !== "all" || group.tasks.some(({ task }) =>
      matchesBoardFilter(task.status, "active") || task.status === "failed"));
    return <GroupTrack key={key} group={group} filter={filter} expanded={expanded}
      onToggle={() => setExpansion(key, !expanded)} renderTask={renderTask} />;
  }
  return <div className="subtask-board">
    <div className="board-filters" role="group" aria-label={tr("子任务状态筛选")}>
      {(Object.keys(filters) as BoardFilter[]).map(key => <button type="button" key={key}
        aria-pressed={filter === key} onClick={() => setFilter(key)}>{filters[key]}</button>)}
    </div>
    <div className="board-list">
      {!visible.length && <p>{tasks.length ? tr("没有符合筛选条件的任务") : tr("这里还没有后台任务")}</p>}
      {current.length > 0 && <section className="board-current">
        <h3>{tr("当前任务")}</h3>
        {currentRows(current).map(row => <div className="board-current-row" key={row[0].id}>{row.map(renderGroup)}</div>)}
      </section>}
      {[...dated].sort(([, a], [, b]) => +b.day - +a.day).map(([key, { day, groups }]) =>
        <section key={key}><h3>{boardDate(day, today, yesterday)}</h3>{groups.map(renderGroup)}</section>)}
    </div>
  </div>;
}
