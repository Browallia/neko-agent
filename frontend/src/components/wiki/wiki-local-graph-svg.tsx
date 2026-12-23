import { useMemo, useState } from "react";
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
    <svg className="wiki-local-svg" viewBox="0 0 260 150" role="group" aria-label={hops === 1 ? "当前专页的一跳关系图" : "当前专页的两跳关系图"}>
      {layout.edges.map((edge, i) => {
        const a = layout.positions.get(edge.source)!;
        const b = layout.positions.get(edge.target)!;
        return <line key={i} className={`is-${edge.kind}`}
          data-active={target === undefined ? undefined : edge.source === target || edge.target === target} x1={a.x} y1={a.y} x2={b.x} y2={b.y} />;
      })}
      {[...layout.positions.values()].map((point) => {
        const title = nodes.get(point.id)?.title ?? "当前专页";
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
          {active && <circle className="wiki-node-ring" cx={point.x} cy={point.y} r={14} />}
          <circle cx={point.x} cy={point.y} r={active ? 9 : 5} />
          {(active || layout.positions.size <= 9 || target === point.id) && <text x={point.x} y={point.y + 18}>{label}</text>}
        </g>;
      })}
    </svg>
    <div className="wiki-action-row wiki-inspector-action">
      <button onClick={() => setHops(hops === 1 ? 2 : 1)}>{hops === 1 ? "显示两跳" : "显示一跳"}</button>
      <button onClick={openGraph}>展开全局图谱 ↗</button>
    </div>
  </>;
}
