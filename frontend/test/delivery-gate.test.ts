import assert from "node:assert/strict";
import test from "node:test";
import { deliveryPatch, deliveryValues } from "../src/lib/delivery-preferences.ts";
import { safeWebLink, watchDraft, watchFrequency, watchOutcome, watchPayload, watchRequestError, type WatchJob } from "../src/lib/watch-schedules.ts";

const draft = { ...watchDraft(), name: " 新书到馆 ", instruction: " 有新书时告诉我 ", url: "https://example.com/books" };

test("a new watch uses the minimal declared page and interval, with a quiet first check", () => {
  const payload = watchPayload(draft);
  assert.deepEqual(payload, { watch: {
    name: "新书到馆", instruction: "有新书时告诉我", schedule_mode: "interval", interval_minutes: 120, weekdays: null,
    gate_type: "web_hash", gate_config: { url: "https://example.com/books" },
    notify_policy: "auto", notify_on_init: false, active_window_start: null, active_window_end: null,
    target_space: null, target_topic_id: null, max_llm_runs_per_day: 18,
  } });
});

test("weekly times and limits are validated with overnight ranges", () => {
  const weekly = { ...draft, mode: "weekly" as const, weekdays: [0, 6], time: "05:00", windowEnabled: true, start: "23:00", end: "06:00", policy: "morning_only" as const };
  const payload = watchPayload(weekly);
  assert.equal(payload.at, "05:00");
  assert.equal(payload.watch.interval_minutes, null);
  assert.deepEqual(payload.watch.weekdays, [0, 6]);
  assert.throws(() => watchPayload({ ...weekly, time: "06:00" }), /允许检查的时段/);
  assert.throws(() => watchPayload({ ...weekly, weekdays: [] }), /至少选一天/);
  assert.throws(() => watchPayload({ ...draft, minutes: "14" }), /15 到 1440/);
  assert.throws(() => watchPayload({ ...draft, aiLimit: "25" }), /1 到 24/);
  assert.throws(() => watchPayload({ ...draft, gate: "web_selector" }), /网页区域/);
});

test("editing retains existing filters and routing, but does not send read-only backend fields", () => {
  const job: WatchJob = { id: 2, kind: "custom_watch", at: "00:00", enabled: 0, last_run: null, result: "",
    watch: { ...watchPayload(draft).watch, max_llm_runs_per_day: 6, next_run_at: null, notify_on_init: 0,
      gate_type: "json_field", gate_config: { url: draft.url, json_path: "$.inventory", match_op: "gt", match_value: 0 },
      target_space: "life", target_topic_id: 43, notify_policy: "push_now",
    },
  };
  const values = watchDraft(job);
  const saved = watchPayload({ ...values, name: "补货提醒" }, job);
  assert.equal(saved.watch.max_llm_runs_per_day, 6);
  assert.equal(saved.watch.name, "补货提醒");
  assert.equal(saved.watch.notify_on_init, false);
  assert.equal(saved.watch.notify_policy, "push_now");
  assert.equal(saved.watch.target_topic_id, 43);
  assert.deepEqual(saved.watch.gate_config, job.watch.gate_config);
  assert.equal("next_run_at" in saved.watch, false);
  assert.equal("enabled" in saved, false);
  assert.deepEqual(watchPayload({ ...values, gate: "web_hash" }, job).watch.gate_config, { url: draft.url });
  assert.equal(watchFrequency(job), "每 2 小时");
});

test("watch history and errors never expose internal status or unsafe links", () => {
  assert.equal(watchOutcome("gate_304").text, "没有变化，未用 AI");
  assert.equal(watchOutcome("changed_feed").text, "有变化，已留在聊天里");
  assert.equal(watchOutcome("future_internal_code").text, "检查已结束");
  assert.match(watchRequestError(new Error("盯梢正在错误退避"), "run"), /稍后再试/);
  assert.doesNotMatch(watchRequestError({ status: 422, message: "gate_config.url" }, "save"), /gate_config/);
  for (const value of ["javascript:alert(1)", "//example.com", "https://user:pass@example.com", "https:example.com"]) {
    assert.equal(safeWebLink(value), undefined);
    assert.throws(() => watchPayload({ ...draft, url: value }), /网页链接/);
  }
});

test("delivery settings send only changed keys and convert strings to API booleans/numbers", () => {
  const settings = deliveryValues({});
  assert.equal(settings.delivery_urgent_reserve, "9");
  assert.deepEqual(deliveryPatch(settings, {}), {});
  assert.deepEqual(deliveryPatch(settings, { delivery_daily_preset: "strict", delivery_gate_enabled: "false", delivery_dedup_hours: "0" }), {
    delivery_daily_preset: "strict", delivery_gate_enabled: false, delivery_dedup_hours: 0,
  });
  assert.deepEqual(deliveryPatch(settings, { delivery_daily_preset: "custom", delivery_daily_limit: "12", delivery_urgent_reserve: "2" }), {
    delivery_daily_preset: "custom", delivery_daily_limit: 12, delivery_urgent_reserve: 2,
  });
  assert.deepEqual(deliveryPatch(settings, { delivery_daily_preset: "custom" }), { delivery_daily_preset: "custom", delivery_daily_limit: 30 });
  assert.deepEqual(deliveryPatch(settings, { delivery_quiet_start: "22:30", delivery_quiet_end: "07:00" }), {
    delivery_quiet_start: "22:30", delivery_quiet_end: "07:00",
  });
  for (const value of ["", "0", "101", "4.5"]) assert.throws(() => deliveryPatch(settings, { delivery_daily_preset: "custom", delivery_daily_limit: value }), /1 到 100/);
  assert.throws(() => deliveryPatch(settings, { delivery_quiet_start: "08:00" }), /不能相同/);
  assert.doesNotThrow(() => deliveryPatch(settings, { delivery_quiet_start: "08:00", delivery_quiet_enabled: "false" }));
});

test("the deduplication window is a whole number from 0 to 168 hours", () => {
  for (const value of ["0", "168"]) {
    assert.deepEqual(deliveryPatch({}, { delivery_dedup_hours: value }), { delivery_dedup_hours: Number(value) });
  }
  for (const value of ["", "-1", "24.5", "169", "invalid"]) {
    assert.throws(() => deliveryPatch({}, { delivery_dedup_hours: value }), /0 到 168/);
  }
});
