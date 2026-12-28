import { createContext, useContext } from "react";
import { tr } from "../i18n/index.ts";
import { statusLabels } from "../lib/subtask-ui";

export const OpenTask = createContext<((id: number) => void) | undefined>(undefined);

export type TaskLineage = {
  pipeline_key?: string | null;
  task_mode?: string;
  resume_from_subtask_id?: number | null;
  resumed_from_subtask_id?: number | null;
  resumed_from_summary?: {
    id: number; title: string; status: keyof typeof statusLabels; summary: string | null; finished_at: string | null;
  };
};

export function taskRole(mode?: string) {
  if (mode === "review") return tr("评审");
  if (mode === "research") return tr("调研");
  if (mode === "design") return tr("设计");
  return tr("执行");
}

export function ResumeLink({ id }: { id: number }) {
  const open = useContext(OpenTask);
  const label = tr("续接自 #{0} 原会话", id);
  return open ? <button type="button" className="resume-link" onClick={() => open(id)}>{label}</button>
    : <span className="resume-link">{label}</span>;
}

export function PreviousConclusion({ task }: { task: TaskLineage }) {
  const open = useContext(OpenTask);
  const previous = task.resumed_from_summary;
  if (!previous || previous.id !== task.resumed_from_subtask_id) return null;
  return <details className="previous-conclusion">
    <summary title={tr("展开上一段结论")}>
      <b>#{previous.id}</b><span>{previous.title}</span><small>{statusLabels[previous.status]}</small>
    </summary>
    <p>{previous.summary || tr("暂无结论摘要")}</p>
    {open && <button type="button" onClick={() => open(previous.id)}>{tr("查看原任务 #{0}", previous.id)}</button>}
  </details>;
}
