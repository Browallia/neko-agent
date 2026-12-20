import { useCallback, useEffect, useState } from "react";
import { Calendar, ChevronLeft, ChevronRight, RefreshCw } from "lucide-react";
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
    stats?: {
      yesterday_turns?: number;
      open_todos?: number;
      active_topics?: number;
    };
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
  fetchJson,
  postJson,
  onAskPrompt,
  onOpenDetail,
}: {
  todayIso: string;
  fetchJson: (path: string) => Promise<any>;
  postJson: (path: string, body: Record<string, unknown>) => Promise<any>;
  onAskPrompt?: (prompt: string) => void;
  onOpenDetail?: (section: BriefingPluginSection) => void;
}) {
  const [mode, setMode] = useState<"daily" | "weekly">("daily");
  const [selectedDate, setSelectedDate] = useState<string>(todayIso);
  const [selectedWeek, setSelectedWeek] = useState<string>("");
  const [dailyData, setDailyData] = useState<DailyBriefingResponse | null>(null);
  const [weeklyData, setWeeklyData] = useState<WeeklyBriefingResponse | null>(null);
  const [calendar, setCalendar] = useState<CalendarResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setSelectedDate((current) => current || todayIso);
  }, [todayIso]);

  const loadCalendar = useCallback(
    async (month: string) => {
      try {
        const res: CalendarResponse = await fetchJson(
          `briefing/calendar?month=${encodeURIComponent(month)}`,
        );
        setCalendar(res);
      } catch {
        // Non-blocking calendar index
      }
    },
    [fetchJson],
  );

  const loadDaily = useCallback(
    async (day: string) => {
      setLoading(true);
      setError("");
      try {
        const res: DailyBriefingResponse = await fetchJson(
          `briefing?date=${encodeURIComponent(day)}`,
        );
        setDailyData(res);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setLoading(false);
      }
    },
    [fetchJson],
  );

  const loadWeekly = useCallback(
    async (week?: string) => {
      setLoading(true);
      setError("");
      try {
        const query = week ? `?week=${encodeURIComponent(week)}` : "";
        const res: WeeklyBriefingResponse = await fetchJson(`briefing/weekly${query}`);
        setWeeklyData(res);
        if (!week && res.period_key) {
          setSelectedWeek(res.period_key);
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setLoading(false);
      }
    },
    [fetchJson],
  );

  useEffect(() => {
    if (mode === "daily" && selectedDate) {
      void loadDaily(selectedDate);
      void loadCalendar(selectedDate.slice(0, 7));
    }
  }, [mode, selectedDate, loadDaily, loadCalendar]);

  useEffect(() => {
    if (mode === "weekly") {
      void loadWeekly(selectedWeek || undefined);
    }
  }, [mode, selectedWeek, loadWeekly]);

  async function handleRefresh() {
    if (refreshing) return;
    setRefreshing(true);
    setError("");
    try {
      if (mode === "daily") {
        await postJson("briefing/refresh", {
          period_type: "daily",
          period_key: selectedDate,
        });
        await loadDaily(selectedDate);
        await loadCalendar(selectedDate.slice(0, 7));
      } else {
        const target = selectedWeek || weeklyData?.period_key;
        await postJson("briefing/refresh", {
          period_type: "weekly",
          period_key: target,
        });
        await loadWeekly(target);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setRefreshing(false);
    }
  }

  const dailySections = dailyData?.plugin_sections || [];
  const weeklySections = weeklyData?.plugin_sections || [];
  const currentWeekKey = selectedWeek || weeklyData?.period_key || "";

  return (
    <section className="card briefing-history-card" aria-label="每日与每周简报回看">
      <div className="briefing-history-topbar">
        <div className="briefing-mode-tabs" role="tablist" aria-label="简报周期">
          <button
            type="button"
            role="tab"
            aria-selected={mode === "daily"}
            className={"briefing-mode-tab" + (mode === "daily" ? " is-active" : "")}
            onClick={() => setMode("daily")}
          >
            每日简报
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "weekly"}
            className={"briefing-mode-tab" + (mode === "weekly" ? " is-active" : "")}
            onClick={() => setMode("weekly")}
          >
            每周报告
          </button>
        </div>

        <button
          type="button"
          className="pill briefing-refresh-btn"
          disabled={refreshing || loading}
          onClick={() => void handleRefresh()}
          title="重新拉取该周期的插件简报数据"
        >
          <RefreshCw className={refreshing ? "spin" : undefined} aria-hidden="true" />
          {refreshing ? "刷新中…" : "补刷新"}
        </button>
      </div>

      {mode === "daily" ? (
        <>
          <div className="briefing-date-nav">
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label="前一天"
              onClick={() => setSelectedDate((d) => shiftIsoDate(d, -1))}
            >
              <ChevronLeft aria-hidden="true" />
            </button>
            <label className="briefing-date-input-wrap">
              <Calendar aria-hidden="true" />
              <input
                type="date"
                aria-label="选择简报日期"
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
              aria-label="后一天"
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
                回到今天
              </button>
            )}
          </div>

          {!!calendar?.dates.length && (
            <div className="briefing-calendar-strip" aria-label="当月有记录的日期">
              {calendar.dates.slice(0, 14).map((day) => {
                const info = calendar.days.find((item) => item.date === day);
                return (
                  <button
                    key={day}
                    type="button"
                    className={
                      "briefing-day-pill" +
                      (day === selectedDate ? " is-selected" : "") +
                      (info?.has_plugin ? " has-plugin" : "")
                    }
                    onClick={() => setSelectedDate(day)}
                    title={day}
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

          {loading ? (
            <p className="briefing-history-muted">加载 {selectedDate} 简报中…</p>
          ) : dailyData ? (
            <div className="briefing-history-body">
              <div className="briefing-history-headline">
                <strong>{dailyData.morning_briefing?.title || `${selectedDate} 简报`}</strong>
                <p>{dailyData.morning_briefing?.headline || "当日暂无宿主摘要"}</p>
              </div>
              {dailySections.length > 0 ? (
                <BriefingPluginSections
                  items={dailySections}
                  onAsk={onAskPrompt}
                  onOpenDetail={onOpenDetail}
                />
              ) : (
                <p className="briefing-history-muted">
                  该日期暂无插件贡献段落（若数据刚同步，可点击右上角「补刷新」）。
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
              aria-label="上一周"
              disabled={!currentWeekKey}
              onClick={() =>
                currentWeekKey && setSelectedWeek(shiftIsoWeek(currentWeekKey, -1))
              }
            >
              <ChevronLeft aria-hidden="true" />
            </button>
            <span className="briefing-week-label">
              {weeklyData
                ? `${weeklyData.period_key}（${weeklyData.start_date.slice(5)} – ${weeklyData.end_date.slice(5)}）`
                : currentWeekKey || "最近周报"}
            </span>
            <button
              type="button"
              className="briefing-nav-btn"
              aria-label="下一周"
              disabled={!currentWeekKey}
              onClick={() =>
                currentWeekKey && setSelectedWeek(shiftIsoWeek(currentWeekKey, 1))
              }
            >
              <ChevronRight aria-hidden="true" />
            </button>
          </div>

          {!!weeklyData?.available_weeks?.length && (
            <div className="briefing-calendar-strip" aria-label="历史周报">
              {weeklyData.available_weeks.slice(0, 8).map((wk) => (
                <button
                  key={wk}
                  type="button"
                  className={
                    "briefing-day-pill" + (wk === currentWeekKey ? " is-selected" : "")
                  }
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

          {loading ? (
            <p className="briefing-history-muted">加载每周报告中…</p>
          ) : weeklyData ? (
            <div className="briefing-history-body">
              <div className="briefing-history-headline">
                <strong>{weeklyData.briefing?.title || `每周报告 · ${weeklyData.period_key}`}</strong>
                <p>{weeklyData.briefing?.headline || "本周暂无汇总记录"}</p>
              </div>
              {weeklySections.length > 0 ? (
                <BriefingPluginSections
                  items={weeklySections}
                  onAsk={onAskPrompt}
                  onOpenDetail={onOpenDetail}
                />
              ) : (
                <p className="briefing-history-muted">
                  该周暂无插件周报段落，可点击「补刷新」重新拉取。
                </p>
              )}
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}
