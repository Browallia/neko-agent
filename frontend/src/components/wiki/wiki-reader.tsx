import { tr } from "../../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import { BookOpen, CalendarDays, Eye, Pin, ShieldCheck } from "lucide-react";
import { Markdown, WikiMarkdownTokens } from "../markdown";
import type { WikiGraphNode } from "../../lib/wiki/wiki-types";
import type { WikiIndex } from "../../lib/wiki/wiki-index";
import type { parseWikiMarkdown } from "../../lib/wiki/wiki-markdown";
import type { WikiPage } from "../../lib/wiki/wiki-types";

export function WikiNodeSummary({ node }: { node: WikiGraphNode }) {
  return <>
    <small>{node.space_name || node.space_slug}{node.as_of ? tr(" · 截至 {0}", node.as_of) : ""} · {node.degree} {tr("条关联")}</small>
    <p>{node.summary || tr("暂无摘要")}</p>
    {!!node.entities?.length && <small>{node.entities.join(" · ")}</small>}
  </>;
}

function Wikilink({ node, target, label, open, preview, create }: {
  node?: WikiGraphNode; target: string; label: string;
  open: (id: number) => void; preview: (node: WikiGraphNode) => void; create: (target: string) => void;
}) {
  const [hovered, setHovered] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  const hold = useRef<{ id: number; x: number; y: number } | null>(null);
  const held = useRef(false);
  const clear = () => window.clearTimeout(timer.current);
  useEffect(() => clear, []);
  if (!node) return <button type="button" className="wiki-wikilink is-broken" title={tr("目标页面尚未创建")}
    onClick={() => create(target)}>{label}</button>;
  return <span className="wiki-link-wrap"
    onPointerEnter={(event) => {
      if (event.pointerType === "mouse" && matchMedia("(hover: hover) and (pointer: fine)").matches) {
        timer.current = window.setTimeout(() => setHovered(true), 260);
      }
    }}
    onPointerLeave={() => { clear(); setHovered(false); }}>
    <button type="button" className="wiki-wikilink"
      onPointerDown={(event) => {
        if (!event.isPrimary) return;
        clear();
        hold.current = null;
        held.current = false;
        if (event.pointerType !== "touch") return;
        hold.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
        timer.current = window.setTimeout(() => {
          held.current = true;
          preview(node);
        }, 500);
      }}
      onPointerMove={(event) => {
        const gesture = hold.current;
        if (gesture?.id === event.pointerId && Math.hypot(gesture.x - event.clientX, gesture.y - event.clientY) > 9) {
          clear();
          hold.current = null;
        }
      }}
      onPointerUp={(event) => {
        if (event.isPrimary) { clear(); hold.current = null; }
      }}
      onPointerCancel={(event) => {
        if (event.isPrimary) { clear(); hold.current = null; held.current = false; }
      }}
      onContextMenu={(event) => { if (hold.current || held.current) event.preventDefault(); }}
      onClick={(event) => {
        if (!held.current || event.detail === 0) open(node.id);
        held.current = false;
      }}>{label}</button>
    <button type="button" className="wiki-link-preview" aria-label={tr("预览 {0}", node.title)} onClick={() => preview(node)}>
      <Eye size={14} />
    </button>
    {hovered && <span className="wiki-link-popover" role="tooltip">
      <strong>{node.title}</strong><small>{node.space_name} · {node.degree} {tr("条关联")}{node.as_of && tr(" · 截至 {0}", node.as_of)}</small>
      <span>{node.summary}</span>
    </span>}
  </span>;
}

export function WikiBody({ content, index, openPage, previewNode, create }: {
  content: ReturnType<typeof parseWikiMarkdown>; index: WikiIndex;
  openPage: (id: number) => void; previewNode: (node: WikiGraphNode) => void; create: (target: string) => void;
}) {
  return <div className="wiki-prose">
    <WikiMarkdownTokens tokens={content.tokens} link={(target, label) =>
      <Wikilink node={index.resolve(target)} target={target} label={label} open={openPage} preview={previewNode} create={create} />} />
  </div>;
}

export function WikiHistoricalBody({ content }: { content: ReturnType<typeof parseWikiMarkdown> }) {
  return <div className="wiki-prose"><WikiMarkdownTokens tokens={content.tokens} link={(_target, label) => <span>{label}</span>} /></div>;
}

export function WikiReader({ page, spaceName, children, onResolve, saving }: {
  onResolve?: (fingerprint: string) => void; saving?: boolean;
  page: WikiPage; spaceName: string; children: React.ReactNode;
}) {
  return <article className="wiki-paper">
    <div className="wiki-title-block tide-scene">
      <div className="wiki-page-meta">
        <span><BookOpen size={14} aria-hidden="true" />{spaceName}</span>
        {!!page.pinned && <span><Pin size={13} aria-hidden="true" />{tr("置顶")}</span>}
      </div>
      <h1>{page.title}</h1>
      <div className="wiki-page-meta">
        <time><CalendarDays size={13} aria-hidden="true" />{page.updated_at?.slice(0, 10)} {tr("更新")}</time>
        <span><ShieldCheck size={13} aria-hidden="true" />{page.edit_lock === "manual_body" ? tr("手工保护") : tr("自动沉淀")}</span>
        {page.as_of && <span>{tr("截至")} {page.as_of}</span>}
        {page.review_after && <span>{tr("复核日")} {page.review_after}</span>}
        {!!page.entities?.length && <span>{page.entities.join(" · ")}</span>}
      </div>
    </div>
    {page.summary && <div className="wiki-summary" aria-label={tr("摘要")}><Markdown text={page.summary} inline /></div>}
    {page.discipline_rule && <div className="wiki-callout is-tip"><strong>{tr("个人原则")}</strong><Markdown text={page.discipline_rule} inline /></div>}
    {page.conflict_note && <div className="wiki-callout is-warning">
      <div className="wiki-conflict-heading">
        <strong>{tr("待核对")}</strong>
        {onResolve && page.guardian_fingerprint && <button type="button" disabled={saving}
          onClick={() => onResolve(page.guardian_fingerprint!)}>{tr("已核对")}</button>}
      </div>
      <Markdown text={page.conflict_note} inline />
    </div>}
    {children}
  </article>;
}
