import type { WikiGraphNode } from "./wiki-types";

const fold = (value: string) => value.toLowerCase().replace(/[ßςﬀ-ﬆ]/g, (char) => {
  const equivalents: Record<string, string> = {
    "ß": "ss", "ς": "σ", "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
  };
  return equivalents[char];
});
const normalize = (target: string) => fold(target.trim().replace(/\.md$/, ""));

export function wikiIndex(nodes: readonly WikiGraphNode[]) {
  const byId = new Map<number, WikiGraphNode>();
  const refs = new Map<string, WikiGraphNode>();
  const slugs = new Map<string, WikiGraphNode | null>();
  const titles = new Map<string, WikiGraphNode>();
  for (const node of nodes) {
    byId.set(node.id, node);
    refs.set(fold(`${node.space_slug}/${node.slug}`), node);
    const slug = fold(node.slug);
    slugs.set(slug, slugs.has(slug) ? null : node);
    const title = fold(node.title);
    // The backend builds its title map in page ID order.
    if ((titles.get(title)?.id ?? 0) < node.id) titles.set(title, node);
  }
  return {
    byId,
    resolve(target: string) {
      const key = normalize(target);
      return refs.get(key) ?? (key.includes("/") ? undefined : slugs.get(key) ?? titles.get(key));
    },
  };
}
export type WikiIndex = ReturnType<typeof wikiIndex>;

export function matchesWiki(node: { title: string; slug?: string; space_slug: string; space_name?: string; entities?: string[] }, query: string) {
  return fold([node.title, node.slug, node.space_slug, node.space_name, ...(node.entities ?? [])].join(" ")).includes(fold(query.trim()));
}
