import { tr, getLocale } from "../i18n/index.ts";
import { useEffect, useId, useRef, useState } from "react";
import { AlertCircle, ArrowUpRight, BookOpen, Check, CheckCircle2, ChevronRight, Hash, Loader2, Reply } from "lucide-react";
import type { Quote, ToolTrace, Turn } from "../lib/chat-types";

import { topicStatusLabels, type SpaceTopic } from "../lib/dream-types";

export function TurnTopicEntry({ turn, disabled, open, load, assign }: {
  turn: Turn;
  disabled?: boolean;
  open: (id: number) => void;
  load: (space: string, signal: AbortSignal) => Promise<SpaceTopic[]>;
  assign: (id: number) => Promise<boolean>;
}) {
  // Callbacks are reached through the subtask card, not the topic timeline.
  if (!turn.domain || turn.callback_subtask_id != null) return null;
  // Automatically assigned turns may not have been explicitly remembered yet.
  if (turn.topic_id && turn.topic_title) return <span className="turn-topic-entry">
    <button type="button" className="turn-topic-link" title={turn.topic_title}
      aria-label={tr("进入话题：{0}", turn.topic_title)}
      onClick={() => open(turn.topic_id!)}>
      <Hash aria-hidden="true" /> {tr("话题")}
    </button>
  </span>;
  if (!turn.archived) return null;
  return <TopicPicker key={turn.domain} space={turn.domain} disabled={disabled} load={load} assign={assign} />;
}

function TopicPicker({ space, disabled, load, assign }: {
  space: string;
  disabled?: boolean;
  load: (space: string, signal: AbortSignal) => Promise<SpaceTopic[]>;
  assign: (id: number) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false);
  const [options, setOptions] = useState<SpaceTopic[] | null>(null);
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const root = useRef<HTMLSpanElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const loadTopics = useRef(load);
  loadTopics.current = load;
  useEffect(() => {
    if (!open) return;
    function onPointerDown(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    }
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open]);
  useEffect(() => {
    if (!open) return;
    const request = new AbortController();
    setOptions(null);
    setQuery("");
    setError("");
    loadTopics.current(space, request.signal).then((items) => {
      if (!request.signal.aborted) setOptions(items);
    }).catch(() => {
      if (!request.signal.aborted) setError(tr("无法读取话题，请重新打开"));
    });
    return () => request.abort();
  }, [open, space]);
  const term = query.trim().toLowerCase();
  const matches = term ? options?.filter((topic) => topic.title.toLowerCase().includes(term)) : options;
  return <span className="turn-topic-entry" ref={root} onBlur={(event) => {
    // Close for focus moving to another control (e.g. Tab), not a scrollbar
    // click or a WebKit click on an option that does not take focus.
    if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false);
  }}>
    <button type="button" ref={trigger} className="turn-topic-add" disabled={disabled || saving}
      title={tr("归入话题")} aria-label={tr("归入话题")} aria-expanded={open} onClick={() => setOpen(!open)}>
      <Hash aria-hidden="true" /> {tr("话题")}
    </button>
    {open && <span className="turn-topic-picker" aria-label={tr("选择进行中的话题")}>
      {error && <span role="alert">{error}</span>}
      {!!options?.length && <input type="search" aria-label={tr("搜索话题")} placeholder={tr("搜索话题")}
        value={query} onChange={(event) => setQuery(event.target.value)} />}
      {!matches ? (!error && <span role="status">{tr("正在读取话题…")}</span>) : matches.length ? matches.map((topic) => (
        <button key={topic.id} type="button" disabled={saving} onClick={async () => {
          setSaving(true);
          setError("");
          try {
            if (await assign(topic.id)) setOpen(false);
            else setError(tr("归类失败，请重试"));
          } finally { setSaving(false); }
        }}>{topic.title} <small>{topicStatusLabels[topic.status]}</small></button>
      )) : <span>{term ? tr("未找到匹配的话题") : tr("暂无进行中的话题")}</span>}
    </span>}
  </span>;
}

