import { tr } from "../i18n/index.ts";
import { useEffect, useId, useRef, useState } from "react";
import { ArrowLeft, ArrowUpRight, Reply } from "lucide-react";
import { topicFollowupTexts, topicStatusLabels, spaceTone, type DismissTopicAction, type TopicDetail, type UpdateTopic } from "../lib/dream-types";
import { TopicLoading, TopicRename, TopicTodoRow, type TurnActions } from "./space-topics";
import { TopicFollowups, TopicWait } from "./topic-followups";
import { statusLabels } from "./subtasks";
import "../styles/topic-detail.css";

const mobileQuery = "(max-width: 768px)";
const tabs = ["turns", "subtasks", "todos"] as const;
type Tab = typeof tabs[number];

export function TopicDetailView({ topic, error, spaceName, backLabel, back, retry, ...actions }: TurnActions & {
  topic: TopicDetail | null;
  error: string;
  spaceName?: string;
  backLabel: string;
  back: () => void;
  retry: () => void;
  update: UpdateTopic;
  dismiss: DismissTopicAction;
  toggle: (mid: number, done: boolean) => Promise<boolean>;
}) {
  const backButton = useRef<HTMLButtonElement>(null);
  useEffect(() => { backButton.current?.focus({ preventScroll: true }); }, []);
  return <section className={`topic-detail list ${topic ? spaceTone(topic.space_slug) : ""}`}>
    <div className="topic-actions topic-detail-path">
      <button ref={backButton} type="button" onClick={back}><ArrowLeft aria-hidden="true" />{backLabel}</button>
      {topic && <span><i className="topic-dot" aria-hidden="true" /> {spaceName || topic.space_slug}</span>}
    </div>
    {error && <div className="topic-actions" role="alert"><span>{error}</span><button onClick={retry}>{tr("重试")}</button></div>}
    {topic ? <TopicContent topic={topic} {...actions} /> : !error && <TopicLoading label={tr("正在读取话题…")} />}
  </section>;
}

