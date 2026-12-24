import assert from "node:assert/strict";
import test from "node:test";
import { dreamDetailsAvailable, dreamMetrics, filterDreamReport, topicPreview, type DreamReport } from "../src/lib/dream-types.ts";

test("topic previews only shorten a conclusion at a sentence boundary", () => {
  const first = "已确认上海南至宜兴高铁车次。";
  const long = "超出卡片显示范围".repeat(15);
  assert.equal(topicPreview({ conclusion: first + long + "。", summary: "", progress: "" }), first);
  assert.equal(topicPreview({ conclusion: long, summary: "待抢高铁票", progress: "" }), "待抢高铁票");
  assert.equal(topicPreview({ conclusion: long, summary: "", progress: "" }), long);
});

test("Dreaming metric chips only show nonzero counts", () => {
  assert.deepEqual(dreamMetrics({ open_todos: 1, active_topics: 3, proposals: 0, reclassified_turns: 0 }),
    ["1 项待办", "3 个主题"]);
});

const now = Date.parse("2026-12-19T12:00:00+08:00");

test("Dreaming filters report items and counts by space while preserving the original report", () => {
  const report: DreamReport = {
    version: 2,
    day: "2026-12-17",
    headline: "每日摘要",
    todos: [{
      message_id: 1, content: "日常待办", status: "todo", created_at: "",
      space_slug: "daily", space_name: "日常", topic_id: null, topic_title: "",
    }],
    topics: [{
      topic_id: 1, title: "工作主题", space_slug: "work", space_name: "工作", status: "active",
      summary: "", key_conclusions: [], next_actions: [], latest_message_id: null,
      turn_count: 1, subtask_count: 0, open_todo_count: 0, last_activity_at: "2026-12-17T04:00:00Z",
    }],
    insights: [{ message_id: 2, text: "工作决策", space_slug: "work" }, { message_id: 3, text: "全局偏好" }],
    proposals: [
      { id: "1", kind: "route", text: "日常提案", space_slug: "daily", status: "pending" },
      { id: "2", kind: "route", text: "已采纳提案", space_slug: "daily", status: "accepted" },
      { id: "3", kind: "route", text: "已忽略提案", space_slug: "daily", status: "rejected" },
    ],
    stats: { open_todos: 1, active_topics: 1, reclassified_turns: 2, proposals: 1 },
    brief_note: "全局附注",
    conflicts_text: "全局冲突",
  };
  const work = filterDreamReport(report, "work", now);
  assert.deepEqual(work.topics, report.topics);
  assert.deepEqual(work.insights, [report.insights[0]]);
  assert.deepEqual(work.todos, []);
  assert.deepEqual(work.proposals, []);
  assert.deepEqual(dreamMetrics(work.stats), ["1 个主题"]);
  assert.equal(work.brief_note, "");
  assert.equal(work.conflicts_text, "");
  const daily = filterDreamReport(report, "daily", now);
  assert.deepEqual(daily.todos, report.todos);
  assert.deepEqual(daily.proposals, report.proposals);
  assert.deepEqual(dreamMetrics(daily.stats), ["1 项待办", "1 项待确认"]);
  assert.deepEqual(dreamMetrics(filterDreamReport(report, "stock", now).stats), []);

  const expired = filterDreamReport(report, "", now + 1);
  assert.equal(expired.headline, "1 项待办待跟进");
  assert.equal(filterDreamReport(report, "daily", now + 1).headline, "1 项待办待跟进");
  assert.equal(filterDreamReport(report, "work", now + 1).headline, "记忆已整理 · 暂无近期主题");
  assert.deepEqual(filterDreamReport(report, "", now), report);
});


