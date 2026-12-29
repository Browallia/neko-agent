import { tr } from "../i18n/index.ts";
export type TopicStatus = "active" | "done" | "paused" | "archived";
export const topicStatusLabels: Record<TopicStatus, string> = {
  get active() { return tr("进行中"); }, get done() { return tr("已完成"); }, get paused() { return tr("已暂停"); }, get archived() { return tr("已归档"); },
};

export type DreamStats = {
  active_topics: number; open_todos: number; reclassified_turns: number; proposals: number;
};
export type DreamTopicLink = {
  topic_id: number; title: string; space_slug: string; space_name: string; status: TopicStatus;
};
export type TopicTodo = {
  message_id: number; content: string; summary?: string | null; due_at?: string | null;
  status: "todo" | "done"; created_at: string;
  archived?: boolean;
};
export type TopicTurn = {
  id: number; content: string; reply_excerpt: string; created_at: string;
  has_attachment: boolean; is_noise: boolean; subtask_ids?: number[]; has_report?: boolean;
};
export type TopicSubtask = {
  id: number; title: string; status: "queued" | "running" | "waiting_approval" | "paused_budget" | "done" | "failed" | "cancelled";
  conclusion: string; message_id: number; anchor_message_id: number | null; result_message_id: number | null;
};
export type DreamTodoItem = TopicTodo & {
  space_slug: string; space_name: string; topic_id: number | null; topic_title: string;
};
export type DreamNextAction = {
  text: string;
  evidence_kind: "open_todo" | "pending_decision" | "open_subtask" | "external_wait" | "recent_turn_commitment";
  source_message_id: number;
  source_subtask_id?: number;
};
export type TopicFollowupFields = {
  next_actions?: string[];
  next_action_items?: DreamNextAction[];
  wait_state?: "waiting_external" | "";
  wait_note?: string;
};
export type UpdateTopic = (id: number, patch: { title?: string; status?: TopicStatus; status_locked?: boolean }) => Promise<boolean>;
export type DismissTopicAction = (id: number, text: string) => Promise<boolean>;

export function topicFollowupTexts(topic: TopicFollowupFields): string[] {
  return topic.next_action_items?.length ? topic.next_action_items.map((action) => action.text) : topic.next_actions ?? [];
}

export function queueTopicChange(
  pending: Map<number, Promise<boolean>>, id: number, change: () => Promise<boolean>,
): Promise<boolean> {
  const previous = pending.get(id) ?? Promise.resolve();
  const request = previous.catch(() => {}).then(change).finally(() => {
    if (pending.get(id) === request) pending.delete(id);
  });
  pending.set(id, request);
  return request;
}

export type DreamTopicItem = DreamTopicLink & TopicFollowupFields & {
  summary: string; key_conclusions: string[];
  latest_message_id: number | null; turn_count: number; subtask_count: number;
  open_todo_count: number; last_activity_at?: string;
};
export type DreamInsightItem = { text: string; message_id: number; space_slug?: string };
export type SkillProposalPreview = {
  schema_version?: number; slug?: string; title?: string; trigger?: string; executor?: string;
  when_not_to_use?: string; goal?: string; steps?: string[]; pitfalls?: string[];
  evidence_ids?: number[]; evidence_summary?: string;
  evidence_sources?: { id: number; day: string; topic_id: number | null }[];
  incremental_value?: string; content_preview?: string;
};
export type DreamProposalItem = {
  id: string; kind: string; text: string; space_slug?: string; skill?: SkillProposalPreview;
  status: "pending" | "accepted" | "rejected" | "review" | "unavailable";
};
export type ProposalResolution = { id: string; action: "accept" | "dismiss" | "ignore" };
export type ResolveProposal = (id: string, action: ProposalResolution["action"]) => Promise<boolean>;
export const proposalLabels: Partial<Record<string, string>> = {
  get skill() { return tr("Skill 建议"); }, get space() { return tr("空间建议"); }, get memory() { return tr("记忆合并"); }, get route() { return tr("归类规则"); }, get preference() { return tr("偏好建议"); },
  get behavior() { return tr("偏好建议"); },
};
export type DigestSensitivity = "normal" | "personal" | "sensitive";
export const digestSensitivityLabels: Record<DigestSensitivity, string> = {
  get normal() { return tr("常规"); }, get personal() { return tr("个人"); }, get sensitive() { return tr("敏感"); },
};
export type DreamPluginSource = { plugin_id: string; plugin_name: string };
export type DreamPluginSignal = DreamPluginSource & {
  facts: {
    fact_id: string; domain: string; text: string; sensitivity: DigestSensitivity;
    kind: "metric" | "trend" | "alert" | "milestone" | "blocker";
    tone: "ok" | "warn" | "danger" | "neutral" | "info";
  }[];
};
export type DreamCrossDomainNote = {
  text: string;
  evidence: ({ source: "plugin_fact"; plugin_id: string; fact_id: string; quote: string } |
    { source: "topic"; topic_id: number })[];
};
export type DreamWikiAudit = {
  documents: number; bytes: number; oversized: number; page_limit_bytes: number;
  cold_candidates: number; cold_days: number; archived: number; rollback_sha?: string | null;
  largest_oversized?: { page_id: number; bytes: number }[];
};
export type DreamAttention =
  | { code: "sqlite_unavailable" | "sqlite_integrity"; bytes?: number }
  | { code: "service_log_errors"; errors: number; critical: number }
  | { code: "orphan_worktrees" | "orphan_task_worktrees"; count: number }
  | { code: "large_tmp"; area: "tmp" | "wiki_worktrees"; bytes: number }
  | { code: "tmp_scan_limit"; area: "tmp" | "wiki_worktrees" };
