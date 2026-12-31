import { useState } from "react";
import { tr } from "../i18n/index.ts";
import { ArrowUpRight, BookOpen, ChevronDown, Download, History, ListTodo, LockKeyhole, MoonStar, NotebookPen, ShieldCheck, Sparkles } from "lucide-react";
import { digestSensitivityLabels, dreamDetailsAvailable, dreamMetrics, filterDreamReport, proposalLabels, shortDay, spaceTone, topicFollowupTexts, type UpdateTopic, type DismissTopicAction, type DreamEntry, type DreamReport, type ProposalResolution, type ResolveProposal } from "../lib/dream-types";
import { DreamMemoryConflicts, type DreamConflictActions } from "./dream-memory-conflicts.tsx";
import { Markdown } from "./markdown";
import { SkillProposalCard } from "./skill-proposal-card";
import { ProposalActions } from "./proposal-actions";
import { TopicFollowups, TopicWait } from "./topic-followups";
import { TopicTodoRow } from "./space-topics";
import "../styles/dream-report.css";

function CrossDomainSignals({ report }: { report: DreamReport }) {
  const signals = report.plugin_signals ?? [];
  const notes = report.cross_domain_notes ?? [];
  const skipped = report.plugin_signal_meta?.cloud_skipped ?? [];
  if (!signals.length && !notes.length && !skipped.length) return null;
  const groups = new Map(signals.map(group => [group.plugin_id, group]));
  const topics = new Map(report.topics.map(topic => [topic.topic_id, topic.title]));
  const total = signals.reduce((count, group) => count + group.facts.length, 0);
  const privacy = skipped.length > 0 && <p className="dream-privacy-note">
    <LockKeyhole aria-hidden="true" />
    <span>{tr("为保护隐私，云端整理已跳过这些来源：{0}。", skipped.map(source => source.plugin_name).join(tr("、")))}</span>
  </p>;
  return <section className="dream-section dream-cross-domain" aria-label={tr("跨领域关联与插件摘要")}>
    {notes.length > 0 && <>
      <h3><Sparkles aria-hidden="true" />{tr("跨领域关联")}</h3>
      {notes.map(note => <article key={note.text} className="dream-cross-note">
        <p>{note.text}</p>
        <ul className="dream-evidence" aria-label={tr("已核对的证据来源")}>
          {note.evidence.map(ref => ref.source === "topic" ?
            <li key={`topic:${ref.topic_id}`} title={tr("整理时引用的主题")}>{tr("主题 ·")} {topics.get(ref.topic_id) || `#${ref.topic_id}`}</li> :
            <li key={JSON.stringify([ref.plugin_id, ref.fact_id, ref.quote])} title={ref.quote}>
              {groups.get(ref.plugin_id)?.plugin_name ?? tr("插件来源")} · {ref.quote}
            </li>)}
        </ul>
      </article>)}
    </>}
    {signals.length > 0 && <details className="dream-plugin-signals">
      <summary><ChevronDown aria-hidden="true" /><strong>{tr("来自插件的参考信息")}</strong><small>{signals.length} {tr("个来源 ·")} {total} {tr("条记录")}</small></summary>
      <div className="dream-signal-groups">
        {signals.map(group => <div key={group.plugin_id} className="dream-signal-group">
          <h4>{group.plugin_name}</h4>
          <ul>{group.facts.map(fact => <li key={fact.fact_id} data-tone={fact.tone}>
            <span>{fact.text}</span>
            <small>{digestSensitivityLabels[fact.sensitivity]}</small>
          </li>)}</ul>
        </div>)}
      </div>
    </details>}
    {privacy}
  </section>;
}