export function QuoteButton({ quote, compact = true, disabled, onQuote }: {
  quote: Quote;
  compact?: boolean;
  disabled?: boolean;
  onQuote: (value: Quote) => void;
}) {
  const assistant = quote.quoted_role === "assistant";
  return (
    <button
      type="button"
      aria-label={assistant ? tr("引用助手回复") : tr("引用我的消息")}
      title={assistant ? tr("引用助手回复") : tr("引用我的消息")}
      disabled={disabled}
      onClick={() => onQuote(quote)}
    >
      <Reply />
      {compact ? tr("引用") : assistant ? tr("引用回复") : tr("引用原文")}
    </button>
  );
}

export function QuoteBlock({ value }: { value: { quoted_role?: Quote["quoted_role"] | null; quoted_text?: string | null } }) {
  if (!value.quoted_text) return null;
  return (
    <blockquote className="quote">
      <b>{value.quoted_role === "assistant" ? tr("助手") : tr("我")}</b>
      <span>{value.quoted_text}</span>
    </blockquote>
  );
}

const TOOL_HUMAN: Record<string, { pending: string; done: string }> = {
  dispatch_subtask: {
    get pending() { return tr("派发后台任务…"); },
    get done() { return tr("已派发后台任务"); },
  },
  list_subtasks: {
    get pending() { return tr("查看后台任务…"); },
    get done() { return tr("已查看后台任务"); },
  },
  get_subtask_result: {
    get pending() { return tr("读取任务结果…"); },
    get done() { return tr("已读取任务结果"); },
  },
  cancel_subtask: {
    get pending() { return tr("取消后台任务…"); },
    get done() { return tr("已取消后台任务"); },
  },
  retry_subtask: {
    get pending() { return tr("重试后台任务…"); },
    get done() { return tr("已重试后台任务"); },
  },
  search_memory: {
    get pending() { return tr("检索历史记忆…"); },
    get done() { return tr("已检索历史记忆"); },
  },
  list_todos: {
    get pending() { return tr("查看待办…"); },
    get done() { return tr("已查看待办"); },
  },
  toggle_todo: {
    get pending() { return tr("更新待办状态…"); },
    get done() { return tr("已更新待办"); },
  },
  manage_schedule: {
    get pending() { return tr("管理定时任务…"); },
    get done() { return tr("已更新定时任务"); },
  },
  update_profile: {
    get pending() { return tr("更新个人画像…"); },
    get done() { return tr("已更新个人画像"); },
  },
  manage_space: {
    get pending() { return tr("管理空间…"); },
    get done() { return tr("已更新空间"); },
  },
  assign_space: {
    get pending() { return tr("归类空间…"); },
    get done() { return tr("已归类空间"); },
  },
  read_wiki: {
    get pending() { return tr("查阅 Wiki…"); },
    get done() { return tr("已查阅 Wiki"); },
  },
  read_skill: {
    get pending() { return tr("读取 Skill…"); },
    get done() { return tr("已读取 Skill"); },
  },
  save_to_wiki: {
    get pending() { return tr("写入 Wiki…"); },
    get done() { return tr("已写入 Wiki"); },
  },
  manage_echo: {
    get pending() { return tr("处理决策复盘…"); },
    get done() { return tr("已预约复盘"); },
  },
  present_options: {
    get pending() { return tr("整理确认选项…"); },
    get done() { return tr("已生成确认选项"); },
  },
};

function humanToolLine(tc: ToolTrace): string {
  const mapped = TOOL_HUMAN[tc.name];
  if (tc.pending) {
    return mapped?.pending || tr("执行中…");
  }
  if (tc.name === "dispatch_subtask") {
    const title =
      typeof tc.arguments?.title === "string" ? tc.arguments.title.trim() : "";
    if (tc.ok === false) return tr("派发后台任务失败");
    return title ? tr("已派发后台调研 · {0}", title) : tr("已派发后台任务");
  }
  const summary = (tc.summary || "").trim();
  if (
    summary && !(getLocale() === "en" && /\p{Script=Han}/u.test(summary) && mapped) &&
    !/^(dispatch_subtask|read_wiki|read_skill|save_to_wiki|manage_space|manage_echo|search_memory|list_subtasks|get_subtask_result|cancel_subtask|retry_subtask|list_todos|toggle_todo|manage_schedule|update_profile)\b/i.test(
      summary,
    ) &&
    !/子任务 #\d+\s*\(/.test(summary)
  ) {
    return summary
      .replace(/收入专页/g, tr("写入 Wiki"))
      .replace(/读取专页/g, tr("查阅 Wiki"))
      .replace(/决策回音/g, tr("决策复盘"));
  }
  if (tc.ok === false) {
    return tr("操作未完成");
  }
  return mapped?.done || tr("已完成");
}

