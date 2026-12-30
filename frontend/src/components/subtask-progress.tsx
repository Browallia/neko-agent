import { ChevronRight } from "lucide-react";
import { getLocale, tr } from "../i18n/index.ts";
import { formatStepDuration, safeSnapshot, type SubtaskStep } from "../lib/subtask-ui";

export type Milestone = { id: number; summary: string; detail: string; elapsed_ms: number | null; created_at: string };
type Operation = { id: number; kind: string; label: string; failed: boolean; running?: boolean; duration_ms?: number | null };
export type TraceGroup = { id: number; summary: string | null; operations: Operation[] };

const operationKinds = new Set(["command", "file_read", "file_edit", "search", "web", "mcp", "patch"]);

function legacyTrace(steps: SubtaskStep[], attempt: number): TraceGroup[] {
  const operations = steps.flatMap((step, index) => {
    const kind = step.kind || "";
    const label = safeSnapshot(step.title || step.detail);
    return step.attempt === attempt && operationKinds.has(kind) && label
      ? [{ id: step.seq ?? index, label, kind, failed: step.step_status === "failed", running: step.step_status === "running", duration_ms: step.duration_ms }]
      : [];
  });
  return operations.length ? [{ id: operations[0].id, summary: null, operations }] : [];
}

export function currentActivity(trace?: TraceGroup[]) {
  const operation = trace?.flatMap(group => group.operations).reverse().find(op => op.running);
  switch (operation?.kind) {
    case "command": return tr("正在执行命令…");
    case "file_read": return tr("正在读取文件…");
    case "file_edit": case "patch": return tr("正在修改文件…");
    case "search": return tr("正在检索…");
    case "web": return tr("正在联网检索…");
    case "mcp": return tr("正在调用工具…");
    default: return "";
  }
}

function timestamp(stage: Milestone) {
  if (stage.elapsed_ms == null) return new Date(stage.created_at).toLocaleTimeString(getLocale(), { hour: "2-digit", minute: "2-digit" });
  const seconds = Math.floor(stage.elapsed_ms / 1000);
  return `+${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

export function ExecutionProgress({ milestones = [], trace, steps, attempt, active, pruned }: {
  milestones?: Milestone[]; trace?: TraceGroup[]; steps: SubtaskStep[]; attempt: number; active: boolean; pruned?: boolean;
}) {
  const groups = trace ?? legacyTrace(steps, attempt);
  return <>
    <section className="milestones">
      <div className="execution-section-head"><h2>{tr("阶段进展")}</h2>
        {milestones.some(stage => stage.elapsed_ms != null) && <small>{tr("耗时自任务启动计")}</small>}
      </div>
      {milestones.length ? <ol className="milestone-rail">
        {milestones.map((stage, index) => <li key={stage.id}>
          <div className="milestone-time">
            <time dateTime={stage.created_at}>{timestamp(stage)}</time>
            {index === milestones.length - 1 && <span>{tr("最新进展")}</span>}
          </div>
          <h3>{stage.summary}</h3>
          {stage.detail && <p>{stage.detail}</p>}
        </li>)}
      </ol> : <p className="exec-muted-hint">{pruned ? tr("执行明细已归档清理，完整结果见上方报告")
        : active ? tr("等待阶段进展…") : tr("没有记录阶段进展。")}</p>}
    </section>
    {groups.length > 0 && <section className="execution-trace">
      <div className="execution-section-head"><h2>{tr("执行脉络")}</h2><small>{tr("展开查看操作")}</small></div>
      <div className="execution-trace-rail">{groups.map(group => {
        const duration = formatStepDuration(group.operations.reduce((sum, op) => sum + (op.duration_ms ?? 0), 0) || null);
        return <details key={group.id}>
          <summary><span>{group.summary || tr("执行操作")}</span><small>{tr("{0} 项操作", group.operations.length)}{duration && ` · ${duration}`}</small><ChevronRight aria-hidden="true" /></summary>
          <ul>{group.operations.map(op => <li key={op.id}>
            <span>{op.kind === "command" ? <code>{op.label}</code> : op.label}</span>
            {op.failed && <small>{tr("失败")}</small>}
          </li>)}</ul>
        </details>;
      })}</div>
    </section>}
  </>;
}
