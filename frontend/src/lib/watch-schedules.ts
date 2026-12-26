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

export const WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
export const WATCH_POLICIES = [
  { value: "auto", label: "有变化就推送", description: "重要变化会尝试推送，仍遵守防刷屏设置。" },
  { value: "feed_only", label: "安静留在聊天里", description: "只留一条记录，手机不响。" },
  { value: "morning_only", label: "攒进每日早报", description: "和同一件事的其他变化一起汇报。" },
] as const;

const outcomes: Record<string, { text: string; tone?: "change" | "warn" }> = {
  baseline_init: { text: "已记下当前内容，先不提醒" },
  gate_304: { text: "没有变化，未用 AI" },
  gate_unchanged: { text: "没有变化，未用 AI" },
  gate_filtered: { text: "有变化，但没达到提醒条件" },
  llm_vetoed: { text: "没有值得提醒的变化" },
  changed_pushed: { text: "有变化，已推送", tone: "change" },
  changed_feed: { text: "有变化，已留在聊天里", tone: "change" },
  changed_morning: { text: "有变化，已攒进早报", tone: "change" },
  changed_dropped: { text: "有变化，这次没有提醒" },
  fetch_error: { text: "没能读到内容", tone: "warn" },
  llm_error: { text: "这次没能判断有没有变化", tone: "warn" },
  noisy_paused: { text: "已达到这项盯梢的每日 AI 上限", tone: "warn" },
  budget_skipped: { text: "已达到后台用量上限", tone: "warn" },
  interrupted: { text: "检查已中断", tone: "warn" },
};

export function watchOutcome(result: string | null | undefined) {
  return result ? Object.hasOwn(outcomes, result) ? outcomes[result] : { text: "检查已结束" } : { text: "还没检查过" };
}

export function watchFrequency(job: WatchJob) {
  const { schedule_mode, interval_minutes, weekdays, active_window_start, active_window_end } = job.watch;
  const frequency = schedule_mode === "interval" && interval_minutes != null
    ? `每 ${interval_minutes % 60 ? `${interval_minutes} 分钟` : `${interval_minutes / 60} 小时`}`
    : job.at;
  const days = weekdays?.length ? weekdays.map(day => WEEKDAYS[day]).join("、") + " " : "";
  return `${days || (schedule_mode === "daily" ? "每天 " : "")}${frequency}`
    + (active_window_start ? ` · 只在 ${active_window_start}–${active_window_end} 检查` : "");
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
    aiLimit: String(spec?.max_llm_runs_per_day ?? 6), notifyOnInit: Boolean(spec?.notify_on_init),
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
  if (!draft.name.trim()) throw new Error("请给这项盯梢起个名字。");
  if (!instruction) throw new Error("请写一句你想留意的变化。");
  if (draft.gate !== "approved_probe" && (draft.gate !== "llm_only" || url) && !safeWebLink(url)) {
    throw new Error("请填写可公开访问的完整网页链接（以 https:// 或 http:// 开头）。");
  }
  const interval = draft.mode === "interval";
  if (interval && !wholeBetween(draft.minutes, 15, 1440)) throw new Error("检查间隔须为 15 到 1440 分钟的整数。");
  if (!interval && !validClock(draft.time)) throw new Error("请选择检查时间。");
  if (draft.mode === "weekly" && !draft.weekdays.length) throw new Error("请至少选一天。");
  if (draft.windowEnabled) {
    if (!validClock(draft.start) || !validClock(draft.end) || draft.start === draft.end) {
      throw new Error("请选择不同的开始和结束时间。");
    }
    if (!interval && !inTimeRange(draft.time, draft.start, draft.end)) throw new Error("定时检查的时间要在允许检查的时段内。");
  }
  if (!wholeBetween(draft.aiLimit, 1, 24)) throw new Error("每天最多请 AI 判断的次数须为 1 到 24 的整数。");

  let config: GateConfig = {};
  switch (draft.gate) {
    case "web_selector":
      if (!draft.selector.trim()) throw new Error("请填写想盯的网页区域，或者改为检查整页文字。");
      config = { url, selector: draft.selector.trim() };
      break;
    case "json_field":
      config = { ...(previous?.gate_type === "json_field" ? previous.gate_config : {}), url, json_path: draft.path.trim() };
      break;
    case "approved_probe":
      if (previous?.gate_type !== "approved_probe") throw new Error("请先在本机设置好要检查的程序。");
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
  "最多同时启用 20 项盯梢": "最多同时开启 20 项盯梢。先暂停一项，再试一次。",
  "盯梢正在错误退避": "这项盯梢刚刚连续检查失败，稍后再试。",
  "盯梢不存在或已暂停": "这项盯梢已暂停或不存在，请刷新状态。",
  "此盯梢正在检查": "这项盯梢正在检查，等这次结束再试。",
  "正有其他盯梢在运行，请稍后重试": "有其他盯梢正在检查，请稍后再试。",
  "盯梢配置已变更，本次检查中断": "设置有变化，本次检查已中断。",
  "盯梢配置不可携带敏感凭证": "链接和检查内容不能包含登录密钥等敏感信息。",
  "探针不在本机批准清单内": "这项本机检查已不在允许使用的清单里。",
  "定时检查时间必须落在活跃时段内": "定时检查的时间要在允许检查的时段内。",
};

export function watchRequestError(error: unknown, action: "save" | "run" | "toggle" | "delete") {
  const { status, message } = (error ?? {}) as { status?: number; message?: string };
  if (message && Object.hasOwn(watchErrors, message)) return watchErrors[message];
  if (status === 422 && action !== "delete") return "这些设置不能保存，请检查链接和更多选项后重试。";
  if (status === 404) return "找不到这项盯梢，请刷新状态。";
  if (status === 503) return "Neko 正忙，请稍后再试。";
  return {
    save: "没能保存盯梢，请重试。", run: "没能完成这次检查，请刷新状态后重试。",
    toggle: "没能更改盯梢状态，请重试。", delete: "没能删除盯梢，请重试。",
  }[action];
}
