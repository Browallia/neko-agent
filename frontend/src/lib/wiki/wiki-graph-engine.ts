import { forceCollide, forceLink, forceManyBody, forceSimulation, forceX, forceY } from "d3-force";
import { quadtree, type Quadtree } from "d3-quadtree";
import type { PositionedNode, WikiGraphData, WikiGraphEdge, WikiGraphEdgeKind, WikiGraphNode } from "./wiki-types";

export type GraphFilter = {
  space?: string;
  kinds: ReadonlySet<WikiGraphEdgeKind>;
  relation?: string;
  connected?: boolean;
  conflicts?: boolean;
};

export function filterGraph(data: WikiGraphData, filter: GraphFilter) {
  const nodes = data.nodes.filter((node) => (!filter.space || node.space_slug === filter.space)
    && (!filter.conflicts || node.has_conflict));
  const ids = new Set(nodes.map((node) => node.id));
  const edges = data.edges.filter((edge) => ids.has(edge.source) && ids.has(edge.target)
    && filter.kinds.has(edge.kind) && (!filter.relation || edge.relation === filter.relation));
  if (!filter.connected && !filter.relation) return { nodes, edges };
  const connected = new Set<number>();
  for (const edge of edges) {
    connected.add(edge.source);
    connected.add(edge.target);
  }
  return { nodes: nodes.filter((node) => connected.has(node.id)), edges };
}

/** Expand from the filtered graph, never reintroducing excluded links or spaces. */
export function neighborhood(graph: Pick<WikiGraphData, "nodes" | "edges">, root: number, hops: 1 | 2) {
  const ids = new Set([root]);
  for (let hop = 0; hop < hops; hop++) {
    const frontier = new Set(ids);
    for (const { source, target } of graph.edges) {
      if (frontier.has(source)) ids.add(target);
      if (frontier.has(target)) ids.add(source);
    }
  }
  return {
    nodes: graph.nodes.filter(node => ids.has(node.id)),
    edges: graph.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target)),
  };
}

export type GraphPoint = PositionedNode & { fx?: number | null; fy?: number | null };
type ForceEdge = Omit<WikiGraphEdge, "source" | "target"> & { source: GraphPoint; target: GraphPoint };
export type Point = { x: number; y: number };
export type Camera = Point & { scale: number };

export function makeLayout(nodes: WikiGraphNode[], edges: WikiGraphEdge[], viewport?: {
  width: number; height: number; root?: number;
}) {
  const spaces = [...new Set(nodes.map((node) => node.space_slug))].sort();
  const clusters = new Map(spaces.map((space, index) => {
    const angle = 2 * Math.PI * index / spaces.length;
    const spread = spaces.length > 1 ? 110 + Math.sqrt(nodes.length) * 10 : 0;
    return [space, { x: spread * Math.cos(angle), y: spread * Math.sin(angle) }];
  }));
  const points: GraphPoint[] = nodes.map((node) => {
    const center = clusters.get(node.space_slug)!;
    const angle = node.id * 2.399963;
    const distance = 10 + (node.id % 53) * 2;
    return { ...node, x: center.x + Math.cos(angle) * distance, y: center.y + Math.sin(angle) * distance,
      radius: Math.min(12, 4 + Math.sqrt(node.degree) * 1.2) };
  });
  const byId = new Map(points.map((point) => [point.id, point]));
  const links: ForceEdge[] = edges.flatMap((edge) => {
    const source = byId.get(edge.source), target = byId.get(edge.target);
    return source && target ? [{ ...edge, source, target }] : [];
  });
  const simulation = forceSimulation(points).stop().alphaMin(.015).alphaDecay(.035)
    .force("links", forceLink<GraphPoint, ForceEdge>(links).distance((edge) => edge.kind === "semantic" ? 95 : 66).strength(.15))
    .force("charge", forceManyBody().strength(-35).theta(.9))
    .force("collide", forceCollide<GraphPoint>((node) => node.radius + 4))
    .force("space-x", forceX<GraphPoint>((node) => clusters.get(node.space_slug)!.x).strength(.05))
    .force("space-y", forceY<GraphPoint>((node) => clusters.get(node.space_slug)!.y).strength(.05));
  // Small maps can afford a legible radial seed. Large libraries retain the
  // space-clustered simulation and quadtree, with no per-node DOM required.
  if (viewport && points.length >= 3 && points.length <= 90) {
    const hub = viewport.root !== undefined && byId.has(viewport.root) ? viewport.root
      : [...points].sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.degree - a.degree)[0].id;
    const targets = radialTargets(points, links, hub, viewport.width, viewport.height);
    simulation.force("space-x", forceX<GraphPoint>(node => targets.get(node.id)!.x).strength(.22))
      .force("space-y", forceY<GraphPoint>(node => targets.get(node.id)!.y).strength(.22))
      .force("links", forceLink<GraphPoint, ForceEdge>(links).distance(110).strength(.025))
      .force("collide", forceCollide<GraphPoint>(node => node.radius + (viewport.width < 500 ? 18 : 32)));
    for (const node of points) Object.assign(node, targets.get(node.id));
  }
  return { points, byId, links, simulation };
}

