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

export type GraphPoint = PositionedNode & { fx?: number | null; fy?: number | null };
type ForceEdge = Omit<WikiGraphEdge, "source" | "target"> & { source: GraphPoint; target: GraphPoint };
export type Point = { x: number; y: number };
export type Camera = Point & { scale: number };

export function makeLayout(nodes: WikiGraphNode[], edges: WikiGraphEdge[]) {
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
  return { points, byId, links, simulation };
}

export const nodeTree = (points: readonly GraphPoint[]) =>
  quadtree<GraphPoint>().x((node) => node.x).y((node) => node.y).addAll([...points]);

export function hitNode(tree: Quadtree<GraphPoint>, point: Point, scale: number, touch: boolean) {
  const closest = tree.find(point.x, point.y, Math.max(touch ? 24 / scale : 5 / scale, touch ? 24 : 15));
  if (!closest) return;
  const radius = touch ? Math.max(closest.radius + 12, 24 / scale) : closest.radius + 3 / scale;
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
