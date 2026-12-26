import { tr } from "../i18n/index.ts";
import { useState } from "react";
import { Sun } from "lucide-react";

const readBriefingStorageKey = "neko:read-morning-briefing";

export type BriefingShortcut = {
  turnId: number | null;
  isToday: boolean;
  hasAttention: boolean;
  date: string | null;
};

export function BriefingTopButton({
  briefing,
  onJump,
  onOpenSettings,
}: {
  briefing: BriefingShortcut | null;
  onJump: (turnId: number) => void;
  onOpenSettings: () => void;
}) {
  const [readBriefing, setReadBriefing] = useState(() => {
    try {
      return localStorage.getItem(readBriefingStorageKey);
    } catch {
      return null;
    }
  });

  if (!briefing) return null;

  const { turnId, isToday, hasAttention, date } = briefing;
  const briefingKey = turnId === null ? null : JSON.stringify([turnId, date]);
  const showAttention = hasAttention && briefingKey !== null && briefingKey !== readBriefing;
  const description = turnId === null
    ? tr("尚未生成早报，点击前往定时设置")
    : isToday
      ? tr("定位到今日早报")
      : date ? tr("定位到最近早报（{0}）", date) : tr("定位到最近早报");
  const accessibleLabel = showAttention ? tr("{0}，含待处理提案或 Wiki 更新", description) : description;

  function openBriefing() {
    if (turnId === null || briefingKey === null) {
      onOpenSettings();
      return;
    }
    setReadBriefing(briefingKey);
    try {
      localStorage.setItem(readBriefingStorageKey, briefingKey);
    } catch {
      // The button can still mark it as read and jump when storage is unavailable.
    }
    onJump(turnId);
  }

  return (
    <button
      type="button"
      className={`briefing-trigger${isToday ? " is-today" : ""}${turnId === null ? " is-scheduled" : ""}`}
      title={!isToday && turnId !== null && date ? tr("最近早报 · {0}", date) : accessibleLabel}
      aria-label={accessibleLabel}
      onClick={openBriefing}
    >
      <Sun aria-hidden="true" />
      <span className="briefing-trigger-label">
        <span className="briefing-today-prefix">{isToday ? tr("今日") : ""}</span>{tr("早报")}
      </span>
    </button>
  );
}
