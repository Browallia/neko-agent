import type { BriefingMemoryConflict } from "./memory-conflicts";
import type { MemoryRef } from "./memory-trust";
import type { MentionRef } from "./batch-a";
import type { LooseEnd } from "./batch-d";
import type { DreamProposalItem, TopicFollowupFields, TopicStatus } from "./dream-types";
import type { DecisionData, DecisionReplyPayload } from "../components/decision-card";
import type { Subtask } from "../components/subtasks";

type Scene = string;

export type Quote = {
  reply_to: number;
  quoted_role: "user" | "assistant";
  quoted_text: string;
  is_excerpt?: boolean;
};
export type ToolTrace = {
  id?: string;
  name: string;
  arguments?: Record<string, any>;
  ok?: boolean;
  summary?: string;
  subtask_id?: number | null;
  wiki_page?: { id: number; title?: string };
  pending?: boolean;
};
export type ChatSubmission = {
  text: string;
  selected: string;
  attachments: File[];
  reference?: Quote;
  mentions?: MentionRef[];
  decisionReply?: DecisionReplyPayload;
};

export type MessageAttachment = { id?: number; name: string; mime: string | null };

export type BriefingTodo = {
  id: number;
  content: string;
  summary?: string | null;
  due_at: string | null;
  domain?: string | null;
  done: boolean;
  archived?: boolean;
};
export type BriefingTopic = TopicFollowupFields & {
  topic_id: number; space_slug: string; space_label: string; title: string; summary: string;
  status?: TopicStatus; done?: boolean;
};
export type BriefingWikiItem = {
  id: number;
  title: string;
  summary?: string;
  evolution_delta?: string;
  as_of?: string;
  review_after?: string;
  conflict_note?: string;
  space_slug: string;
  space_name: string;
  source?: string;
  updated_at?: string;
};
export type BriefingWikiCuration = {
  date?: string;
  timestamp?: string;
  rollback_sha?: string | null;
  merged_count: number;
  pruned_count: number;
  archived_count?: number;
  merged?: { source_title: string; target_id?: number; target_title: string; reason?: string }[];
  pruned?: { title: string; reason?: string }[];
};

export type BriefingTone = "ok" | "warn" | "danger" | "neutral" | "info";

export type BriefingBadge = {
  label: string;
  tone?: BriefingTone;
};

export type BriefingMetric = {
  label: string;
  value: string;
  delta?: string;
  tone?: BriefingTone;
};

export type BriefingAlert = {
  tone?: BriefingTone;
  text: string;
};

export type BriefingLineSparkline = {
  kind?: "line";
  label?: string;
  values: number[];
  unit?: string;
  dates?: string[];
};

export type StackedBarsTone = "deep" | "mid" | "accent" | "warm" | "info" | "warn";

export type StackedBarsItem = {
  date?: string;
  label?: string;
  sublabel?: string;
  total: number;
  total_display?: string;
  segments: Record<string, number>;
  badge?: BriefingBadge;
  detail?: {
    summary?: string;
    meta?: (string | { label: string; value: string })[];
    breakdown?: { key: string; value_display?: string; share_display?: string; note?: string }[];
  };
};

export type StackedBarsData = {
  label?: string;
  unit?: string;
  series: { key: string; label: string; tone_slot?: StackedBarsTone; optional?: boolean }[];
  items: StackedBarsItem[];
  target?: { value: number; label?: string };
  average?: { value: number; label?: string };
  show_average?: boolean;
  interactive?: boolean;
  summary_line?: string;
  toggle_optional_series?: { key: string; label: string; default_visible: boolean };
};

export type BriefingSparkline = BriefingLineSparkline | (StackedBarsData & { kind: "stacked_bars" });

export type BriefingDetailView = {
  view_id: string;
  params?: Record<string, unknown>;
  label?: string;
};

export type BriefingPluginSection = {
  plugin_id: string;
  plugin_name?: string;
  icon?: string;
  section_id: string;
  title: string;
  subtitle?: string;
  status?: "ok" | "empty" | "stale" | "error";
  badge?: BriefingBadge | null;
  summary?: string;
  metrics?: BriefingMetric[];
  highlights?: string[];
  alerts?: BriefingAlert[];
  sparkline?: BriefingSparkline | null;
  detail_view?: BriefingDetailView | null;
  deep_link?: string;
  ask_prompt?: string;
  data_as_of?: string;
  priority?: number;
  display?: {
    density?: "compact" | "detailed";
    show_metrics?: boolean;
    show_highlights?: boolean;
    show_alerts?: boolean;
    show_sparkline?: boolean;
  };
};

