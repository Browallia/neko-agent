import { useEffect, useId, useState, type ReactNode } from "react";
import {
  BellRing,
  BookMarked,
  Check,
  Feather,
  List,
  ListTodo,
  MoonStar,
  Network,
  Pencil,
  Sparkles,
  Trash2,
} from "lucide-react";
import {
  isCompactBriefingCard,
  type BriefingCardLike,
} from "../lib/briefing-ui";
import { dreamMetrics, shortDay, spaceTone, type ProposalResolution, type ResolveProposal } from "../lib/dream-types";
import type { Turn } from "../lib/chat-types";
import { formatSkillExecutor } from "./skills";
import { Markdown } from "./markdown";
import { MarkdownArtifactLink } from "./artifact-links";
import { ModalDialog } from "./modal-dialog";
import { SpaceIcon, SpaceIconPicker } from "./space-icon-picker";
import { WikiGraph } from "./wiki-graph";
import type { WikiGraphData } from "../lib/wiki-graph-layout";
import "../styles/library.css";

export type Space = {
  slug: string;
  name: string;
  icon?: string | null;
  keywords: string;
  description: string;
  sort_order: number;
  archived: number;
  message_count: number;
  page_count: number;
  topic_count: number;
};
export type SpaceSuggestion = {
  slug: string;
  name: string;
  reason: string;
  keywords: string[];
  matched_message_ids: number[];
  count: number;
};
type WikiSource = {
  kind: string;
  label: string;
  path?: string;
  chars?: number;
  message_id?: number;
};
type WikiLink = { id: number; title: string; relation_label?: string | null };
type Page = {
  id: number;
  title: string;
  space_slug: string;
  summary: string;
  conclusions: string;
  discipline_rule: string;
  conflict_note: string;
  timeline: { at: string; text?: string; delta?: string; kind?: string; source_ref?: string; message_id?: number }[];
  links: WikiLink[];
  backlinks?: WikiLink[];
  sources?: WikiSource[];
  as_of?: string;
  review_after?: string;
  edit_lock?: string;
  source?: string;
  pinned?: number;
  updated_at: string;
  raw_refs: string[];
};
type WikiIssue = {
  code: string;
  wiki_page_id: number;
  text: string;
};
type Echo = {
  id: number;
  space_slug: string;
  decision_quote: string;
  expectation: string;
  due_date: string;
  is_due: boolean;
  status: string;
  actual_outcome: string;
  reflection: string;
  wiki_page_id?: number;
};
export type Card = BriefingCardLike & {
  skills?: Card[];
  health_tags?: string[];
  id?: string;
  wiki_page_id?: number;
  echo_id?: number;
  title?: string;
  slug?: string;
  trigger?: string;
  steps?: string[];
  executor?: string;
  name?: string;
};
export type Destination = {
  tab: "记忆" | "Wiki" | "复盘" | "空间";
  page?: number;
  echo?: number;
  dreamDay?: string;
};
export type Request = (
  path: string,
  method?: string,
  body?: object,
) => Promise<any>;
type Actions = { request: Request; visit: (d: Destination) => void };

function isSkillProposal(c: Card): boolean {
  return (
    c.kind === "skill" ||
    (c.kind === "proposal" && c.proposal_kind === "skill")
  );
}

