import type { ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import { tr } from "../i18n/index.ts";
import type { ContinuationMeta, Turn } from "../lib/chat-types";
import { ResumeLink, taskRole } from "../components/task-lineage";
import type { Subtask } from "../components/subtasks";
import { boardStatusLabels, matchesBoardFilter } from "../lib/subtask-board";
import "./chat.css";

type Node = ContinuationMeta["subtasks"][number];

type Stage = Omit<Node, "callback_status" | "delivery_status" | "blocker_kind">;

// While intermediate callbacks are silent, anchor the live track to the dispatch turn.
export function livePipelines(tasks: Subtask[]) {
  const groups = new Map<string, Subtask[]>();
  for (const task of tasks) {
    if (!task.pipeline_key || (task.owner && task.owner !== "main")) continue;
    if (!groups.has(task.pipeline_key)) groups.set(task.pipeline_key, []);
    groups.get(task.pipeline_key)!.push(task);
  }
  const anchors = new Map<number, Subtask[][]>();
  for (const group of groups.values()) {
    if (group.length < 2 || !group.some(t => t.dependency_mode === "pipeline") ||
        !group.some(t => matchesBoardFilter(t.status, "active"))) continue;
    group.sort((a, b) => a.id - b.id);
    const last = group.at(-1)!;
    const anchor = last.anchor_message_id ?? last.message_id;
    if (!anchor) continue;
    if (!anchors.has(anchor)) anchors.set(anchor, []);
    anchors.get(anchor)!.push(group);
  }
  return anchors;
}

// Suppress only callbacks covered by a later receipt. A pending user gate or
// attached media must remain accessible even when the chain has moved on.
export function aggregatePlans(turns: Turn[]) {
  const covered = new Map<number, number>();
  for (const turn of turns) {
    if (turn.continuation_meta?.completed_at) {
      for (const node of turn.continuation_meta.subtasks) covered.set(node.id, turn.id);
    }
  }
  const visible = turns.filter(t => !t.callback_subtask_id || t.content || t.decision?.status === "pending" ||
    t.reply_media?.length || t.attachment || t.id >= (covered.get(t.callback_subtask_id) ?? 0));
  // Keep historical receipts intact. Only the newest receipt shows the combined timeline.
  // A callback and a plan can share any ancestor, not necessarily the first one.
  // Resolve all links before rendering so a later fan-in also joins earlier receipts.
  const parents = new Map<string, string>();
  function root(key: string) {
    let current = key;
    while (parents.has(current)) current = parents.get(current)!;
    if (key !== current) parents.set(key, current);
    return current;
  }
  const receipts = [];
  for (const turn of visible) {
    const plan = turn.continuation_meta;
    const upstream = Object.values(turn.pipeline_nodes ?? {});
    if (!plan?.subtasks.length && !upstream.length) continue;
    const keys = new Set<string>();
    if (plan) keys.add(`plan:${plan.root_plan_id ?? plan.plan_id}`);
    if (turn.callback_subtask_id) keys.add(`task:${turn.callback_subtask_id}`);
    for (const node of [...upstream, ...(plan?.subtasks ?? [])]) {
      keys.add(`task:${node.id}`);
      if (node.pipeline_key) keys.add(`pipeline:${node.pipeline_key}`);
      if (node.resumed_from_subtask_id) keys.add(`task:${node.resumed_from_subtask_id}`);
    }
    const key = root([...keys][0]);
    for (const alias of keys) {
      const other = root(alias);
      if (other !== key) parents.set(other, key);
    }
    receipts.push({ key, turn, plan, upstream });
  }
  const groups = new Map<string, { last: number; nodes: Map<number, Node> }>();
  for (const receipt of receipts) {
    const { turn, plan, upstream } = receipt;
    const key = root(receipt.key);
    const group = groups.get(key) ?? { last: turn.id, nodes: new Map<number, Node>() };
    group.last = turn.id;
    for (const node of upstream) if (!group.nodes.has(node.id)) group.nodes.set(node.id, node);
    for (const node of plan?.subtasks ?? []) group.nodes.set(node.id, node);
    groups.set(key, group);
  }
  const timelines = new Map<number, Node[]>();
  for (const { last, nodes } of groups.values()) {
    timelines.set(last, [...nodes.values()].sort((a, b) => a.id - b.id));
  }
  return { visible, covered, timelines };
}

export function drawerDeliveries(turn: Turn, nodes?: Node[]) {
  return (nodes ?? turn.continuation_meta?.subtasks ?? []).filter(node => node.id !== turn.callback_subtask_id);
}

function Timeline({ nodes, onDraft }: { nodes: Stage[]; onDraft?: (text: string) => void }) {
  const writer = nodes.filter(n => n.task_mode === "execute" && n.status === "done").at(-1);
  const last = nodes.at(-1)!;
  return <>
    <ol className="relay-flow" aria-label={tr("协作时间线")}>
      {nodes.map((node, index) => <li key={node.id} data-status={node.status}>
        <div className="relay-stage"><strong>{tr("阶段 {0}/{1}", index + 1, nodes.length)} · #{node.id} · {taskRole(node.task_mode)}</strong>
          <span>{boardStatusLabels[node.status]}</span></div>
        <span>{[node.target_provider ?? node.callback_meta?.executor, node.target_model].filter(Boolean).join(" / ")}</span>
        {node.resumed_from_subtask_id ? <ResumeLink id={node.resumed_from_subtask_id} />
          : !node.resume_from_subtask_id && node.target_model && node.status !== "queued" && <small>{tr("独立会话")}</small>}
        <div>{node.title}</div>
        {node.handoff && <p>{node.handoff}</p>}
      </li>)}
    </ol>
    {onDraft && <div className="relay-actions">
      {writer && <button type="button" onClick={() => onDraft(tr(
        "请依赖 #{0}，用 #{1} 的原执行器、模型和角色续接施工，结合最新交接结果返工。", last.id, writer.id,
      ))}>{tr("追发给原施工模型")}</button>}
      <button type="button" onClick={() => onDraft(tr(
        "请基于 #{0} 的交付结果，新开独立会话进行只读评审。", last.id,
      ))}>{tr("发起独立评审")}</button>
    </div>}
  </>;
}

export function PlanChain({ turn, children, nodes, onDraft }: {
  turn: Turn; children?: ReactNode; nodes?: Stage[]; onDraft?: (text: string) => void;
}) {
  const plan = turn.continuation_meta;
  if (!plan?.subtasks.length && !nodes?.length) return null;
  const current = nodes?.find(node => matchesBoardFilter(node.status, "active"));
  const phase = plan?.status === "failed" ? tr("未完成") : plan?.status === "cancelled" ? tr("已停止")
    : plan?.completed_at ? tr("计划已完成") : tr("计划执行中");
  return <details className="plan-chain" data-plan={plan?.plan_id}>
    <summary>
      <ChevronRight className="plan-chain-chevron" aria-hidden="true" />
      <span>{plan ? tr("计划 #{0} · {1} · 查看 {2} 项执行详情", plan.plan_id, phase, nodes?.length ?? plan.subtasks.length)
        : [tr("协作时间线 · {0} 步", nodes?.length ?? 0), current && `#${current.id} ${taskRole(current.task_mode)} · ${boardStatusLabels[current.status]}`].filter(Boolean).join(" · ")}</span>
    </summary>
    <div className="plan-drawer">
      {!!nodes?.length && <Timeline nodes={nodes} onDraft={onDraft} />}
      {children}
    </div>
  </details>;
}
