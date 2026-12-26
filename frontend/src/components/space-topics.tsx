import { tr } from "../i18n/index.ts";
import { useState } from "react";
import { ArrowUpRight, ChevronDown, Pencil, Reply } from "lucide-react";
import { shortDay, spaceTone, topicPreview, topicStatusLabels, type UpdateTopic, type DismissTopicAction, type SpaceTopic, type SpaceTopicsResponse, type TopicTodo } from "../lib/dream-types";
import { todoDisplayDetail, todoDisplaySummary } from "../lib/todo-display";
import { TopicFollowups, TopicWait } from "./topic-followups";
import { statusLabels } from "./subtasks";
import "../styles/space-topics.css";

export function TopicTodoRow({ item, done, toggle, context }: {
  item: TopicTodo;
  done: boolean;
  toggle: (mid: number, done: boolean) => Promise<boolean>;
  context?: string;
}) {
  const [pendingDone, setPendingDone] = useState<boolean | null>(null);
  const archived = item.archived === true;
  return (
    <label className="topic-todo">
      <input type="checkbox" checked={archived || (pendingDone ?? done)} disabled={archived || pendingDone !== null}
        onChange={archived ? undefined : async (event) => {
          const checked = event.target.checked;
          setPendingDone(checked);
          try { await toggle(item.message_id, checked); }
          finally { setPendingDone(null); }
        }} />
      <span>
        <span className="topic-todo-content">{todoDisplaySummary(item)}</span>
        {todoDisplayDetail(item) && <small>{todoDisplayDetail(item)}</small>}
        {(context || archived) && <small>{[context, archived && tr("已归档")].filter(Boolean).join(" · ")}</small>}
      </span>
    </label>
  );
}

export type TurnActions = { locate: (id: number) => void; quote: (id: number) => void };

type TopicActions = { update: UpdateTopic; dismiss: DismissTopicAction };

export function TopicRename({ topic: t, update }: { topic: SpaceTopic; update: UpdateTopic }) {
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(t.title);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  if (!renaming) return <button type="button" onClick={() => { setTitle(t.title); setError(""); setRenaming(true); }}>
    <Pencil aria-hidden="true" /> {tr("重命名")}
  </button>;
  return <form onSubmit={async (event) => {
    event.preventDefault();
    setSaving(true);
    setError("");
    try {
      if (await update(t.id, { title: title.trim() })) setRenaming(false);
      else setError(tr("名称保存失败，请检查内容后重试"));
    } finally { setSaving(false); }
  }}>
    <input aria-label={tr("主题名称")} value={title} maxLength={80} required onChange={(event) => setTitle(event.target.value)} />
    <button type="submit" disabled={saving || !title.trim()}>{tr("保存")}</button>
    <button type="button" disabled={saving} onClick={() => setRenaming(false)}>{tr("取消")}</button>
    {error && <small role="alert">{error}</small>}
  </form>;
}

function TopicCard({ topic: t, update, dismiss, open }: TopicActions & { topic: SpaceTopic; open: (id: number) => void }) {
  const preview = topicPreview(t);
  const counts = [
    t.turn_count && tr("{0} 轮对话", t.turn_count),
    t.todo_count && tr("{0} 项待办", t.todo_count),
    t.subtask_count && tr("{0} 个子任务", t.subtask_count),
  ].filter(Boolean);
  return (
    <article className={`topic-card ${spaceTone(t.space_slug)}`}>
      <button type="button" className="topic-card-link" onClick={() => open(t.id)}>
        <span className="topic-card-heading">
          <i aria-hidden="true" className="topic-dot" />
          <strong>{t.title}</strong>
          {t.pinned && <small>{tr("置顶")}</small>}
          {t.status === "active" && <span className="topic-status active">{topicStatusLabels.active}</span>}
          <time dateTime={t.last_activity_at}>{shortDay(t.last_activity_at)}</time>
        </span>
        {preview && <span className="topic-card-preview">{preview}</span>}
        {t.status === "active" && <TopicWait wait_state={t.wait_state} wait_note={t.wait_note} />}
        <span className="topic-card-footer">
          <span className="topic-metrics">{counts.map((count) => <small key={count}>{count}</small>)}</span>
          <span className="topic-expand">{tr("进入话题")} <ArrowUpRight aria-hidden="true" /></span>
        </span>
      </button>
      <div className="topic-card-controls">
        <TopicFollowups id={t.id} status={t.status} update={update} dismiss={dismiss} canRestore />
        <div className="topic-actions"><TopicRename topic={t} update={update} /></div>
      </div>
    </article>
  );
}

export function TopicLoading({ label }: { label: string }) {
  return <div className="topic-loading" role="status">
    {label}
    <div aria-hidden="true"><span /><span /><span /></div>
  </div>;
}

export function SpaceTopicsView({ data, error, searched, locate, quote, open, ...actions }: TopicActions & TurnActions & {
  data: SpaceTopicsResponse | null; error: string; searched: boolean; open: (id: number) => void;
}) {
  if (!data) return error ? <p role="alert">{error}</p> : <TopicLoading label={tr("正在读取主题…")} />;
  if (!data.topics.length && !data.ungrouped_turns.length) return <p>{error || (searched ? tr("没有匹配的主题或记录") : tr("暂无主题记录"))}</p>;
  return (
    <div className="space-topics">
      {error && <p role="alert">{error}</p>}
      {data.topics.map((topic) => <TopicCard key={topic.id} topic={topic} open={open} {...actions} />)}
      {data.ungrouped_turns.length > 0 && <details className="topic-card topic-ungrouped">
        <summary>{tr("待整理记录 ·")} {data.ungrouped_turns.length} {tr("条")} <ChevronDown /></summary>
        <div className="topic-card-body"><ol className="topic-timeline">
          {data.ungrouped_turns.map((turn) => <li key={turn.id}>
            <time dateTime={turn.created_at}>{shortDay(turn.created_at)}</time>
            <b>{turn.content || tr("会话记录")}</b>
            <div className="topic-actions">
              <button onClick={() => locate(turn.id)}>{tr("定位原文")} <ArrowUpRight /></button>
              <button onClick={() => quote(turn.id)}>{tr("引用原文")} <Reply /></button>
            </div>
          </li>)}
        </ol></div>
      </details>}
    </div>
  );
}
