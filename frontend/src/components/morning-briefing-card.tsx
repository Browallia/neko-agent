import { tr, getLocale } from "../i18n/index.ts";
import { useId, useRef, useState } from "react";
import { ArrowUpRight, BookOpen, CalendarRange, ChevronDown, ChevronRight, HeartPulse, History, ListTodo, RotateCcw, Sparkles, Sunrise } from "lucide-react";
import { BriefingMemoryConflicts } from "./briefing-memory-conflicts.tsx";
import type { OpenMemoryConflicts } from "../lib/memory-conflicts";
import { BriefingLooseEnds } from "./briefing-loose-ends";
import type { ActOnLooseEnd } from "../lib/batch-d";
import type { BriefingPluginSection, BriefingTarget, MorningBriefing } from "../lib/chat-types";
import { todoDisplayDetail, todoDisplaySummary } from "../lib/todo-display";
import { proposalLabels, topicFollowupTexts, type UpdateTopic, type DismissTopicAction, type ProposalResolution, type ResolveProposal } from "../lib/dream-types";
import { TopicFollowups, TopicWait } from "./topic-followups";
import { BriefingPluginSections } from "./briefing-plugin-sections";
import { BriefingActions, hasWatchUpdates, WatchDigest } from "./watch-notices";
import { briefingDigest, briefingSummary } from "../lib/briefing-text";
import { ProposalActions } from "./proposal-actions";
import "./morning-briefing-card.css";

type Props = {
  briefing: MorningBriefing;
  scheduledAt: string | null;
  actOnLooseEnd?: ActOnLooseEnd;
  locateLooseEnd?: (id: number) => void;
  editSchedule: () => void;
  finishTodo: (id: number) => Promise<boolean>;
  updateTopic?: UpdateTopic;
  dismissTopicAction?: DismissTopicAction;
  openSpace: (slug: string) => void;
  openEcho: (id: number) => void;
  openDreaming: () => void;
  openMemoryConflicts?: OpenMemoryConflicts;
  openHistory?: () => void;
  openProposals: () => void;
  resolveProposal?: ResolveProposal;
  resolvingProposal?: ProposalResolution | null;
  openWiki?: (id: number) => void;
  deleteWiki?: (id: number) => Promise<boolean>;
  rollbackWiki?: (sha: string) => Promise<boolean>;
  askPrompt?: (prompt: string) => void;
  askWatch?: (prompt: string) => void;
  openBriefingTarget?: (target: BriefingTarget) => void;
  canOpenWorkbench?: (section: BriefingPluginSection) => boolean;
  openWorkbench?: (section: BriefingPluginSection) => void;
  openPluginDetail?: (section: BriefingPluginSection) => void;
};

const dateFormat = () => new Intl.DateTimeFormat(getLocale(), {
  month: "long", day: "numeric", weekday: "short", timeZone: "UTC",
});
const collapsedWikiLimit = 2;
const collapsedProposalLimit = 2;

function spaceTone(slug: string): string {
  if (slug === "life" || slug === "daily" || slug === "work" || slug === "stock") return slug;
  return "custom";
}