export function ToolChips({ items, openWiki }: { items: ToolTrace[]; openWiki: (id: number) => void }) {
  const [expanded, setExpanded] = useState(false);
  const detailId = useId();
  if (!items.length) return null;
  const active = items.find((tc) => tc.pending);
  const hasErr = items.some((tc) => tc.ok === false);
  const headline = active
    ? humanToolLine(active)
    : items.length === 1
      ? humanToolLine(items[0])
      : tr("{0}（共 {1} 步）", humanToolLine(items[items.length - 1]), items.length);

  const wikiPages = new Map<number, string>();
  for (const item of items) {
    if (item.pending || item.ok === false || (item.name !== "read_wiki" && item.name !== "save_to_wiki")) continue;
    const id = item.wiki_page?.id ?? (item.name === "read_wiki" ? item.arguments?.page_id : item.arguments?.wiki_page_id);
    if (typeof id !== "number" || !Number.isSafeInteger(id) || id <= 0) continue;
    const title = item.wiki_page?.title?.trim();
    wikiPages.set(id, title || wikiPages.get(id) || tr("Wiki 笔记 · {0}", id));
  }

  const hasSteps = items.length > 1;
  const canExpand = hasSteps || wikiPages.size > 0;
  const Bar = canExpand ? "button" : "div";

  return (
    <div
      className={
        "tool-trace " +
        (active ? "pending" : hasErr ? "err" : "ok") +
        (expanded && canExpand ? " expanded" : "")
      }
    >
      <Bar
        className="tool-trace-bar"
        {...(canExpand && {
          type: "button",
          "aria-expanded": expanded,
          "aria-controls": detailId,
          onClick: () => setExpanded((v) => !v),
        })}
      >
        <span className="tool-trace-icon" aria-hidden="true">
          {active ? (
            <span className="subtask-pulse-dot" />
          ) : hasErr ? (
            <AlertCircle />
          ) : (
            <CheckCircle2 />
          )}
        </span>
        <span className="tool-trace-text">{headline}</span>
        {canExpand && (
          <ChevronRight className="tool-trace-chevron" aria-hidden="true" />
        )}
      </Bar>
      {canExpand && (
        <div className="tide-fold" id={detailId} inert={!expanded} aria-hidden={!expanded}>
          <div>
            {wikiPages.size > 0 && (
              <div className="tool-trace-wiki-pages">
                {[...wikiPages].map(([id, title]) => (
                  <button type="button" key={id} onClick={() => openWiki(id)}>
                    <BookOpen aria-hidden="true" />
                    <span>{title}</span>
                    <ArrowUpRight aria-hidden="true" />
                  </button>
                ))}
              </div>
            )}
            {hasSteps && <ToolSteps items={items} />}
          </div>
        </div>
      )}
    </div>
  );
}

export function ToolSteps({ items }: { items: ToolTrace[] }) {
  return (
    <div className="tool-trace-list">
      {items.map((tc, idx) => (
        <div
          key={tc.id || idx}
          className={
            "tool-trace-row " +
            (tc.pending ? "pending" : tc.ok === false ? "err" : "ok")
          }
        >
          {tc.pending ? (
            <Loader2 className="spin" />
          ) : tc.ok === false ? (
            <AlertCircle />
          ) : (
            <Check />
          )}
          <span>{humanToolLine(tc)}</span>
        </div>
      ))}
    </div>
  );
}