export function BriefingDetails({
  cards,
  visit,
  resolveProposal,
  resolving,
  onNotify,
}: {
  cards: Card[];
  visit: Actions["visit"];
  resolveProposal: ResolveProposal;
  resolving: ProposalResolution | null;
  onNotify?: (message: string) => void;
}) {
  const [expandedSteps, setExpandedSteps] = useState<Record<string, boolean>>(
    {},
  );
  if (!cards.length) return null;

  async function resolveCard(c: Card, action: ProposalResolution["action"]) {
    if (!c.id || !await resolveProposal(c.id, action)) return;
    if (isSkillProposal(c)) {
      onNotify?.(
        action === "accept"
          ? `已采纳 Skill「${c.title || c.slug || "未命名"}」`
          : "已忽略该 Skill 建议",
      );
    } else if (c.proposal_kind === "space") {
      onNotify?.(
        action === "accept" ? `已创建空间「${c.name}」` : "已忽略该空间建议",
      );
    } else {
      onNotify?.(action === "accept" ? "已记下该偏好建议" : "已忽略该建议");
    }
  }

  return (
    <section>
      <div className="glance">
        {cards.map(function renderCard(c): ReactNode {
          const skillCard = isSkillProposal(c);
          const compactCard = !skillCard && isCompactBriefingCard(c);
          const isResolving = Boolean(c.id && resolving?.id === c.id);
          const steps = Array.isArray(c.steps)
            ? c.steps.map((s) => s.trim()).filter(Boolean)
            : [];
          const showAll = Boolean(c.id && expandedSteps[c.id]);
          const visibleSteps = showAll ? steps : steps.slice(0, 3);
          return (
            <div
              className={
                "card" +
                (c.kind === "dreaming" ? " dream-briefing-card" : skillCard
                  ? " skill-briefing-card"
                  : compactCard
                    ? " compact-briefing-card"
                    : "")
              }
              key={c.id || c.slug || c.kind}
            >
              {c.kind === "dreaming" ? (
                <>
                  <button type="button" className="dream-briefing-open" onClick={() => visit({ tab: "记忆", dreamDay: c.day })}>
                    <span className="dream-briefing-heading">
                      <MoonStar aria-hidden="true" /> <b>Dreaming 整理</b>
                      {c.day && <time dateTime={c.day}>{shortDay(c.day)}</time>}
                    </span>
                    <span className="dream-briefing-headline">{c.headline || c.text}</span>
                    {c.stats && <span className="topic-metrics">{dreamMetrics(c.stats).slice(0, 2).map((metric) => <small key={metric}>{metric}</small>)}</span>}
                    {!!c.top_topics?.length && <span className="topic-metrics">{c.top_topics.slice(0, 3).map((t) =>
                      <small key={t.topic_id} className={`dream-topic-chip ${spaceTone(t.space_slug)}`}><i className="topic-dot" />{t.title}</small>
                    )}</span>}
                  </button>
                  {c.conflicts_text && <p className="dream-next">记忆冲突待核对 · {c.conflicts_text}</p>}
                </>
              ) : skillCard ? (
                <>
                  <div className="skill-briefing-head">
                    <span className="skill-briefing-kicker">
                      <Sparkles aria-hidden="true" />
                      Skill 建议
                    </span>
                    <span
                      className="skill-briefing-executor"
                      title={`默认执行器：${c.executor || "main"}`}
                    >
                      执行器 · {formatSkillExecutor(c.executor)}
                    </span>
                  </div>
                  <div className="skill-briefing-title">
                    {c.title || c.slug || "可复用工作流"}
                  </div>
                  {c.trigger && (
                    <div className="skill-briefing-trigger">
                      <span className="skill-briefing-label">触发条件</span>
                      <span>{c.trigger}</span>
                    </div>
                  )}
                  {steps.length > 0 ? (
                    <div className="skill-briefing-steps">
                      <ol>
                        {visibleSteps.map((step, idx) => (
                          <li key={idx}>{step}</li>
                        ))}
                      </ol>
                      {steps.length > 3 && c.id && (
                        <button
                          type="button"
                          className="skill-steps-toggle"
                          onClick={() =>
                            setExpandedSteps((prev) => ({
                              ...prev,
                              [c.id!]: !prev[c.id!],
                            }))
                          }
                        >
                          {showAll
                            ? "收起步骤"
                            : `展开其余 ${steps.length - 3} 步`}
                        </button>
                      )}
                    </div>
                  ) : (
                    <p className="skill-briefing-fallback">{c.text}</p>
                  )}
                  <div className="row skill-briefing-actions">
                    <button
                      type="button"
                      className="pill skill-adopt-btn"
                      disabled={Boolean(resolving)}
                      onClick={() => resolveCard(c, "accept")}
                    >
                      <Check aria-hidden="true" />
                      {isResolving && resolving?.action === "accept"
                        ? "采纳中…"
                        : "采纳"}
                    </button>
                    <button
                      type="button"
                      className="pill skill-dismiss-btn"
                      disabled={Boolean(resolving)}
                      onClick={() => resolveCard(c, "dismiss")}
                    >
                      {isResolving && resolving?.action === "dismiss"
                        ? "处理中…"
                        : "先不用"}
                    </button>
                  </div>
                </>
              ) : c.kind === "proposal" ? (
                <>
                  <b>{c.proposal_kind === "space" ? "空间建议" : "偏好建议"}</b> · {c.text}
                  <div className="row">
                    {(["accept", "ignore"] as const).map((action, i) => (
                      <button
                        type="button"
                        className="pill"
                        key={action}
                        disabled={Boolean(resolving)}
                        onClick={() => resolveCard(c, action)}
                      >
                        {i ? "先不用" : "记下来"}
                      </button>
                    ))}
                  </div>
                </>
              ) : (
                <button
                  onClick={() =>
                    visit(
                      c.echo_id
                        ? { tab: "复盘", echo: c.echo_id }
                        : c.wiki_page_id
                          ? { tab: "Wiki", page: c.wiki_page_id }
                          : { tab: "记忆" },
                    )
                  }
                >
                  {c.kind === "echo" ? <BellRing /> : <Feather />}
                  {c.text} ↗
                </button>
              )}
              {c.kind === "dreaming" && c.skills?.map(renderCard)}
            </div>
          );
        })}
      </div>
    </section>
  );
}

