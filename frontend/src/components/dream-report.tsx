import { ArrowUpRight, BookOpen, ChevronDown, Download, History, ListTodo, MoonStar, NotebookPen, ShieldCheck, Sparkles } from "lucide-react";
import { dreamDetailsAvailable, dreamMetrics, filterDreamReport, proposalLabels, shortDay, spaceTone, topicFollowupTexts, type UpdateTopic, type DismissTopicAction, type DreamEntry, type ProposalResolution, type ResolveProposal } from "../lib/dream-types";
import { Markdown } from "./markdown";
import { SkillProposalCard } from "./skill-proposal-card";
import { ProposalActions } from "./proposal-actions";
import { TopicFollowups, TopicWait } from "./topic-followups";
import { TopicTodoRow } from "./space-topics";
import "../styles/dream-report.css";

export function DreamReportView({
  entries, day, select, space, spaceName, clearSpace, expanded, toggleExpanded, locate, enter, toggle, todoStates,
  resolveProposal, resolving, updateTopic, dismissTopicAction,
}: {
  entries: DreamEntry[]; day?: string; select: (day: string) => void;
  space: string; spaceName?: string; clearSpace: () => void;
  expanded: boolean; toggleExpanded: () => void;
  locate: (id: number) => void; enter: (space: string) => void;
  toggle: (mid: number, done: boolean) => Promise<boolean>;
  todoStates: Map<number, boolean>;
  resolveProposal: ResolveProposal;
  resolving: ProposalResolution | null;
  updateTopic: UpdateTopic; dismissTopicAction: DismissTopicAction;
}) {
  const entry = entries.find((item) => item.day === day) || entries[0];
  if (!entry) return null;
  const report = entry.report?.version === 2 ? filterDreamReport(entry.report, space) : null;
  const pending = report?.proposals.filter((item) => item.status === "pending") ?? [];
  const review = report?.proposals.filter((item) => item.status === "review") ?? [];
  const history = report?.proposals.filter((item) => item.status !== "pending" && item.status !== "review") ?? [];
  const hasDetails = report ? dreamDetailsAvailable(report) : !space && Boolean(entry.memory.trim());
  const emptySpace = Boolean(space) && !hasDetails;
  const heroContent = <>
    <span className="dream-hero-date"><MoonStar aria-hidden="true" /> <time dateTime={entry.day}>{entry.day}</time></span>
    <strong className="dream-headline">{report?.headline || "每日记忆"}</strong>
    <span className="topic-metrics">
      {space && <small>{spaceName || space}</small>}
      {report && dreamMetrics(report.stats).map((metric) => <small key={metric}><b>{metric.split(" ")[0]}</b> {metric.slice(metric.indexOf(" ") + 1)}</small>)}
    </span>
  </>;
  return (
    <section className="dream-report" id="recent-dreams" aria-label="Dreaming 整理结果">
      <div className="dream-report-toolbar">
        <div className="dream-date-list" aria-label="报告日期">
          {entries.map((item) => <button key={item.day} className="pill" title={item.day}
            aria-label={item.day} aria-pressed={entry.day === item.day}
            onClick={() => { if (entry.day !== item.day) select(item.day); }}>{shortDay(item.day)}</button>)}
        </div>
        <a download={entry.day + ".md"} href={"data:text/markdown;charset=utf-8," + encodeURIComponent(entry.memory)}>
          <Download /> 导出 MD
        </a>
      </div>
      {!hasDetails ? <>
        <div className="dream-hero tide-scene">{heroContent}</div>
        {emptySpace && <div className="dream-section dream-empty">
          <p>该空间当日暂无整理记录</p>
          <button type="button" className="pill" onClick={clearSpace}>查看全部</button>
        </div>}
      </> : (
        <button type="button" className="dream-hero tide-scene" aria-expanded={expanded}
          aria-controls="dream-report-details" onClick={toggleExpanded}>
          {heroContent}
          <span className="dream-details-toggle">
            {expanded ? "收起详情" : "展开详情"} <ChevronDown aria-hidden="true" />
          </span>
        </button>
      )}
      <div className="dream-details tide-fold" id="dream-report-details" inert={!hasDetails || !expanded}>
        <div key={entry.day}>
          {hasDetails && (!report ? <div className="dream-section"><Markdown text={entry.memory} /></div> : <div className="dream-columns">
            <div>
              {report.todos.length > 0 && <section className="dream-section">
                <h3><ListTodo aria-hidden="true" />待办与提醒</h3>
                {report.todos.map((item) => <TopicTodoRow key={item.message_id} item={item}
                  done={item.archived || (todoStates.get(item.message_id) ?? (item.status === "done"))} toggle={toggle}
                  context={[item.space_name, item.topic_title].filter(Boolean).join(" · ")} />)}
              </section>}
              {report.topics.length > 0 && <section className="dream-topics">
                <h3><BookOpen aria-hidden="true" />核心主题进展</h3>
                {report.topics.map((topic) => <article key={topic.topic_id} className={`dream-section dream-topic ${spaceTone(topic.space_slug)}`}>
                  <div className="dream-topic-heading">
                    <h4>{topic.title}</h4>
                    {!space && <span className="dream-topic-space">{topic.space_name}</span>}
                  </div>
                  {topic.summary && !topic.key_conclusions.includes(topic.summary) && <p>{topic.summary}</p>}
                  {topic.key_conclusions.length > 0 && <ul>{topic.key_conclusions.map((text) => <li key={text}>{text}</li>)}</ul>}
                  <TopicWait wait_state={topic.wait_state} wait_note={topic.wait_note} />
                  <TopicFollowups id={topic.topic_id} status={topic.status} actions={topicFollowupTexts(topic)}
                    update={updateTopic} dismiss={dismissTopicAction} />
                  <div className="topic-actions">
                    {topic.latest_message_id != null && <button type="button" onClick={() => locate(topic.latest_message_id!)}>定位原文 <ArrowUpRight /></button>}
                    <button type="button" onClick={() => enter(topic.space_slug)}>进入空间 <ArrowUpRight /></button>
                  </div>
                </article>)}
              </section>}
              {report.insights.length > 0 && <section className="dream-section">
                <h3><NotebookPen aria-hidden="true" />沉淀的决策与偏好</h3>
                <ul>{report.insights.map((item) => <li key={item.message_id}>{item.text}</li>)}</ul>
              </section>}
            </div>
            <div>
              {pending.length > 0 && <section className="dream-section">
                <h3><Sparkles aria-hidden="true" />待确认提案</h3>
                <ul className="dream-proposals">{pending.map((item) => <li key={item.id}>
                  {item.kind === "skill" ? <SkillProposalCard skill={item.skill} text={item.text}
                    id={item.id} resolving={resolving} locate={locate}
                    onResolve={(action) => void resolveProposal(item.id, action)} /> : <>
                  {proposalLabels[item.kind] && <small className="topic-status">{proposalLabels[item.kind]}</small>} {item.text}
                  <ProposalActions id={item.id} resolving={resolving}
                    onResolve={(action) => void resolveProposal(item.id, action)} />
                  </>}
                </li>)}</ul>
              </section>}
              {history.length > 0 && <section className="dream-section">
                <h3><History aria-hidden="true" />提案记录</h3>
                <ul className="dream-proposals">{history.map((item) => <li key={item.id}>
                  {item.kind === "skill" ? <SkillProposalCard skill={item.skill} text={item.text} locate={locate} /> : item.text}{" "}
                  <small className={item.status === "accepted" ? "topic-status done" : "topic-status"}>
                    {item.status === "accepted" ? "已接受" : item.status === "rejected" ? "已忽略" : "状态未知"}
                  </small>
                </li>)}</ul>
              </section>}
              {(report.conflicts_text || review.length > 0) && <section className="dream-section dream-review">
                <h3><ShieldCheck aria-hidden="true" />待核对事项</h3>
                {report.conflicts_text && <p>记忆冲突待核对 · {report.conflicts_text}</p>}
                {review.length > 0 && <ul>{review.map((item) => <li key={item.id}>{item.text}</li>)}</ul>}
              </section>}
            </div>
            {report.brief_note && <p className="dream-next">{report.brief_note}</p>}
          </div>)}
        </div>
      </div>
    </section>
  );
}
