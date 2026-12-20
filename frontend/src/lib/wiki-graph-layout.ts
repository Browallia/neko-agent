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

export type GraphBounds = {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
  width: number;
  height: number;
  centerX: number;
  centerY: number;
};

export type GraphLayoutResult = {
  nodes: PositionedNode[];
  bounds: GraphBounds;
};

export type LayoutOptions = {
  width?: number;
  height?: number;
  iterations?: number;
};

export const RELATION_DEFAULT_LABELS: Record<string, string> = {
  evolves: "演进自",
  depends_on: "依赖",
  part_of: "属于",
  conflicts: "冲突",
  relates: "补充",
};

export function resolveRelationLabel(edge: WikiGraphEdge): string | null {
  const explicit = (edge.relation_label ?? "").trim();
  if (explicit) return explicit;
  const key = (edge.relation ?? "").trim();
  if (!key) return null;
  return RELATION_DEFAULT_LABELS[key] ?? key;
}

export function nodeRadius(degree: number): number {
  const d = Math.max(0, Number.isFinite(degree) ? degree : 0);
  if (d === 0) return 7;
  return Math.min(20, 8.5 + Math.sqrt(d) * 3.1);
}

/** Deterministic PRNG (Mulberry32) so layout is stable across renders and tests. */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function hashString(str: string): number {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

export function computeGraphBounds(nodes: readonly PositionedNode[]): GraphBounds {
  if (!nodes.length) {
    return {
      minX: 0,
      maxX: 0,
      minY: 0,
      maxY: 0,
      width: 0,
      height: 0,
      centerX: 0,
      centerY: 0,
    };
  }
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const n of nodes) {
    const pad = n.radius + 18;
    if (n.x - pad < minX) minX = n.x - pad;
    if (n.x + pad > maxX) maxX = n.x + pad;
    if (n.y - pad < minY) minY = n.y - pad;
    if (n.y + pad > maxY) maxY = n.y + pad;
  }
  return {
    minX,
    maxX,
    minY,
    maxY,
    width: Math.max(1, maxX - minX),
    height: Math.max(1, maxY - minY),
    centerX: (minX + maxX) / 2,
    centerY: (minY + maxY) / 2,
  };
}

/**
 * Deterministic lightweight force-directed layout:
 * - Space-sector initial placement for clean clustering & fast convergence
 * - Coulomb repulsion + Hooke spring attraction + gentle centering + same-space cohesion
 * - Overlap separation guarantee and finite coordinate guards
 */
