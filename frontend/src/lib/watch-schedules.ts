import { tr } from "../i18n/index.ts";
export type WatchKind = "web_hash" | "web_selector" | "json_field" | "approved_probe" | "llm_only";
export type WatchPolicy = "auto" | "push_now" | "feed_only" | "morning_only" | "silent_log";
export type WatchMode = "daily" | "weekly" | "interval";

type GateConfig = {
  url?: string;
  selector?: string;
  json_path?: string;
  match_op?: "eq" | "ne" | "gt" | "gte" | "lt" | "lte";
  match_value?: string | number | boolean | null;
  program?: string;
  probe?: "version" | "help" | "status" | "auth_status";
};

export type WatchSpec = {
  name: string;
  instruction: string;
  schedule_mode: WatchMode;
  interval_minutes: number | null;
  weekdays: number[] | null;
  active_window_start: string | null;
  active_window_end: string | null;
  gate_type: WatchKind;
  gate_config: GateConfig;
  notify_policy: WatchPolicy;
  notify_on_init: boolean;
  target_space: string | null;
  target_topic_id: number | null;
  max_llm_runs_per_day: number;
};

export type ScheduleRow = { id: number; at: string; enabled: number; last_run: string | null; result: string };
export type WatchJob = ScheduleRow & {
  kind: "custom_watch";
  watch: Omit<WatchSpec, "notify_on_init"> & {
    notify_on_init: number | boolean;
    next_run_at: string | null;
    cooldown_until?: string | null;
  };
};
export type WatchRun = { id: number; started_at: string; outcome: string; status: string; summary: string };

export const watchDays = () => [tr("周一"), tr("周二"), tr("周三"), tr("周四"), tr("周五"), tr("周六"), tr("周日")];
export const WATCH_POLICIES = [
  { value: "auto", get label() { return tr("有变化就推送"); }, get description() { return tr("重要变化会尝试推送，仍遵守防刷屏设置。"); } },
  { value: "feed_only", get label() { return tr("安静留在聊天里"); }, get description() { return tr("只留一条记录，手机不响。"); } },
  { value: "morning_only", get label() { return tr("攒进每日早报"); }, get description() { return tr("和同一件事的其他变化一起汇报。"); } },
] as const;

const outcomes: Record<string, { text: string; tone?: "change" | "warn" }> = {
  baseline_init: { get text() { return tr("已记下当前内容，先不提醒"); } },
  gate_304: { get text() { return tr("没有变化，未用 AI"); } },
  gate_unchanged: { get text() { return tr("没有变化，未用 AI"); } },
  gate_filtered: { get text() { return tr("有变化，但没达到提醒条件"); } },
  llm_vetoed: { get text() { return tr("没有值得提醒的变化"); } },
  changed_pushed: { get text() { return tr("有变化，已推送"); }, tone: "change" },
  changed_feed: { get text() { return tr("有变化，已留在聊天里"); }, tone: "change" },
  changed_morning: { get text() { return tr("有变化，已攒进早报"); }, tone: "change" },
  changed_dropped: { get text() { return tr("有变化，这次没有提醒"); } },
  fetch_error: { get text() { return tr("没能读到内容"); }, tone: "warn" },
  llm_error: { get text() { return tr("这次没能判断有没有变化"); }, tone: "warn" },
  noisy_paused: { get text() { return tr("已达到这项盯梢的每日 AI 上限"); }, tone: "warn" },
  budget_skipped: { get text() { return tr("已达到 Token 消耗保护上限"); }, tone: "warn" },
  interrupted: { get text() { return tr("检查已中断"); }, tone: "warn" },
};

export function watchOutcome(result: string | null | undefined) {
  return result ? Object.hasOwn(outcomes, result) ? outcomes[result] : { text: tr("检查已结束") } : { text: tr("还没检查过") };
}

