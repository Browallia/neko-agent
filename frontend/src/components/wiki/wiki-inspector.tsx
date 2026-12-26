import { tr } from "../../i18n/index.ts";
import { useMemo, useState } from "react";
import { ArrowDownRight, ArrowUpRight, ChevronRight, FileSearch, History, Link2, ListTree, Waypoints } from "lucide-react";
import { Markdown } from "../markdown";
import { MarkdownArtifactLink } from "../artifact-links";
import { WikiLocalGraph } from "./wiki-local-graph-svg";
import { WikiOutline } from "./wiki-outline";
import type { WikiGraphEdge, WikiGraphNode, WikiIssue, WikiLocalNode, WikiPage } from "../../lib/wiki/wiki-types";
import type { TocItem } from "../../lib/wiki/wiki-markdown";

function Section({ compact, title, children }: { compact: boolean; title: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(!compact);
  const Icon = title === tr("局部图谱") ? Waypoints : title === tr("大纲") ? ListTree
    : title.startsWith(tr("演进")) ? History : title.startsWith(tr("原件")) ? FileSearch : Link2;
  return <section>
    <h3><button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
      <Icon size={15} aria-hidden="true" />{title}<ChevronRight size={14} aria-hidden="true" className="tide-chevron" />
    </button></h3>
    <div className="tide-fold" inert={!open}><div>{children}</div></div>
  </section>;
}

export function WikiInspector({ page, nodes, edges, toc, active, jump, openPage, openGraph, openConversation, issues, openHistory, compact = false }: {
  page: WikiPage; nodes: ReadonlyMap<number, WikiGraphNode>; edges: WikiGraphEdge[]; toc: TocItem[];
  active: string; jump: (id: string) => void; openPage: (id: number) => void; openGraph: () => void;
  openConversation: (id: number) => void; openHistory?: () => void; issues: WikiIssue[]; compact?: boolean;
}) {
  const neighborhood = useMemo(() => {
    if (nodes.has(page.id)) return { nodes, edges };
    const nodesFromDetail = new Map<number, WikiLocalNode>([[page.id, { id: page.id, title: page.title, entities: page.entities, degree: 0 }]]);
    const edgesFromDetail: WikiGraphEdge[] = [];
    for (const [direction, links] of [["out", page.links ?? []], ["in", page.backlinks ?? []]] as const) {
      for (const link of links) {
        nodesFromDetail.set(link.id, { id: link.id, title: link.title, degree: 1 });
        edgesFromDetail.push({ source: direction === "out" ? page.id : link.id,
          target: direction === "out" ? link.id : page.id, kind: link.relation_label ? "relation" : "wikilink" });
      }
    }
    return { nodes: nodesFromDetail, edges: edgesFromDetail };
  }, [nodes, edges, page]);
  const history = (page.timeline ?? []).map((item, index) => ({ item, index, date: Date.parse(item.at) || 0 }))
    .sort((a, b) => b.date - a.date || b.index - a.index);
  const additions = history.filter(({ item }) => item.kind === "auto_append").length;
  const broken = issues.filter((issue) => issue.wiki_page_id === page.id && issue.code === "broken_link");
  const original = (id?: number) => id && <button type="button" onClick={() => openConversation(id)}>{tr("原对话 #")}{id} ↗</button>;
  return <div className="wiki-inspector-content">
    <Section compact={compact} title={tr("局部图谱")}>
      <WikiLocalGraph key={page.id} id={page.id} {...neighborhood} openPage={openPage} openGraph={openGraph} />
    </Section>
    {!!toc.length && <Section compact={compact} title={tr("大纲")}><WikiOutline toc={toc} active={active} jump={jump} /></Section>}
    <Section compact={compact} title={tr("双向链接  {0}", (page.links?.length ?? 0) + (page.backlinks?.length ?? 0))}>
      {([
        [tr("引用了"), page.links ?? [], tr("暂未引用其他页面")],
        [tr("被引用"), page.backlinks ?? [], tr("暂无其他页面引用此页")],
      ] as const).map(([title, links, empty]) =>
        <div key={title} role="group" aria-label={`${title} · ${links.length}`}>
          {links.map((link, index) => <button type="button" className="wiki-related-link" key={`${link.id}-${index}`} onClick={() => openPage(link.id)}>
            {title === tr("引用了") ? <ArrowUpRight /> : <ArrowDownRight />}{link.title}
            <small>{link.relation_label && `${link.relation_label} · `}{title}</small>
          </button>)}
          {!links.length && <small>{empty}</small>}
        </div>)}
      {broken.map((issue) => <p className="wiki-warn" key={issue.text}>{issue.text}</p>)}
    </Section>
    {(!!history.length || openHistory) && <Section compact={compact} title={tr("演进日志{0}", additions ? tr(" · 自动追加 {0}", additions) : "")}>
      {openHistory && <button type="button" className="memory-action" onClick={openHistory}><History aria-hidden="true" />{tr("此页历史")}</button>}
      <ol className="wiki-timeline">{history.map(({ item, index }) => <li key={index}>
        <time title={item.at} dateTime={item.at}>{item.at?.slice(5, 10).replace("-", ".")}</time>
        <p><Markdown text={item.delta ?? item.text ?? ""} inline /></p>
        {item.source_ref?.toLowerCase().endsWith(".md") && <MarkdownArtifactLink path={item.source_ref}>{tr("查看原件 ↗")}</MarkdownArtifactLink>}
        {original(item.message_id)}
      </li>)}</ol>
    </Section>}
    {!!page.sources?.length && <Section compact={compact} title={tr("原件与溯源 · {0}", page.sources.length)}>
      <ul className="wiki-sources">{page.sources.map((source, index) => <li key={index}>
        {source.path?.toLowerCase().endsWith(".md") ? <MarkdownArtifactLink path={source.path}>{source.label}</MarkdownArtifactLink> : source.label}
        {original(source.message_id)}
      </li>)}</ul>
    </Section>}
  </div>;
}
