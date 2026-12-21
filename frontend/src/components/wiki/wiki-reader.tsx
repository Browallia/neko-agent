import { useEffect, useRef, useState } from "react";
import { Eye } from "lucide-react";
import { Markdown, WikiMarkdownTokens } from "../markdown";
import type { WikiGraphNode } from "../../lib/wiki/wiki-types";
import type { WikiIndex } from "../../lib/wiki/wiki-index";
import type { parseWikiMarkdown } from "../../lib/wiki/wiki-markdown";
import type { WikiPage } from "../../lib/wiki/wiki-types";

export function WikiNodeSummary({ node }: { node: WikiGraphNode }) {
  return <>
    <small>{node.space_name || node.space_slug}{node.as_of ? ` · 截至 ${node.as_of}` : ""} · {node.degree} 条关联</small>
    <p>{node.summary || "暂无摘要"}</p>
    {!!node.entities?.length && <small>{node.entities.join(" · ")}</small>}
  </>;
}

function Wikilink({ node, target, label, open, preview, create }: {
  node?: WikiGraphNode; target: string; label: string;
  open: (id: number) => void; preview: (node: WikiGraphNode) => void; create: (target: string) => void;
}) {
  const [hovered, setHovered] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  const hold = useRef<{ x: number; y: number; fired: boolean } | null>(null);
  const clear = () => window.clearTimeout(timer.current);
  useEffect(() => clear, []);
  if (!node) return <button type="button" className="wiki-wikilink is-broken" title="目标页面尚未创建"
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
        clear();
        hold.current = null;
        if (event.pointerType !== "touch") return;
        const gesture = { x: event.clientX, y: event.clientY, fired: false };
        hold.current = gesture;
        timer.current = window.setTimeout(() => {
          gesture.fired = true;
          preview(node);
        }, 500);
      }}
      onPointerMove={(event) => {
        if (hold.current && Math.hypot(hold.current.x - event.clientX, hold.current.y - event.clientY) > 9) clear();
      }}
      onPointerUp={clear} onPointerCancel={clear}
      onContextMenu={(event) => { if (hold.current) event.preventDefault(); }}
      onClick={(event) => {
        if (!hold.current?.fired || event.detail === 0) open(node.id);
        hold.current = null;
      }}>{label}</button>
    <button type="button" className="wiki-link-preview" aria-label={`预览 ${node.title}`} onClick={() => preview(node)}>
      <Eye size={14} />
    </button>
    {hovered && <span className="wiki-link-popover" role="tooltip">
      <strong>{node.title}</strong><small>{node.space_name} · {node.degree} 条关联{node.as_of && ` · 截至 ${node.as_of}`}</small>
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

export function WikiReader({ page, spaceName, children }: {
  page: WikiPage; spaceName: string; children: React.ReactNode;
}) {
  return <article className="wiki-paper">
    <div className="wiki-page-meta">
      <span>{spaceName}</span><time>{page.updated_at?.slice(0, 10)}</time>
      <span>{page.edit_lock === "manual_body" ? "已受手工保护" : "自动沉淀"}</span>
      {page.as_of && <span>截至 {page.as_of}</span>}
      {page.review_after && <span>复核日 {page.review_after}</span>}
      {!!page.entities?.length && <span>{page.entities.join(" · ")}</span>}
    </div>
    <h1>{page.title}</h1>
    {page.summary && <div className="wiki-summary"><strong>摘要</strong><Markdown text={page.summary} inline /></div>}
    {page.discipline_rule && <div className="wiki-callout is-tip"><strong>个人原则</strong><Markdown text={page.discipline_rule} inline /></div>}
    {page.conflict_note && <div className="wiki-callout is-warning"><strong>待核对</strong><Markdown text={page.conflict_note} inline /></div>}
    {children}
  </article>;
}
