import { tr } from "../../i18n/index.ts";
import { useMemo, useState } from "react";
import { Maximize2 } from "lucide-react";
import { graphCategory, type WikiGraphEdge, type WikiLocalNode } from "../../lib/wiki/wiki-types";
import { localGraph } from "../../lib/wiki/wiki-local-graph";

export function WikiLocalGraph({ id, nodes, edges, openPage, openGraph }: {
  id: number; nodes: ReadonlyMap<number, WikiLocalNode>; edges: WikiGraphEdge[];
  openPage: (id: number) => void; openGraph: () => void;
}) {
  const [hops, setHops] = useState(1);
  const layout = useMemo(() => localGraph(nodes, edges, id, hops), [nodes, edges, id, hops]);
  const [hover, setHover] = useState<number>();
  const [focus, setFocus] = useState<number>();
  const target = hover ?? focus;
  const adjacent = new Set([target]);
  for (const { source, target: end } of layout.edges) {
    if (source === target) adjacent.add(end);
    if (end === target) adjacent.add(source);
  }
  return <>
    <svg className="wiki-local-svg" viewBox="0 0 260 150" role="group" aria-label={hops === 1 ? tr("当前专页的一跳关系图") : tr("当前专页的两跳关系图")}>
      {layout.edges.map((edge, i) => {
        const a = layout.positions.get(edge.source)!;
        const b = layout.positions.get(edge.target)!;
        const neighbor = edge.target === id ? edge.source : edge.target;
        return <path key={i} stroke={`var(--graph-${graphCategory(nodes.get(neighbor))})`}
          d={`M${a.x} ${a.y} Q${(a.x + b.x) / 2 + 4} ${(a.y + b.y) / 2 - 5} ${b.x} ${b.y}`} className={`is-${edge.kind}`}
          data-active={target === undefined ? undefined : edge.source === target || edge.target === target} />;
      })}
      {[...layout.positions.values()].map((point) => {
        const title = nodes.get(point.id)?.title ?? tr("当前专页");
        const active = point.id === id;
        const label = title.length > 9 ? title.slice(0, 9) + "…" : title;
        return <g key={point.id} role={active ? undefined : "button"} tabIndex={active ? undefined : 0}
          aria-label={active ? undefined : title} className={active ? "is-current" : ""}
          style={{ color: `var(--graph-${graphCategory(nodes.get(point.id))})` }}
          data-active={target === undefined ? undefined : adjacent.has(point.id)}
          onPointerEnter={() => setHover(point.id)} onPointerLeave={() => setHover(undefined)}
          onFocus={() => setFocus(point.id)} onBlur={() => setFocus(undefined)}
          onClick={() => { if (!active) openPage(point.id); }}
          onKeyDown={(event) => {
            if (!active && (event.key === "Enter" || event.key === " ")) {
              event.preventDefault();
              openPage(point.id);
            }
          }}>
          <title>{title}</title>
          {active && <circle className="wiki-node-ring" cx={point.x} cy={point.y} r={18} />}
          <circle cx={point.x} cy={point.y} r={active ? 10 : 6} />
          {(target === point.id) && <text x={Math.max(56, Math.min(204, point.x))} y={point.y > 118 ? point.y - 14 : point.y + 20}>{label}</text>}
        </g>;
      })}
    </svg>
    <div className="wiki-action-row wiki-inspector-action">
      <button type="button" aria-label={hops === 1 ? tr("显示两跳") : tr("显示一跳")} onClick={() => setHops(hops === 1 ? 2 : 1)}>{hops === 1 ? tr("一跳") : tr("两跳")}</button>
      <button type="button" aria-label={tr("展开全局图谱")} title={tr("展开全局图谱")} onClick={openGraph}><Maximize2 /></button>
    </div>
  </>;
}
