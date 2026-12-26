import test from "node:test";
import assert from "node:assert/strict";
import {
  buildCardStatsText,
  buildDrawerMessagePayload,
  buildReportEndpoint,
  safeSnapshot,
  createOptimisticMessage,
  formatCacheHitRate,
  formatElapsedMs,
  formatModelFallback,
  formatStepDuration,
  formatTokensCompact,
  isStepDefaultExpanded,
  mergeExecutionSteps,
  mergeThreadMessages,
  stepKindMeta,
  workspaceSummary,
  type SubtaskMessage,
  type SubtaskStep,
} from "../src/lib/subtask-ui.ts";

test("model fallback shows both model IDs and distinguishes how the retry was triggered", () => {
  const route = {
    from_model: "gemini-2.5-pro",
    to_model: "custom/proxy/gemini-2.5-pro",
    from_attempt: 1,
    to_attempt: 2,
    trigger: "automatic" as const,
  };
  assert.equal(
    formatModelFallback(route),
    "失败后按记忆规则自动接力 · gemini-2.5-pro → custom/proxy/gemini-2.5-pro",
  );
  assert.match(formatModelFallback({ ...route, trigger: "manual" }), /^重试时按记忆规则接力/);
  assert.equal(formatModelFallback(), "");
  assert.equal(stepKindMeta("model_fallback").label, "模型接力");
});

test("mergeExecutionSteps merges same (attempt, item_id) in place and preserves failed auto-expand", () => {
  const raw: SubtaskStep[] = [
    { attempt: 1, created_at: "2026-12-17T00:00:00Z", status: "running", detail: null, event_type: "lifecycle" },
    {
      attempt: 1,
      created_at: "2026-12-17T00:00:01Z",
      status: null,
      step_status: "running",
      detail: "pytest -q",
      item_id: "cmd-1",
      kind: "command",
      title: "pytest -q",
      summary: "执行中",
      output_preview: null,
      duration_ms: null,
      event_type: "step",
    },
    {
      attempt: 1,
      created_at: "2026-12-17T00:00:03Z",
      status: null,
      step_status: "failed",
      detail: "pytest -q · 退出码 1",
      item_id: "cmd-1",
      kind: "command",
      title: "pytest -q",
      summary: "退出码 1 · 2.1s",
      output_preview: "AssertionError: boom",
      duration_ms: 2100,
      event_type: "step",
    },
  ];
  const merged = mergeExecutionSteps(raw);
  assert.equal(merged.length, 2);
  const cmd = merged[1];
  assert.equal(cmd.item_id, "cmd-1");
  assert.equal(cmd.step_status, "failed");
  assert.equal(cmd.duration_ms, 2100);
  assert.equal(cmd.output_preview, "AssertionError: boom");
  assert.equal(isStepDefaultExpanded(cmd), true);
});

test("card stats and duration/token formatters produce compact readable labels", () => {
  assert.equal(formatTokensCompact(18420), "18.4K tok");
  assert.equal(formatTokensCompact(640), "640 tok");
  assert.equal(formatElapsedMs(95000), "1 分 35 秒");
  assert.equal(formatStepDuration(420), "420ms");
  assert.equal(formatStepDuration(2450), "2.5s");
  assert.equal(formatCacheHitRate(10000, 6200), "62%");
  assert.equal(
    buildCardStatsText({ step_count: 7, files_count: 3, tokens: 18420 }),
    "7 步 · 3 文件 · 18.4K tok",
  );
});

test("workspace distinguishes missing snapshots, file changes and uncommitted edits", () => {
  const workspace = { repo: "/src", path: "/tasks/42", branch: "task/42", base_sha: "abc1234" };
  assert.equal(workspaceSummary(workspace), "暂无快照");
  assert.equal(workspaceSummary({ ...workspace, head_sha: "def5678", dirty: false }), "暂无文件清单");
  assert.equal(workspaceSummary({ ...workspace, changed_files: [], dirty: false }), "无文件变更");
  assert.equal(workspaceSummary({ ...workspace, changed_files: [], dirty: true }), "有未提交修改");
  assert.equal(workspaceSummary({ ...workspace, changed_files: ["src/a", "src/b"], dirty: false }), "变更 2 个文件");
  assert.equal(workspaceSummary({ ...workspace, changed_files: ["src/a"], changed_file_count: 126 }), "变更 126 个文件");
});

test("drawer message builder and optimistic thread reconciliation", () => {
  assert.deepEqual(
    buildDrawerMessagePayload("  补充测试  ", "steer", true),
    { content: "补充测试", mode: "steer" },
  );
  // Terminal task forces queue mode for resume
  assert.deepEqual(
    buildDrawerMessagePayload("继续查下日志", "steer", false),
    { content: "继续查下日志", mode: "queue" },
  );
  assert.equal(buildDrawerMessagePayload("   ", "queue", true), null);

  const opt = createOptimisticMessage(4, "顺便跑 ruff", "queue", 3);
  assert.equal(opt.status, "pending");
  assert.equal(opt.optimistic, true);

  const serverBefore: SubtaskMessage[] = [
    {
      id: 1,
      subtask_id: 4,
      turn_seq: 1,
      role: "user",
      source: "main_chat",
      mode: "queue",
      content: "初始任务",
      status: "done",
      created_at: "2026-12-17T00:00:00Z",
    },
  ];
  assert.equal(mergeThreadMessages(serverBefore, [opt]).length, 2);

  const serverAfter: SubtaskMessage[] = [
    ...serverBefore,
    {
      id: 2,
      subtask_id: 4,
      turn_seq: 3,
      role: "user",
      source: "drawer",
      mode: "queue",
      content: "顺便跑 ruff",
      status: "processing",
      created_at: "2026-12-17T00:01:00Z",
    },
  ];
  assert.equal(mergeThreadMessages(serverAfter, [opt]).length, 2);
});

test("buildReportEndpoint pins historical attempt filename via query param", () => {
  assert.equal(
    buildReportEndpoint(42, "subtask-42-attempt-1-report.md"),
    "subtasks/42/report?file=subtask-42-attempt-1-report.md",
  );
  assert.equal(
    buildReportEndpoint(42, "subtask-42-attempt-1-report.md", "messages/9/report"),
    "messages/9/report",
  );
});

test("safeSnapshot preserves Markdown links, Git SHAs, and Bearer concepts while redacting real secrets", () => {
  const sha = "3e7b508f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d";
  assert.equal(
    safeSnapshot(`查看 [插件页面](/Users/alice/app/src/plugin.tsx) 提交 ${sha}`),
    `查看 [插件页面](~/app/src/plugin.tsx) 提交 ${sha}`,
  );
  assert.equal(safeSnapshot("复用现有 Bearer Token 鉴权"), "复用现有 Bearer Token 鉴权");
  assert.equal(safeSnapshot("Authorization: Bearer abc123secret"), "[已隐藏]");
  assert.equal(safeSnapshot("key sk-1234567890abcdefghij"), "key [已隐藏]");
});


test("safeSnapshot redacts complete device tokens including trailing hyphens", () => {
  const token = "neko_dev_" + "A_3-".repeat(10) + "--";
  assert.equal(safeSnapshot(`凭证：${token}。`), "凭证：[已隐藏]。");
  assert.equal(safeSnapshot(`Authorization: Bearer ${token}`), "[已隐藏]");
  const short = "neko_dev_" + "a".repeat(23);
  assert.equal(safeSnapshot(short), short);
});