export function watchFrequency(job: WatchJob) {
  const { schedule_mode, interval_minutes, weekdays, active_window_start, active_window_end } = job.watch;
  const frequency = schedule_mode === "interval" && interval_minutes != null
    ? tr("每 {0}", interval_minutes % 60 ? tr("{0} 分钟", interval_minutes) : tr("{0} 小时", interval_minutes / 60))
    : job.at;
  const daysOfWeek = watchDays();
  const days = weekdays?.length ? weekdays.map(day => daysOfWeek[day]).join(tr("、")) + " " : "";
  return `${days || (schedule_mode === "daily" ? tr("每天 ") : "")}${frequency}`
    + (active_window_start ? tr(" · 只在 {0}–{1} 检查", active_window_start, active_window_end) : "");
}

export function safeWebLink(value?: string | null) {
  if (!value || !/^https?:\/\//i.test(value)) return undefined;
  try {
    const url = new URL(value);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) return url.href;
  } catch { /* Incomplete or invalid address. */ }
  return undefined;
}

export type WatchDraft = {
  name: string;
  instruction: string;
  url: string;
  mode: WatchMode;
  time: string;
  minutes: string;
  weekdays: number[];
  policy: WatchPolicy;
  windowEnabled: boolean;
  start: string;
  end: string;
  gate: WatchKind;
  selector: string;
  path: string;
  aiLimit: string;
  notifyOnInit: boolean;
};

export function watchDraft(job?: WatchJob): WatchDraft {
  const spec = job?.watch;
  return {
    name: spec?.name ?? "", instruction: spec?.instruction ?? "", url: spec?.gate_config.url ?? "",
    mode: spec?.schedule_mode ?? "interval", time: spec?.schedule_mode !== "interval" ? job?.at ?? "09:00" : "09:00",
    minutes: String(spec?.interval_minutes ?? 120), weekdays: spec?.weekdays ?? (spec?.schedule_mode === "weekly" ? [0] : []),
    policy: spec?.notify_policy === "push_now" ? "auto" : spec?.notify_policy ?? "auto",
    windowEnabled: Boolean(spec?.active_window_start), start: spec?.active_window_start ?? "09:00",
    end: spec?.active_window_end ?? "22:00", gate: spec?.gate_type ?? "web_hash",
    selector: spec?.gate_config.selector ?? "", path: spec?.gate_config.json_path ?? "",
    aiLimit: String(spec?.max_llm_runs_per_day ?? 18), notifyOnInit: Boolean(spec?.notify_on_init),
  };
}

export const validClock = (value: string) => /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value);
export const inTimeRange = (at: string, start: string, end: string) =>
  start < end ? start <= at && at < end : at >= start || at < end;
export const wholeBetween = (value: string, min: number, max: number) =>
  /^\d+$/.test(value) && Number(value) >= min && Number(value) <= max;