export function DreamReportView({
  entries, day, select, space, spaceName, clearSpace, expanded, toggleExpanded, locate, enter, toggle, todoStates,
  resolveProposal, resolving, updateTopic, dismissTopicAction, conflictActions, requireDay,
}: {
  conflictActions?: DreamConflictActions; requireDay?: boolean;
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
  const [expandedDay, setExpandedDay] = useState("");
  const entry = entries.find((item) => item.day === day) || (!requireDay ? entries[0] : undefined);
  if (!entry) return null;
  const report = entry.report?.version === 2 ? filterDreamReport(entry.report, space) : null;
  const pending = report?.proposals.filter((item) => item.status === "pending") ?? [];
  const showAll = expandedDay === entry.day;
  // One allowance across both columns. Always leave conflicts visible.
  const conflicts = report?.memory_conflicts ?? [];
  const hasConflicts = conflicts.length > 0 || Boolean(report?.conflicts_text);
  let actionCount = Number(hasConflicts);
  function visible<T>(items: T[]) {
    const remaining = Math.max(0, 5 - actionCount);
    actionCount += items.length;
    return showAll ? items : items.slice(0, remaining);
  }
  const visiblePending = visible(pending);
  const visibleTodos = visible(report?.todos ?? []);
  const followups = new Map(report?.topics.map(topic => [topic.topic_id, visible(topicFollowupTexts(topic))]));
  const review = visible(report?.proposals.filter((item) => item.status === "review") ?? []);
  const hidden = actionCount - 5;
  const history = report?.proposals.filter((item) => item.status !== "pending" && item.status !== "review") ?? [];
  const hasDetails = report ? dreamDetailsAvailable(report) : !space && Boolean(entry.memory.trim());
  const emptySpace = Boolean(space) && !hasDetails;
  const heroContent = <>
    <span className="dream-hero-date"><MoonStar aria-hidden="true" /> <time dateTime={entry.day}>{entry.day}</time></span>
    <strong className="dream-headline">{report?.headline || tr("每日记忆")}</strong>
    <span className="topic-metrics">
      {space && <small>{spaceName || space}</small>}
      {report && dreamMetrics(report.stats).map((metric) => <small key={metric}><b>{metric.split(" ")[0]}</b> {metric.slice(metric.indexOf(" ") + 1)}</small>)}
      {!!report?.cross_domain_notes?.length && <small><b>{report.cross_domain_notes.length}</b> {tr("条跨领域关联")}</small>}
      {!!report?.plugin_signals?.length && <small><b>{report.plugin_signals.reduce((n, group) => n + group.facts.length, 0)}</b> {tr("条插件参考信息")}</small>}
    </span>
  </>;
  return (
    <section className="dream-report" id="recent-dreams" aria-label={tr("Dreaming 整理结果")}>
      <div className="dream-report-toolbar">
        <div className="dream-date-list" aria-label={tr("报告日期")}>
          {entries.map((item) => <button key={item.day} className="pill" title={item.day}
            aria-label={item.day} aria-pressed={entry.day === item.day}
            onClick={() => { if (entry.day !== item.day) select(item.day); }}>{shortDay(item.day)}</button>)}
        </div>
        {!space && <a download={entry.day + ".md"} href={"data:text/markdown;charset=utf-8," + encodeURIComponent(entry.memory)}>
          <Download /> {tr("导出文档")}
        </a>}
      </div>
      {!hasDetails ? <>
        <div className="dream-hero tide-scene">{heroContent}</div>
        {emptySpace && <div className="dream-section dream-empty">
          <p>{tr("该空间当日暂无整理记录")}</p>
          <button type="button" className="pill" onClick={clearSpace}>{tr("查看全部")}</button>
        </div>}
      </> : (
        <button type="button" className="dream-hero tide-scene" aria-expanded={expanded}
          aria-controls="dream-report-details" onClick={toggleExpanded}>
          {heroContent}
          <span className="dream-details-toggle">
            {expanded ? tr("收起详情") : tr("展开详情")} <ChevronDown aria-hidden="true" />
          </span>
        </button>
      )}
      <div className="dream-details tide-fold" id="dream-report-details" inert={!hasDetails || !expanded}>
        <div key={entry.day}>
          {hasDetails && (!report ? <div className="dream-section"><Markdown text={entry.memory} /></div> : <div className="dream-columns">
            <div>
              <CrossDomainSignals report={report} />
              {hidden > 0 && <button type="button" className="pill" aria-expanded={showAll}
                onClick={() => setExpandedDay(showAll ? "" : entry.day)}>
                {showAll ? tr("收起") : tr("展开其余 {0} 条", hidden)} <ChevronDown aria-hidden="true" />
              </button>}
              {visibleTodos.length > 0 && <section className="dream-section">
                <h3><ListTodo aria-hidden="true" />{tr("待办与提醒")}</h3>
                {visibleTodos.map((item) => <TopicTodoRow key={item.message_id} item={item}
                  done={item.archived || (todoStates.get(item.message_id) ?? (item.status === "done"))} toggle={toggle}
                  context={[item.space_name, item.topic_title].filter(Boolean).join(" · ")} />)}
              </section>}
              {report.topics.length > 0 && <section className="dream-topics">
                <h3><BookOpen aria-hidden="true" />{tr("核心主题进展")}</h3>
                {report.topics.map((topic) => <article key={topic.topic_id} className={`dream-section dream-topic ${spaceTone(topic.space_slug)}`}>
                  <div className="dream-topic-heading">
                    <h4>{topic.title}</h4>
                    {!space && <span className="dream-topic-space">{topic.space_name}</span>}
                  </div>
                  {topic.summary && !topic.key_conclusions.includes(topic.summary) && <p>{topic.summary}</p>}
                  {topic.key_conclusions.length > 0 && <ul>{topic.key_conclusions.map((text) => <li key={text}>{text}</li>)}</ul>}
                  <TopicWait wait_state={topic.wait_state} wait_note={topic.wait_note} />
                  <TopicFollowups id={topic.topic_id} status={topic.status} actions={followups.get(topic.topic_id) ?? []}
                    update={updateTopic} dismiss={dismissTopicAction} />
                  <div className="topic-actions">
                    {topic.latest_message_id != null && <button type="button" onClick={() => locate(topic.latest_message_id!)}>{tr("定位原文")} <ArrowUpRight /></button>}
                    <button type="button" onClick={() => enter(topic.space_slug)}>{tr("进入空间")} <ArrowUpRight /></button>
                  </div>
                </article>)}
              </section>}
              {report.insights.length > 0 && <section className="dream-section">
                <h3><NotebookPen aria-hidden="true" />{tr("沉淀的决策与偏好")}</h3>
                <ul>{report.insights.map((item) => <li key={item.message_id}>{item.text}</li>)}</ul>
              </section>}
            </div>
            <div>
              {pending.length > 0 && <section className="dream-section">
                <h3><Sparkles aria-hidden="true" />{tr("待确认提案")}</h3>
                <ul className="dream-proposals">{visiblePending.map((item) => <li key={item.id}>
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
                <h3><History aria-hidden="true" />{tr("提案记录")}</h3>
                <ul className="dream-proposals">{history.map((item) => <li key={item.id}>
                  {item.kind === "skill" ? <SkillProposalCard skill={item.skill} text={item.text} locate={locate} /> : item.text}{" "}
                  <small className={item.status === "accepted" ? "topic-status done" : "topic-status"}>
                    {item.status === "accepted" ? tr("已接受") : item.status === "rejected" ? tr("已忽略") : tr("状态未知")}
                  </small>
                </li>)}</ul>
              </section>}
              {(hasConflicts || review.length > 0) && <section className="dream-section dream-review" id="dream-review-conflicts" tabIndex={-1}>
                <h3><ShieldCheck aria-hidden="true" />{tr("待核对事项")}</h3>
                {conflicts.length > 0 && conflictActions ? <DreamMemoryConflicts pairs={conflicts} actions={conflictActions} />
                  : hasConflicts && <p>{tr("请核对相冲突的偏好。")}</p>}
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
