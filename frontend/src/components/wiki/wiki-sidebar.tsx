import { tr, getLocale } from "../../i18n/index.ts";
import { useState } from "react";
import { ArrowDownUp, ChevronRight, Ellipsis, FileText, GitBranch, ListChecks, Pin, Plus, Search } from "lucide-react";
import { SpaceIcon } from "../space-icon-picker";
import type { Space } from "../library";
import type { WikiIndex } from "../../lib/wiki/wiki-index";
import type { WikiCatalogPage, WikiIssue } from "../../lib/wiki/wiki-types";

const issueLabels: Record<string, string> = {
  get conflict() { return tr("冲突"); }, get stale_review() { return tr("复核到期"); }, get broken_link() { return tr("断链"); }, get orphan_page() { return tr("孤页"); }, get empty_body() { return tr("缺正文"); },
};
type Sort = "recent" | "title" | "degree";

export function WikiSidebar({ spaces, pages, index, current, issues, query, setQuery, scope, setScope,
  status, openPage, create, snapshots, searchRef }: {
  spaces: Space[]; pages: WikiCatalogPage[]; index: WikiIndex; current?: number; issues: WikiIssue[];
  query: string; setQuery: (query: string) => void; scope: string; setScope: (scope: string) => void;
  status: string; openPage: (id: number, edit?: boolean) => void; create: () => void;
  snapshots: () => void; searchRef: React.RefObject<HTMLInputElement | null>;
}) {
  const [fullGroups, setFullGroups] = useState<string[]>([]);
  const [sort, setSort] = useState<Sort>("recent");
  const [folded, setFolded] = useState<string[]>(() => {
    try {
      const value: unknown = JSON.parse(localStorage.getItem("neko.wiki.tree") ?? "[]");
      return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
    } catch { return []; }
  });
  function toggle(space: string) {
    const next = folded.includes(space) ? folded.filter((slug) => slug !== space) : [...folded, space];
    setFolded(next);
    try { localStorage.setItem("neko.wiki.tree", JSON.stringify(next)); } catch { /* Storage may be unavailable. */ }
  }
  const compare = (a: WikiCatalogPage, b: WikiCatalogPage) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))
    || (sort === "title" ? a.title.localeCompare(b.title, getLocale())
      : sort === "degree" ? (index.byId.get(b.id)?.degree ?? 0) - (index.byId.get(a.id)?.degree ?? 0)
        : b.updated_at.localeCompare(a.updated_at)) || b.id - a.id;
  const overdue = new Set(issues.filter((issue) => issue.code === "stale_review").map((issue) => issue.wiki_page_id));
  const groups = new Map<string, WikiCatalogPage[]>();
  for (const page of pages) {
    if (scope && page.space_slug !== scope) continue;
    const group = groups.get(page.space_slug) ?? [];
    if (!groups.has(page.space_slug)) groups.set(page.space_slug, group);
    group.push(page);
  }
  const slugs = [...new Set([...spaces.map((space) => space.slug), ...groups.keys()])];
  return <div className="wiki-directory">
    <label className="wiki-directory-search"><Search size={17} />
      <input ref={searchRef} type="search" aria-label={tr("搜索 Wiki")} placeholder={tr("搜索专页或正文")} value={query}
        onChange={(event) => setQuery(event.target.value)} />
      {!query && <kbd>⌘ K</kbd>}
    </label>
    <div className="wiki-tree-controls">
      <label>{scope ? spaces.find(item => item.slug === scope)?.name ?? scope : tr("空间与专页")}
        <select aria-label={tr("检索空间")} value={scope} onChange={(event) => setScope(event.target.value)}>
          <option value="">{tr("全部空间")}</option>
          {slugs.map((slug) => <option key={slug} value={slug}>{spaces.find((item) => item.slug === slug)?.name ?? slug}</option>)}
        </select>
      </label>
      <label title={tr("专页排序")}><ArrowDownUp />
        <select aria-label={tr("专页排序")} value={sort} onChange={(event) => setSort(event.target.value as Sort)}>
          <option value="recent">{tr("最近更新")}</option><option value="title">{tr("标题")}</option><option value="degree">{tr("关联度")}</option>
        </select>
      </label>
      <button type="button" onClick={create} aria-label={tr("新建专页")} title={tr("新建专页")}><Plus /></button>
    </div>
    {status && <p className="wiki-directory-status" role="status">{status}</p>}
    <nav className="wiki-tree" aria-label={tr("空间与专页")}>
      {slugs.filter((slug) => groups.has(slug)).map((slug) => {
        const space = spaces.find((item) => item.slug === slug);
        const group = groups.get(slug)!;
        const expanded = Boolean(query.trim()) || !folded.includes(slug);
        const limit = query.trim() || scope || fullGroups.includes(slug) ? group.length
          : group.some(page => page.id === current) ? 8 : 3;
        const ordered = group.sort(compare);
        const shown = ordered.slice(0, limit);
        const active = ordered.find(page => page.id === current);
        if (active && !shown.includes(active)) shown[limit - 1] = active;
        return <div key={slug}>
          <button type="button" className="wiki-tree-group" aria-expanded={expanded} onClick={() => toggle(slug)}>
            <SpaceIcon space={space ?? { slug }} />
            {space?.name ?? index.byId.get(group[0].id)?.space_name ?? slug}<small>{group.length}</small><ChevronRight className="tide-chevron" aria-hidden="true" />
          </button>
          <div className="tide-fold" inert={!expanded}><div><ul>{shown.map((page) => <li key={page.id}>
            <button type="button" title={page.title} aria-current={current === page.id ? "page" : undefined} onClick={() => openPage(page.id)}>
              <FileText aria-hidden="true" /><span>{page.title}</span>
              {!!page.pinned && <Pin className="wiki-tree-pin" aria-label={tr("置顶")} />}
              {query.trim() && <small>{page._via_link ? tr("关联扩展") : tr("检索命中")}</small>}
              {page.conflict_note && <small className="wiki-warn">{tr("待核对")}</small>}
              {overdue.has(page.id) && <small className="wiki-warn">{tr("待复核")}</small>}
            </button>
          </li>)}
            {shown.length < group.length && <li><button type="button" className="wiki-more-pages"
              onClick={() => setFullGroups([...fullGroups, slug])}><Ellipsis />{tr("另有")} {group.length - shown.length} {tr("篇")}</button></li>}
          </ul></div></div>
        </div>;
      })}
    </nav>
    <details className="wiki-lint">
      <summary><ListChecks />{tr("结构巡检")} <span>{issues.length}</span></summary>
      {Object.entries(issueLabels).map(([code, label]) => {
        const items = issues.filter((issue) => issue.code === code);
        return items.length > 0 && <section key={code}><h3>{label} · {items.length}</h3>
          {items.map((issue, index) => <div key={index}>
            <button type="button" onClick={() => openPage(issue.wiki_page_id)}>{issue.text}</button>
            {["broken_link", "empty_body"].includes(code) && <button type="button" onClick={() => openPage(issue.wiki_page_id, true)}>{tr("去编辑")}</button>}
          </div>)}
        </section>;
      })}
      {!issues.length && <p>{tr("暂无巡检问题。")}</p>}
    </details>
    <div className="wiki-directory-actions">
      <button type="button" aria-label={tr("快照历史")} onClick={snapshots}><GitBranch />{tr("Git 快照")}<ChevronRight /></button>
    </div>
  </div>;
}