export function computeWikiGraphLayout(
  inputNodes: readonly WikiGraphNode[],
  inputEdges: readonly WikiGraphEdge[],
  options: LayoutOptions = {},
): GraphLayoutResult {
  const width = options.width ?? 640;
  const height = options.height ?? 440;
  const cx = width / 2;
  const cy = height / 2;
  const count = inputNodes.length;

  if (count === 0) {
    return { nodes: [], bounds: computeGraphBounds([]) };
  }

  // Sort deterministically by space then degree descending then id
  const ordered = [...inputNodes].sort((a, b) =>
    a.space_slug.localeCompare(b.space_slug) || b.degree - a.degree || a.id - b.id,
  );

  if (count === 1) {
    const only = ordered[0];
    const positioned: PositionedNode[] = [
      { ...only, x: cx, y: cy, radius: nodeRadius(only.degree) },
    ];
    return { nodes: positioned, bounds: computeGraphBounds(positioned) };
  }

  // Group into space sectors
  const spaceOrder = [...new Set(ordered.map((n) => n.space_slug))].sort();
  const spaceIndex = new Map(spaceOrder.map((s, idx) => [s, idx]));
  const spaceCount = Math.max(1, spaceOrder.length);
  const bySpaceCounter = new Map<string, number>();

  const seed = ordered.reduce(
    (acc, n) => (acc ^ hashString(`${n.id}:${n.space_slug}:${n.slug}`)) >>> 0,
    0x9e3779b9,
  );
  const rand = mulberry32(seed || 1337);

  const sectorRadius = Math.min(width, height) * (spaceCount === 1 ? 0.16 : 0.28);
  const anchorX = new Map<string, number>();
  const anchorY = new Map<string, number>();
  for (let i = 0; i < spaceOrder.length; i++) {
    const slug = spaceOrder[i];
    if (spaceCount === 1) {
      anchorX.set(slug, cx);
      anchorY.set(slug, cy);
    } else {
      const angle = (i / spaceCount) * Math.PI * 2 - Math.PI / 2;
      anchorX.set(slug, cx + Math.cos(angle) * sectorRadius);
      anchorY.set(slug, cy + Math.sin(angle) * sectorRadius);
    }
  }

  const posX = new Float64Array(count);
  const posY = new Float64Array(count);
  const velX = new Float64Array(count);
  const velY = new Float64Array(count);
  const radii = new Float64Array(count);
  const idToIdx = new Map<number, number>();

  for (let i = 0; i < count; i++) {
    const node = ordered[i];
    idToIdx.set(node.id, i);
    radii[i] = nodeRadius(node.degree);
    const localIdx = bySpaceCounter.get(node.space_slug) ?? 0;
    bySpaceCounter.set(node.space_slug, localIdx + 1);

    const ax = anchorX.get(node.space_slug) ?? cx;
    const ay = anchorY.get(node.space_slug) ?? cy;
    const sIdx = spaceIndex.get(node.space_slug) ?? 0;
    // Golden-angle spiral around space anchor so initial layout never overlaps
    const angle = localIdx * 2.399963229728653 + sIdx * 0.7;
    const dist =
      localIdx === 0 && node.degree > 0
        ? 4 + rand() * 6
        : 22 + Math.sqrt(localIdx + 1) * 26 + rand() * 8;
    posX[i] = ax + Math.cos(angle) * dist;
    posY[i] = ay + Math.sin(angle) * dist;
  }

  // Filter valid internal edges
  const validEdges: { s: number; t: number; kind: WikiGraphEdgeKind; hasRelation: boolean }[] = [];
  for (const edge of inputEdges) {
    const s = idToIdx.get(edge.source);
    const t = idToIdx.get(edge.target);
    if (s !== undefined && t !== undefined && s !== t) {
      validEdges.push({
        s,
        t,
        kind: edge.kind,
        hasRelation: Boolean(edge.relation),
      });
    }
  }

  const iterations =
    options.iterations ?? Math.min(200, Math.max(90, 120 + Math.round(count * 1.4)));
  const repulsion = count > 40 ? 2800 : 2200;
  const centerGravity = 0.018;
  const spaceGravity = spaceCount > 1 ? 0.026 : 0.008;
  const damping = 0.82;
  const maxStep = 28;

  for (let iter = 0; iter < iterations; iter++) {
    const cooling = 1 - iter / (iterations + 18);
    const fx = new Float64Array(count);
    const fy = new Float64Array(count);

    // 1. Coulomb repulsion + soft collision spacing
    for (let i = 0; i < count; i++) {
      for (let j = i + 1; j < count; j++) {
        let dx = posX[i] - posX[j];
        let dy = posY[i] - posY[j];
        let distSq = dx * dx + dy * dy;
        if (distSq < 0.01) {
          dx = ((i - j) % 2 === 0 ? 1 : -1) * 0.5;
          dy = ((i + j) % 2 === 0 ? 1 : -1) * 0.5;
          distSq = dx * dx + dy * dy;
        }
        const dist = Math.sqrt(distSq);
        const minGap = radii[i] + radii[j] + 34;
        let force = repulsion / (distSq + 64);
        if (dist < minGap) {
          force += (minGap - dist) * 0.24;
        }
        const ux = dx / dist;
        const uy = dy / dist;
        fx[i] += ux * force;
        fy[i] += uy * force;
        fx[j] -= ux * force;
        fy[j] -= uy * force;
      }
    }

    // 2. Hooke spring attraction along edges
    for (const e of validEdges) {
      const dx = posX[e.t] - posX[e.s];
      const dy = posY[e.t] - posY[e.s];
      const dist = Math.sqrt(dx * dx + dy * dy) || 0.001;
      const idealLen = e.hasRelation || e.kind === "wikilink" ? 96 : 126;
      const stiffness = e.hasRelation ? 0.044 : e.kind === "wikilink" ? 0.038 : 0.02;
      const pull = (dist - idealLen) * stiffness;
      const ux = dx / dist;
      const uy = dy / dist;
      fx[e.s] += ux * pull;
      fy[e.s] += uy * pull;
      fx[e.t] -= ux * pull;
      fy[e.t] -= uy * pull;
    }

    // 3. Centering + gentle space-sector cohesion
    for (let i = 0; i < count; i++) {
      const slug = ordered[i].space_slug;
      const ax = anchorX.get(slug) ?? cx;
      const ay = anchorY.get(slug) ?? cy;
      // Keep orphan nodes slightly further out from the busy center
      const isOrphan = ordered[i].degree === 0;
      const cg = isOrphan ? centerGravity * 0.65 : centerGravity;
      fx[i] += (cx - posX[i]) * cg + (ax - posX[i]) * spaceGravity;
      fy[i] += (cy - posY[i]) * cg + (ay - posY[i]) * spaceGravity;

      velX[i] = (velX[i] + fx[i] * cooling) * damping;
      velY[i] = (velY[i] + fy[i] * cooling) * damping;

      const speed = Math.hypot(velX[i], velY[i]);
      if (speed > maxStep) {
        velX[i] = (velX[i] / speed) * maxStep;
        velY[i] = (velY[i] / speed) * maxStep;
      }
      posX[i] += velX[i];
      posY[i] += velY[i];
    }
  }

  // Final overlap-resolution pass to ensure clean separation
  for (let pass = 0; pass < 8; pass++) {
    for (let i = 0; i < count; i++) {
      for (let j = i + 1; j < count; j++) {
        let dx = posX[i] - posX[j];
        let dy = posY[i] - posY[j];
        const dist = Math.hypot(dx, dy) || 0.001;
        const minSep = radii[i] + radii[j] + 22;
        if (dist < minSep) {
          const push = (minSep - dist) * 0.5;
          const ux = dx / dist;
          const uy = dy / dist;
          posX[i] += ux * push;
          posY[i] += uy * push;
          posX[j] -= ux * push;
          posY[j] -= uy * push;
        }
      }
    }
  }

  const positioned: PositionedNode[] = ordered.map((node, i) => ({
    ...node,
    x: Number.isFinite(posX[i]) ? Math.round(posX[i] * 100) / 100 : cx,
    y: Number.isFinite(posY[i]) ? Math.round(posY[i] * 100) / 100 : cy,
    radius: radii[i],
  }));

  return {
    nodes: positioned,
    bounds: computeGraphBounds(positioned),
  };
}

export function computeFitTransform(
  bounds: GraphBounds,
  viewportWidth: number,
  viewportHeight: number,
  padding = 42,
): { x: number; y: number; scale: number } {
  const vw = Math.max(120, viewportWidth);
  const vh = Math.max(120, viewportHeight);
  if (bounds.width <= 0 || bounds.height <= 0) {
    return { x: vw / 2, y: vh / 2, scale: 1 };
  }
  const usableW = Math.max(60, vw - padding * 2);
  const usableH = Math.max(60, vh - padding * 2);
  const rawScale = Math.min(usableW / bounds.width, usableH / bounds.height);
  const scale = Math.max(0.35, Math.min(1.5, rawScale));
  return {
    x: vw / 2 - bounds.centerX * scale,
    y: vh / 2 - bounds.centerY * scale,
    scale,
  };
}
