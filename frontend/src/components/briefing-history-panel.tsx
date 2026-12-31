import { tr } from "../i18n/index.ts";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Calendar, ChevronLeft, ChevronRight, RefreshCw } from "lucide-react";
import { BriefingMemoryConflicts } from "./briefing-memory-conflicts.tsx";
import type { BriefingMemoryConflict } from "../lib/memory-conflicts";
import { BriefingLooseEnds } from "./briefing-loose-ends";
import type { ActOnLooseEnd, LooseEnd } from "../lib/batch-d";
import type { SubscribeEvents } from "../hooks/use-events";
import type { BriefingPluginSection } from "../lib/chat-types";
import { BriefingPluginSections } from "./briefing-plugin-sections";
import "./briefing-history-panel.css";

type DailyBriefingResponse = {
  date: string;
  is_today?: boolean;
  has_snapshot?: boolean;
  morning_briefing?: {
    date: string;
    title?: string;
    headline?: string;
    plugin_sections?: BriefingPluginSection[];
    stats?: {
      yesterday_turns?: number;
      open_todos?: number;
      active_topics?: number;
    };
    memory_conflicts?: BriefingMemoryConflict[];
    loose_ends?: LooseEnd[];
    todos?: { id: number; content: string; summary?: string | null; done?: boolean }[];
    topics?: { topic_id: number; space_label: string; title: string; summary?: string }[];
  };
  plugin_sections?: BriefingPluginSection[];
};

type WeeklyBriefingResponse = {
  period_key: string;
  week: string;
  start_date: string;
  end_date: string;
  has_snapshot: boolean;
  available_weeks: string[];
  briefing?: {
    title?: string;
    headline?: string;
    plugin_sections?: BriefingPluginSection[];
    stats?: {
      turns?: number;
      done_todos?: number;
      open_todos?: number;
      active_topics?: number;
      wiki_updates?: number;
    };
    topics?: { topic_id: number; space_label: string; title: string; summary?: string }[];
    wiki?: { id: number; title: string; space_name: string }[];
  };
  plugin_sections?: BriefingPluginSection[];
};

type CalendarResponse = {
  month: string;
  today: string;
  dates: string[];
  days: { date: string; has_snapshot: boolean; has_plugin: boolean; has_dream: boolean }[];
  weeks: string[];
};

export function shiftIsoDate(isoDate: string, deltaDays: number): string {
  const [y, m, d] = isoDate.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return dt.toISOString().slice(0, 10);
}

export function shiftIsoWeek(weekKey: string, deltaWeeks: number): string {
  const match = /^(\d{4})-W(\d{2})$/.exec(weekKey);
  if (!match) return weekKey;
  const year = Number(match[1]);
  const week = Number(match[2]);
  // ISO week 1 always contains Jan 4.
  const jan4 = new Date(Date.UTC(year, 0, 4));
  const jan4Day = jan4.getUTCDay() || 7;
  const mondayW1 = new Date(Date.UTC(year, 0, 4 - (jan4Day - 1)));
  const targetMonday = new Date(mondayW1.getTime() + (week - 1 + deltaWeeks) * 7 * 86400_000);
  // Compute ISO week year and week number for targetMonday (Thursday determines ISO year)
  const thursday = new Date(targetMonday.getTime() + 3 * 86400_000);
  const isoYear = thursday.getUTCFullYear();
  const yearStart = new Date(Date.UTC(isoYear, 0, 1));
  const weekNum = Math.ceil(((thursday.getTime() - yearStart.getTime()) / 86400_000 + 1) / 7);
  return `${isoYear}-W${String(weekNum).padStart(2, "0")}`;
}