export function watchPayload(draft: WatchDraft, job?: WatchJob) {
  const previous = job?.watch;
  const url = draft.url.trim();
  const instruction = draft.instruction.trim();
  if (!draft.name.trim()) throw new Error(tr("请给这项盯梢起个名字。"));
  if (!instruction) throw new Error(tr("请写一句你想留意的变化。"));
  if (draft.gate !== "approved_probe" && (draft.gate !== "llm_only" || url) && !safeWebLink(url)) {
    throw new Error(tr("请填写可公开访问的完整网页链接（以 https:// 或 http:// 开头）。"));
  }
  const interval = draft.mode === "interval";
  if (interval && !wholeBetween(draft.minutes, 15, 1440)) throw new Error(tr("检查间隔须为 15 到 1440 分钟的整数。"));
  if (!interval && !validClock(draft.time)) throw new Error(tr("请选择检查时间。"));
  if (draft.mode === "weekly" && !draft.weekdays.length) throw new Error(tr("请至少选一天。"));
  if (draft.windowEnabled) {
    if (!validClock(draft.start) || !validClock(draft.end) || draft.start === draft.end) {
      throw new Error(tr("请选择不同的开始和结束时间。"));
    }
    if (!interval && !inTimeRange(draft.time, draft.start, draft.end)) throw new Error(tr("定时检查的时间要在允许检查的时段内。"));
  }
  if (!wholeBetween(draft.aiLimit, 1, 24)) throw new Error(tr("每天最多请 AI 判断的次数须为 1 到 24 的整数。"));

  let config: GateConfig = {};
  switch (draft.gate) {
    case "web_selector":
      if (!draft.selector.trim()) throw new Error(tr("请填写想盯的网页区域，或者改为检查整页文字。"));
      config = { url, selector: draft.selector.trim() };
      break;
    case "json_field":
      config = { ...(previous?.gate_type === "json_field" ? previous.gate_config : {}), url, json_path: draft.path.trim() };
      break;
    case "approved_probe":
      if (previous?.gate_type !== "approved_probe") throw new Error(tr("请先在本机设置好要检查的程序。"));
      config = previous.gate_config;
      break;
    default:
      if (url) config.url = url;
  }
  const watch: WatchSpec = {
    name: draft.name.trim(), instruction, gate_type: draft.gate, gate_config: config,
    schedule_mode: draft.mode, interval_minutes: interval ? Number(draft.minutes) : null,
    weekdays: draft.weekdays.length ? draft.weekdays : null,
    active_window_start: draft.windowEnabled ? draft.start : null,
    active_window_end: draft.windowEnabled ? draft.end : null,
    notify_policy: previous?.notify_policy === "push_now" && draft.policy === "auto" ? "push_now" : draft.policy,
    notify_on_init: draft.notifyOnInit,
    target_space: previous?.target_space ?? null,
    target_topic_id: previous?.target_topic_id ?? null,
    max_llm_runs_per_day: Number(draft.aiLimit),
  };
  return { ...(interval ? {} : { at: draft.time }), watch };
}

const watchErrors: Record<string, string> = {
  get "最多同时启用 20 项盯梢"() { return tr("最多同时开启 20 项盯梢。先暂停一项，再试一次。"); },
  get "盯梢正在错误退避"() { return tr("这项盯梢刚刚连续检查失败，稍后再试。"); },
  get "盯梢不存在或已暂停"() { return tr("这项盯梢已暂停或不存在，请刷新状态。"); },
  get "此盯梢正在检查"() { return tr("这项盯梢正在检查，等这次结束再试。"); },
  get "正有其他盯梢在运行，请稍后重试"() { return tr("有其他盯梢正在检查，请稍后再试。"); },
  get "盯梢配置已变更，本次检查中断"() { return tr("设置有变化，本次检查已中断。"); },
  get "盯梢配置不可携带敏感凭证"() { return tr("链接和检查内容不能包含登录密钥等敏感信息。"); },
  get "探针不在本机批准清单内"() { return tr("这项本机检查已不在允许使用的清单里。"); },
  get "定时检查时间必须落在活跃时段内"() { return tr("定时检查的时间要在允许检查的时段内。"); },
};

export function watchRequestError(error: unknown, action: "save" | "run" | "toggle" | "delete") {
  const { status, message, detail } = (error ?? {}) as { status?: number; message?: string; detail?: unknown };
  const reason = typeof detail === "string" ? detail : message;
  if (reason && Object.hasOwn(watchErrors, reason)) return watchErrors[reason];
  if (status === 422 && action !== "delete") return tr("这些设置不能保存，请检查链接和更多选项后重试。");
  if (status === 404) return tr("找不到这项盯梢，请刷新状态。");
  if (status === 503) return tr("Neko 正忙，请稍后再试。");
  return {
    save: tr("没能保存盯梢，请重试。"), run: tr("没能完成这次检查，请刷新状态后重试。"),
    toggle: tr("没能更改盯梢状态，请重试。"), delete: tr("没能删除盯梢，请重试。"),
  }[action];
}