export type WatchNotice = {
  id?: number;
  source_kind: string;
  source_id?: string;
  title: string;
  summary?: string;
  url?: string;
  occurrence_count?: number;
};

export type BriefingTarget =
  | { kind: "message"; message_id: number; subtask_id?: number }
  | { kind: "subtask"; subtask_id: number }
  | { kind: "approval"; approval_id: string }
  | { kind: "todo" | "echo"; id: number };

export type BriefingAction = WatchNotice & {
  item_kind: "decision" | "approval" | "subtask_failed" | "todo" | "echo";
  target?: BriefingTarget;
  affected_count?: number;
  live_status?: "open" | "resolved";
};

export type BriefingOvernight = {
  completed_count: number;
  recovered_count: number;
  dismissed_stale_count: number;
  items: WatchNotice[];
  overflow_count: number;
};

export type WatchDigestSection =
  | { kind: "watch_digest"; schema_version?: 1; items: WatchNotice[]; overflow_count: number }
  | { kind: "watch_digest"; schema_version: 2; actionable: BriefingAction[]; watches: WatchNotice[];
      overnight: BriefingOvernight; overflow_count: number };

export type MorningBriefing = {
  layout_version?: 2;
  date: string;
  period_type?: "daily" | "weekly";
  period_key?: string;
  start_date?: string;
  end_date?: string;
  headline?: string;
  sections: (
    | { kind: "todos"; items: BriefingTodo[] }
    | { kind: "memory_conflicts"; items: BriefingMemoryConflict[] }
    | { kind: "loose_ends"; items: LooseEnd[] }
    | { kind: "topics"; items: BriefingTopic[] }
    | { kind: "echoes"; items: { id: number; decision_quote?: string; due_date?: string; space_slug?: string }[] }
    | { kind: "wiki"; items: BriefingWikiItem[]; curation?: BriefingWikiCuration }
    | { kind: "proposals"; count: number; items?: (Pick<DreamProposalItem, "id" | "kind" | "text"> & { title?: string })[] }
    | { kind: "plugin_sections"; items: BriefingPluginSection[] }
    | WatchDigestSection
  )[];
};

export type BlockerKind = "none" | "code" | "human_gate" | "env_sandbox";

export type CallbackStatus = "done" | "partial" | "failed" | "blocked" | "waiting_auth";

export type CallbackMeta = {
  subtask_id: number;
  delivery_status?: CallbackStatus;
  blocker_kind?: BlockerKind | null;
  closeout?: { status?: string | null; risk?: string | null };
  task_mode?: string;
  sandbox?: string | null;
  title?: string | null;
  executor?: string | null;
  elapsed_ms?: number | null;
  artifact_count?: number;
  artifacts?: string[];
  verified?: string[];
  verification_summary?: string;
  pending_wrapup?: boolean;
};

export type ContinuationHeader = {
  plan_id: number;
  status: "pending" | "triggered" | "paused_budget" | "failed" | "cancelled" | "completed";
  completed_at?: string | null;
};

export type ContinuationMeta = ContinuationHeader & {
  root_plan_id?: number;
  event_summary?: string;
  trigger_mode: "all_done" | "all_succeeded";
  hop_count: number;
  max_hops: number;
  no_progress_streak?: number;
  halt_reason?:
    | "zero_progress_circuit_break" | "repeated_human_gate" | "repeated_env_sandbox" | "chain_circuit_broken"
    | null;
  subtasks: {
    id: number;
    title: string | null;
    status: Subtask["status"];
    delivery_status?: CallbackStatus;
    blocker_kind?: BlockerKind | null;
    closeout?: { status?: string | null; risk?: string | null };
    target_provider?: string;
    target_model?: string;
    pipeline_key?: string | null;
    resumed_from_subtask_id?: number | null;
    resume_from_subtask_id?: number | null;
    handoff?: string;
    task_mode?: string;
    sandbox?: string | null;
    callback_status: CallbackStatus;
    callback_meta?: CallbackMeta;
    report_path?: string | null;
    report_chars?: number | null;
    has_callback?: boolean;
  }[];
};

export type PluginViewMode = "declarative" | "sandbox_html";

export type PluginViewKpiItem = {
  label: string;
  value: string;
  unit?: string;
  delta?: string;
  tone?: BriefingTone;
  sparkline?: number[];
};

export type PluginViewSeries = {
  name: string;
  kind?: "line" | "bar" | "area";
  values: (number | null)[];
  unit?: string;
  tone?: BriefingTone;
};

export type PluginViewSegment = {
  label: string;
  value: number;
  tone?: BriefingTone;
  display?: string;
};

