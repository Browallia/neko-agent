import { useMemo, useState } from "react";
import { ChevronRight, FileSearch, History, Link2, ListTree, Network } from "lucide-react";
import { Markdown } from "../markdown";
import { MarkdownArtifactLink } from "../artifact-links";
import { WikiLocalGraph } from "./wiki-local-graph-svg";
import type { WikiGraphEdge, WikiGraphNode, WikiIssue, WikiLocalNode, WikiPage } from "../../lib/wiki/wiki-types";
import type { TocItem } from "../../lib/wiki/wiki-markdown";

function Section({ compact, title, children }: { compact: boolean; title: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(!compact);
  const Icon = title === "局部图谱" ? Network : title === "大纲" ? ListTree
    : title.startsWith("演进") ? History : title.startsWith("原件") ? FileSearch : Link2;
  return <section>
    <h3><button aria-expanded={open} onClick={() => setOpen(!open)}>
      <Icon size={15} aria-hidden="true" />{title}<ChevronRight size={14} aria-hidden="true" className="tide-chevron" />
    </button></h3>
    <div className="tide-fold" inert={!open}><div>{children}</div></div>
  </section>;
}

export function WikiInspector({ page, nodes, edges, toc, active, jump, openPage, openGraph, openConversation, issues, compact = false }: {
  page: WikiPage; nodes: ReadonlyMap<number, WikiGraphNode>; edges: WikiGraphEdge[]; toc: TocItem[];
  active: string; jump: (id: string) => void; openPage: (id: number) => void; openGraph: () => void;
  openConversation: (id: number) => void; issues: WikiIssue[]; compact?: boolean;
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
  const startLevel = toc.reduce((level, item) => Math.min(level, item.level), 5);
  const original = (id?: number) => id && <button onClick={() => openConversation(id)}>原对话 #{id} ↗</button>;
  return <div className="wiki-inspector-content">
    <Section compact={compact} title="局部图谱">
      <WikiLocalGraph key={page.id} id={page.id} {...neighborhood} openPage={openPage} openGraph={openGraph} />
    </Section>
    {!!toc.length && <Section compact={compact} title="大纲">
      <ul className="wiki-toc">{toc.map((item) => <li key={item.id}>
        <button aria-current={active === item.id ? "location" : undefined}
          style={{ paddingInlineStart: 6 + Math.max(0, item.level - startLevel) * 11 }}
          onClick={() => jump(item.id)}>{item.text}</button>
      </li>)}</ul>
    </Section>}
    {([["出链", page.links ?? []], ["反链", page.backlinks ?? []]] as const).map(([title, links]) =>
      <Section compact={compact} key={title} title={`${title} · ${links.length}`}>
        {links.map((link, index) => <button className="wiki-related-link" key={`${link.id}-${index}`} onClick={() => openPage(link.id)}>
          {link.relation_label && <small>{link.relation_label}</small>}{link.title} ↗
        </button>)}
        {title === "出链" && broken.map((issue) => <p className="wiki-warn" key={issue.text}>{issue.text}</p>)}
        {!links.length && <small>暂无{title}</small>}
      </Section>)}
    {!!page.sources?.length && <Section compact={compact} title={`原件与溯源 · ${page.sources.length}`}>
      <ul className="wiki-sources">{page.sources.map((source, index) => <li key={index}>
        {source.path?.toLowerCase().endsWith(".md") ? <MarkdownArtifactLink path={source.path}>{source.label}</MarkdownArtifactLink> : source.label}
        {original(source.message_id)}
      </li>)}</ul>
    </Section>}
    {!!history.length && <Section compact={compact} title={`演进日志${additions ? ` · ${additions} 条自动追加进展` : ""}`}>
      <ol className="wiki-timeline">{history.map(({ item, index }) => <li key={index}>
        <time>{item.at?.slice(0, 16).replace("T", " ")}</time>
        <p><Markdown text={item.delta ?? item.text ?? ""} inline /></p>
        {item.source_ref?.toLowerCase().endsWith(".md") && <MarkdownArtifactLink path={item.source_ref}>查看原件 ↗</MarkdownArtifactLink>}
        {original(item.message_id)}
      </li>)}</ol>
    </Section>}
  </div>;
}
