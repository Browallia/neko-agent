import { useState } from "react";
import { ArrowUpRight, ChevronDown, Pencil, Reply } from "lucide-react";
import { shortDay, spaceTone, topicPreview, topicStatusLabels, topicFollowupTexts, type UpdateTopic, type DismissTopicAction, type SpaceTopic, type SpaceTopicsResponse, type TopicTodo, type TopicTurn } from "../lib/dream-types";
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
        {(context || archived) && <small>{[context, archived && "已归档"].filter(Boolean).join(" · ")}</small>}
      </span>
    </label>
  );
}

type TurnActions = { locate: (id: number) => void; quote: (id: number) => void };
function Timeline({ turns, locate, quote }: TurnActions & { turns: TopicTurn[] }) {
  return (
    <ol className="topic-timeline">
      {turns.map((turn) => (
        <li key={turn.id} className={turn.is_noise ? "topic-noise" : ""}>
          <time dateTime={turn.created_at}>{turn.created_at.slice(5, 10)} {turn.created_at.slice(11, 16)}</time>
          {turn.content && <b>{turn.content}</b>}
          {turn.reply_excerpt && !turn.is_noise && <p>{turn.reply_excerpt}</p>}
          <div className="topic-actions">
            <button onClick={() => locate(turn.id)}>定位原文 <ArrowUpRight /></button>
            <button onClick={() => quote(turn.id)}>引用原文 <Reply /></button>
          </div>
        </li>
      ))}
    </ol>
  );
}

type TopicActions = TurnActions & {
  toggle: (mid: number, done: boolean) => Promise<boolean>;
  update: UpdateTopic;
  dismiss: DismissTopicAction;
};

function TopicCard({ topic: t, toggle, update, dismiss, locate, quote }: TopicActions & { topic: SpaceTopic }) {
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(t.title);
  const [saving, setSaving] = useState(false);
  const [renameError, setRenameError] = useState("");
  const preview = topicPreview(t);
  const counts = [
    t.turn_count && `${t.turn_count} 轮对话`,
    t.todo_count && `${t.todo_count} 项待办`,
    t.subtask_count && `${t.subtask_count} 个子任务`,
  ].filter(Boolean);
  return (
    <article className={`topic-card ${spaceTone(t.space_slug)}`}>
      <details>
        <summary>
          <span className="topic-card-heading">
            <i className="topic-dot" />
            <strong>{t.title}</strong>
            {t.status === "active" && <span className="topic-status active">{topicStatusLabels.active}</span>}
            <time dateTime={t.last_activity_at}>{shortDay(t.last_activity_at)}</time>
          </span>
          {preview && <p>{preview}</p>}
          {t.status === "active" && <TopicWait wait_state={t.wait_state} wait_note={t.wait_note} />}
          <span className="topic-card-footer">
            <span className="topic-metrics">{counts.map((count) => <small key={count}>{count}</small>)}</span>
            <span className="topic-expand"><span>展开</span><ChevronDown /></span>
          </span>
        </summary>
        <div className="topic-card-body">
          {t.conclusion && t.conclusion !== preview && <p>{t.conclusion}</p>}
          {t.progress && t.progress !== preview && t.progress !== t.conclusion && <p>{t.progress}</p>}
          {t.todos.length > 0 && <section>
            <h4>待办</h4>
            {t.todos.map((item) => <TopicTodoRow key={item.message_id} item={item} done={item.status === "done"} toggle={toggle} />)}
          </section>}
          {t.subtasks.length > 0 && <section>
            <h4>子任务</h4>
            {t.subtasks.map((s) => <div className="topic-subtask" key={s.id}>
              <span className="topic-status">{statusLabels[s.status]}</span> <b>{s.title}</b>
              {s.conclusion && <p>{s.conclusion}</p>}
              <div className="topic-actions">
                <button onClick={() => locate(s.result_message_id || s.anchor_message_id || s.message_id)}>
                  {s.result_message_id ? "查看结果" : "定位原文"} <ArrowUpRight />
                </button>
              </div>
            </div>)}
          </section>}
          {t.turns.length > 0 && <section><h4>对话</h4><Timeline turns={[...t.turns].reverse()} locate={locate} quote={quote} /></section>}
          <div className="topic-actions">
            {renaming ? <form onSubmit={async (event) => {
              event.preventDefault();
              setSaving(true);
              setRenameError("");
              try {
                if (await update(t.id, { title: title.trim() })) setRenaming(false);
                else setRenameError("名称保存失败，请检查内容后重试");
              }
              finally { setSaving(false); }
            }}>
              <input aria-label="主题名称" value={title} maxLength={80} required onChange={(event) => setTitle(event.target.value)} />
              <button type="submit" disabled={saving || !title.trim()}>保存</button>
              <button type="button" onClick={() => setRenaming(false)}>取消</button>
            </form> : <button onClick={() => { setTitle(t.title); setRenameError(""); setRenaming(true); }}><Pencil /> 重命名</button>}
          </div>
          {renameError && renaming && <small role="alert">{renameError}</small>}
        </div>
      </details>
      <div className="topic-card-controls">
        <TopicFollowups id={t.id} status={t.status} actions={topicFollowupTexts(t)} update={update} dismiss={dismiss} canRestore />
      </div>
    </article>
  );
}

export function SpaceTopicsView({ data, error, searched, ...actions }: TopicActions & {
  data: SpaceTopicsResponse | null; error: string; searched: boolean;
}) {
  if (error) return <p role="alert">{error}</p>;
  if (!data) return <p aria-live="polite">正在读取主题…</p>;
  if (!data.topics.length && !data.ungrouped_turns.length) return <p>{searched ? "没有匹配的主题或记录" : "暂无主题记录"}</p>;
  return (
    <div className="space-topics">
      {data.topics.map((topic) => <TopicCard key={topic.id} topic={topic} {...actions} />)}
      {data.ungrouped_turns.length > 0 && <details className="topic-card topic-ungrouped">
        <summary>待整理记录 · {data.ungrouped_turns.length} 条 <ChevronDown /></summary>
        <div className="topic-card-body"><Timeline turns={data.ungrouped_turns} {...actions} /></div>
      </details>}
    </div>
  );
}
