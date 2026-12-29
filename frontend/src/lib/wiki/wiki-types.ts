import { tr } from "../../i18n/index.ts";
export type WikiGraphEdgeKind = "wikilink" | "semantic" | "relation";

export type WikiGraphRelation =
  | "evolves"
  | "depends_on"
  | "part_of"
  | "conflicts"
  | "relates"
  | string;

export type WikiGraphNode = {
  id: number;
  slug: string;
  title: string;
  summary: string;
  as_of?: string;
  entities?: string[];
  space_slug: string;
  space_name: string;
  source: string;
  pinned: boolean;
  degree: number;
  updated_at: string;
  has_conflict: boolean;
};

export type WikiGraphEdge = {
  source: number;
  target: number;
  kind: WikiGraphEdgeKind;
  relation?: WikiGraphRelation | null;
  relation_label?: string | null;
};

export type WikiGraphSpace = {
  slug: string;
  name: string;
  count: number;
};

export type WikiGraphStats = {
  node_count: number;
  edge_count: number;
  orphan_count: number;
};

export type WikiGraphData = {
  nodes: WikiGraphNode[];
  edges: WikiGraphEdge[];
  spaces: WikiGraphSpace[];
  stats: WikiGraphStats;
};

export type PositionedNode = WikiGraphNode & {
  x: number;
  y: number;
  radius: number;
};

export const RELATION_DEFAULT_LABELS: Record<string, string> = {
  get evolves() { return tr("演进自"); },
  get depends_on() { return tr("依赖"); },
  get part_of() { return tr("属于"); },
  get conflicts() { return tr("冲突"); },
  get relates() { return tr("补充"); },
};

export type WikiCatalogPage = Pick<WikiGraphNode, "id" | "slug" | "title" | "space_slug" | "summary" | "updated_at" | "entities"> & {
  pinned?: boolean | number;
  conflict_note?: string;
  review_after?: string;
  _via_link?: boolean;
};

export type WikiLocalNode = Pick<WikiGraphNode, "id" | "title" | "degree" | "entities"> & { space_name?: string };

export const graphCategories = { get concept() { return tr("概念"); }, get space() { return tr("空间"); }, get decision() { return tr("决策"); }, get review() { return tr("复盘"); } } as const;

/** Presentation only: a space index is still a regular page, not a new kind of graph record. */
export function graphCategory(node?: Pick<WikiLocalNode, "title" | "entities" | "space_name">): keyof typeof graphCategories {
  if (!node) return "concept";
  for (const kind of Object.keys(graphCategories) as (keyof typeof graphCategories)[]) {
    if (node.entities?.some(tag => tag === graphCategories[kind] || tag.toLowerCase() === kind)) return kind;
  }
  if (node.title === node.space_name) return "space";
  if (/复盘|回顾|retrospective/i.test(node.title)) return "review";
  if (/决策|\b(?:ADR|decision)\b/i.test(node.title)) return "decision";
  return "concept";
}
export type WikiLink = { id: number; title: string; relation_label?: string | null };
export type WikiPage = WikiCatalogPage & {
  guardian_fingerprint?: string;
  conclusions: string;
  discipline_rule: string;
  conflict_note: string;
  timeline: { at: string; text?: string; delta?: string; kind?: string; source_ref?: string; message_id?: number }[];
  links: WikiLink[];
  backlinks?: WikiLink[];
  sources?: { kind: string; label: string; path?: string; chars?: number; message_id?: number }[];
  as_of?: string;
  edit_lock?: string;
};
export type WikiIssue = { code: string; wiki_page_id: number; text: string };
export type WikiSnapshot = { sha: string; date: string; message: string };
export type WikiPastPage = WikiPage & {
  found: true; historical: true; resolved_sha: string; snapshot_date: string;
};
export type WikiMissingVersion = {
  found: false; reason: "git_unavailable" | "snapshot_not_found" | "no_snapshot_before" | "page_not_in_snapshot";
  earliest_snapshot_date?: string | null;
};
export type WikiHistoricalResult = WikiPastPage | WikiMissingVersion;
export type WikiApi = (path: string, options?: RequestInit) => Promise<Response>;
export type WikiDraft = {
  title: string;
  conclusions: string;
  summary: string;
  discipline_rule: string;
  conflict_note: string;
  as_of: string;
  review_after: string;
  pinned: boolean;
};

export function readDraft(page: WikiPage): WikiDraft {
  return {
    title: page.title, conclusions: page.conclusions ?? "", summary: page.summary ?? "",
    discipline_rule: page.discipline_rule ?? "", conflict_note: page.conflict_note ?? "",
    as_of: page.as_of ?? "", review_after: page.review_after ?? "", pinned: Boolean(page.pinned),
  };
}

export async function wikiRequest<T>(api: WikiApi, path: string, method: string, body?: object): Promise<T> {
  return (await api(path, {
    method,
    ...(body && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  })).json();
}