function TopicContent({ topic: t, locate, quote, update, dismiss, toggle }: TurnActions & {
  topic: TopicDetail; update: UpdateTopic; dismiss: DismissTopicAction;
  toggle: (mid: number, done: boolean) => Promise<boolean>;
}) {
  const [mobileTabs, setMobileTabs] = useState(() => window.matchMedia(mobileQuery).matches);
  useEffect(() => {
    const query = window.matchMedia(mobileQuery);
    const sync = () => setMobileTabs(query.matches);
    query.addEventListener("change", sync);
    sync();
    return () => query.removeEventListener("change", sync);
  }, []);
  const panelA11y = (key: Tab) => mobileTabs ? {
    role: "tabpanel", "aria-labelledby": `${id}-${key}-tab`, tabIndex: 0,
  } : { "aria-labelledby": `${id}-${key}-title` };
  const [tab, setTab] = useState<Tab>("turns");
  const [oldest, setOldest] = useState(false);
  const [hideNoise, setHideNoise] = useState(false);
  const [focusedTask, setFocusedTask] = useState<number>();
  const taskCards = useRef(new Map<number, HTMLElement>());
  const id = useId();
  const followups = topicFollowupTexts(t);
  const counts = [t.turn_count, t.subtask_count, t.todo_count + followups.length];
  const labels = [tr("对话"), tr("子任务"), tr("待办")];
  const turns = hideNoise ? t.turns.filter((turn) => !turn.is_noise) : t.turns;
  const ordered = oldest ? turns.slice().reverse() : turns;
  const tasks = new Map(t.subtasks.map((item) => [item.id, item]));
  const statusProps = { id: t.id, status: t.status, update, dismiss };
  useEffect(() => {
    if (focusedTask === undefined) return;
    const card = taskCards.current.get(focusedTask);
    card?.focus({ preventScroll: true });
    card?.scrollIntoView({ block: "nearest" });
    setFocusedTask(undefined);
  }, [focusedTask]);
  return <>
    <div className="topic-detail-hero topic-card">
      <div className="topic-detail-hero-header">
        <h1>{t.title}</h1>
        <div className="topic-actions">
          <TopicFollowups {...statusProps} canRestore restoreArchived />
          <TopicRename topic={t} update={update} />
          {t.turns[0] && <button className="topic-continue" onClick={() => quote(t.turns[0].id)}>{tr("继续此话题")} <Reply aria-hidden="true" /></button>}
        </div>
      </div>
      <div className="topic-metrics">
        {t.status === "active" && <span className="topic-status active">{topicStatusLabels.active}</span>}
        {t.status === "active" && <TopicWait wait_state={t.wait_state} wait_note={t.wait_note} />}
        <small>{t.turn_count} {tr("轮对话")}</small><small>{t.subtask_count} {tr("个子任务")}</small><small>{t.open_todo_count} {tr("项待办未完成")}</small>
        <small>{tr("最近活跃")} <time dateTime={t.last_activity_at}>{t.last_activity_at.slice(0, 10)}</time></small>
      </div>
      {(t.conclusion || t.progress || t.summary) && <div className="topic-detail-progress">
        <strong>{tr("当前进展")}</strong>
        {[...new Set([t.conclusion, t.progress, t.summary].filter(Boolean))].map((text) => <p key={text}>{text}</p>)}
      </div>}
    </div>
    <div role="tablist" aria-label={tr("话题内容")} className="topic-detail-tabs" onKeyDown={(event) => {
      const index = tabs.indexOf(tab);
      const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ?
        (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
      if (next < 0) return;
      event.preventDefault();
      setTab(tabs[next]);
      document.getElementById(`${id}-${tabs[next]}-tab`)?.focus();
    }}>
      {tabs.map((key, index) => <button key={key} type="button" role="tab" id={`${id}-${key}-tab`}
        aria-controls={`${id}-${key}`} aria-selected={tab === key} tabIndex={tab === key ? 0 : -1} onClick={() => setTab(key)}>
        {labels[index]} <small>{counts[index]}</small>
      </button>)}
    </div>
    <div className="topic-detail-tracks">
      <section id={`${id}-turns`} className="topic-detail-panel topic-detail-turns" data-selected={tab === "turns"} {...panelA11y("turns")}>
        <div className="topic-detail-section-head">
          <h2 id={`${id}-turns-title`}>{tr("关联对话")}</h2>
          <div className="topic-actions">
            <button onClick={() => setOldest(!oldest)}>{oldest ? tr("时间正序") : tr("最新优先")}</button>
            <label><input type="checkbox" checked={hideNoise} onChange={(event) => setHideNoise(event.target.checked)} /> {tr("隐藏寒暄")}</label>
          </div>
        </div>
        {ordered.length ? <ol className="topic-detail-stream">
          {ordered.map((turn) => <li key={turn.id} className="topic-card">
            <div className="topic-turn-meta">
              <time dateTime={turn.created_at}>{turn.created_at.slice(0, 10)} {turn.created_at.slice(11, 16)}</time>
              {turn.has_report && <span className="topic-status">{tr("含完整报告")}</span>}
            </div>
            {turn.content && <b>{turn.content}</b>}
            {turn.reply_excerpt && <p>{turn.reply_excerpt}</p>}
            {!!turn.subtask_ids?.length && <div className="topic-actions topic-causal-links">
              {turn.subtask_ids.map((sid) => {
                const task = tasks.get(sid);
                return task && <button key={sid} onClick={() => { setTab("subtasks"); setFocusedTask(sid); }}>
                  #{sid} {task.title} · {statusLabels[task.status]}
                </button>;
              })}
            </div>}
            <div className="topic-actions">
              <button onClick={() => locate(turn.id)}>{tr("定位原文")} <ArrowUpRight aria-hidden="true" /></button>
              <button onClick={() => quote(turn.id)}>{tr("引用续问")} <Reply aria-hidden="true" /></button>
            </div>
          </li>)}
        </ol> : <p className="topic-detail-empty">{t.turns.length ? tr("没有其他对话") : tr("暂无关联对话")}</p>}
      </section>
      <div className="topic-detail-background">
        <section id={`${id}-subtasks`} className="topic-detail-panel" data-selected={tab === "subtasks"} {...panelA11y("subtasks")}>
          <div className="topic-detail-section-head"><h2 id={`${id}-subtasks-title`}>{tr("后台子任务")}</h2></div>
          {t.subtasks.length ? <ol className="topic-detail-stream">{t.subtasks.map((s) => <li className="topic-card" key={s.id}
            tabIndex={-1} ref={(el) => { if (el) taskCards.current.set(s.id, el); else taskCards.current.delete(s.id); }}>
            <span className="topic-task-meta">#{s.id} <span className={`topic-status ${s.status}`}>{statusLabels[s.status]}</span></span>
            <strong>{s.title}</strong>
            {s.conclusion && <p>{s.conclusion}</p>}
            <div className="topic-actions">
              {s.result_message_id && <button onClick={() => locate(s.result_message_id!)}>{tr("查看回传结果")} <ArrowUpRight aria-hidden="true" /></button>}
              {(s.anchor_message_id || s.message_id) != null &&
                <button onClick={() => locate((s.anchor_message_id || s.message_id)!)}>{tr("定位派发原文")} <ArrowUpRight aria-hidden="true" /></button>}
            </div>
          </li>)}</ol> : <p className="topic-detail-empty">{tr("暂无后台子任务")}</p>}
        </section>
        <section id={`${id}-todos`} className="topic-detail-panel" data-selected={tab === "todos"} {...panelA11y("todos")}>
          <div className="topic-detail-section-head"><h2 id={`${id}-todos-title`}>{tr("待办与跟进")}</h2></div>
          {t.todos.length || followups.length ? <div className="topic-card topic-detail-todos">
            {t.todos.map((todo) => <TopicTodoRow key={todo.message_id} item={todo} done={todo.status === "done"} toggle={toggle} />)}
            <TopicFollowups {...statusProps} actions={followups} hideStatusControls locateAction={(text) => {
              const action = t.next_action_items?.find((item) => item.text === text);
              return action && (() => locate(action.source_message_id));
            }} />
          </div> : <p className="topic-detail-empty">{tr("暂无待办或跟进建议")}</p>}
        </section>
      </div>
    </div>
  </>;
}
