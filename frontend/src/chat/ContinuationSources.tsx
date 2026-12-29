import { Fragment, useContext } from "react";
import { OpenTask } from "../components/task-lineage";
import { tr } from "../i18n/index.ts";
import type { ContinuationHeader, ContinuationMeta } from "../lib/chat-types";

export function ScheduledContinuation({ plan }: { plan: ContinuationHeader }) {
  const status = plan.status === "failed" ? tr("未完成")
    : plan.status === "cancelled" ? tr("已停止")
    : plan.status === "paused_budget" ? tr("已自动暂停")
    : plan.status === "completed" || plan.completed_at ? tr("已完成")
    : plan.status === "triggered" ? tr("计划执行中") : tr("等待触发");
  return <div className="scheduled-continuation" data-status={plan.status}>
    {tr("自动续跑计划 #{0}", plan.plan_id)} · <span>{status}</span>
  </div>;
}

export function ContinuationSources({ tasks }: { tasks: ContinuationMeta["subtasks"] }) {
  const open = useContext(OpenTask);
  const ids = [...new Set(tasks.map(task => task.id))];
  if (!ids.length) return null;
  return <div className="continuation-sources">
    <span>{tr("汇总自")}</span>{" "}
    {ids.map((id, i) => <Fragment key={id}>
      {i > 0 && tr("、")}
      {open ? <button type="button" onClick={() => open(id)} aria-label={tr("查看子任务 #{0}", id)}>#{id}</button> : `#${id}`}
    </Fragment>)}
  </div>;
}
