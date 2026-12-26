import { spaceLabel } from "../../i18n/format.ts";
import { tr } from "../../i18n/index.ts";
import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, BookOpen, CalendarDays, ChevronRight, Globe, Link2, List, Maximize, Minus, Orbit, Pencil, Plus, RotateCcw, Search, SlidersHorizontal, Waypoints, X } from "lucide-react";
import { graphCategories, graphCategory, RELATION_DEFAULT_LABELS, type WikiGraphData, type WikiGraphEdgeKind } from "../../lib/wiki/wiki-types";
import { filterGraph, neighborhood } from "../../lib/wiki/wiki-graph-engine";
import { matchesWiki } from "../../lib/wiki/wiki-index";
import { WikiDialog } from "./wiki-dialog";
import { WikiGraphCanvas } from "./wiki-graph-canvas";
import "./wiki-graph.css";

const kinds = (): [WikiGraphEdgeKind, string][] => [["wikilink", tr("显式双链")], ["relation", tr("语义关系")], ["semantic", tr("共现连线")]];

export default function WikiGlobalGraph({ data, space, focus, lastPage, mobile, selectSpace, openPage }: {
  data: WikiGraphData; space?: string; focus?: number; lastPage?: number; mobile: boolean;
  selectSpace: (space?: string) => void; openPage: (id: number, edit?: boolean) => void;
}) {
  const simplified = data.nodes.length > 1500 || data.edges.length > 4000;
  const [settings, setSettings] = useState<Partial<Record<WikiGraphEdgeKind, boolean>>>({});
  const [connected, setConnected] = useState(false);
  const [conflicts, setConflicts] = useState(false);
  const [relation, setRelation] = useState("");
  const [query, setQuery] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [selection, select] = useState<{ id?: number; focus?: number }>({ id: focus, focus });
  const [localRoot, setLocalRoot] = useState<number>();
  const [hops, setHops] = useState<1 | 2>(1);
  const filters = useRef<HTMLDetailsElement>(null);
  const [routeFocus, setRouteFocus] = useState(focus);
  if (routeFocus !== focus) {
    setRouteFocus(focus);
    setLocalRoot(undefined);
    select({ id: focus, focus });
  }
  const zoomLabel = useRef<HTMLSpanElement>(null);
  const controls = useRef<{ zoom: (factor: number) => void; fit: () => void; reset: () => void }>(null);
  const enabled = useMemo(() => new Set(kinds().filter(([kind]) => settings[kind] ?? (kind !== "semantic" || !simplified)).map(([kind]) => kind)),
    [settings, simplified]);
  const filtered = useMemo(() => filterGraph(data, { space, kinds: enabled, relation, connected, conflicts }),
    [data, space, enabled, relation, connected, conflicts]);
  const root = filtered.nodes.find(node => node.id === localRoot);
  const graph = useMemo(() => root ? neighborhood(filtered, root.id, hops) : filtered, [filtered, root, hops]);
  const results = useMemo(() => query.trim() ? graph.nodes.filter((node) => matchesWiki(node, query)) : graph.nodes,
    [graph.nodes, query]);
  const hits = useMemo(() => new Set(query.trim() ? results.map((node) => node.id) : []), [results, query]);
  const selected = graph.nodes.find((node) => node.id === selection.id);
  const byId = useMemo(() => new Map(graph.nodes.map((node) => [node.id, node])), [graph.nodes]);
  const localTarget = selected ?? byId.get(lastPage ?? -1) ?? graph.nodes.find(node => node.pinned) ?? graph.nodes[0];
  function showLocal() {
    if (!localTarget) return;
    setLocalRoot(localTarget.id);
    select({ id: localTarget.id });
  }
  const related = new Map<number, string>();
  if (selected) for (const edge of graph.edges) {
    const neighbor = edge.source === selected.id ? edge.target : edge.target === selected.id ? edge.source : null;
    if (neighbor !== null && !related.has(neighbor)) {
      const direction = edge.source === selected.id ? tr("引用了") : tr("被引用");
      related.set(neighbor, edge.relation_label || (edge.kind === "semantic" ? tr("共现") : direction));
    }
  }
  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || document.querySelector("dialog:modal")) return;
      if (filters.current?.open) filters.current.open = false;
      else if (browsing) setBrowsing(false);
      else select({});
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [browsing]);
  const tags = selected?.entities?.filter(tag => tag !== graphCategories[graphCategory(selected)]) ?? [];
  const preview = selected && <div className="wiki-preview-body">
    {!mobile && <>
      <div className="wiki-graph-preview-heading"><Waypoints />{tr("节点预览")}
        <button type="button" aria-label={tr("关闭预览")} onClick={() => select({})}><X /></button>
      </div>
      <div className="tide-scene wiki-preview-cover" aria-hidden="true" />
    </>}
    <div className="wiki-category"><i style={{ background: `var(--graph-${graphCategory(selected)})` }} />
      {graphCategories[graphCategory(selected)]}<span>{selected.space_name || selected.space_slug}</span>
    </div>
    {!mobile && <h2>{selected.title}</h2>}
    <p>{selected.summary || tr("暂无摘要")}</p>
    <div className="wiki-preview-meta">
      <CalendarDays />{selected.updated_at?.slice(0, 10)} {tr("更新")} <Link2 />{selected.degree} {tr("条关联")}
    </div>
    {(selected.as_of || !!tags.length) && <small>
      {[selected.as_of && tr("截至 {0}", selected.as_of), ...tags].filter(Boolean).join(" · ")}
    </small>}
    <div className="wiki-graph-neighbors">
      <div>{tr("相邻专页")}<button type="button" onClick={showLocal}><Orbit />{tr("局部图谱")}</button></div>
      {[...related].map(([id, label]) => <button type="button" key={id} onClick={() => select({ id, focus: id })}>
        <i style={{ background: `var(--graph-${graphCategory(byId.get(id))})` }} />
        {byId.get(id)?.title}<small>{label}</small><ChevronRight />
      </button>)}
    </div>
    <div className="wiki-preview-actions">
      <button type="button" aria-label={tr("打开专页 →")} className="primary" onClick={() => openPage(selected.id)}><BookOpen />{tr("打开专页")}<ArrowRight /></button>
      <button type="button" aria-label={tr("编辑专页")} title={tr("编辑专页")} onClick={() => openPage(selected.id, true)}><Pencil /></button>
    </div>
  </div>;
  return <section className="wiki-global" data-local={!!root}>
    <div className="wiki-graph-stage">
      <div className="wiki-canvas-wrap">
        <div className="wiki-graph-filters">
          <div className="wiki-mode" data-graph={!!root} role="group" aria-label={tr("图谱范围")}>
            <button type="button" aria-pressed={!root} onClick={() => setLocalRoot(undefined)}><Globe />{tr("全局")}</button>
            <button type="button" aria-pressed={!!root} disabled={!localTarget} onClick={showLocal}><Orbit />{tr("局部")}</button>
          </div>
          {root && <button type="button" className="wiki-hops" title={tr("切换一跳 / 两跳")} onClick={() => setHops(hops === 1 ? 2 : 1)}>{hops === 1 ? tr("一跳") : tr("两跳")}</button>}
          <div className="wiki-action-row">
            <form className="wiki-graph-search" onSubmit={(event) => {
              event.preventDefault();
              if (results[0]) { select({ id: results[0].id, focus: results[0].id }); setBrowsing(false); }
            }}>
              <Search aria-hidden="true" />
              <input type="search" aria-label={tr("查找图谱节点")} placeholder={tr("查找节点")} value={query}
                onFocus={() => setBrowsing(true)} onChange={(event) => { setQuery(event.target.value); setBrowsing(true); }} />
              <button type="button" aria-label={tr("节点列表")} title={tr("节点列表")} aria-expanded={browsing} onClick={event => {
                setBrowsing(!browsing);
                if (!browsing && mobile) event.currentTarget.form?.querySelector("input")?.focus();
                if (filters.current) filters.current.open = false;
              }}>{mobile && !browsing ? <Search /> : <List />}</button>
              {browsing && <div className="wiki-graph-results" aria-label={tr("节点搜索结果")}>
                {!results.length && <p>{tr("没有匹配节点。")}</p>}
                {results.slice(0, 40).map((node) => <button type="button" key={node.id} onClick={() => {
                  select({ id: node.id, focus: node.id });
                  setBrowsing(false);
                }}>{node.title} <small>{node.space_name}</small></button>)}
                {results.length > 40 && <small>{tr("显示前 40 个节点，可输入关键词缩小范围。")}</small>}
              </div>}
            </form>
            <details ref={filters} className="wiki-graph-settings" onToggle={event => { if (event.currentTarget.open) setBrowsing(false); }}>
              <summary><SlidersHorizontal size={15} />{tr("筛选")}</summary>
              <div>
                <div className="wiki-space-chips" aria-label={tr("图谱空间")}>
                  <button type="button" aria-pressed={!space} onClick={() => selectSpace()}>{tr("全部 ·")} {data.nodes.length}</button>
                  {data.spaces.map((item) => <button type="button" key={item.slug} aria-pressed={space === item.slug}
                    onClick={() => selectSpace(item.slug)}>{spaceLabel(item)} · {item.count}</button>)}
                </div>
                {kinds().map(([kind, label]) => <label key={kind}><input type="checkbox" checked={enabled.has(kind)}
                  onChange={(event) => setSettings({ ...settings, [kind]: event.target.checked })} />{label}</label>)}
                <label><input type="checkbox" checked={connected} onChange={(event) => setConnected(event.target.checked)} />{tr("隐藏孤立节点")}</label>
                <label><input type="checkbox" checked={conflicts} onChange={(event) => setConflicts(event.target.checked)} />{tr("仅看待核对")}</label>
                <label>{tr("关系类型")} <select value={relation} onChange={(event) => setRelation(event.target.value)}>
                  <option value="">{tr("全部")}</option>
                  {Object.entries(RELATION_DEFAULT_LABELS).map(([kind, label]) => <option key={kind} value={kind}>{label}</option>)}
                </select></label>
              </div>
            </details>
          </div>
          {simplified && !enabled.has("semantic") && <small>{tr("已隐藏弱共现连线，可在筛选中开启。")}</small>}
        </div>
        <WikiGraphCanvas root={root?.id ?? focus} nodes={graph.nodes} edges={graph.edges} selected={selected?.id} hits={hits}
          focus={selection.focus} onSelect={(id) => {
            if (filters.current) filters.current.open = false;
            setBrowsing(false);
            select({ id });
          }} controls={controls} zoomLabel={zoomLabel} />
        {!graph.nodes.length && <p className="wiki-graph-empty" role="status">{tr("当前筛选下没有节点。")}</p>}
        <div className="wiki-legend" aria-hidden="true">
          {Object.entries(graphCategories).map(([kind, label]) => <span key={kind}>
            <i style={{ background: `var(--graph-${kind})` }} />{label}
          </span>)}
          <small>{graph.nodes.length} {tr("个节点 ·")} {graph.edges.length} {tr("条连线")}</small>
        </div>
        <div className="wiki-graph-controls">
          <button type="button" aria-label={tr("缩小")} onClick={() => controls.current?.zoom(.8)}><Minus size={16} /></button>
          <span ref={zoomLabel} />
          <button type="button" aria-label={tr("放大")} onClick={() => controls.current?.zoom(1.25)}><Plus size={16} /></button>
          <button type="button" aria-label={tr("自适应居中")} onClick={() => controls.current?.fit()}><Maximize size={16} /></button>
          <button type="button" aria-label={tr("重置布局")} onClick={() => controls.current?.reset()}><RotateCcw size={16} /></button>
        </div>
        <p className="wiki-sr-only" role="status">{graph.nodes.length} {tr("个节点，")}{graph.edges.length} {tr("条连线。")}{selected?.title}</p>
      </div>
      {selected && (mobile
        ? <WikiDialog key={selected.id} modal={false} title={selected.title} variant="wiki-node-sheet wiki-graph-sheet"
          onDismiss={() => select({})}>{preview}</WikiDialog>
        : <aside className="wiki-graph-preview" aria-label={tr("图谱节点预览")}>{preview}</aside>)}
    </div>
  </section>;
}
