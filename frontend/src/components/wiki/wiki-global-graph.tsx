import { useEffect, useMemo, useRef, useState } from "react";
import { Maximize, Minus, Network, Plus, RotateCcw, SlidersHorizontal, X } from "lucide-react";
import { graphCategories, graphCategory, RELATION_DEFAULT_LABELS, type WikiGraphData, type WikiGraphEdgeKind } from "../../lib/wiki/wiki-types";
import { filterGraph } from "../../lib/wiki/wiki-graph-engine";
import { matchesWiki } from "../../lib/wiki/wiki-index";
import { WikiDialog } from "./wiki-dialog";
import { WikiGraphCanvas } from "./wiki-graph-canvas";
import { WikiNodeSummary } from "./wiki-reader";

const kinds: [WikiGraphEdgeKind, string][] = [["wikilink", "显式双链"], ["relation", "语义关系"], ["semantic", "共现连线"]];

export default function WikiGlobalGraph({ data, space, focus, mobile, selectSpace, openPage }: {
  data: WikiGraphData; space?: string; focus?: number; mobile: boolean;
  selectSpace: (space?: string) => void; openPage: (id: number) => void;
}) {
  const simplified = data.nodes.length > 1500 || data.edges.length > 4000;
  const [settings, setSettings] = useState<Partial<Record<WikiGraphEdgeKind, boolean>>>({});
  const [connected, setConnected] = useState(false);
  const [conflicts, setConflicts] = useState(false);
  const [relation, setRelation] = useState("");
  const [query, setQuery] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [selection, select] = useState<{ id?: number; focus?: number }>({ id: focus, focus });
  const [routeFocus, setRouteFocus] = useState(focus);
  if (routeFocus !== focus) {
    setRouteFocus(focus);
    select({ id: focus, focus });
  }
  const zoomLabel = useRef<HTMLSpanElement>(null);
  const controls = useRef<{ zoom: (factor: number) => void; fit: () => void; reset: () => void }>(null);
  const enabled = useMemo(() => new Set(kinds.filter(([kind]) => settings[kind] ?? (kind !== "semantic" || !simplified)).map(([kind]) => kind)),
    [settings, simplified]);
  const graph = useMemo(() => filterGraph(data, { space, kinds: enabled, relation, connected, conflicts }),
    [data, space, enabled, relation, connected, conflicts]);
  const results = useMemo(() => query.trim() ? graph.nodes.filter((node) => matchesWiki(node, query)) : graph.nodes,
    [graph.nodes, query]);
  const hits = useMemo(() => new Set(query.trim() ? results.map((node) => node.id) : []), [results, query]);
  const selected = graph.nodes.find((node) => node.id === selection.id);
  const byId = useMemo(() => new Map(graph.nodes.map((node) => [node.id, node])), [graph.nodes]);
  const related = new Map<number, string>();
  if (selected) for (const edge of graph.edges) {
    const neighbor = edge.source === selected.id ? edge.target : edge.target === selected.id ? edge.source : null;
    if (neighbor !== null && !related.has(neighbor)) related.set(neighbor, edge.relation_label ?? "");
    if (related.size === 6) break;
  }
  useEffect(() => {
    if (!selected && !browsing) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || document.querySelector("dialog:modal")) return;
      if (browsing) setBrowsing(false);
      else select({});
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [selected, browsing]);
  const preview = selected && <>
    {!mobile && <>
      <div className="wiki-graph-preview-heading"><Network size={15} />节点预览
        <button aria-label="关闭预览" onClick={() => select({})}><X size={16} /></button>
      </div>
      <div className="tide-scene wiki-preview-cover" aria-hidden="true" />
      <h2>{selected.title}</h2>
    </>}
    <span className="wiki-category"><i style={{ background: `var(--graph-${graphCategory(selected)})` }} />
      {graphCategories[graphCategory(selected)]}</span>
    <WikiNodeSummary node={selected} />
    {!!related.size && <div className="wiki-graph-neighbors">
      {[...related].map(([id, label]) => <button key={id} onClick={() => select({ id, focus: id })}>
        <i style={{ background: `var(--graph-${graphCategory(byId.get(id))})` }} />
        {byId.get(id)?.title}{label && <small>{label}</small>}
      </button>)}
    </div>}
    <button className="primary" onClick={() => openPage(selected.id)}>打开专页 →</button>
  </>;
  return <section className="wiki-global">
    <div className="wiki-graph-filters">
      <div className="wiki-space-chips" aria-label="图谱空间">
        <button aria-pressed={!space} onClick={() => selectSpace()}>全部 · {data.nodes.length}</button>
        {data.spaces.map((item) => <button key={item.slug} aria-pressed={space === item.slug}
          onClick={() => selectSpace(item.slug)}>{item.name} · {item.count}</button>)}
      </div>
      <div className="wiki-action-row">
        <form className="wiki-graph-search" onSubmit={(event) => {
          event.preventDefault();
          if (results[0]) { select({ id: results[0].id, focus: results[0].id }); setBrowsing(false); }
        }}>
          <input type="search" aria-label="查找图谱节点" placeholder="查找图谱节点" value={query}
            onChange={(event) => { setQuery(event.target.value); setBrowsing(true); }} />
          <button type="button" aria-expanded={browsing} onClick={() => setBrowsing(!browsing)}>节点列表</button>
          {browsing && <div className="wiki-graph-results" aria-label="节点搜索结果">
            {!results.length && <p>没有匹配节点。</p>}
            {results.slice(0, 40).map((node) => <button type="button" key={node.id} onClick={() => {
              select({ id: node.id, focus: node.id });
              setBrowsing(false);
            }}>{node.title} <small>{node.space_name}</small></button>)}
            {results.length > 40 && <small>显示前 40 个节点，可输入关键词缩小范围。</small>}
          </div>}
        </form>
        <details className="wiki-graph-settings">
          <summary><SlidersHorizontal size={15} />筛选</summary>
          <div>
            {kinds.map(([kind, label]) => <label key={kind}><input type="checkbox" checked={enabled.has(kind)}
              onChange={(event) => setSettings({ ...settings, [kind]: event.target.checked })} />{label}</label>)}
            <label><input type="checkbox" checked={connected} onChange={(event) => setConnected(event.target.checked)} />隐藏孤立节点</label>
            <label><input type="checkbox" checked={conflicts} onChange={(event) => setConflicts(event.target.checked)} />仅看待核对</label>
            <label>关系类型 <select value={relation} onChange={(event) => setRelation(event.target.value)}>
              <option value="">全部</option>
              {Object.entries(RELATION_DEFAULT_LABELS).map(([kind, label]) => <option key={kind} value={kind}>{label}</option>)}
            </select></label>
          </div>
        </details>
      </div>
      {simplified && !enabled.has("semantic") && <small>已隐藏弱共现连线，可在筛选中开启。</small>}
    </div>
    <div className="wiki-graph-stage">
      <div className="wiki-canvas-wrap">
        <WikiGraphCanvas nodes={graph.nodes} edges={graph.edges} selected={selected?.id} hits={hits}
          focus={selection.focus} onSelect={(id) => { setBrowsing(false); select({ id }); }} controls={controls} zoomLabel={zoomLabel} />
        {!graph.nodes.length && <p className="wiki-graph-empty" role="status">当前筛选下没有节点。</p>}
        <div className="wiki-legend" aria-hidden="true">
          {Object.entries(graphCategories).map(([kind, label]) => <span key={kind}>
            <i style={{ background: `var(--graph-${kind})` }} />{label}
          </span>)}
          <small>{graph.nodes.length} 个节点 · {graph.edges.length} 条连线</small>
        </div>
        <div className="wiki-graph-controls">
          <button aria-label="缩小" onClick={() => controls.current?.zoom(.8)}><Minus size={16} /></button>
          <span ref={zoomLabel} />
          <button aria-label="放大" onClick={() => controls.current?.zoom(1.25)}><Plus size={16} /></button>
          <button aria-label="自适应居中" onClick={() => controls.current?.fit()}><Maximize size={16} /></button>
          <button aria-label="重置布局" onClick={() => controls.current?.reset()}><RotateCcw size={16} /></button>
        </div>
        <p className="wiki-sr-only" role="status">{graph.nodes.length} 个节点，{graph.edges.length} 条连线。{selected?.title}</p>
      </div>
      {selected && (mobile
        ? <WikiDialog key={selected.id} modal={false} title={selected.title} variant="wiki-node-sheet wiki-graph-sheet"
          onDismiss={() => select({})}>{preview}</WikiDialog>
        : <aside className="wiki-graph-preview" aria-label="图谱节点预览">{preview}</aside>)}
    </div>
  </section>;
}