export function BriefingHistoryPanel({
  todayIso,
  initial,
  fetchJson,
  postJson,
  onAskPrompt,
  onOpenDetail, openMemoryConflicts, reviewingDay, actOnLooseEnd, locateLooseEnd, subscribeEvents,
  canOpenWorkbench, onOpenWorkbench,
}: {
  actOnLooseEnd?: ActOnLooseEnd;
  locateLooseEnd?: (id: number) => void;
  subscribeEvents?: SubscribeEvents;
  todayIso: string;
  initial?: { date: string; week?: string };
  fetchJson: (path: string, signal?: AbortSignal) => Promise<any>;
  postJson: (path: string, body: Record<string, unknown>) => Promise<any>;
  openMemoryConflicts?: (day: string, briefingDate: string) => void;
  reviewingDay?: string;
  onAskPrompt?: (prompt: string) => void;
  canOpenWorkbench?: (section: BriefingPluginSection) => boolean;
  onOpenWorkbench?: (section: BriefingPluginSection) => void;
  onOpenDetail?: (section: BriefingPluginSection) => void;
}) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    setMode(initial?.week != null ? "weekly" : "daily");
    setSelectedDate(initial?.date || todayIso);
    setSelectedWeek(initial?.week ?? "");
    if (!initial) return;
    panel.current?.focus({ preventScroll: true });
    panel.current?.scrollIntoView({ block: "start" });
  }, [initial?.date, initial?.week]);
  const [mode, setMode] = useState<"daily" | "weekly">(initial?.week != null ? "weekly" : "daily");
  const [selectedDate, setSelectedDate] = useState<string>(initial?.date || todayIso);
  const [selectedWeek, setSelectedWeek] = useState<string>(initial?.week || "");
  const [dailyData, setDailyData] = useState<DailyBriefingResponse | null>(null);
  const [weeklyData, setWeeklyData] = useState<WeeklyBriefingResponse | null>(null);
  const [calendar, setCalendar] = useState<CalendarResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshVersion, setRefreshVersion] = useState(0);
  useEffect(() => subscribeEvents?.(event => {
    if (event.type === "sync" || event.type === "briefing") setRefreshVersion(version => version + 1);
  }), [subscribeEvents]);
  const [error, setError] = useState("");
  const fetchJsonRef = useRef(fetchJson);
  const periodKey = mode === "daily" ? selectedDate : selectedWeek;
  const calendarMonth = mode === "daily" ? selectedDate.slice(0, 7) : "";
  const viewKey = `${mode}:${periodKey}`;
  const activeView = useRef<string | null>(null);

  useLayoutEffect(() => {
    fetchJsonRef.current = fetchJson;
  }, [fetchJson]);

  useLayoutEffect(() => {
    activeView.current = viewKey;
    return () => { activeView.current = null; };
  }, [viewKey]);

  useEffect(() => {
    setSelectedDate((current) => current || todayIso);
  }, [todayIso]);

  useEffect(() => {
    if (mode === "daily" && !periodKey) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError("");
    const key = encodeURIComponent(periodKey);

    async function loadBriefing() {
      try {
        if (mode === "daily") {
          const res: DailyBriefingResponse = await fetchJsonRef.current(`briefing?date=${key}`, signal);
          if (!signal.aborted) setDailyData(res);
        } else {
          const query = key ? `?week=${key}` : "";
          const res: WeeklyBriefingResponse = await fetchJsonRef.current(`briefing/weekly${query}`, signal);
          if (!signal.aborted) setWeeklyData(res);
        }
      } catch (e) {
        if (!signal.aborted) setError(e instanceof Error ? e.message : String(e));
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    }

    void loadBriefing();
    return () => controller.abort();
  }, [mode, periodKey, refreshVersion]);

  useEffect(() => {
    if (!calendarMonth) return;
    const controller = new AbortController();

    async function loadCalendar() {
      try {
        const res: CalendarResponse = await fetchJsonRef.current(
          `briefing/calendar?month=${encodeURIComponent(calendarMonth)}`, controller.signal,
        );
        if (!controller.signal.aborted) setCalendar(res);
      } catch {
        // The calendar index is optional.
      }
    }

    void loadCalendar();
    return () => controller.abort();
  }, [calendarMonth, refreshVersion]);

  const currentWeekKey = selectedWeek || weeklyData?.period_key || "";

  async function handleRefresh() {
    if (refreshing) return;
    const target = mode === "daily" ? selectedDate : currentWeekKey;
    setRefreshing(true);
    setError("");
    try {
      await postJson("briefing/refresh", {
        period_type: mode,
        period_key: target || undefined,
      });
      if (activeView.current === viewKey) {
        if (mode === "weekly" && target) setSelectedWeek(target);
        setRefreshVersion((version) => version + 1);
      }
    } catch (e) {
      if (activeView.current === viewKey) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (activeView.current !== null) setRefreshing(false);
    }
  }

  const conflicts = dailyData?.date === selectedDate ? dailyData.morning_briefing?.memory_conflicts ?? [] : [];
  const dailySections = dailyData?.plugin_sections ?? dailyData?.morning_briefing?.plugin_sections ?? [];
  const weeklySections = weeklyData?.plugin_sections ?? weeklyData?.briefing?.plugin_sections ?? [];
  const showingRefresh = refreshing || (loading && Boolean(mode === "daily" ? dailyData : weeklyData));

  return (
    <section ref={panel} tabIndex={-1} className="briefing-history-card" aria-label={tr("每日与每周简报回看")}>
      <div className="briefing-history-topbar">
        <div className="briefing-mode-tabs" role="tablist" aria-label={tr("简报周期")}>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "daily"}
            className={"briefing-mode-tab" + (mode === "daily" ? " is-active" : "")}
            onClick={() => setMode("daily")}
          >
            {tr("每日简报")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "weekly"}
            className={"briefing-mode-tab" + (mode === "weekly" ? " is-active" : "")}
            onClick={() => setMode("weekly")}
          >
            {tr("每周报告")}
          </button>
        </div>

        <button
          type="button"
          className="pill briefing-refresh-btn"
          disabled={refreshing || loading}
          onClick={() => void handleRefresh()}
          title={tr("重新拉取该周期的插件简报数据")}
        >
          <RefreshCw className={showingRefresh ? "spin" : undefined} aria-hidden="true" />
          {showingRefresh ? tr("刷新中…") : tr("补刷新")}
        </button>
      </div>

      {mode === "daily" ? (
        <>
          <div className="briefing-date-nav">
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label={tr("前一天")} title={tr("前一天")}
              onClick={() => setSelectedDate((d) => shiftIsoDate(d, -1))}
            >
              <ChevronLeft aria-hidden="true" />
            </button>
            <label className="briefing-date-input-wrap">
              <Calendar aria-hidden="true" />
              <input
                type="date"
                aria-label={tr("选择简报日期")}
                max={todayIso}
                value={selectedDate}
                onChange={(e) => {
                  if (e.target.value) setSelectedDate(e.target.value);
                }}
              />
            </label>
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label={tr("后一天")} title={tr("后一天")}
              disabled={selectedDate >= todayIso}
              onClick={() => setSelectedDate((d) => shiftIsoDate(d, 1))}
            >
              <ChevronRight aria-hidden="true" />
            </button>
            {selectedDate !== todayIso && (
              <button
                type="button"
                className="pill briefing-today-btn"
                onClick={() => setSelectedDate(todayIso)}
              >
                {tr("回到今天")}
              </button>
            )}
          </div>

          {calendar?.month === calendarMonth && !!calendar.dates.length && (
            <div className="briefing-calendar-strip" aria-label={tr("当月有记录的日期")}>
              {calendar.dates.map((day) => {
                const info = calendar.days?.find((item) => item.date === day);
                return (
                  <button
                    key={day}
                    type="button"
                    className={
                      "briefing-day-pill" +
                      (day === selectedDate ? " is-selected" : "")
                    }
                    aria-pressed={day === selectedDate}
                    onClick={() => setSelectedDate(day)}
                    title={info?.has_plugin ? tr("{0} · 含插件内容", day) : day}
                  >
                    {day.slice(5)}
                  </button>
                );
              })}
            </div>
          )}

          {error && (
            <p className="briefing-history-error" role="alert">
              {error}
            </p>
          )}

          {loading && !dailyData ? (
            <p className="briefing-history-muted">{tr("加载")} {selectedDate} {tr("简报中…")}</p>
          ) : dailyData ? (
            <div className="briefing-history-body" aria-busy={loading || refreshing}>
              <div className="briefing-history-headline tide-scene">
                <strong>{dailyData.morning_briefing?.title || tr("{0} 简报", dailyData.date)}</strong>
                <p>{dailyData.morning_briefing?.headline || tr("当日暂无宿主摘要")}</p>
              </div>
              {conflicts.length > 0 && conflicts[0].day !== reviewingDay && openMemoryConflicts && <BriefingMemoryConflicts
                items={conflicts} open={day => openMemoryConflicts(day, selectedDate)} />}
              {dailyData.date === selectedDate && <BriefingLooseEnds items={dailyData.morning_briefing?.loose_ends ?? []}
                date={dailyData.date} act={actOnLooseEnd} locate={locateLooseEnd} />}
              {dailySections.length > 0 ? (
                <BriefingPluginSections
                  items={dailySections}
                  endDate={dailyData.date}
                  onAsk={onAskPrompt}
                  onOpenDetail={onOpenDetail}
                  canOpenWorkbench={canOpenWorkbench} onOpenWorkbench={onOpenWorkbench}
                />
              ) : (
                <p className="briefing-history-muted">
                  {tr("该日期暂无插件贡献段落（若数据刚同步，可点击右上角「补刷新」）。")}
                </p>
              )}
            </div>
          ) : null}
        </>
      ) : (
        <>
          <div className="briefing-date-nav">
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label={tr("上一周")} title={tr("上一周")}
              disabled={!currentWeekKey}
              onClick={() =>
                currentWeekKey && setSelectedWeek(shiftIsoWeek(currentWeekKey, -1))
              }
            >
              <ChevronLeft aria-hidden="true" />
            </button>
            <span className="briefing-week-label">
              {weeklyData?.period_key === currentWeekKey
                ? tr("{0}（{1} – {2}）", weeklyData.period_key, weeklyData.start_date.slice(5), weeklyData.end_date.slice(5))
                : currentWeekKey || tr("最近周报")}
            </span>
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label={tr("下一周")} title={tr("下一周")}
              disabled={!currentWeekKey}
              onClick={() =>
                currentWeekKey && setSelectedWeek(shiftIsoWeek(currentWeekKey, 1))
              }
            >
              <ChevronRight aria-hidden="true" />
            </button>
          </div>

          {!!weeklyData?.available_weeks?.length && (
            <div className="briefing-calendar-strip" aria-label={tr("历史周报")}>
              {weeklyData.available_weeks.map((wk) => (
                <button
                  key={wk}
                  type="button"
                  className={
                    "briefing-day-pill" + (wk === currentWeekKey ? " is-selected" : "")
                  }
                  aria-pressed={wk === currentWeekKey}
                  onClick={() => setSelectedWeek(wk)}
                >
                  {wk}
                </button>
              ))}
            </div>
          )}

          {error && (
            <p className="briefing-history-error" role="alert">
              {error}
            </p>
          )}

          {loading && !weeklyData ? (
            <p className="briefing-history-muted">{tr("加载每周报告中…")}</p>
          ) : weeklyData ? (
            <div className="briefing-history-body" aria-busy={loading || refreshing}>
              <div className="briefing-history-headline tide-scene">
                <strong>{weeklyData.briefing?.title || tr("每周报告 · {0}", weeklyData.period_key)}</strong>
                <p>{weeklyData.briefing?.headline || tr("本周暂无汇总记录")}</p>
              </div>
              {weeklySections.length > 0 ? (
                <BriefingPluginSections
                  items={weeklySections}
                  endDate={weeklyData.end_date}
                  onAsk={onAskPrompt}
                  onOpenDetail={onOpenDetail}
                  canOpenWorkbench={canOpenWorkbench} onOpenWorkbench={onOpenWorkbench}
                />
              ) : (
                <p className="briefing-history-muted">
                  {tr("该周暂无插件周报段落，可点击「补刷新」重新拉取。")}
                </p>
              )}
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}