export type DreamReport = {
  version: 2; day: string; headline: string; stats: DreamStats; topics: DreamTopicItem[];
  todos: DreamTodoItem[]; insights: DreamInsightItem[]; proposals: DreamProposalItem[];
  brief_note: string; conflicts_text: string;
  wiki_audit?: DreamWikiAudit;
  attention?: DreamAttention[];
  plugin_signals?: DreamPluginSignal[];
  cross_domain_notes?: DreamCrossDomainNote[];
  plugin_signal_meta?: { cloud_skipped?: DreamPluginSource[] | null } | null;
};
export type DreamEntry = { day: string; memory: string; report: DreamReport | null };
export type SpaceTopic = TopicFollowupFields & {
  id: number; space_slug: string; title: string; summary: string; progress: string;
  conclusion: string; status: TopicStatus; pinned: boolean; locked: boolean;
  title_locked?: boolean; status_locked?: boolean; closed_at?: string | null; closed_reason?: string;
  last_activity_at: string; turn_count: number; todo_count: number;
  open_todo_count: number; subtask_count: number;
};
export type TopicDetail = SpaceTopic & { turns: TopicTurn[]; subtasks: TopicSubtask[]; todos: TopicTodo[] };
export type UngroupedTurn = Pick<TopicTurn, "id" | "content" | "created_at">;
export type SpaceTopicsResponse = { space_slug: string; topics: SpaceTopic[]; ungrouped_turns: UngroupedTurn[] };

export function spaceTone(slug: string) {
  return ["daily", "work", "stock", "life"].includes(slug) ? slug : "custom-space";
}

export function shortDay(date: string) {
  return date.slice(5, 10);
}

export function dreamMetrics(stats: DreamStats) {
  return [
    [stats.open_todos, tr("项待办")],
    [stats.active_topics, tr("个主题")],
    [stats.reclassified_turns, tr("条自动归类")],
    [stats.proposals, tr("项待确认")],
  ].flatMap(([count, unit]) => count ? [`${count} ${unit}`] : []);
}

export function filterDreamReport(report: DreamReport, space: string, now = Date.now()): DreamReport {
  const latestAllowed = now + 5 * 60 * 1000;
  const topics = report.topics.filter((topic) => {
    if (topic.status !== "active" || (space && topic.space_slug !== space)) return false;
    const activity = Date.parse(topic.last_activity_at ?? "");
    const days = topic.wait_state === "waiting_external" ? 14 : 2;
    const cutoff = now - days * 24 * 60 * 60 * 1000;
    return activity >= cutoff && activity <= latestAllowed;
  });
  const matches = (item: { space_slug?: string }) => item.space_slug === space;
  const todos = space ? report.todos.filter(matches) : report.todos;
  const openTodos = space ? todos.filter((item) => !item.archived && item.status === "todo").length : report.stats.open_todos;
  let headline = report.headline;
  if (topics.length < report.topics.length) {
    if (topics.length) {
      const { title } = topics[0];
      const summary = tr("{0} · {1} 个近期主题{2}", title, topics.length, openTodos ? tr(" · {0} 项待办", openTodos) : "");
      headline = [...summary].length <= 40 ? summary : title;
    } else {
      headline = openTodos ? tr("{0} 项待办待跟进", openTodos) : tr("记忆已整理 · 暂无近期主题");
    }
  }
  if (!space) return { ...report, headline, topics, stats: { ...report.stats, active_topics: topics.length } };
  const insights = report.insights.filter(matches);
  const proposals = report.proposals.filter(matches);
  return {
    ...report,
    headline,
    todos,
    topics,
    insights,
    proposals,
    stats: {
      open_todos: openTodos,
      active_topics: topics.length,
      reclassified_turns: 0,
      proposals: proposals.filter((item) => item.status === "pending").length,
    },
    brief_note: "",
    conflicts_text: "",
    wiki_audit: undefined,
    attention: undefined,
    plugin_signals: undefined,
    cross_domain_notes: undefined,
    plugin_signal_meta: undefined,
  };
}

export function dreamDetailsAvailable(report: DreamReport): boolean {
  return Boolean(report.todos.length || report.topics.length || report.insights.length ||
    report.proposals.length || report.conflicts_text || report.brief_note || report.wiki_audit || report.attention?.length || report.plugin_signals?.length ||
    report.cross_domain_notes?.length || report.plugin_signal_meta?.cloud_skipped?.length);
}

export function topicPreview({ conclusion, summary, progress }: Pick<SpaceTopic, "conclusion" | "summary" | "progress">) {
  const maximum = 86;
  const value = conclusion || summary || progress;
  if (value.length <= maximum) return value;
  const sentences = value.match(/[^。！？；!?]+[。！？；!?]+/gu) || [];
  let preview = "";
  for (const sentence of sentences) {
    if ((preview + sentence).length > maximum) break;
    preview += sentence;
  }
  return preview.trim() || summary || progress || value;
}
