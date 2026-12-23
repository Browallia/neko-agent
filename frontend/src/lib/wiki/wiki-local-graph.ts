import type { WikiGraphEdge, WikiLocalNode } from "./wiki-types";

export function localGraph(nodes: ReadonlyMap<number, WikiLocalNode>, edges: readonly WikiGraphEdge[],
  focus: number, hops = 1, cap = 30) {
  const found = new Set([focus]);
  for (let hop = 0; hop < hops && found.size < cap; hop++) {
    const frontier = new Set(found);
    const candidates = new Map<number, number>();
    for (const edge of edges) {
      const neighbor = frontier.has(edge.source) && !found.has(edge.target) ? edge.target
        : frontier.has(edge.target) && !found.has(edge.source) ? edge.source : undefined;
      if (neighbor === undefined || !nodes.has(neighbor)) continue;
      const priority = edge.relation ? 2 : edge.kind === "semantic" ? 0 : 1;
      candidates.set(neighbor, Math.max(priority, candidates.get(neighbor) ?? 0));
    }
    const sorted = [...candidates].sort(([a, priorityA], [b, priorityB]) =>
      priorityB - priorityA || nodes.get(b)!.degree - nodes.get(a)!.degree || a - b);
    for (const [id] of sorted.slice(0, cap - found.size)) found.add(id);
  }
  const positions = new Map([...found].map((id, index) => {
    const angle = (index - 1) * 2 * Math.PI / Math.max(1, found.size - 1) - Math.PI / 2;
    const radius = index ? 53 : 0;
    return [id, { id, x: 130 + Math.cos(angle) * radius * 1.6, y: 70 + Math.sin(angle) * radius }];
  }));
  return {
    positions,
    edges: edges.filter((edge) => positions.has(edge.source) && positions.has(edge.target)),
  };
}