export type PluginViewBlock =
  | (StackedBarsData & { type: "stacked_bars"; title?: string; subtitle?: string })
  | {
      type: "kpi_grid";
      title?: string;
      subtitle?: string;
      columns?: number;
      items: PluginViewKpiItem[];
    }
  | {
      type: "bar_line_chart";
      title?: string;
      subtitle?: string;
      labels: string[];
      series: PluginViewSeries[];
      unit?: string;
      reference_band?: { min: number; max: number; label?: string };
    }
  | {
      type: "stacked_bar";
      title?: string;
      subtitle?: string;
      unit?: string;
      segments?: PluginViewSegment[];
      rows?: { label: string; total_label?: string; segments: PluginViewSegment[] }[];
    }
  | {
      type: "heatmap_calendar";
      title?: string;
      subtitle?: string;
      unit?: string;
      cells: { date: string; value: number; level?: number; note?: string }[];
    }
  | {
      type: "alert_list";
      title?: string;
      subtitle?: string;
      items: { tone?: BriefingTone; title?: string; text: string; suggestion?: string }[];
    }
  | {
      type: "data_table";
      title?: string;
      subtitle?: string;
      columns: { key: string; label: string; align?: "left" | "right" | "center" }[];
      rows: Record<string, string>[];
      empty_text?: string;
    };

export type PluginViewSpec = {
  blocks: PluginViewBlock[];
  empty_message?: string;
  disclaimer?: string;
};

export type PluginViewCardData = {
  plugin_id: string;
  plugin_name?: string;
  view_id: string;
  title: string;
  subtitle?: string;
  mode: PluginViewMode;
  status?: "ok" | "empty" | "error";
  spec?: PluginViewSpec | null;
  html?: string;
  height_hint?: number;
  max_height?: number;
  params?: Record<string, unknown>;
  interactive_params?: Record<string, unknown>;
  as_of?: string;
  deep_link?: string;
  fallback_markdown?: string;
  ask_prompt?: string;
  live_render?: boolean;
  rendered?: boolean;
};

export type AttentionCard = {
  title: string; summary: string; receipts: string[]; deep_link?: string;
  source_label?: string; status_label?: string;
};

export type Turn = {
  context_kind?: string;
  turn_outcome?: "answered" | "blocked" | "needs_decision" | "dispatched";
  mentions?: MentionRef[];
  memory_refs?: MemoryRef[] | null;
  resolved_decision_turn?: Turn;
  attention_cards?: AttentionCard[];
  steer_status?: "queued" | "running" | "merged" | "done" | null;
  merged_into_id?: number | null;
  pipeline_nodes?: Record<number, ContinuationMeta["subtasks"][number]>;
  continuation_meta?: ContinuationMeta | null;
  scheduled_continuations?: ContinuationHeader[];
  morning_briefing?: MorningBriefing | null;
  delivery_event?: WatchNotice | null;
  ui_cards?: PluginViewCardData[];
  reply_media?: ReplyMedia[];
  guardian?: {
    message: string; title: string; wiki_page_id?: number | null;
    fingerprint?: string; kind?: "rule" | "conflict";
  } | null;
  topic?: { title?: string; progress?: string; conclusion?: string };
  topic_parent?: number;
  topic_id?: number | null;
  topic_title?: string | null;
  topic_status?: TopicStatus | null;
  reply_to: number | null;
  quoted_role: Quote["quoted_role"] | null;
  quoted_text: string | null;
  id: number;
  content: string;
  domain: Scene | null;
  reply: string;
  created_at: string;
  archived: number;
  system_record?: number;
  filed: number;
  is_task: number;
  task_status?: "todo" | "done" | null;
  task_summary?: string | null;
  subtask_id: number | null;
  subtasks?: Subtask[];
  subtask_refs?: { id: number; anchor_message_id: number; title: string }[];
  tool_calls?: ToolTrace[];
  decision?: DecisionData | null;
  callback_subtask_id?: number | null;
  callback_revision?: number;
  callback_status?: CallbackStatus;
  callback_meta?: CallbackMeta;
  subtask_report_path?: string | null;
  subtask_report_chars?: number | null;
  reply_preview?: string;
  report_path?: string | null;
  report_chars?: number | null;
  attachments?: MessageAttachment[];
  attachment: string | null;
  mime: string | null;
};

export type ReplyMedia = {
  id: string;
  name: string;
  caption?: string;
  mime: "image/png" | "image/jpeg" | "image/webp" | "image/gif";
  size_bytes: number;
  width: number;
  height: number;
};
