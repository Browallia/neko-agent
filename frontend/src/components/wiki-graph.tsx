import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type WheelEvent as ReactWheelEvent,
} from "react";
import {
  ArrowRight,
  ChevronRight,
  Focus,
  Minus,
  Plus,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import {
  computeFitTransform,
  computeGraphBounds,
  computeWikiGraphLayout,
  resolveRelationLabel,
  type PositionedNode,
  type WikiGraphData,
  type WikiGraphEdge,
  type WikiGraphNode,
} from "../lib/wiki-graph-layout";
import { resolveSpaceIcon } from "../lib/space-icons";
import "../styles/wiki-graph.css";

export type WikiGraphSpaceMeta = {
  slug: string;
  name: string;
  icon?: string | null;
};

type ViewTransform = { x: number; y: number; scale: number };

const DEFAULT_VIEW_W = 640;
const DEFAULT_VIEW_H = 440;
const MIN_SCALE = 0.3;
const MAX_SCALE = 2.6;

/** Map space slug/icon tone to Neko warm palette CSS variable. */
export function spaceNodeColor(
  slug: string,
  spaceMap: ReadonlyMap<string, WikiGraphSpaceMeta>,
): string {
  if (slug === "life") return "var(--domain-life)";
  if (slug === "daily") return "var(--domain-daily)";
  if (slug === "work") return "var(--domain-work)";
  if (slug === "stock") return "var(--domain-stock)";

  const meta = spaceMap.get(slug);
  if (meta?.icon) {
    const { tone } = resolveSpaceIcon({ slug, icon: meta.icon });
    if (tone === "tech") return "var(--dream-accent)";
    if (tone === "study") return "var(--domain-daily)";
    if (tone === "work") return "var(--domain-work)";
    if (tone === "finance") return "var(--domain-stock)";
    if (tone === "life") return "var(--domain-life)";
  }

  const palette = [
    "var(--accent-primary)",
    "var(--dream-accent)",
    "var(--domain-daily)",
    "var(--domain-work)",
    "var(--domain-life)",
    "var(--domain-stock)",
  ];
  let hash = 0;
  for (let i = 0; i < slug.length; i++) {
    hash = (hash * 31 + slug.charCodeAt(i)) >>> 0;
  }
  return palette[hash % palette.length];
}

function relationToneClass(relation: string | null | undefined): string {
  if (!relation) return "";
  if (relation === "conflicts") return "is-rel-conflicts";
  if (relation === "evolves") return "is-rel-evolves";
  if (relation === "depends_on") return "is-rel-depends";
  if (relation === "part_of") return "is-rel-part";
  return "is-rel-relates";
}

function relationMarkerId(relation: string | null | undefined, highlighted: boolean): string {
  const suffix = highlighted ? "-active" : "";
  if (relation === "conflicts") return `url(#wg-arrow-conflicts${suffix})`;
  if (relation === "evolves") return `url(#wg-arrow-evolves${suffix})`;
  if (relation === "depends_on") return `url(#wg-arrow-depends${suffix})`;
  if (relation === "part_of") return `url(#wg-arrow-part${suffix})`;
  return `url(#wg-arrow-relates${suffix})`;
}

type RelatedLink = {
  direction: "outgoing" | "incoming";
  node: WikiGraphNode;
  edge: WikiGraphEdge;
  label: string | null;
};

export function WikiGraph({
  data,
  loading = false,
  spaces = [],
  activeSpace,
  focusPageId,
  onFocusHandled,
  onSelectSpace,
  onOpenPage,
}: {
  data: WikiGraphData | null;
  loading?: boolean;
  spaces?: WikiGraphSpaceMeta[];
  activeSpace: string;
  focusPageId?: number;
  onFocusHandled?: () => void;
  onSelectSpace: (spaceSlug: string) => void;
  onOpenPage: (pageId: number) => void;
}) {
  const [searchText, setSearchText] = useState("");
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [hoveredId, setHoveredId] = useState<number | null>(null);
  const [dragOverrides, setDragOverrides] = useState<Record<number, { x: number; y: number }>>({});
  const [viewport, setViewport] = useState({ width: DEFAULT_VIEW_W, height: DEFAULT_VIEW_H });
  const [transform, setTransform] = useState<ViewTransform>({ x: 0, y: 0, scale: 1 });

  const stageRef = useRef<HTMLDivElement | null>(null);
  const focusOnLoad = useRef(focusPageId);
  const pointersRef = useRef<Map<number, { x: number; y: number }>>(new Map());
  const pinchStartRef = useRef<{
    dist: number;
    scale: number;
    midX: number;
    midY: number;
    tx: number;
    ty: number;
  } | null>(null);
  const interactionRef = useRef<
    | {
        mode: "pan";
        pointerId: number;
        startX: number;
        startY: number;
        origX: number;
        origY: number;
        moved: boolean;
      }
    | {
        mode: "node";
        pointerId: number;
        nodeId: number;
        startX: number;
        startY: number;
        origNodeX: number;
        origNodeY: number;
        moved: boolean;
      }
    | null
  >(null);

  const spaceMap = useMemo(() => {
    const map = new Map<string, WikiGraphSpaceMeta>();
    for (const s of spaces) map.set(s.slug, s);
    for (const s of data?.spaces ?? []) {
      if (!map.has(s.slug)) map.set(s.slug, { slug: s.slug, name: s.name });
    }
    return map;
  }, [spaces, data?.spaces]);

  // Measure canvas stage responsively
  useEffect(() => {
    const el = stageRef.current;
    if (!el) return;
    const syncSize = () => {
      const rect = el.getBoundingClientRect();
      if (rect.width > 40 && rect.height > 40) {
        setViewport({ width: Math.round(rect.width), height: Math.round(rect.height) });
      }
    };
    syncSize();
    if (typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(syncSize);
      observer.observe(el);
      return () => observer.disconnect();
    }
    return undefined;
  }, [Boolean(data?.nodes.length)]);

  // Client-side space filtering (works seamlessly whether API was filtered or full)
  const filteredNodes = useMemo(() => {
    const all = data?.nodes ?? [];
    if (!activeSpace) return all;
    return all.filter((n) => n.space_slug === activeSpace);
  }, [data?.nodes, activeSpace]);

  const filteredNodeIds = useMemo(
    () => new Set(filteredNodes.map((n) => n.id)),
    [filteredNodes],
  );

  const filteredEdges = useMemo(() => {
    const all = data?.edges ?? [];
    return all.filter((e) => filteredNodeIds.has(e.source) && filteredNodeIds.has(e.target));
  }, [data?.edges, filteredNodeIds]);

  // Recompute base deterministic force-directed layout when graph topology changes
  const baseLayout = useMemo(
    () =>
      computeWikiGraphLayout(filteredNodes, filteredEdges, {
        width: DEFAULT_VIEW_W,
        height: DEFAULT_VIEW_H,
      }),
    [filteredNodes, filteredEdges],
  );

  // Reset manual node drag offsets and invalid selection on topology/space change
  useEffect(() => {
    setDragOverrides({});
    setSelectedId((prev) => (prev !== null && filteredNodeIds.has(prev) ? prev : null));
    setHoveredId((prev) => (prev !== null && filteredNodeIds.has(prev) ? prev : null));
  }, [filteredNodeIds]);

  const nodes: PositionedNode[] = useMemo(
    () =>
      baseLayout.nodes.map((n) => {
        const offset = dragOverrides[n.id];
        return offset ? { ...n, x: offset.x, y: offset.y } : n;
      }),
    [baseLayout.nodes, dragOverrides],
  );

  const nodeById = useMemo(() => {
    const map = new Map<number, PositionedNode>();
    for (const n of nodes) map.set(n.id, n);
    return map;
  }, [nodes]);

  // Keep the selected neighborhood in view when the layout or viewport changes.
  useEffect(() => {
    if (!baseLayout.nodes.length) return;
    const targetId = focusPageId ?? focusOnLoad.current;
    if (targetId !== undefined && filteredNodeIds.has(targetId)) {
      focusOnLoad.current = targetId;
      setSelectedId(targetId);
      const nearby = new Set([targetId]);
      for (const edge of filteredEdges) {
        if (edge.source === targetId) nearby.add(edge.target);
        if (edge.target === targetId) nearby.add(edge.source);
      }
      const bounds = computeGraphBounds(baseLayout.nodes.filter((node) => nearby.has(node.id)));
      setTransform(computeFitTransform(bounds, viewport.width, viewport.height, 46));
    } else {
      focusOnLoad.current = undefined;
      setTransform(computeFitTransform(baseLayout.bounds, viewport.width, viewport.height, 46));
    }
  }, [baseLayout, filteredEdges, filteredNodeIds, viewport.width, viewport.height, focusPageId]);

  useEffect(() => {
    if (focusPageId !== undefined && filteredNodeIds.has(focusPageId)) onFocusHandled?.();
  }, [focusPageId, filteredNodeIds, onFocusHandled]);

  function fitToView() {
    focusOnLoad.current = undefined;
    const bounds = computeGraphBounds(nodes);
    setTransform(computeFitTransform(bounds, viewport.width, viewport.height, 46));
  }

  function zoomBy(factor: number) {
    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const cx = viewport.width / 2;
      const cy = viewport.height / 2;
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: cx - (cx - prev.x) * ratio,
        y: cy - (cy - prev.y) * ratio,
      };
    });
  }

  // Keyword highlight matching
  const normalizedQuery = searchText.trim().toLowerCase();
  const matchedIds = useMemo(() => {
    if (!normalizedQuery) return new Set<number>();
    const set = new Set<number>();
    for (const n of nodes) {
      if (
        n.title.toLowerCase().includes(normalizedQuery) ||
        n.summary.toLowerCase().includes(normalizedQuery) ||
        n.space_name.toLowerCase().includes(normalizedQuery)
      ) {
        set.add(n.id);
      }
    }
    return set;
  }, [nodes, normalizedQuery]);

  // Active focus node (selected takes priority, hover previews when nothing selected or overrides lightly)
  const focusId = hoveredId ?? selectedId;

  const adjacentNodeIds = useMemo(() => {
    const set = new Set<number>();
    if (focusId === null) return set;
    set.add(focusId);
    for (const e of filteredEdges) {
      if (e.source === focusId) set.add(e.target);
      else if (e.target === focusId) set.add(e.source);
    }
    return set;
  }, [focusId, filteredEdges]);

  // Determine which core nodes show labels by default
  const coreLabelIds = useMemo(() => {
    const set = new Set<number>();
    if (nodes.length <= 10) {
      for (const n of nodes) set.add(n.id);
      return set;
    }
    const sorted = [...nodes].sort((a, b) => b.degree - a.degree || a.id - b.id);
    const limit = Math.min(10, Math.max(4, Math.ceil(nodes.length * 0.35)));
    for (const n of sorted.slice(0, limit)) {
      if (n.degree > 0 || n.pinned) set.add(n.id);
    }
    return set;
  }, [nodes]);

  const selectedNode = selectedId !== null ? nodeById.get(selectedId) ?? null : null;

  const selectedRelations: RelatedLink[] = useMemo(() => {
    if (selectedId === null) return [];
    const list: RelatedLink[] = [];
    for (const e of filteredEdges) {
      if (e.source === selectedId) {
        const target = nodeById.get(e.target);
        if (target) {
          list.push({
            direction: "outgoing",
            node: target,
            edge: e,
            label: resolveRelationLabel(e),
          });
        }
      } else if (e.target === selectedId) {
        const source = nodeById.get(e.source);
        if (source) {
          list.push({
            direction: "incoming",
            node: source,
            edge: e,
            label: resolveRelationLabel(e),
          });
        }
      }
    }
    // Sort semantic relations first, then explicit wikilinks, then semantic co-occurrence
    const rank = (item: RelatedLink) =>
      item.label ? 0 : item.edge.kind === "wikilink" ? 1 : 2;
    list.sort((a, b) => rank(a) - rank(b) || b.node.degree - a.node.degree);
    return list;
  }, [selectedId, filteredEdges, nodeById]);

  const orphanCount = useMemo(
    () => filteredNodes.filter((n) => n.degree === 0).length,
    [filteredNodes],
  );

  // Pointer handlers for canvas pan, pinch-zoom, and node dragging
  function handleStagePointerDown(e: ReactPointerEvent<SVGSVGElement>) {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    pointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });

    if (pointersRef.current.size === 2) {
      const pts = [...pointersRef.current.values()];
      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y) || 1;
      const rect = stageRef.current?.getBoundingClientRect();
      const midX = (pts[0].x + pts[1].x) / 2 - (rect?.left ?? 0);
      const midY = (pts[0].y + pts[1].y) / 2 - (rect?.top ?? 0);
      pinchStartRef.current = {
        dist,
        scale: transform.scale,
        midX,
        midY,
        tx: transform.x,
        ty: transform.y,
      };
      interactionRef.current = null;
      return;
    }

    if (interactionRef.current) return;
    interactionRef.current = {
      mode: "pan",
      pointerId: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      origX: transform.x,
      origY: transform.y,
      moved: false,
    };
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // Ignore in test environments without full pointer capture support
    }
  }

  function handleNodePointerDown(e: ReactPointerEvent<SVGGElement>, node: PositionedNode) {
    e.stopPropagation();
    if (e.button !== 0 && e.pointerType === "mouse") return;
    pointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
    interactionRef.current = {
      mode: "node",
      pointerId: e.pointerId,
      nodeId: node.id,
      startX: e.clientX,
      startY: e.clientY,
      origNodeX: node.x,
      origNodeY: node.y,
      moved: false,
    };
  }

  function handleStagePointerMove(e: ReactPointerEvent<SVGSVGElement>) {
    if (pointersRef.current.has(e.pointerId)) {
      pointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
    }

    if (pointersRef.current.size === 2 && pinchStartRef.current) {
      const pts = [...pointersRef.current.values()];
      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y) || 1;
      const start = pinchStartRef.current;
      const nextScale = Math.max(
        MIN_SCALE,
        Math.min(MAX_SCALE, start.scale * (dist / start.dist)),
      );
      const ratio = nextScale / start.scale;
      setTransform({
        scale: nextScale,
        x: start.midX - (start.midX - start.tx) * ratio,
        y: start.midY - (start.midY - start.ty) * ratio,
      });
      return;
    }

    const active = interactionRef.current;
    if (!active || active.pointerId !== e.pointerId) return;
    const dx = e.clientX - active.startX;
    const dy = e.clientY - active.startY;
    if (Math.hypot(dx, dy) > 4) {
      active.moved = true;
    }
    if (active.mode === "pan") {
      setTransform((prev) => ({
        ...prev,
        x: active.origX + dx,
        y: active.origY + dy,
      }));
    } else if (active.mode === "node" && active.moved) {
      const scale = transform.scale || 1;
      setDragOverrides((prev) => ({
        ...prev,
        [active.nodeId]: {
          x: active.origNodeX + dx / scale,
          y: active.origNodeY + dy / scale,
        },
      }));
    }
  }

  function handleStagePointerUp(e: ReactPointerEvent<SVGSVGElement>) {
    pointersRef.current.delete(e.pointerId);
    if (pointersRef.current.size < 2) {
      pinchStartRef.current = null;
    }
    const active = interactionRef.current;
    if (!active || active.pointerId !== e.pointerId) return;
    interactionRef.current = null;

    if (!active.moved) {
      focusOnLoad.current = undefined;
      if (active.mode === "pan") {
        setSelectedId(null);
      } else if (active.mode === "node") {
        setSelectedId((prev) => (prev === active.nodeId ? null : active.nodeId));
      }
    }
  }

  function handleWheel(e: ReactWheelEvent<SVGSVGElement>) {
    e.preventDefault();
    const rect = stageRef.current?.getBoundingClientRect();
    const px = rect ? e.clientX - rect.left : viewport.width / 2;
    const py = rect ? e.clientY - rect.top : viewport.height / 2;
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: px - (px - prev.x) * ratio,
        y: py - (py - prev.y) * ratio,
      };
    });
  }

  function focusNodeById(nodeId: number) {
    focusOnLoad.current = undefined;
    setSelectedId(nodeId);
    const target = nodeById.get(nodeId);
    if (!target) return;
    setTransform((prev) => ({
      ...prev,
      x: viewport.width / 2 - target.x * prev.scale,
      y: viewport.height / 2 - target.y * prev.scale,
    }));
  }

  const allSpaces = data?.spaces ?? [];
  const totalCount = data?.stats.node_count ?? filteredNodes.length;
  const hasNodes = filteredNodes.length > 0;

  return (
    <div className="wiki-graph" data-testid="wiki-graph">
      <div className="wiki-graph-toolbar">
        <div className="wiki-graph-spaces" role="group" aria-label="图谱空间筛选">
          <button
            type="button"
            className="wiki-graph-chip"
            aria-pressed={!activeSpace}
            onClick={() => onSelectSpace("")}
          >
            全部
            <span className="wiki-graph-chip-count">{totalCount}</span>
          </button>
          {allSpaces.map((s) => (
            <button
              key={s.slug}
              type="button"
              className="wiki-graph-chip"
              aria-pressed={activeSpace === s.slug}
              onClick={() => onSelectSpace(activeSpace === s.slug ? "" : s.slug)}
            >
              <span
                className="wiki-graph-dot"
                style={{ background: spaceNodeColor(s.slug, spaceMap) }}
                aria-hidden="true"
              />
              {s.name}
              <span className="wiki-graph-chip-count">{s.count}</span>
            </button>
          ))}
        </div>

        <div className="wiki-graph-controls">
          <label className="wiki-graph-search">
            <Search aria-hidden="true" />
            <input
              type="search"
              aria-label="高亮搜索图谱节点"
              placeholder="高亮节点…"
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
            />
            {searchText && (
              <button
                type="button"
                className="wiki-graph-clear"
                aria-label="清除搜索"
                onClick={() => setSearchText("")}
              >
                <X aria-hidden="true" />
              </button>
            )}
          </label>

          <div className="wiki-graph-actions">
            <span className="wiki-graph-stats" data-testid="wiki-graph-stats">
              {filteredNodes.length} 节点 · {filteredEdges.length} 关联
              {orphanCount > 0 ? ` · ${orphanCount} 孤立` : ""}
            </span>
            <div className="wiki-graph-zoom-group" role="group" aria-label="画布缩放">
              <button
                type="button"
                aria-label="缩小"
                title="缩小"
                onClick={() => zoomBy(0.82)}
              >
                <Minus aria-hidden="true" />
              </button>
              <button
                type="button"
                aria-label="放大"
                title="放大"
                onClick={() => zoomBy(1.22)}
              >
                <Plus aria-hidden="true" />
              </button>
              <button
                type="button"
                aria-label="适配居中"
                title="重置视角并适配画布"
                onClick={fitToView}
              >
                <Focus aria-hidden="true" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <div className="wiki-graph-stage" ref={stageRef}>
        {loading && !data ? (
          <div className="wiki-graph-empty" role="status">
            <Sparkles aria-hidden="true" />
            <p>正在编织个人知识图谱…</p>
          </div>
        ) : !hasNodes ? (
          <div className="wiki-graph-empty" role="status">
            <Sparkles aria-hidden="true" />
            <b>{activeSpace ? "当前空间暂无 Wiki 节点" : "尚未沉淀 Wiki 知识节点"}</b>
            <p>
              {activeSpace
                ? "切换至「全部」空间，或在对话中将重要结论写入 Wiki。"
                : "在对话下方点击「写入 Wiki」，即可自动构建属于你的个人知识图谱。"}
            </p>
          </div>
        ) : (
          <svg
            className="wiki-graph-svg"
            width="100%"
            height="100%"
            viewBox={`0 0 ${viewport.width} ${viewport.height}`}
            role="img"
            aria-label={`个人知识图谱，共 ${filteredNodes.length} 个节点，${filteredEdges.length} 条关联`}
            onPointerDown={handleStagePointerDown}
            onPointerMove={handleStagePointerMove}
            onPointerUp={handleStagePointerUp}
            onPointerCancel={handleStagePointerUp}
            onWheel={handleWheel}
          >
            <defs>
              <pattern
                id="wg-dot-grid"
                width="24"
                height="24"
                patternUnits="userSpaceOnUse"
              >
                <circle className="wg-grid-dot" cx="12" cy="12" r="1" />
              </pattern>
              {(
                [
                  ["conflicts", "var(--status-danger)"],
                  ["evolves", "var(--accent-primary)"],
                  ["depends", "var(--domain-work)"],
                  ["part", "var(--domain-daily)"],
                  ["relates", "var(--dream-accent)"],
                ] as const
              ).map(([key, color]) => (
                <g key={key}>
                  <marker
                    id={`wg-arrow-${key}`}
                    viewBox="0 0 10 10"
                    refX="8.5"
                    refY="5"
                    markerWidth="5.5"
                    markerHeight="5.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill={color} opacity="0.78" />
                  </marker>
                  <marker
                    id={`wg-arrow-${key}-active`}
                    viewBox="0 0 10 10"
                    refX="8.5"
                    refY="5"
                    markerWidth="6.5"
                    markerHeight="6.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill={color} />
                  </marker>
                </g>
              ))}
            </defs>

            <rect
              className="wg-backdrop"
              x="0"
              y="0"
              width={viewport.width}
              height={viewport.height}
              fill="url(#wg-dot-grid)"
            />

            <g transform={`translate(${transform.x} ${transform.y}) scale(${transform.scale})`}>
              {/* Edges Layer */}
              <g className="wg-edges">
                {filteredEdges.map((edge) => {
                  const src = nodeById.get(edge.source);
                  const dst = nodeById.get(edge.target);
                  if (!src || !dst) return null;

                  const relLabel = resolveRelationLabel(edge);
                  const hasRelation = Boolean(edge.relation || relLabel);
                  const isFocusEdge =
                    focusId !== null && (edge.source === focusId || edge.target === focusId);
                  const isSelectedEdge =
                    selectedId !== null &&
                    (edge.source === selectedId || edge.target === selectedId);
                  const dimmed =
                    (focusId !== null && !isFocusEdge) ||
                    (normalizedQuery.length > 0 &&
                      !matchedIds.has(edge.source) &&
                      !matchedIds.has(edge.target) &&
                      !isFocusEdge);

                  // Shorten endpoint slightly so arrowheads touch target perimeter cleanly
                  const dx = dst.x - src.x;
                  const dy = dst.y - src.y;
                  const len = Math.hypot(dx, dy) || 1;
                  const startPad = src.radius + 2;
                  const endPad = dst.radius + (hasRelation ? 5 : 2);
                  const x1 = src.x + (dx / len) * Math.min(startPad, len * 0.4);
                  const y1 = src.y + (dy / len) * Math.min(startPad, len * 0.4);
                  const x2 = dst.x - (dx / len) * Math.min(endPad, len * 0.4);
                  const y2 = dst.y - (dy / len) * Math.min(endPad, len * 0.4);
                  const midX = (x1 + x2) / 2;
                  const midY = (y1 + y2) / 2;

                  const cls = [
                    "wg-edge",
                    `is-${edge.kind}`,
                    hasRelation ? "has-relation" : "",
                    relationToneClass(edge.relation),
                    isFocusEdge ? "is-highlighted" : "",
                    dimmed ? "is-dimmed" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");

                  const showEdgeLabel = Boolean(relLabel && (isSelectedEdge || isFocusEdge));

                  return (
                    <g
                      key={`${edge.source}-${edge.target}-${edge.kind}`}
                      className={cls}
                      data-edge-kind={edge.kind}
                      data-relation={edge.relation ?? ""}
                    >
                      <line
                        x1={x1}
                        y1={y1}
                        x2={x2}
                        y2={y2}
                        markerEnd={
                          hasRelation
                            ? relationMarkerId(edge.relation, isFocusEdge)
                            : undefined
                        }
                      />
                      {showEdgeLabel && relLabel && (
                        <g
                          className={`wg-edge-label ${relationToneClass(edge.relation)}`}
                          transform={`translate(${midX} ${midY})`}
                        >
                          <rect
                            x={-(relLabel.length * 5.6 + 8)}
                            y={-9.5}
                            width={relLabel.length * 11.2 + 16}
                            height={19}
                            rx={9.5}
                          />
                          <text textAnchor="middle" dominantBaseline="central">
                            {relLabel}
                          </text>
                        </g>
                      )}
                    </g>
                  );
                })}
              </g>

              {/* Nodes Layer */}
              <g className="wg-nodes">
                {nodes.map((node) => {
                  const color = spaceNodeColor(node.space_slug, spaceMap);
                  const isSelected = selectedId === node.id;
                  const isHovered = hoveredId === node.id;
                  const isNeighbor = focusId !== null && adjacentNodeIds.has(node.id);
                  const isSearchHit = normalizedQuery.length > 0 && matchedIds.has(node.id);
                  const dimmed =
                    (focusId !== null && !isNeighbor) ||
                    (normalizedQuery.length > 0 && !isSearchHit && !isNeighbor);
                  const showLabel =
                    isSelected ||
                    isHovered ||
                    isSearchHit ||
                    (focusId !== null && isNeighbor) ||
                    coreLabelIds.has(node.id) ||
                    transform.scale >= 1.12;

                  const cls = [
                    "wg-node",
                    node.degree === 0 ? "is-orphan" : "",
                    node.has_conflict ? "has-conflict" : "",
                    isSelected ? "is-selected" : "",
                    isHovered ? "is-hovered" : "",
                    isNeighbor && focusId !== null ? "is-neighbor" : "",
                    isSearchHit ? "is-search-hit" : "",
                    dimmed ? "is-dimmed" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");

                  const labelText =
                    node.title.length > 16 ? `${node.title.slice(0, 15)}…` : node.title;

                  return (
                    <g
                      key={node.id}
                      className={cls}
                      data-node-id={node.id}
                      data-space={node.space_slug}
                      transform={`translate(${node.x} ${node.y})`}
                      role="button"
                      tabIndex={0}
                      aria-label={`${node.title}，${node.space_name}，${node.degree} 条关联`}
                      onPointerDown={(e) => handleNodePointerDown(e, node)}
                      onPointerEnter={() => setHoveredId(node.id)}
                      onPointerLeave={() =>
                        setHoveredId((prev) => (prev === node.id ? null : prev))
                      }
                      onClick={(e) => {
                        e.stopPropagation();
                        // Fallback click handler for keyboard / synthetic test clicks
                        if (!interactionRef.current) {
                          focusOnLoad.current = undefined;
                          setSelectedId((prev) => (prev === node.id ? null : node.id));
                        }
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          focusOnLoad.current = undefined;
                          setSelectedId((prev) => (prev === node.id ? null : node.id));
                        }
                      }}
                    >
                      {(isSelected || isSearchHit) && (
                        <circle
                          className="wg-node-halo"
                          r={node.radius + 6}
                          stroke={color}
                        />
                      )}
                      <circle
                        className="wg-node-circle"
                        r={node.radius}
                        fill={color}
                      />
                      {node.has_conflict && (
                        <circle
                          className="wg-node-conflict-dot"
                          cx={node.radius * 0.72}
                          cy={-node.radius * 0.72}
                          r={3.4}
                        />
                      )}
                      {showLabel && (
                        <text
                          className="wg-node-label"
                          y={node.radius + 14}
                          textAnchor="middle"
                        >
                          {labelText}
                        </text>
                      )}
                    </g>
                  );
                })}
              </g>
            </g>
          </svg>
        )}

        {/* Lightweight legend pill */}
        {hasNodes && !selectedNode && (
          <div className="wiki-graph-legend" aria-hidden="true">
            <span><i className="legend-line is-wikilink" />双链</span>
            <span><i className="legend-line is-relation" />语义关系</span>
            <span><i className="legend-line is-semantic" />共现</span>
          </div>
        )}

        {/* Floating bottom preview card on node selection */}
        {selectedNode && (
          <div className="wiki-graph-preview" role="region" aria-label="节点预览">
            <div className="wiki-graph-preview-head">
              <span
                className="wiki-graph-preview-space"
                style={{
                  color: spaceNodeColor(selectedNode.space_slug, spaceMap),
                }}
              >
                <span
                  className="wiki-graph-dot"
                  style={{
                    background: spaceNodeColor(selectedNode.space_slug, spaceMap),
                  }}
                  aria-hidden="true"
                />
                {selectedNode.space_name}
              </span>
              <span className="wiki-graph-preview-meta">
                {selectedNode.degree} 条关联
                {selectedNode.has_conflict ? " · 待核对" : ""}
              </span>
              <button
                type="button"
                className="wiki-graph-preview-close"
                aria-label="收起预览"
                onClick={() => {
                  focusOnLoad.current = undefined;
                  setSelectedId(null);
                }}
              >
                <X aria-hidden="true" />
              </button>
            </div>

            <div className="wiki-graph-preview-body">
              <b className="wiki-graph-preview-title">{selectedNode.title}</b>
              {selectedNode.as_of && <small>截至 {selectedNode.as_of}</small>}
              {!!selectedNode.entities?.length && (
                <div className="wiki-graph-preview-link-list" aria-label="实体">
                  {Array.from(new Set(selectedNode.entities)).map((entity) => <span className="pill" key={entity}>{entity}</span>)}
                </div>
              )}
              <p className="wiki-graph-preview-summary">
                {selectedNode.summary || "暂无摘要，点击打开专页查看完整内容。"}
              </p>
            </div>

            {selectedRelations.length > 0 && (
              <div className="wiki-graph-preview-links">
                <span className="wiki-graph-preview-links-title">关联脉络</span>
                <div className="wiki-graph-preview-link-list">
                  {selectedRelations.slice(0, 6).map((item) => (
                    <button
                      key={`${item.direction}-${item.node.id}-${item.edge.kind}`}
                      type="button"
                      className={`wiki-graph-rel-chip ${relationToneClass(item.edge.relation)}`}
                      onClick={() => focusNodeById(item.node.id)}
                    >
                      <span className="wiki-graph-rel-dir" aria-hidden="true">
                        {item.direction === "outgoing" ? (
                          <ArrowRight />
                        ) : (
                          "←"
                        )}
                      </span>
                      {item.label && (
                        <span className="wiki-graph-rel-tag">{item.label}</span>
                      )}
                      <span className="wiki-graph-rel-target">{item.node.title}</span>
                    </button>
                  ))}
                </div>
              </div>
            )}

            <div className="wiki-graph-preview-foot">
              <button
                type="button"
                className="wiki-graph-open-btn"
                onClick={() => onOpenPage(selectedNode.id)}
              >
                打开专页
                <ChevronRight aria-hidden="true" />
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