test("Dreaming excludes completed, stale, future and dateless topics and hides empty details", () => {
  const report: DreamReport = {
    version: 2, day: "2026-12-19", headline: "报告",
    topics: [], todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 6, open_todos: 0, reclassified_turns: 0, proposals: 0 },
  };
  const topic = {
    topic_id: 1, title: "活跃主题", space_slug: "work", space_name: "工作", status: "active" as const,
    summary: "", key_conclusions: [], next_actions: [], latest_message_id: null,
    turn_count: 1, subtask_count: 0, open_todo_count: 0,
  };
  report.topics = [
    { ...topic, topic_id: 3, title: "过期主题", last_activity_at: "2026-12-17T03:59:59Z" },
    { ...topic, last_activity_at: "2026-12-17T12:00:00+08:00" },
    { ...topic, topic_id: 2, status: "done", last_activity_at: "2026-12-19T11:59:00+08:00" },
    { ...topic, topic_id: 4, last_activity_at: "2026-12-19T04:05:01Z" },
    { ...topic, topic_id: 5 },
    { ...topic, topic_id: 6, last_activity_at: "invalid" },
  ];
  const fresh = filterDreamReport(report, "", now);
  assert.deepEqual(fresh.topics.map(({ topic_id }) => topic_id), [1]);
  assert.equal(fresh.stats.active_topics, 1);
  assert.equal(fresh.headline, "活跃主题 · 1 个近期主题");
  assert.equal(filterDreamReport({ ...report, stats: { ...report.stats, open_todos: 2 } }, "", now).headline,
    "活跃主题 · 1 个近期主题 · 2 项待办");
  assert.equal(dreamDetailsAvailable(fresh), true);
  const expired = filterDreamReport(report, "", now + 1);
  assert.equal(expired.topics.length, 0);
  assert.equal(expired.stats.active_topics, 0);
  assert.equal(expired.headline, "记忆已整理 · 暂无近期主题");
  assert.equal(dreamDetailsAvailable(expired), false);
  assert.equal(dreamDetailsAvailable({ ...expired, brief_note: "其他整理内容" }), true);
  assert.equal(report.topics.length, 6);
});


test("Dreaming keeps a fresh topic when the client clock is one minute slow", () => {
  const report: DreamReport = {
    version: 2, day: "2026-12-19", headline: "最新进展 · 1 个近期主题",
    topics: [{
      topic_id: 1, title: "最新进展", space_slug: "work", space_name: "工作", status: "active",
      summary: "", key_conclusions: [], next_actions: [], latest_message_id: null,
      turn_count: 1, subtask_count: 0, open_todo_count: 0, last_activity_at: new Date(now).toISOString(),
    }],
    todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 1, open_todos: 0, reclassified_turns: 0, proposals: 0 },
  };
  assert.deepEqual(filterDreamReport(report, "", now - 60_000), report);
});

test("Dreaming retains external waits for fourteen days from the activity sent by the server", () => {
  const wait = {
    topic_id: 1, title: "接口复审", space_slug: "work", space_name: "工作", status: "active" as const,
    summary: "", key_conclusions: [], latest_message_id: null, turn_count: 1, subtask_count: 0,
    open_todo_count: 0, last_activity_at: new Date(now - 14 * 86_400_000).toISOString(),
    wait_state: "waiting_external" as const,
  };
  const report: DreamReport = {
    version: 2, day: "2026-12-02", headline: "每日摘要",
    topics: [wait, { ...wait, topic_id: 2, wait_state: "" }],
    todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 2, open_todos: 0, reclassified_turns: 0, proposals: 0 },
  };
  assert.deepEqual(filterDreamReport(report, "work", now).topics, [wait]);
  assert.deepEqual(filterDreamReport(report, "work", now + 1).topics, []);
});

test("global Dreaming signals, notes and skip metadata are not retained in a single space", () => {
  const report: DreamReport = {
    version: 2, day: "2026-12-19", headline: "报告",
    topics: [], todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 0 },
    plugin_signal_meta: { cloud_skipped: [{ plugin_id: "demo", plugin_name: "示例" }] },
  };
  assert.equal(dreamDetailsAvailable(filterDreamReport(report, "", now)), true);
  const scoped = filterDreamReport(report, "work", now);
  assert.equal(scoped.plugin_signals, undefined);
  assert.equal(scoped.cross_domain_notes, undefined);
  assert.equal(scoped.plugin_signal_meta, undefined);
  assert.equal(dreamDetailsAvailable(scoped), false);
  assert.equal(report.plugin_signal_meta?.cloud_skipped?.length, 1);
});

test("Dreaming treats missing, null and empty cloud skip metadata as no details", () => {
  const report: DreamReport = {
    version: 2, day: "2026-12-19", headline: "报告",
    topics: [], todos: [], insights: [], proposals: [], brief_note: "", conflicts_text: "",
    stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 0 },
  };
  assert.equal(dreamDetailsAvailable(report), false);
  const emptyMetadata: DreamReport["plugin_signal_meta"][] = [null, {}, { cloud_skipped: null }, { cloud_skipped: [] }];
  for (const plugin_signal_meta of emptyMetadata) {
    assert.equal(dreamDetailsAvailable({ ...report, plugin_signal_meta }), false);
  }
});
