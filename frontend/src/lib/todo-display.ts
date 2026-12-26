import { tr } from "../i18n/index.ts";
export type TodoDisplaySource = {
  content: string;
  summary?: string | null;
};

const MAX_SUMMARY = 30;
const LEADING_FILLER =
  /^(?:(?:你好|嗨|哈喽|对了|顺便|麻烦|请问|记得|别忘了|别忘|不要忘|务必|帮我|帮忙|请帮我|请你|请|能不能|可不可以|麻烦你|我想|我要|我需要|需要|加个待办|记个待办|建个待办|添加待办|新建待办|创建待办|设个提醒|定个提醒|提醒我|提醒一下|待办事项|待办)[\s,，:：、。!！?？~～-]*)+/u;
const TRAILING_FILLER =
  /[\s,，。!！?？~～]*(?:谢谢|感谢|辛苦了|好不好|行不行|可以吗|吗|吧|呀|啊|哦|哈|呢|一下)+[\s,，。!！?？~～]*$/u;

function cleanLine(text?: string | null): string {
  if (!text) return "";
  return text
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/https?:\/\/\S+/g, " ")
    .replace(/[*_~#>]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

export function todoDisplaySummary(item: TodoDisplaySource): string {
  const explicit = cleanLine(item.summary);
  if (explicit) return explicit;
  const plain = cleanLine(item.content);
  if (!plain) return "";
  const firstClause = plain.split(/[。！？!?；;\n]+/u).find((c) => c.trim()) || plain;
  let stripped = firstClause.trim();
  for (let i = 0; i < 3; i++) {
    const next = stripped.replace(LEADING_FILLER, "").trim();
    if (next === stripped) break;
    stripped = next;
  }
  stripped = stripped.replace(TRAILING_FILLER, "").trim();
  const base = stripped || plain;
  if (base.length <= MAX_SUMMARY) return base;
  return base.slice(0, MAX_SUMMARY - 1).trimEnd() + "…";
}

export function todoDisplayDetail(item: TodoDisplaySource): string | null {
  const summary = todoDisplaySummary(item);
  const content = cleanLine(item.content);
  if (!content || content === summary) return null;
  if (summary.endsWith("…") && content.startsWith(summary.slice(0, -1))) {
    return content;
  }
  // Show original detail when summary was condensed or differs materially.
  if (content.length > summary.length + 4 || !content.includes(summary)) {
    return content;
  }
  return null;
}

export function todoShortDueLabel(dueAt: string | null | undefined, todayIso?: string): {
  label: string;
  overdue: boolean;
} | null {
  if (!dueAt) return null;
  const day = dueAt.slice(0, 10);
  const time = dueAt.slice(11, 16);
  const today = todayIso || new Date().toLocaleDateString("sv-SE");
  const overdue = Boolean(day && today && day < today);
  if (day === today) {
    return { label: time ? tr("今天 {0}", time) : tr("今天"), overdue: false };
  }
  return {
    label: time ? `${dueAt.slice(5, 10)} ${time}` : dueAt.slice(5, 10),
    overdue,
  };
}