export const nodeTree = (points: readonly GraphPoint[]) =>
  quadtree<GraphPoint>().x((node) => node.x).y((node) => node.y).addAll([...points]);

export function hitNode(tree: Quadtree<GraphPoint>, point: Point, scale: number, touch: boolean, displayRadii?: ReadonlyMap<number, number>) {
  const closest = tree.find(point.x, point.y, Math.max(32 / scale, touch ? 24 : 15));
  if (!closest) return;
  const visual = (displayRadii?.get(closest.id) ?? closest.radius * scale) / scale;
  const radius = touch ? Math.max(visual + 5 / scale, 24 / scale) : visual + 3 / scale;
  if (Math.hypot(point.x - closest.x, point.y - closest.y) <= radius) return closest;
}

export const clampScale = (scale: number) => Math.max(.25, Math.min(3, scale));
export function fitGraph(points: readonly GraphPoint[], width: number, height: number): Camera {
  if (!points.length) return { x: width / 2, y: height / 2, scale: 1 };
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const node of points) {
    minX = Math.min(minX, node.x - node.radius);
    maxX = Math.max(maxX, node.x + node.radius);
    minY = Math.min(minY, node.y - node.radius);
    maxY = Math.max(maxY, node.y + node.radius);
  }
  const fitX = Math.max(1, width - 45) / Math.max(1, maxX - minX);
  const fitY = Math.max(1, height - 45) / Math.max(1, maxY - minY);
  const scale = Math.min(1.5, clampScale(Math.min(fitX, fitY)));
  return { x: width / 2 - (minX + maxX) / 2 * scale, y: height / 2 - (minY + maxY) / 2 * scale, scale };
}

export function zoomAt(camera: Camera, from: Point, to: Point, factor: number): Camera {
  const scale = clampScale(camera.scale * factor);
  const ratio = scale / camera.scale;
  return { x: to.x - (from.x - camera.x) * ratio, y: to.y - (from.y - camera.y) * ratio, scale };
}

export function labelBudget(scale: number) {
  return scale < .7 ? 8 : scale < 1.15 ? 25 : Infinity;
}

// Keep each first-hop branch in its own sector. Subtrees share that sector,
// leaving the hub and its direct links clear even in portrait orientation.
function radialTargets(points: GraphPoint[], links: ForceEdge[], hub: number, width: number, height: number) {
  const adjacent = new Map(points.map(node => [node.id, new Set<number>()]));
  for (const { source, target } of links) {
    adjacent.get(source.id)!.add(target.id);
    adjacent.get(target.id)!.add(source.id);
  }
  const seen = new Set([hub]);
  const roots = [...adjacent.get(hub)!].filter(id => id !== hub);
  const branches = roots.map(id => [id]);
  roots.forEach(id => seen.add(id));
  const queue = [...roots];
  const branchOf = new Map(roots.map((id, i) => [id, branches[i]]));
  for (const id of queue) {
    const branch = branchOf.get(id)!;
    for (const neighbor of adjacent.get(id)!) {
      if (seen.has(neighbor)) continue;
      seen.add(neighbor);
      branchOf.set(neighbor, branch);
      branch.push(neighbor);
      queue.push(neighbor);
    }
  }
  // Walk adjacent branches together to avoid long cross-map edges. Use the
  // original order to break ties so identical snapshots remain stable.
  const connections = new Map(branches.map(branch => [branch, new Set<number>()]));
  for (const [id, branch] of branchOf) {
    for (const neighbor of adjacent.get(id)!) {
      const other = branchOf.get(neighbor);
      if (other && other !== branch) connections.get(branch)!.add(other[0]);
    }
  }
  for (let i = 1; i < branches.length; i++) {
    const near = connections.get(branches[i - 1])!;
    const next = branches.findIndex(([id], j) => j >= i && near.has(id));
    if (next > i) branches.splice(i, 0, ...branches.splice(next, 1));
  }
  for (const point of points) if (!seen.has(point.id)) branches.push([point.id]);
  const targets = new Map<number, Point>([[hub, { x: 0, y: 0 }]]);
  const weights = branches.map(branch => Math.sqrt(branch.length));
  const total = weights.reduce((a, b) => a + b, 0);
  let angle = -Math.PI;
  branches.forEach((branch, i) => {
    const span = 2 * Math.PI * weights[i] / total;
    branch.forEach((id, j) => {
      const fraction = j === 0 ? .5 : (j - .5) / (branch.length - 1);
      const theta = angle + span * fraction;
      const radius = j === 0 ? (seen.size === roots.length + 1 ? .9 : .49) : j % 2 ? .82 : 1;
      targets.set(id, {
        x: Math.cos(theta) * radius * Math.max(100, width / 2 - 45),
        y: Math.sin(theta) * radius * Math.max(100, height / 2 - 52),
      });
    });
    angle += span;
  });
  return targets;
}