export function GuardianBanner({
  turn,
  visit,
}: {
  turn: Turn;
  visit: (d: Destination) => void;
}) {
  const guard = turn.guardian;
  if (!guard) return null;
  return guard.wiki_page_id ? (
    <button
      title={guard.title}
      className="guard"
      onClick={() => visit({ tab: "Wiki", page: guard.wiki_page_id })}
    >
      {guard.message} ↗
    </button>
  ) : (
    <div className="guard">{guard.message}</div>
  );
}

export function TurnToolbar({
  turn,
  request,
  visit,
  role = "assistant",
  showKnowledge = true,
  leftSlot,
  rightSlot,
}: Actions & {
  turn: Turn;
  role?: "user" | "assistant";
  showKnowledge?: boolean;
  leftSlot?: ReactNode;
  rightSlot?: ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const receipt =
    /^(已收进|已记下这笔支出|已加入日常待办|已记在日常里|已存入股票笔记)/.test(
      turn.reply,
    );
  const source = turn.content && receipt ? "user" : role;
  const text = source === "user" ? turn.content : turn.reply;
  const canKnowledge = Boolean(showKnowledge && text?.trim());

  async function save(path: string, body: object, label: string) {
    setBusy(true);
    try {
      const res = await request(path, "POST", body);
      if (res) {
        setNote(label);
        setTimeout(() => setNote(""), 2800);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {role === "assistant" && <GuardianBanner turn={turn} visit={visit} />}
      <div className="turn-toolbar">
        {leftSlot}
        <div className="actions turn-actions">
          {canKnowledge && (
            <>
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  save(
                    "wiki/compile",
                    { message_id: turn.id, role: source },
                    "已写入 Wiki",
                  )
                }
              >
                <BookMarked />
                写入 Wiki
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  save(
                    "tasks",
                    {
                      title:
                        text
                          .replace(/^[#* >-]+/, "")
                          .split(/[。！？\n]/)[0]
                          .trim()
                          .slice(0, 80) || text.slice(0, 80),
                    },
                    "已转为待办",
                  )
                }
              >
                <ListTodo />
                转为待办
              </button>
              {rightSlot && <span className="toolbar-sep" aria-hidden="true" />}
            </>
          )}
          {rightSlot}
          {note && (
            <span className="toolbar-feedback" aria-live="polite">
              {note}
            </span>
          )}
        </div>
      </div>
    </>
  );
}

export function Quick({
  turn,
  request,
  visit,
  role = "assistant",
}: Actions & { turn: Turn; role?: "user" | "assistant" }) {
  return (
    <TurnToolbar
      turn={turn}
      request={request}
      visit={visit}
      role={role}
      showKnowledge
    />
  );
}

function SpaceEditor({
  edit, spaces, request, close, busy,
}: {
  edit: Partial<Space>;
  spaces?: Space[];
  request: Request;
  close: () => void;
  busy?: boolean;
}) {
  const [pickedIcon, setPickedIcon] = useState<string>();
  const [target, setTarget] = useState("");
  const [confirm, setConfirm] = useState(false);
  async function change(path: string, method: string, body?: object) {
    if (await request(path, method, body)) close();
  }
  const path = "spaces/" + encodeURIComponent(edit.slug ?? "");
  return (
    <form
      className={spaces ? "card space-editor" : "space-editor"}
      onSubmit={(e) => {
        e.preventDefault();
        const data = new FormData(e.currentTarget);
        change(edit.slug ? path : "spaces", edit.slug ? "PATCH" : "POST", {
          name: data.get("name"),
          ...(pickedIcon !== undefined ? { icon: pickedIcon } : {}),
          keywords: data.get("keywords"),
          description: data.get("description"),
          sort_order: Number(data.get("order")),
        });
      }}
    >
      {spaces && <b>{edit.slug ? "编辑空间" : "新建空间"}</b>}
      <label>
        名称
        <input
          required
          name="name"
          maxLength={40}
          readOnly={busy}
          defaultValue={edit.name}
          placeholder="例如：日本旅行、阅读笔记"
        />
      </label>
      <div className="space-icon-field">
        <span>图标</span>
        <SpaceIconPicker
          space={{ slug: edit.slug, icon: pickedIcon ?? edit.icon }}
          disabled={busy}
          onSelect={setPickedIcon}
        />
      </div>
      <label>
        自动归类关键词
        <input
          name="keywords"
          maxLength={1000}
          readOnly={busy}
          defaultValue={edit.keywords}
          placeholder="例如：京都、奈良、机票"
        />
      </label>
      <label>
        简介
        <input
          name="description"
          maxLength={500}
          readOnly={busy}
          defaultValue={edit.description}
          placeholder="简单说明这个空间用来放什么"
        />
      </label>
      <label>
        排序（数字越小越靠前）
        <input
          type="number"
          required
          name="order"
          readOnly={busy}
          defaultValue={edit.sort_order ?? spaces?.length ?? 0}
        />
      </label>
      <div className="row">
        <button className="primary" disabled={busy}>保存</button>
        <button type="button" onClick={close} disabled={busy}>
          取消
        </button>
        {spaces && edit.slug && (
          <button
            type="button"
            onClick={() =>
              change(path, "PATCH", { archived: !edit.archived })
            }
          >
            {edit.archived ? "恢复显示" : "归档隐藏"}
          </button>
        )}
      </div>
      {spaces && edit.slug && (
        <details>
          <summary>合并到其他空间</summary>
          <select
            aria-label="合并目标"
            value={target}
            onChange={(e) => {
              setTarget(e.target.value);
              setConfirm(false);
            }}
          >
            <option value="">选择目标空间</option>
            {spaces
              .filter((s) => s.slug !== edit.slug && !s.archived)
              .map((s) => (
                <option key={s.slug} value={s.slug}>
                  {s.name}
                </option>
              ))}
          </select>
          {target && (
            <>
              <p>
                该空间的全部对话、Wiki 页面和决策复盘将移至目标空间，原空间会被删除，且无法撤销。
              </p>
              <button
                type="button"
                className="danger-btn"
                onClick={() =>
                  confirm
                    ? change(path + "?merge_into=" + target, "DELETE")
                    : setConfirm(true)
                }
              >
                {confirm ? "确认迁移并删除原空间" : "合并空间"}
              </button>
            </>
          )}
        </details>
      )}
    </form>
  );
}

export function SpaceManagement({ space, canDelete, busy, request, notify }: {
  space: Space;
  canDelete: boolean;
  busy: boolean;
  request: (path: string, action: string, method: string, body?: object, onError?: (message: string) => void) => Promise<unknown>;
  notify: (message: string) => void;
}) {
  const title = useId();
  const [action, setAction] = useState<"edit" | "delete">();
  const [error, setError] = useState("");
  const editing = action === "edit";
  const close = () => {
    setAction(undefined);
    setError("");
  };
  const change: Request = (path, method = "PATCH", body) => {
    setError("");
    return request(path, space.slug, method, body, setError);
  };

  return (
    <>
      <div className="space-actions" role="group" aria-label="空间管理">
        <button type="button" aria-haspopup="dialog" disabled={busy} onClick={() => setAction("edit")}>
          <Pencil aria-hidden="true" /> 编辑空间
        </button>
        {canDelete && (
          <button type="button" aria-haspopup="dialog" disabled={busy} onClick={() => setAction("delete")}>
            <Trash2 aria-hidden="true" /> 删除空间
          </button>
        )}
      </div>
      {action && (
        <ModalDialog className="space-management-dialog" aria-labelledby={title} onDismiss={close}>
          <h2 id={title}>{editing ? "编辑空间" : "确认删除空间"}</h2>
          {editing ? (
            <SpaceEditor edit={space} request={change} close={close} busy={busy} />
          ) : (
            <>
              <p>删除「{space.name}」？原有记录会保留。</p>
              <div className="row">
                <button type="button" onClick={close} disabled={busy}>取消</button>
                <button
                  type="button"
                  className="danger-btn"
                  disabled={busy || !canDelete}
                  onClick={async () => {
                    if (await change("spaces/" + encodeURIComponent(space.slug), "DELETE")) {
                      close();
                      notify(`已隐藏空间「${space.name}」`);
                    }
                  }}
                >
                  确认删除
                </button>
              </div>
            </>
          )}
          {error && <p className="space-management-error" role="alert">{error}</p>}
        </ModalDialog>
      )}
    </>
  );
}

function Spaces({ spaces, request }: { spaces: Space[]; request: Request }) {
  const [edit, setEdit] = useState<Partial<Space>>();
  if (edit)
    return <SpaceEditor edit={edit} spaces={spaces} request={request} close={() => setEdit(undefined)} />;
  return (
    <>
      <button className="pill" onClick={() => setEdit({})}>
        ＋ 新建空间
      </button>
      {spaces.map((s) => (
        <button key={s.slug} className="shelf" onClick={() => setEdit(s)}>
          <SpaceIcon space={s} />
          <span>
            {s.name}
            {s.archived ? " · 已隐藏" : ""}
            <small>
              {s.message_count} 条记录 · {s.page_count} 篇 Wiki
            </small>
          </span>
        </button>
      ))}
    </>
  );
}

function Reader({
  p, request, visit, locate, spaceName, onLocateInGraph,
}: Actions & {
  p: Page;
  locate?: (id: number) => void;
  spaceName: string;
  onLocateInGraph: (id: number) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [preview, showPreview] = useState(false);
  const [body, setBody] = useState(p.conclusions);
  const [allSources, showAllSources] = useState(false);
  const [deleting, confirmDelete] = useState(false);

  function messageLink(id?: number) {
    return id && locate ? (
      <button type="button" className="pill" onClick={() => locate(id)}>原对话 #{id} ↗</button>
    ) : null;
  }

  if (editing) return (
    <form
      className="card wiki-editor"
      onSubmit={async (e) => {
        e.preventDefault();
        const data = new FormData(e.currentTarget);
        if (await request("wiki/" + p.id, "PUT", {
          ...Object.fromEntries(data), conclusions: body, pinned: data.has("pinned"),
        })) setEditing(false);
      }}
    >
      <label>标题 <input name="title" defaultValue={p.title} required maxLength={160} /></label>
      <label>摘要 <textarea className="drawer-textarea" name="summary" defaultValue={p.summary} /></label>
      <div className="row">
        <b>知识正文</b>
        <button type="button" aria-pressed={preview} onClick={() => showPreview(!preview)}>
          {preview ? "继续编辑" : "预览 Markdown"}
        </button>
      </div>
      {preview ? <Markdown text={body} /> : (
        <textarea className="drawer-textarea" rows={14} aria-label="知识正文"
          value={body} onChange={(e) => setBody(e.currentTarget.value)} />
      )}
      <label>个人原则 <textarea className="drawer-textarea" name="discipline_rule" defaultValue={p.discipline_rule} /></label>
      <label>待核对 <textarea className="drawer-textarea" name="conflict_note" defaultValue={p.conflict_note} /></label>
      <div className="row">
        <label>事实基准 <input name="as_of" defaultValue={p.as_of} maxLength={40} placeholder="YYYY-MM-DD / YYYY-Q1" /></label>
        <label>建议复核日期 <input type="date" name="review_after" defaultValue={p.review_after} /></label>
        <label><input type="checkbox" name="pinned" defaultChecked={!!p.pinned} /> 置顶</label>
      </div>
      <small>保存正文修改后，自动沉淀仅追加到演进日志。</small>
      <div className="row">
        <button className="primary">保存修改</button>
        <button type="button" onClick={() => setEditing(false)}>取消</button>
      </div>
    </form>
  );

  const sources = p.sources ?? [];
  const summary = p.summary.trim();
  const hasBody = p.conclusions.trim() && p.conclusions.trim() !== summary;
  const timeline = p.timeline.filter((item) => (item.delta ?? item.text)?.trim());
  const showTimeline = timeline.length > 1 || (timeline.length === 1 &&
    ![summary, p.conclusions.trim()].includes((timeline[0].delta ?? timeline[0].text ?? "").trim()));
  const additions = timeline.filter((item) => item.kind === "auto_append").length;
  const occurrences = new Map<string, number>();
  const evolution = timeline.map((item) => {
    const identity = JSON.stringify([item.at, item.kind, item.source_ref, item.message_id, item.delta ?? item.text]);
    const occurrence = (occurrences.get(identity) ?? 0) + 1;
    occurrences.set(identity, occurrence);
    const time = Date.parse(item.at);
    return { item, key: identity + ":" + occurrence, time: Number.isFinite(time) ? time : -Infinity };
  }).reverse().sort((a, b) => a.time === b.time ? 0 : a.time > b.time ? -1 : 1);

  return (
    <article className="reader card">
      <div className="row">
        <button onClick={() => visit({ tab: "Wiki" })}>← 返回目录</button>
        <span className="pill">{spaceName}</span>
        <span>{p.edit_lock === "manual_body" ? "已受手工保护" : p.source === "manual" ? "手工沉淀" : "自动沉淀"}</span>
        {p.as_of && <span>截至 {p.as_of}</span>}
        <time>{p.updated_at.slice(0, 10)}</time>
        <button type="button" onClick={() => onLocateInGraph(p.id)}>在图谱中定位</button>
        <button aria-pressed={!!p.pinned} onClick={() => request("wiki/" + p.id, "PUT", { pinned: !p.pinned })}>
          {p.pinned ? "取消置顶" : "置顶"}
        </button>
        <button onClick={() => { setBody(p.conclusions); showPreview(false); setEditing(true); }}>编辑</button>
        <button onClick={() => confirmDelete(true)}>删除</button>
      </div>
      {deleting && <div className="guard row" role="group" aria-label="删除专页">
        <span>删除这篇专页？</span>
        <button onClick={async () => {
          if (await request("wiki/" + p.id, "DELETE")) visit({ tab: "Wiki" });
        }}>确认删除</button>
        <button onClick={() => confirmDelete(false)}>取消</button>
      </div>}
      <h1>{p.title}</h1>
      {showTimeline && !!additions && <a href={"#wiki-evolution-" + p.id}>{additions} 条自动追加进展 · 查看演进日志</a>}
      {summary && <p className="wiki-summary"><Markdown text={p.summary} inline /></p>}
      {p.discipline_rule && (
        <div className="principle">个人原则 · <Markdown text={p.discipline_rule} inline /></div>
      )}
      {p.conflict_note && (
        <div className="guard">待核对 · <Markdown text={p.conflict_note} inline /></div>
      )}
      {hasBody && <div className="wiki-body"><Markdown text={p.conclusions} /></div>}
      {!!sources.length && (
        <section>
          <h3>原件与溯源</h3>
          <ul className="wiki-sources">
            {sources.slice(0, allSources ? undefined : 3).map((source) => (
              <li key={source.path ?? source.message_id} className="row">
                {source.path?.toLowerCase().endsWith(".md") ? (
                  <MarkdownArtifactLink path={source.path}>{source.label}</MarkdownArtifactLink>
                ) : <span>{source.label}</span>}
                {(source.kind === "subtask_report" || source.kind === "raw_note") && <small>
                  {source.kind === "subtask_report" ? "完整报告" : "原始快照"}
                  {source.chars ? ` · ${source.chars.toLocaleString()} 字` : ""}
                </small>}
                {messageLink(source.message_id)}
              </li>
            ))}
          </ul>
          {sources.length > 3 && <button aria-expanded={allSources} onClick={() => showAllSources(!allSources)}>
            {allSources ? "收起来源" : `查看其余 ${sources.length - 3} 条来源`}
          </button>}
        </section>
      )}
      {([["出链", p.links], ["反链", p.backlinks ?? []]] as const).map(([label, links]) => !!links.length && (
        <section key={label}>
          <h3>{label}</h3>
          <div className="row">
            {links.map((link) => (
              <button className="pill" key={link.id} onClick={() => visit({ tab: "Wiki", page: link.id })}>
                {link.relation_label ? link.relation_label + " · " : ""}{link.title} ↗
              </button>
            ))}
          </div>
        </section>
      ))}
      {showTimeline && <section id={"wiki-evolution-" + p.id}>
        <h3>演进日志</h3>
        {evolution.map(({ item, key }) => (
          <div className="evolution" key={key}>
            <small>{item.at.slice(0, 16).replace("T", " ")}</small>
            <p><Markdown text={item.delta ?? item.text ?? ""} inline /></p>
            <div className="row">
              {item.source_ref?.toLowerCase().endsWith(".md") && (
                <MarkdownArtifactLink path={item.source_ref}>查看原件 ↗</MarkdownArtifactLink>
              )}
              {messageLink(item.message_id)}
            </div>
          </div>
        ))}
      </section>}
    </article>
  );
}

function EchoCard({
  echo: e,
  request,
  visit,
  focus,
}: Actions & { echo: Echo; focus: boolean }) {
  const done = e.status === "resolved";
  return (
    <article className="card">
      <small>
        {e.due_date} · {done ? "已复盘" : e.is_due ? "已到期" : "待复盘"}
      </small>
      <div className="compare">
        <div>
          <b>当时的判断</b>
          <p>{e.decision_quote}</p>
          {e.expectation && <p>预期 · {e.expectation}</p>}
        </div>
        <div>
          <b>实际结果</b>
          <p>{e.actual_outcome || "到期后写下实际进展"}</p>
        </div>
      </div>
      {done ? (
        <>
          <p>{e.reflection}</p>
          {e.wiki_page_id && (
            <button
              className="pill"
              onClick={() => visit({ tab: "Wiki", page: e.wiki_page_id })}
            >
              查看 Wiki ↗
            </button>
          )}
        </>
      ) : (
        <details open={focus || e.is_due}>
          <summary>填写复盘</summary>
          <form
            onSubmit={(ev) => {
              ev.preventDefault();
              const data = new FormData(ev.currentTarget);
              request("echoes/" + e.id, "PATCH", {
                actual_outcome: data.get("actual"),
                reflection: data.get("reflection"),
                write_to_wiki: data.has("write"),
              });
            }}
          >
            <textarea
              required
              className="drawer-textarea"
              name="actual"
              aria-label="实际结果"
              placeholder="后来实际发展怎么样？"
              maxLength={4000}
            />
            <textarea
              className="drawer-textarea"
              name="reflection"
              aria-label="复盘心得"
              placeholder="下次遇到类似情况会怎么做？"
              maxLength={4000}
            />
            <label>
              <input type="checkbox" defaultChecked name="write" />{" "}
              同时写入 Wiki
            </label>
            <button className="primary">保存复盘</button>
          </form>
        </details>
      )}
    </article>
  );
}

export function Library({
  dest,
  visit,
  request,
  spaces,
  children,
  locate,
}: Actions & {
  dest: Destination;
  locate?: (id: number) => void;
  spaces: Space[];
  children: (space: string, clearSpace: () => void) => ReactNode;
}) {
  const [space, filter] = useState("");
  const [pages, setPages] = useState<Page[]>([]);
  const [wikiView, setWikiView] = useState<"list" | "graph">("list");
  const [graphFocus, setGraphFocus] = useState<number>();
  const [graphData, setGraphData] = useState<WikiGraphData | null>(null);
  const [graphLoading, setGraphLoading] = useState(false);
  const [wikiIssues, setWikiIssues] = useState<WikiIssue[]>([]);
  const [detail, setDetail] = useState<{ id: number; page: Page | null }>();
  const [echoes, setEchoes] = useState<Echo[]>([]);
  const [version, bump] = useState(0);
  const [query, search] = useState("");
  const [searchResult, setSearchResult] = useState<{ key: string; rows: Page[] | null }>();
  const tab = dest.tab;
  const pageId = tab === "Wiki" ? dest.page : undefined;
  const wikiDirectory = tab === "Wiki" && pageId === undefined;
  useEffect(() => {
    if (pageId === undefined) return;
    let active = true;
    request(`wiki/${pageId}`).then((row) => {
      if (active) setDetail({ id: pageId, page: row ?? null });
    });
    return () => {
      active = false;
    };
  }, [pageId, version]);
  useEffect(() => {
    let active = true;
    if (wikiDirectory) {
      request("wiki").then((rows) => {
        if (active && rows) setPages(rows);
      });
      request("wiki/lint").then((data) => {
        if (active) setWikiIssues(data?.issues ?? []);
      });
    }
    if (tab === "复盘")
      request("echoes").then((rows) => {
        if (active && rows) setEchoes(rows);
      });
    return () => {
      active = false;
    };
  }, [tab, wikiDirectory, version]);
  useEffect(() => {
    if (!wikiDirectory || wikiView !== "graph") return;
    let active = true;
    setGraphLoading(true);
    request("wiki/graph").then((data) => {
      if (active) {
        setGraphData(data ?? null);
        setGraphLoading(false);
      }
    });
    return () => {
      active = false;
    };
  }, [wikiDirectory, wikiView, version]);
  const mutate: Request = async (...args) => {
    const data = await request(...args);
    if (data) bump((v) => v + 1);
    return data;
  };
  function show(d: Destination) {
    filter("");
    search("");
    visit(d);
  }
  const page = detail?.id === pageId ? detail?.page : undefined;
  const selected =
    spaces.find((s) => s.slug === space && !s.archived)?.slug || "";
  const searchTerm = query.trim();
  const searchParams = new URLSearchParams({ q: searchTerm });
  if (selected) searchParams.set("space", selected);
  const searchPath = `wiki?${searchParams}`;
  const searchKey = `${version}/${searchPath}`;
  useEffect(() => {
    if (!wikiDirectory || wikiView !== "list" || !searchTerm) return;
    let active = true;
    setSearchResult(undefined);
    const timer = setTimeout(async () => {
      try {
        const rows = await request(searchPath);
        if (active) setSearchResult({ key: searchKey, rows: Array.isArray(rows) ? rows : null });
      } catch {
        if (active) setSearchResult({ key: searchKey, rows: null });
      }
    }, 250);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [wikiDirectory, wikiView, searchTerm, searchPath, searchKey]);

  function locateInGraph(id: number) {
    setGraphFocus(id);
    setWikiView("graph");
    show({ tab: "Wiki" });
  }
  const clearSpace = () => filter("");
  const matches = (s: string) =>
    selected ? selected === s : spaces.some((x) => x.slug === s && !x.archived);
  const result = searchResult?.key === searchKey ? searchResult.rows : undefined;
  const list = (searchTerm ? result ?? [] : pages).filter((p) => matches(p.space_slug));
  const wall = echoes
    .filter((e) => matches(e.space_slug) || e.id === dest.echo)
    .sort((a, b) => Number(b.id === dest.echo) - Number(a.id === dest.echo));
  return (
    <div className="library">
      <div className="filters tabs">
        {(
          [
            ["记忆", "记忆"],
            ["Wiki", "Wiki"],
            ["复盘", "决策复盘"],
            ["空间", "空间"],
          ] as const
        ).map(([t, label]) => (
          <button
            key={t}
            aria-pressed={tab === t}
            onClick={() => show({ tab: t })}
          >
            {label}
          </button>
        ))}
      </div>
      {tab !== "空间" && !dest.page && !(tab === "Wiki" && wikiView === "graph") && (
        <div className="filters">
          <button
            className="pill"
            aria-pressed={!selected}
            onClick={clearSpace}
          >
            全部
          </button>
          {spaces
            .filter((s) => !s.archived)
            .map((s) => (
              <button
                className="pill"
                key={s.slug}
                aria-pressed={s.slug === selected}
                onClick={() => filter(s.slug)}
              >
                <SpaceIcon space={s} />
                {s.name}
              </button>
            ))}
        </div>
      )}
      {tab === "记忆" && children(selected, clearSpace)}
      {tab === "空间" && <Spaces spaces={spaces} request={mutate} />}
      {tab === "Wiki" &&
        (!wikiDirectory ? (
          page ? (
            <Reader key={page.id} p={page} request={mutate} visit={show} locate={locate}
              spaceName={spaces.find((s) => s.slug === page.space_slug)?.name ?? page.space_slug}
              onLocateInGraph={locateInGraph} />
          ) : (
            <div className="row">
              <button type="button" onClick={() => show({ tab: "Wiki" })}>
                ← 返回目录
              </button>
              <p role="status">{page === null ? "无法打开 Wiki 页面" : "正在加载 Wiki 页面…"}</p>
            </div>
          )
        ) : (
          <>
            <div className="wiki-view-bar">
              <div className="wiki-view-switch" role="group" aria-label="Wiki 视图切换">
                <button
                  type="button"
                  aria-pressed={wikiView === "list"}
                  onClick={() => setWikiView("list")}
                >
                  <List aria-hidden="true" />
                  列表
                </button>
                <button
                  type="button"
                  aria-pressed={wikiView === "graph"}
                  onClick={() => setWikiView("graph")}
                >
                  <Network aria-hidden="true" />
                  图谱
                </button>
              </div>
            </div>
            {wikiView === "graph" ? (
              <WikiGraph
                data={graphData}
                loading={graphLoading}
                spaces={spaces}
                activeSpace={selected}
                focusPageId={graphFocus}
                onFocusHandled={() => setGraphFocus(undefined)}
                onSelectSpace={filter}
                onOpenPage={(id) => show({ tab: "Wiki", page: id })}
              />
            ) : (
              <>
            {wikiIssues.length > 0 && (
              <details className="card wiki-lint" open>
                <summary>Wiki 巡检 · {wikiIssues.length} 项</summary>
                <ul>
                  {wikiIssues.map((issue) => (
                    <li key={`${issue.wiki_page_id}:${issue.code}:${issue.text}`}>
                      <button
                        type="button"
                        onClick={() => show({ tab: "Wiki", page: issue.wiki_page_id })}
                      >
                        {issue.text} <span aria-hidden="true">↗</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </details>
            )}
            <input
              className="search"
              aria-label="搜索 Wiki"
              placeholder="搜索 Wiki 标题、结论或个人原则"
              value={query}
              onChange={(e) => search(e.target.value)}
            />
            {!list.length && (searchTerm ? (
              <p role="status">{result === undefined ? "搜索中…" : result === null ? "Wiki 搜索失败" : "没有找到匹配的 Wiki 页面"}</p>
            ) : (
              <p>暂无 Wiki 页面。在对话下方点击「写入 Wiki」，即可将重要结论沉淀到这里。</p>
            ))}
            {list.map((p) => (
              <button
                className="card shelf"
                key={p.id}
                onClick={() => show({ tab: "Wiki", page: p.id })}
              >
                <SpaceIcon space={spaces.find((s) => s.slug === p.space_slug) ?? { slug: p.space_slug }} />
                <span>
                  <small>
                    {spaces.find((s) => s.slug === p.space_slug)?.name} ·{" "}
                    {p.updated_at.slice(0, 10)}
                    {p.conflict_note ? " · 待核对" : ""}
                  </small>
                  <b>{p.title}</b>
                  <p>{p.summary.slice(0, 88)}</p>
                </span>
              </button>
            ))}
              </>
            )}
          </>
        ))}
      {tab === "复盘" &&
        (!wall.length ? (
          <p>
            在对话中说明要回看的内容和时间，到期后可在此对照预期与实际结果。
          </p>
        ) : (
          wall.map((e) => (
            <EchoCard
              key={e.id}
              echo={e}
              focus={e.id === dest.echo}
              visit={show}
              request={mutate}
            />
          ))
        ))}
    </div>
  );
}
