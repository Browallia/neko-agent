import { spaceLabel } from "../i18n/format.ts";
import { tr } from "../i18n/index.ts";
import { useEffect, useId, useLayoutEffect, useState, type ReactNode } from "react";
import {
  BellRing,
  BookMarked,
  Feather,
  ListTodo,
  MoonStar,
  Pencil,
  Trash2,
} from "lucide-react";
import {
  isCompactBriefingCard,
  type BriefingCardLike,
} from "../lib/briefing-ui";
import { dreamMetrics, shortDay, spaceTone, type ProposalResolution, type ResolveProposal, type SkillProposalPreview } from "../lib/dream-types";
import type { Turn } from "../lib/chat-types";
import { BriefingMemoryConflicts } from "./briefing-memory-conflicts.tsx";
import { SkillProposalCard } from "./skill-proposal-card";
import { Markdown } from "./markdown";
import { ModalDialog } from "./modal-dialog";
import { SpaceIcon, SpaceIconPicker } from "./space-icon-picker";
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
export type Card = BriefingCardLike & SkillProposalPreview & {
  skills?: Card[];
  health_tags?: string[];
  id?: string;
  wiki_page_id?: number;
  echo_id?: number;
  name?: string;
};
export type Destination = {
  tab: "记忆" | "复盘" | "空间";
  echo?: number;
  dreamDay?: string;
  focus?: "conflicts";
  history?: { date: string; week?: string };
};
export type Request = (
  path: string,
  method?: string,
  body?: object,
) => Promise<any>;
export type Visit = (destination: Destination | { wikiPage: number }) => void;
type Actions = { request: Request; visit: Visit };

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
  locate,
  onNotify,
  reviewingDay,
}: {
  cards: Card[];
  visit: Actions["visit"];
  resolveProposal: ResolveProposal;
  resolving: ProposalResolution | null;
  locate?: (id: number) => void;
  reviewingDay?: string;
  onNotify?: (message: string) => void;
}) {
  if (!cards.length) return null;

  async function resolveCard(c: Card, action: ProposalResolution["action"]) {
    if (!c.id || !await resolveProposal(c.id, action)) return;
    if (isSkillProposal(c)) {
      onNotify?.(
        action === "accept"
          ? tr("已采纳 Skill「{0}」", c.title || c.slug || tr("未命名"))
          : tr("已忽略该 Skill 建议"),
      );
    } else if (c.proposal_kind === "space") {
      onNotify?.(
        action === "accept" ? tr("已创建空间「{0}」", c.name) : tr("已忽略该空间建议"),
      );
    } else {
      onNotify?.(action === "accept" ? tr("已记下该偏好建议") : tr("已忽略该建议"));
    }
  }

  return (
    <section>
      <div className="glance">
        {cards.map(function renderCard(c): ReactNode {
          if (isSkillProposal(c)) {
            return <SkillProposalCard key={c.id || c.slug || c.kind}
              skill={c} text={c.text} id={c.id} resolving={resolving} locate={locate}
              onResolve={(action) => void resolveCard(c, action)} />;
          }
          const compactCard = isCompactBriefingCard(c);
          return (
            <div
              className={
                "card" +
                (c.kind === "dreaming" ? " dream-briefing-card" : compactCard
                    ? " compact-briefing-card"
                    : "")
              }
              key={c.id || c.slug || c.kind}
            >
              {c.kind === "dreaming" ? (
                <>
                  <button type="button" className="dream-briefing-open" onClick={() => visit({ tab: "记忆", dreamDay: c.day })}>
                    <span className="dream-briefing-heading">
                      <MoonStar aria-hidden="true" /> <b>{tr("Dreaming 整理")}</b>
                      {c.day && <time dateTime={c.day}>{shortDay(c.day)}</time>}
                    </span>
                    <span className="dream-briefing-headline">{c.headline || c.text}</span>
                    {c.stats && <span className="topic-metrics">{dreamMetrics(c.stats).slice(0, 2).map((metric) => <small key={metric}>{metric}</small>)}</span>}
                    {!!c.top_topics?.length && <span className="topic-metrics">{c.top_topics.slice(0, 3).map((t) =>
                      <small key={t.topic_id} className={`dream-topic-chip ${spaceTone(t.space_slug)}`}><i className="topic-dot" />{t.title}</small>
                    )}</span>}
                  </button>
                  {c.day !== reviewingDay && c.memory_conflicts && <BriefingMemoryConflicts items={c.memory_conflicts}
                    open={(dreamDay) => visit({ tab: "记忆", dreamDay, focus: "conflicts" })} />}
                </>
              ) : c.kind === "proposal" ? (
                <>
                  <b>{c.proposal_kind === "space" ? tr("空间建议") : tr("偏好建议")}</b> · {c.text}
                  <div className="row">
                    {(["accept", "ignore"] as const).map((action, i) => (
                      <button
                        type="button"
                        className="pill"
                        key={action}
                        disabled={Boolean(resolving)}
                        onClick={() => resolveCard(c, action)}
                      >
                        {i ? tr("先不用") : tr("记下来")}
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
                          ? { wikiPage: c.wiki_page_id }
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

export function GuardianBanner({ turn, visit, request }: Actions & { turn: Turn }) {
  const [pending, setPending] = useState(false);
  const [dismissed, setDismissed] = useState<string>();
  const guard = turn.guardian;
  if (!guard) return null;
  const { wiki_page_id: wikiPage, fingerprint } = guard;
  if (!wikiPage) return <div className="guard">{guard.message}</div>;
  // Old, unversioned reminders must never resolve a newer conflict.
  if (!fingerprint || dismissed === `${wikiPage}:${fingerprint}`) return null;
  return <div className="guard guard-wiki">
    <button type="button" title={guard.title} onClick={() => visit({ wikiPage })}>
      {guard.message} ↗
    </button>
    <button type="button" disabled={pending} onClick={async () => {
      setPending(true);
      try {
        const saved = await request(`wiki/${wikiPage}/resolve-conflict`, "POST", {
          fingerprint, ...(guard.kind === "rule" && { mute_rule: true }),
        });
        if (saved) setDismissed(`${wikiPage}:${fingerprint}`);
      } finally {
        setPending(false);
      }
    }}>{guard.kind === "rule" ? tr("不再提醒") : tr("已核对")}</button>
  </div>;
}

export function TurnToolbar({
  turn,
  request,
  visit,
  role = "assistant",
  showKnowledge = true,
  leftSlot,
  topicSlot,
  rightSlot,
}: Actions & {
  turn: Turn;
  role?: "user" | "assistant";
  showKnowledge?: boolean;
  leftSlot?: ReactNode;
  topicSlot?: ReactNode;
  rightSlot?: ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [savedWiki, setSavedWiki] = useState<number>();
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
        if (path === "wiki/compile" && Number.isSafeInteger(res.id)) setSavedWiki(res.id);
        setNote(label);
        setTimeout(() => setNote(""), 2800);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {role === "assistant" && <GuardianBanner turn={turn} visit={visit} request={request} />}
      <div className="turn-toolbar">
        {leftSlot}
        <div className="actions turn-actions">
          {canKnowledge && (
            <div className="turn-primary-actions">
              <button
                className={savedWiki === undefined ? "" : "wiki-saved"}
                aria-label={tr("写入 Wiki")} title={tr("写入 Wiki")}
                type="button"
                disabled={busy}
                onClick={() =>
                  save(
                    "wiki/compile",
                    { message_id: turn.id, role: source },
                    tr("已写入 Wiki"),
                  )
                }
              >
                <BookMarked />
                {tr("写入 Wiki")}
              </button>
              <button aria-label={tr("转为待办")} title={tr("转为待办")}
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
                    tr("已转为待办"),
                  )
                }
              >
                <ListTodo />
                {tr("转为待办")}
              </button>
              {topicSlot}
            </div>
          )}
          {!canKnowledge && topicSlot}
          {canKnowledge && rightSlot && <span className="toolbar-sep" aria-hidden="true" />}
          {rightSlot}
          {savedWiki !== undefined && <button type="button" onClick={() => visit({ wikiPage: savedWiki })} className="wiki-saved" title={tr("打开专页")} aria-label={tr("打开专页")}>{tr("已写入 Wiki ↗")}</button>}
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
      {spaces && <b>{edit.slug ? tr("编辑空间") : tr("新建空间")}</b>}
      <label>
        {tr("名称")}
        <input
          required
          name="name"
          maxLength={40}
          readOnly={busy}
          defaultValue={edit.name}
          placeholder={tr("例如：日本旅行、阅读笔记")}
        />
      </label>
      <div className="space-icon-field">
        <span>{tr("图标")}</span>
        <SpaceIconPicker
          space={{ slug: edit.slug, icon: pickedIcon ?? edit.icon }}
          disabled={busy}
          onSelect={setPickedIcon}
        />
      </div>
      <label>
        {tr("自动归类关键词")}
        <input
          name="keywords"
          maxLength={1000}
          readOnly={busy}
          defaultValue={edit.keywords}
          placeholder={tr("例如：京都、奈良、机票")}
        />
      </label>
      <label>
        {tr("简介")}
        <input
          name="description"
          maxLength={500}
          readOnly={busy}
          defaultValue={edit.description}
          placeholder={tr("简单说明这个空间用来放什么")}
        />
      </label>
      <label>
        {tr("排序（数字越小越靠前）")}
        <input
          type="number"
          required
          name="order"
          readOnly={busy}
          defaultValue={edit.sort_order ?? spaces?.length ?? 0}
        />
      </label>
      <div className="row">
        <button className="primary" disabled={busy}>{tr("保存")}</button>
        <button type="button" onClick={close} disabled={busy}>
          {tr("取消")}
        </button>
        {spaces && edit.slug && (
          <button
            type="button"
            onClick={() =>
              change(path, "PATCH", { archived: !edit.archived })
            }
          >
            {edit.archived ? tr("恢复显示") : tr("归档隐藏")}
          </button>
        )}
      </div>
      {spaces && edit.slug && (
        <details>
          <summary>{tr("合并到其他空间")}</summary>
          <select
            aria-label={tr("合并目标")}
            value={target}
            onChange={(e) => {
              setTarget(e.target.value);
              setConfirm(false);
            }}
          >
            <option value="">{tr("选择目标空间")}</option>
            {spaces
              .filter((s) => s.slug !== edit.slug && !s.archived)
              .map((s) => (
                <option key={s.slug} value={s.slug}>
                  {spaceLabel(s)}
                </option>
              ))}
          </select>
          {target && (
            <>
              <p>
                {tr("该空间的全部对话、Wiki 页面和决策复盘将移至目标空间，原空间会被删除，且无法撤销。")}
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
                {confirm ? tr("确认迁移并删除原空间") : tr("合并空间")}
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
      <div className="space-actions" role="group" aria-label={tr("空间管理")}>
        <button type="button" aria-haspopup="dialog" disabled={busy} onClick={() => setAction("edit")}>
          <Pencil aria-hidden="true" /> {tr("编辑空间")}
        </button>
        {canDelete && (
          <button type="button" aria-haspopup="dialog" disabled={busy} onClick={() => setAction("delete")}>
            <Trash2 aria-hidden="true" /> {tr("删除空间")}
          </button>
        )}
      </div>
      {action && (
        <ModalDialog className="space-management-dialog" aria-labelledby={title} onDismiss={close}>
          <h2 id={title}>{editing ? tr("编辑空间") : tr("确认删除空间")}</h2>
          {editing ? (
            <SpaceEditor edit={space} request={change} close={close} busy={busy} />
          ) : (
            <>
              <p>{tr("删除「")}{spaceLabel(space)}{tr("」？原有记录会保留。")}</p>
              <div className="row">
                <button type="button" onClick={close} disabled={busy}>{tr("取消")}</button>
                <button
                  type="button"
                  className="danger-btn"
                  disabled={busy || !canDelete}
                  onClick={async () => {
                    if (await change("spaces/" + encodeURIComponent(space.slug), "DELETE")) {
                      close();
                      notify(tr("已隐藏空间「{0}」", space.name));
                    }
                  }}
                >
                  {tr("确认删除")}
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
        {tr("＋ 新建空间")}
      </button>
      {spaces.map((s) => (
        <button key={s.slug} className="shelf" onClick={() => setEdit(s)}>
          <SpaceIcon space={s} />
          <span>
            {spaceLabel(s)}
            {s.archived ? tr(" · 已隐藏") : ""}
            <small>
              {s.message_count} {tr("条记录 ·")} {s.page_count} {tr("篇 Wiki")}
            </small>
          </span>
        </button>
      ))}
    </>
  );
}

function EchoCard({
  echo: e,
  request,
  visit,
  focus,
}: Actions & { echo: Echo; focus: boolean }) {
  const done = e.status === "resolved";
  const wikiPage = e.wiki_page_id;
  return (
    <article className="card">
      <small>
        {e.due_date} · {done ? tr("已复盘") : e.is_due ? tr("已到期") : tr("待复盘")}
      </small>
      <div className="compare">
        <div>
          <b>{tr("当时的判断")}</b>
          <p>{e.decision_quote}</p>
          {e.expectation && <p>{tr("预期 ·")} {e.expectation}</p>}
        </div>
        <div>
          <b>{tr("实际结果")}</b>
          <p>{e.actual_outcome || tr("到期后写下实际进展")}</p>
        </div>
      </div>
      {done ? (
        <>
          <p>{e.reflection}</p>
          {wikiPage && (
            <button
              className="pill"
              onClick={() => visit({ wikiPage })}
            >
              {tr("查看 Wiki ↗")}
            </button>
          )}
        </>
      ) : (
        <details open={focus || e.is_due}>
          <summary>{tr("填写复盘")}</summary>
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
              aria-label={tr("实际结果")}
              placeholder={tr("后来实际发展怎么样？")}
              maxLength={4000}
            />
            <textarea
              className="drawer-textarea"
              name="reflection"
              aria-label={tr("复盘心得")}
              placeholder={tr("下次遇到类似情况会怎么做？")}
              maxLength={4000}
            />
            <label>
              <input type="checkbox" defaultChecked name="write" />{" "}
              {tr("同时写入 Wiki")}
            </label>
            <button className="primary">{tr("保存复盘")}</button>
          </form>
        </details>
      )}
    </article>
  );
}

export function Library({ dest, visit, request, spaces, children }: Actions & {
  dest: Destination;
  spaces: Space[];
  children: (space: string, clearSpace: () => void) => ReactNode;
}) {
  const [space, filter] = useState("");
  useLayoutEffect(() => { if (dest.focus === "conflicts") filter(""); }, [dest]);
  const [echoes, setEchoes] = useState<Echo[]>([]);
  const [version, bump] = useState(0);
  const tab = dest.tab;
  useEffect(() => {
    if (tab !== "复盘") return;
    let active = true;
    request("echoes").then((rows) => {
      if (active && rows) setEchoes(rows);
    });
    return () => { active = false; };
  }, [tab, version]);
  const mutate: Request = async (...args) => {
    const data = await request(...args);
    if (data) bump((value) => value + 1);
    return data;
  };
  function show(d: Destination) {
    filter("");
    visit(d);
  }
  const selected = spaces.find((s) => s.slug === space && !s.archived)?.slug || "";
  const clearSpace = () => filter("");
  const wall = echoes
    .filter((e) => e.id === dest.echo || (selected ? selected === e.space_slug
      : spaces.some((space) => space.slug === e.space_slug && !space.archived)))
    .sort((a, b) => Number(b.id === dest.echo) - Number(a.id === dest.echo));
  return (
    <div className="library">
      <div className="filters tabs">
        {([["记忆", tr("记忆")], ["复盘", tr("决策复盘")], ["空间", tr("空间")]] as const)
          .map(([t, label]) => <button key={t} aria-pressed={tab === t} onClick={() => show({ tab: t })}>{label}</button>)}
      </div>
      {(tab === "记忆" || tab === "复盘") && (
        <div className="filters">
          <button className="pill" aria-pressed={!selected} onClick={clearSpace}>{tr("全部")}</button>
          {spaces.filter((s) => !s.archived).map((s) => (
            <button className="pill" key={s.slug} aria-pressed={s.slug === selected} onClick={() => filter(s.slug)}>
              <SpaceIcon space={s} />{spaceLabel(s)}
            </button>
          ))}
        </div>
      )}
      {tab === "记忆" && children(selected, clearSpace)}
      {tab === "空间" && <Spaces spaces={spaces} request={mutate} />}
      {tab === "复盘" && (wall.length ? wall.map((e) => (
        <EchoCard key={e.id} echo={e} focus={e.id === dest.echo} visit={visit} request={mutate} />
      )) : <p>{tr("在对话中说明要回看的内容和时间，到期后可在此对照预期与实际结果。")}</p>)}
    </div>
  );
}