export function MorningBriefingCard({
  briefing, scheduledAt, editSchedule, finishTodo, openSpace, openEcho, openHistory,
  openDreaming, openMemoryConflicts = openDreaming, openProposals, openWiki, deleteWiki, rollbackWiki,
  actOnLooseEnd, locateLooseEnd, askPrompt, askWatch, openBriefingTarget, openPluginDetail, canOpenWorkbench, openWorkbench, updateTopic, dismissTopicAction, resolveProposal, resolvingProposal,
}: Props) {
  const { date, sections } = briefing;
  const titleId = useId();
  const updatesRef = useRef<HTMLDivElement>(null);
  const isWeekly = briefing.period_type === "weekly";
  const wikiListId = useId();
  const proposalListId = useId();
  const [proposalsExpanded, setProposalsExpanded] = useState(false);
  const [saving, setSaving] = useState<ReadonlySet<number>>(new Set());
  const [error, setError] = useState("");
  const inFlight = useRef(new Set<number>());

  const [manageWikiId, setManageWikiId] = useState<number | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);
  const [deletingIds, setDeletingIds] = useState<ReadonlySet<number>>(new Set());
  const [removedWikiIds, setRemovedWikiIds] = useState<ReadonlySet<number>>(new Set());
  const [wikiExpanded, setWikiExpanded] = useState(false);
  const [wikiError, setWikiError] = useState("");
  const deletingRef = useRef(new Set<number>());

  const [confirmRollback, setConfirmRollback] = useState(false);
  const [rollingBack, setRollingBack] = useState(false);
  const [rolledBackSha, setRolledBackSha] = useState<string | null>(null);

  const conflicts = sections.find(section => section.kind === "memory_conflicts")?.items ?? [];
  const conflictRow = <BriefingMemoryConflicts key="memory_conflicts" items={conflicts} open={openMemoryConflicts} />;
  const todos = sections.find(section => section.kind === "todos")?.items ?? [];
  const plugins = sections.find(section => section.kind === "plugin_sections")?.items ?? [];
  const echoes = sections.find(section => section.kind === "echoes")?.items ?? [];
  const proposals = sections.find(section => section.kind === "proposals");
  const proposalCount = proposals?.items?.length ?? proposals?.count ?? 0;
  const currentTodos = todos.filter(todo => !todo.archived);
  const pending = currentTodos.filter(todo => !todo.done && !saving.has(todo.id)).length;
  const digest = briefingDigest(sections.find(section => section.kind === "watch_digest"));
  const looseCount = sections.find(section => section.kind === "loose_ends")?.items.filter(item => item.status === "open").length ?? 0;
  let actionCount = digest.actionable.length + pending + echoes.length + looseCount + proposalCount;
  const wiki = sections.find(section => section.kind === "wiki");
  const hasWiki = wiki?.items.some(item => !removedWikiIds.has(item.id))
    || wiki?.curation?.merged_count || wiki?.curation?.pruned_count || wiki?.curation?.archived_count;

  async function complete(id: number) {
    if (inFlight.current.has(id)) return;
    inFlight.current.add(id);
    setSaving(new Set(inFlight.current));
    setError("");
    try {
      if (!await finishTodo(id)) setError(tr("待办未能完成，请重试"));
    } catch {
      setError(tr("待办未能完成，请重试"));
    } finally {
      inFlight.current.delete(id);
      setSaving(new Set(inFlight.current));
    }
  }

  async function handleDeleteWiki(id: number) {
    if (!deleteWiki || deletingRef.current.has(id)) return;
    deletingRef.current.add(id);
    setDeletingIds(new Set(deletingRef.current));
    setWikiError("");
    try {
      const ok = await deleteWiki(id);
      if (ok) {
        setConfirmDeleteId((cur) => (cur === id ? null : cur));
        setManageWikiId((cur) => (cur === id ? null : cur));
        setRemovedWikiIds((cur) => new Set(cur).add(id));
      } else {
        setWikiError(tr("Wiki 页面未能删除，请重试"));
      }
    } catch {
      setWikiError(tr("Wiki 页面未能删除，请重试"));
    } finally {
      deletingRef.current.delete(id);
      setDeletingIds(new Set(deletingRef.current));
    }
  }

  async function handleRollbackWiki(sha: string) {
    if (!rollbackWiki || rollingBack) return;
    setRollingBack(true);
    setWikiError("");
    try {
      const ok = await rollbackWiki(sha);
      if (ok) {
        setConfirmRollback(false);
        setRolledBackSha(sha);
      } else {
        setWikiError(tr("撤销整理失败，请稍后重试"));
      }
    } catch {
      setWikiError(tr("撤销整理失败，请稍后重试"));
    } finally {
      setRollingBack(false);
    }
  }

  function renderSection(section: MorningBriefing["sections"][number]) {
    switch (section.kind) {
      case "todos":
        if (!section.items.length) return null;
        return (
          <section className="morning-section" key={section.kind}>
            <h3><ListTodo aria-hidden="true" />{tr("今日待办")} <span className="morning-todo-count">
              {currentTodos.length - pending} / {currentTodos.length} {tr("已完成")}
            </span></h3>
            <ul>
              {section.items.map((todo) => {
                const checked = Boolean(todo.archived || todo.done || saving.has(todo.id));
                const due = todo.due_at;
                const overdue = due && due.slice(0, 10) < date;
                const summary = todoDisplaySummary(todo);
                const detail = todoDisplayDetail(todo);
                return (
                  <li key={todo.id}>
                    <label className={todo.archived ? "morning-todo morning-todo-archived" : "morning-todo"}>
                      <input type="checkbox" checked={checked} disabled={checked}
                        onChange={todo.archived ? undefined : () => void complete(todo.id)} />
                      <span>
                        <span className="morning-todo-content">{summary}</span>
                        {detail && <small className="morning-todo-detail">{detail}</small>}
                        {todo.archived && <small>{tr("已归档")}</small>}
                      </span>
                      {due && (
                        <time className={overdue && !todo.archived ? "morning-todo-overdue" : undefined}
                          dateTime={due.replace(" ", "T")}>
                          {overdue ? due.slice(5, 10) + " " : ""}{due.slice(11, 16)}
                        </time>
                      )}
                    </label>
                  </li>
                );
              })}
            </ul>
            {error && <p className="morning-error" role="alert">{error}</p>}
          </section>
        );
      case "loose_ends":
        return section.items.length ? <BriefingLooseEnds key={section.kind} items={section.items} date={date}
          act={actOnLooseEnd} locate={locateLooseEnd} /> : null;
      case "topics":
        if (!section.items.length) return null;
        return (
          <section className="morning-section morning-topics-section" key={section.kind}>
            <h3><BookOpen aria-hidden="true" />{isWeekly ? tr("本周进展") : tr("近期进展")}
              <small>{section.items.length} {tr("个关注主题")}</small>
            </h3>
            <ul>
              {section.items.map((topic) => (
                <li key={topic.topic_id} className={topic.done ? "morning-topic-inactive" : undefined}>
                  <button type="button" className="morning-topic" onClick={() => openSpace(topic.space_slug)}>
                    <span className="morning-topic-label">
                      <small>{topic.space_label}</small>{" "}
                      <span>{topic.title}</span>
                    </span>
                    <ArrowUpRight aria-hidden="true" />
                  </button>
                  {topic.summary && <p className="morning-topic-summary" title={topic.summary}>{topic.summary}</p>}
                  {!topic.done && <TopicWait wait_state={topic.wait_state} wait_note={topic.wait_note} />}
                  {Number.isInteger(topic.topic_id) && updateTopic && dismissTopicAction &&
                    <TopicFollowups id={topic.topic_id} status={topic.status ?? "active"}
                      actions={topicFollowupTexts(topic)} update={updateTopic} dismiss={dismissTopicAction} canRestore />}
                </li>
              ))}
            </ul>
          </section>
        );
      case "wiki": {
        const wikiItems = section.items.filter((item) => !removedWikiIds.has(item.id));
        const extraCount = wikiItems.length - collapsedWikiLimit;
        const mobileExtra = wikiItems.length - 1;
        const visibleItems = wikiExpanded ? wikiItems : wikiItems.slice(0, collapsedWikiLimit);
        const curation = section.curation;
        const hasCuration = Boolean(
          curation && (curation.merged_count > 0 || curation.pruned_count > 0 || curation.archived_count),
        );
        if (!visibleItems.length && !hasCuration) return null;

        const curationParts: string[] = [];
        if (curation?.merged_count) curationParts.push(tr("合并 {0} 篇", curation.merged_count));
        if (curation?.pruned_count) curationParts.push(tr("清理 {0} 篇", curation.pruned_count));
        if (curation?.archived_count) curationParts.push(tr("归档 {0} 篇", curation.archived_count));
        const sha = curation?.rollback_sha || null;
        const isRolledBack = Boolean(sha && rolledBackSha === sha);

        return (
          <section className="morning-section morning-wiki-section" key={section.kind}>
            <div className="morning-wiki-header">
              <h3>
                <span>{isWeekly ? tr("本周 Dreaming") : tr("昨夜 Dreaming")}
                  <small>{tr("更新 {0} 篇笔记", wikiItems.length)}</small>
                </span>
              </h3>
              <button type="button" className="morning-report-link" aria-label={tr("查看完整 Dreaming")} onClick={openDreaming}>
                {tr("完整报告")} <ArrowUpRight aria-hidden="true" />
              </button>
            </div>
            {hasCuration && (
              <div className="morning-wiki-curation" role="status">
                <span className="morning-wiki-curation-text">
                  {tr("昨夜 Dreaming")} {curationParts.join(" · ")}
                </span>
                {sha && rollbackWiki && (
                  <div className="morning-wiki-curation-actions">
                    {isRolledBack ? (
                      <span className="morning-wiki-done-tag">{tr("已撤销")}</span>
                    ) : confirmRollback ? (
                      <>
                        <button
                          type="button"
                          className="morning-wiki-confirm-btn"
                          disabled={rollingBack}
                          onClick={() => void handleRollbackWiki(sha)}
                        >
                          {rollingBack ? tr("正在撤销…") : tr("确认撤销")}
                        </button>
                        <button
                          type="button"
                          className="morning-wiki-cancel-btn"
                          disabled={rollingBack}
                          onClick={() => setConfirmRollback(false)}
                        >
                          {tr("取消")}
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        className="morning-wiki-rollback-btn"
                        onClick={() => setConfirmRollback(true)}
                      >
                        <RotateCcw aria-hidden="true" />
                        <span>{tr("撤销本次整理")}</span>
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}
            {visibleItems.length > 0 && (
              <ul className="morning-wiki-list" id={wikiListId} data-expanded={wikiExpanded}>
                {visibleItems.map((item) => {
                  const tone = spaceTone(item.space_slug);
                  const confirming = confirmDeleteId === item.id;
                  const deleting = deletingIds.has(item.id);
                  const summary = briefingSummary(item.evolution_delta || item.summary || "");
                  const managing = manageWikiId === item.id;
                  return (
                    <li
                      key={item.id}
                      className={"morning-wiki-item" + (deleting ? " morning-wiki-item-busy" : "")}
                    >
                      <div className="morning-wiki-row">
                        <button
                          type="button"
                          className="morning-wiki-open"
                          onClick={() => openWiki?.(item.id)}
                          disabled={!openWiki}
                        >
                          <span className="morning-wiki-title-line">
                            <span className={`morning-wiki-space morning-wiki-space-${tone}`}>
                              {item.space_name}
                            </span>
                            <span className="morning-wiki-title">{item.title}</span>
                          </span>
                          {summary && <span className="morning-wiki-summary" title={summary}>{summary}</span>}
                          {item.review_after && <span className="morning-wiki-summary">
                            {tr("复核已到期 ·")} {item.review_after}{item.as_of && tr(" · 基准 {0}", item.as_of)}
                          </span>}
                          {item.conflict_note && <span className="morning-wiki-summary">{tr("待核对 ·")} {item.conflict_note}</span>}
                        </button>
                        {deleteWiki && (
                          <div className="morning-wiki-actions" data-managing={managing}>
                            {confirming ? (
                              <>
                                <button
                                  type="button"
                                  className="morning-wiki-confirm-delete"
                                  disabled={deleting}
                                  onClick={() => void handleDeleteWiki(item.id)}
                                >
                                  {deleting ? tr("删除中…") : tr("确认删除")}
                                </button>
                                <button
                                  type="button"
                                  className="morning-wiki-cancel-btn"
                                  disabled={deleting}
                                  onClick={() => {
                                    setConfirmDeleteId(null);
                                    setManageWikiId(null);
                                  }}
                                >
                                  {tr("取消")}
                                </button>
                              </>
                            ) : (
                              <>
                                {managing && <button type="button" className="morning-wiki-confirm-delete"
                                  aria-label={tr("删除 {0}", item.title)}
                                  onClick={() => setConfirmDeleteId(item.id)}>{tr("删除")}</button>}
                                <button type="button" className="morning-wiki-menu"
                                  aria-label={tr("管理笔记「{0}」", item.title)}
                                  aria-expanded={managing}
                                  onClick={() => {
                                    setConfirmDeleteId(null);
                                    setManageWikiId(managing ? null : item.id);
                                  }}>⋯</button>
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
            {mobileExtra > 0 && (
              <button
                type="button"
                className="morning-wiki-toggle morning-wiki-more"
                data-mobile-only={extraCount === 0}
                aria-expanded={wikiExpanded}
                aria-controls={wikiListId}
                onClick={() => {
                  setWikiExpanded(!wikiExpanded);
                  if (wikiExpanded) {
                    setConfirmDeleteId(null);
                    setManageWikiId(null);
                  }
                }}
              >
                {wikiExpanded ? tr("收起") : <>
                  <span className="morning-wiki-more-desktop">{tr("查看其余 {0} 篇", extraCount)}</span>
                  <span className="morning-wiki-more-mobile">{tr("查看其余 {0} 篇", mobileExtra)}</span>
                </>}
                <ChevronDown aria-hidden="true" />
              </button>
            )}
            {wikiError && <p className="morning-error" role="alert">{wikiError}</p>}
          </section>
        );
      }
      case "echoes":
        if (!section.items.length) return null;
        return (
          <section key={section.kind} className="morning-section morning-echoes">
            <h3><History aria-hidden="true" />{tr("回看 Echo")} <small>{section.items.length} {tr("条到期")}</small>
              <button type="button" className="morning-reminder" onClick={() => openEcho(section.items[0].id)}>
                {tr("去复盘")} <ChevronRight aria-hidden="true" />
              </button>
            </h3>
            {section.items[0].decision_quote && <blockquote>{section.items[0].decision_quote}</blockquote>}
          </section>
        );
      case "proposals": {
        const { items, count } = section;
        if (!items) return count > 0 ? (
          <button key={section.kind} type="button" className="morning-reminder" onClick={openProposals}>
            {count} {tr("条提案待确认")} <ChevronRight aria-hidden="true" />
          </button>
        ) : null;
        if (!items.length) return null;
        const extraCount = items.length - collapsedProposalLimit;
        return (
          <section className="morning-section morning-proposals" key={section.kind}>
            <div className="morning-wiki-header">
              <h3><Sparkles aria-hidden="true" />{tr("待确认提案")} <span className="morning-wiki-pill">{tr("{0} 条", items.length)}</span></h3>
              <button type="button" className="morning-proposals-open" onClick={openProposals}>
                {tr("查看详情")} <ChevronRight aria-hidden="true" />
              </button>
            </div>
            <ul id={proposalListId}>
              {(proposalsExpanded ? items : items.slice(0, collapsedProposalLimit)).map((item) => (
                <li className="morning-proposal" key={item.id}>
                  <div className="morning-proposal-copy">
                    <span className="topic-status">{proposalLabels[item.kind] ?? tr("提案")}</span>
                    <div className="morning-wiki-title morning-proposal-preview">{item.title || item.text}</div>
                    {item.title && item.text && <p className="morning-wiki-summary morning-proposal-preview">{item.text}</p>}
                  </div>
                  {resolveProposal && <ProposalActions id={item.id} skill={item.kind === "skill"}
                    resolving={resolvingProposal} onResolve={(action) => void resolveProposal(item.id, action)} />}
                </li>
              ))}
            </ul>
            {extraCount > 0 && (
              <button type="button" className="morning-wiki-toggle"
                aria-expanded={proposalsExpanded} aria-controls={proposalListId}
                onClick={() => setProposalsExpanded(!proposalsExpanded)}>
                {proposalsExpanded ? tr("收起") : tr("展开其余 {0} 条", extraCount)} <ChevronDown aria-hidden="true" />
              </button>
            )}
          </section>
        );
      }
      case "memory_conflicts":
        return conflictRow;
      case "watch_digest":
        return hasWatchUpdates(digest) ? <WatchDigest key={section.kind} {...digest} ask={askWatch ?? askPrompt} /> : null;
      case "plugin_sections":
        if (!section.items.length) return null;
        return (
          <section className="morning-section morning-plugin-section" key={section.kind}>
            <BriefingPluginSections
              items={section.items.map(item => {
                const freshness = "freshness" in item ? item.freshness : null;
                const label = freshness === "fresh" ? tr("最近更新") : freshness === "cached" ? tr("缓存命中") : freshness === "unavailable" ? tr("离线") : "";
                return label ? { ...item, subtitle: [label, item.subtitle].filter(Boolean).join(" · ") } : item;
              })}
              endDate={briefing.end_date ?? date}
              onAsk={askPrompt}
              onOpenDetail={openPluginDetail}
              canOpenWorkbench={canOpenWorkbench} onOpenWorkbench={openWorkbench}
            />
          </section>
        );
      default:
        return null;
    }
  }

  const openTarget = (target: BriefingTarget) => {
    if (target.kind === "echo") openEcho(target.id);
    else openBriefingTarget?.(target);
  };
  const ask = askWatch ?? askPrompt;
  const compact = briefing.layout_version === 2 && !isWeekly;
  const overview = [];
  const updates = [];
  const order = ["memory_conflicts", "watch_digest", "todos", "loose_ends", "echoes", "proposals", "wiki", "topics", "plugin_sections"];
  if (compact) {
    const actions = [
      ...digest.actionable.map(({title, target}) => ({ title, open: target && (openBriefingTarget || target.kind === "echo")
        ? () => openTarget(target) : ask && (() => ask(tr("聊聊早报里的「{0}」这条变化。", title))) })),
      ...(proposals?.items ?? []).map(p => ({title: p.title || p.text, open: openProposals})),
      ...currentTodos.filter(t => !t.done && !digest.actionable.some(a => a.target?.kind === "todo" && a.target.id === t.id))
        .map(t => ({title: todoDisplaySummary(t), open: () => openBriefingTarget?.({kind: "todo", id: t.id})})),
      ...echoes.filter(e => !digest.actionable.some(a => a.target?.kind === "echo" && a.target.id === e.id))
        .map(e => ({title: e.decision_quote || tr("去复盘"), open: () => openEcho(e.id)})),
      ...(sections.find(s => s.kind === "loose_ends")?.items ?? []).filter(e => e.status === "open")
        .map(e => ({title: e.title, open: () => locateLooseEnd?.(e.source_message_id)})),
    ];
    actionCount = actions.length + Number(conflicts.length > 0);
    overview.push(<section className="morning-section" key="actions"><h3>{tr("今日需要处理")}</h3>
      {conflictRow}
      {actions.length ? <ul>{actions.slice(0, 5).map((a,i) => <li key={i}>{a.open ? <button type="button" className="morning-topic" onClick={a.open}>{a.title}</button> : a.title}</li>)}</ul> : !conflicts.length && tr("今早暂无需要立刻处理的事")}
      {actions.length > 5 && openHistory && <button type="button" onClick={openHistory}>{tr("另有 {0} 条未列出", actions.length-5)}</button>}
    </section>);
    const progress = [
      ...(wiki?.items ?? []).filter(w => !removedWikiIds.has(w.id)).map(w => ({key: `w${w.id}`, title: w.title, open: () => openWiki?.(w.id)})),
      ...(sections.find(s => s.kind === "topics")?.items ?? []).map(t => ({key: `t${t.topic_id}`, title:t.title, open: () => openSpace(t.space_slug)})),
    ];
    updates.push(<section className="morning-section" key="progress"><h3>{tr("昨日推进与沉淀")}</h3>
      {progress.length ? <ul>{progress.slice(0, 5).map(p => <li key={p.key}><button type="button" className="morning-topic" onClick={p.open}>{p.title}<ArrowUpRight /></button></li>)}</ul> : tr("暂无更新")}
    </section>);
    if (plugins.length || hasWatchUpdates(digest)) updates.push(<section key="plugins" className="morning-section"><h3>{tr("插件精选")}</h3>
      {plugins.length > 0 && <BriefingPluginSections items={plugins} endDate={date} onAsk={askPrompt} onOpenDetail={openPluginDetail}
        canOpenWorkbench={canOpenWorkbench} onOpenWorkbench={openWorkbench} />}
      {hasWatchUpdates(digest) && <details><summary>{tr("盯梢与昨夜动态")}</summary><WatchDigest {...digest} ask={askWatch ?? askPrompt} /></details>}
    </section>);
  } else if (!isWeekly) {
    overview.push(<BriefingActions key="actionable" items={digest.actionable} count={actionCount}
      open={openBriefingTarget ? openTarget : undefined} ask={ask} />);
  }
  for (const section of (compact ? [] : [...sections]).sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind))) {
    const content = renderSection(section);
    if (!content) continue;
    if (["memory_conflicts", "todos", "loose_ends", "echoes", "proposals"].includes(section.kind) || (isWeekly && section.kind === "topics")) {
      overview.push(content);
    } else {
      updates.push(content);
    }
  }
  const wikiCount = wiki?.items.filter(item => !removedWikiIds.has(item.id)).length ?? 0;
  const summary = actionCount ? [
    tr("{0} 项需要你处理", actionCount),
    digest.watches.length > 0 && tr("{0} 条盯梢有新动态", digest.watches.length),
    wikiCount > 0 && tr("昨夜整理了 {0} 篇笔记", wikiCount),
  ].filter(Boolean).join(" · ") : tr("今早很清爽，没有卡住你的事。");
  const mobileSummary = actionCount ? [
    tr("{0} 项待处理", actionCount),
    digest.watches.length > 0 && tr("{0} 条盯梢", digest.watches.length),
    wikiCount > 0 && tr("{0} 篇笔记", wikiCount),
  ].filter(Boolean).join(" · ") : summary;
  const periodLabel = isWeekly
    ? tr("每周报告 · {0}{1}", briefing.period_key || date, briefing.start_date && briefing.end_date ? ` (${briefing.start_date.slice(5)}–${briefing.end_date.slice(5)})` : "")
    : null;

  return (
    <section className={"morning-briefing" + (isWeekly ? " is-weekly" : "")} aria-labelledby={titleId}>
      <div className="tide-scene morning-cover">
        <h2 id={titleId}>
          {isWeekly ? <CalendarRange aria-hidden="true" /> : <Sunrise aria-hidden="true" />}
          {isWeekly ? (
            <span>{periodLabel}</span>
          ) : (
            <span>{tr("晨间简报 ·")} <time dateTime={date}>{dateFormat().format(new Date(date)).replace(/\s*(周.)/, " $1")}</time></span>
          )}
        </h2>
        {!isWeekly && <div className="morning-greeting">
          {tr("早安。")}
        </div>}
        {(briefing.headline || (!isWeekly && summary)) && (
          <p className="morning-weekly-headline">{briefing.headline || <>
            <span className="morning-summary-desktop">{summary}</span>
            <span className="morning-summary-mobile">{mobileSummary}</span>
          </>}</p>
        )}
      </div>
      {isWeekly && !!overview.length && !!updates.length && <button type="button" className="morning-jump" onClick={() => {
        updatesRef.current?.focus({ preventScroll: true });
        updatesRef.current?.scrollIntoView({ block: "start" });
      }}>
        <HeartPulse aria-hidden="true" />
        {plugins.length ? tr("插件与记忆") : tr("查看记忆")}
        <ChevronDown aria-hidden="true" />
      </button>}
      {overview.length || updates.length ? <div className="morning-columns">
        {!!overview.length && <div>{overview}</div>}
        {!!updates.length && <div ref={updatesRef} tabIndex={-1}>{updates}</div>}
      </div> : <p className="morning-empty">{isWeekly ? tr("本周暂无汇总事项") : tr("今日暂无待办或跟进事项")}</p>}
      <footer className="morning-footer">
        {(compact || !hasWiki) && <button type="button" onClick={openDreaming}>{tr("查看完整 Dreaming")}</button>}
        {compact && wiki?.curation?.rollback_sha && rollbackWiki && <button type="button" disabled={rollingBack || rolledBackSha === wiki.curation.rollback_sha}
          onClick={() => confirmRollback ? void handleRollbackWiki(wiki.curation!.rollback_sha!) : setConfirmRollback(true)}>
          {confirmRollback ? tr("确认撤销") : tr("撤销本次整理")}</button>}
        {compact && wikiError && <small role="alert">{wikiError}</small>}
        {openHistory && <button type="button" onClick={openHistory}><History aria-hidden="true" />{tr("简报回看")}</button>}
        <button type="button" onClick={editSchedule}>
          {scheduledAt && <span>{tr("每日 {0} 推送 · ", scheduledAt)}</span>}<span className="morning-adjust">{tr("调整")}</span>
        </button>
      </footer>
    </section>
  );
}
