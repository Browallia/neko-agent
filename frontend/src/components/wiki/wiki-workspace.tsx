import { lazy, Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { BookOpen, ListTree, Menu, Network, Search, Waypoints } from "lucide-react";
import type { Space } from "../library";
import type { AppEvent } from "../../hooks/use-events";
import type { WikiGraphData, WikiGraphNode } from "../../lib/wiki/wiki-types";
import { matchesWiki, wikiIndex } from "../../lib/wiki/wiki-index";
import { parseWikiMarkdown } from "../../lib/wiki/wiki-markdown";
import { allowWikiNavigation, type WikiRoute } from "../../lib/wiki/wiki-route";
import { wikiRequest, type WikiApi, type WikiCatalogPage, type WikiDraft, type WikiIssue, type WikiPage } from "../../lib/wiki/wiki-types";
import { WikiCreateDialog } from "./wiki-create-dialog";
import { WikiDialog } from "./wiki-dialog";
import { WikiInspector } from "./wiki-inspector";
import { WikiBody, WikiNodeSummary, WikiReader } from "./wiki-reader";
import { WikiSidebar } from "./wiki-sidebar";
import { WikiSnapshotsDialog } from "./wiki-snapshots-dialog";
import "./wiki-workspace.css";

const WikiEditor = lazy(() => import("./wiki-editor"));
const WikiGlobalGraph = lazy(() => import("./wiki-global-graph"));
const emptyGraph: WikiGraphData = { nodes: [], edges: [], spaces: [], stats: { node_count: 0, edge_count: 0, orphan_count: 0 } };
const mobileQuery = "(width < 840px)";

type Props = {
  api: WikiApi;
  route: WikiRoute;
  spaces: Space[];
  navigate: (route: WikiRoute, replace?: boolean) => boolean;
  navigationGuard: React.RefObject<((hash: string) => boolean) | null>;
  subscribeEvents: (listener: (event: AppEvent) => void) => () => void;
  changed: () => void;
  notify: (message: string) => void;
  openConversation: (id: number) => void;
  openNavigation: () => void;
};

export default function WikiWorkspace({ api, route, spaces, navigate, navigationGuard, subscribeEvents,
  changed, notify, openConversation, openNavigation }: Props) {
  const [mobile, setMobile] = useState(() => matchMedia(mobileQuery).matches);
  const [directoryPanel, setDirectoryPanel] = useState(false);
  const [dialogBusy, setDialogBusy] = useState(false);
  const [directoryCollapsed, setDirectoryCollapsed] = useState(false);
  const [infoPanel, setInfoPanel] = useState(false);
  const [snapshots, setSnapshots] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [creating, setCreating] = useState<{ title: string; space: string }>();
  const [preview, setPreview] = useState<WikiGraphNode>();
  const [version, bump] = useState(0);
  const [catalog, setCatalog] = useState<WikiCatalogPage[]>();
  const [graph, setGraph] = useState<WikiGraphData>();
  const [issues, setIssues] = useState<WikiIssue[]>([]);
  const [libraryError, setLibraryError] = useState("");
  const [lintError, setLintError] = useState("");
  const [graphError, setGraphError] = useState("");
  const [operationError, setOperationError] = useState("");
  const [detail, setDetail] = useState<{ id: number; page?: WikiPage; error?: string }>();
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState("");
  const [result, setResult] = useState<{ key: string; rows?: WikiCatalogPage[]; error?: string }>();
  const [activeHeading, setActiveHeading] = useState("");
  const [saving, setSaving] = useState(false);
  const [lastPage, setLastPage] = useState(() => Number(localStorage.getItem("neko.wiki.last-page")));
  const dirty = useRef(false);
  const pending = useRef(false);
  function dialogPending(value: boolean) {
    pending.current = value;
    setDialogBusy(value);
  }
  const cache = useRef(new Map<number, { version: number; page: WikiPage }>());
  const reader = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const searchRequested = useRef(false);
  const index = useMemo(() => wikiIndex(graph?.nodes ?? []), [graph]);
  const editing = route.kind === "page" && Boolean(route.edit);
  const graphMode = route.kind === "graph";

  const pages = useMemo(() => {
    const all = new Map<number, WikiCatalogPage>(graph?.nodes.map((node) => [node.id, {
      ...node, conflict_note: node.has_conflict ? "待核对" : "",
    }]));
    for (const page of catalog ?? []) all.set(page.id, page);
    return [...all.values()];
  }, [catalog, graph]);
  const homePage = useRef<number | undefined>(undefined);
  if (route.kind !== "home") homePage.current = undefined;
  const defaultPage = pages.find((page) => page.id === homePage.current)
    ?? pages.find((page) => page.id === lastPage)
    ?? pages.reduce<WikiCatalogPage | undefined>((best, page) => {
      if (!best || Number(Boolean(page.pinned)) > Number(Boolean(best.pinned))
        || (Boolean(page.pinned) === Boolean(best.pinned) && page.updated_at > best.updated_at)) return page;
      return best;
    }, undefined);
  const pageId = route.kind === "page" ? route.id : route.kind === "home" && !mobile ? defaultPage?.id : undefined;
  const page = detail && detail.id === pageId ? detail.page : undefined;
  if (route.kind === "home" && pageId !== undefined) homePage.current = pageId;
  const pageError = detail && detail.id === pageId ? detail.error : undefined;
  const content = useMemo(() => parseWikiMarkdown(page?.conclusions ?? ""), [page?.conclusions]);
  const searchTerm = query.trim();
  const searchParams = new URLSearchParams({ q: searchTerm, ...(scope && { space: scope }) }).toString();
  const searchKey = `${version}/${searchParams}`;
  const searchResult = result?.key === searchKey ? result : undefined;
  const visiblePages = useMemo(() => {
    if (!searchTerm) return pages;
    const merged = new Map((searchResult?.rows ?? []).map((page) => [page.id, page]));
    for (const page of pages) if ((!scope || page.space_slug === scope) && matchesWiki(page, searchTerm) && !merged.has(page.id)) {
      merged.set(page.id, page);
    }
    return [...merged.values()];
  }, [pages, scope, searchTerm, searchResult]);

  useEffect(() => {
    const listener = matchMedia(mobileQuery);
    const update = () => setMobile(listener.matches);
    listener.addEventListener("change", update);
    return () => listener.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    let timer: number | undefined;
    const unsubscribe = subscribeEvents(({ type }) => {
      if (!["briefing", "wiki", "sync"].includes(type)) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => bump((value) => value + 1), 150);
    });
    return () => { unsubscribe(); window.clearTimeout(timer); };
  }, [subscribeEvents]);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    async function load<T>(path: string, apply: (data: T) => void, fail: (message: string) => void) {
      try {
        const data: T = await (await api(path, { signal })).json();
        if (!signal.aborted) apply(data);
      } catch (error) {
        if (!signal.aborted) fail((error as Error).message);
      }
    }
    void load<WikiCatalogPage[]>("wiki", (data) => { setCatalog(data); setLibraryError(""); }, setLibraryError);
    void load<WikiGraphData>("wiki/graph", (data) => { setGraph(data); setGraphError(""); }, setGraphError);
    void load<{ issues: WikiIssue[] }>("wiki/lint", (data) => { setIssues(data.issues); setLintError(""); }, setLintError);
    return () => controller.abort();
  }, [api, version]);

  useEffect(() => {
    if (pageId === undefined) return;
    const cached = cache.current.get(pageId);
    if (cached?.version === version) {
      cache.current.delete(pageId);
      cache.current.set(pageId, cached);
      setDetail({ id: pageId, page: cached.page });
      return;
    }
    const controller = new AbortController();
    api(`wiki/${pageId}`, { signal: controller.signal })
      .then((response) => response.json())
      .then((page: WikiPage) => {
        if (controller.signal.aborted) return;
        if (page.id !== pageId) throw new Error("专页不存在或已删除。");
        cache.current.delete(pageId);
        cache.current.set(pageId, { page, version });
        if (cache.current.size > 15) cache.current.delete(cache.current.keys().next().value!);
        setDetail({ id: pageId, page });
      })
      .catch((error: Error) => { if (!controller.signal.aborted) setDetail((previous) => ({ id: pageId,
          page: dirty.current && previous?.id === pageId ? previous.page : undefined, error: error.message })); });
    return () => controller.abort();
  }, [api, pageId, version]);

  useEffect(() => {
    if (!searchTerm) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const rows = await (await api(`wiki?${searchParams}`, { signal: controller.signal })).json();
        if (!controller.signal.aborted) setResult({ key: searchKey, rows });
      } catch (error) {
        if (!controller.signal.aborted) setResult({ key: searchKey, error: (error as Error).message });
      }
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [api, searchKey, searchParams, searchTerm]);

  useLayoutEffect(() => {
    const origin = location.hash;
    const guard = (hash: string) => allowWikiNavigation(hash, origin, dirty.current, pending.current, window.confirm.bind(window));
    navigationGuard.current = guard;
    const unload = (event: BeforeUnloadEvent) => {
      if (dirty.current || pending.current) { event.preventDefault(); event.returnValue = ""; }
    };
    window.addEventListener("beforeunload", unload);
    return () => {
      if (navigationGuard.current === guard) navigationGuard.current = null;
      window.removeEventListener("beforeunload", unload);
    };
  }, [navigationGuard, route]);

  useLayoutEffect(() => {
    dirty.current = false;
    setInfoPanel(false);
    setPreview(undefined);
    setOperationError("");
    reader.current?.scrollTo(0, 0);
  }, [pageId, editing, graphMode]);

  useEffect(() => {
    if (route.kind === "page" && page?.id === route.id) {
      localStorage.setItem("neko.wiki.last-page", String(route.id));
      setLastPage(route.id);
    }
  }, [page?.id, route]);

  useEffect(() => {
    const element = reader.current;
    if (!element || editing || !content.toc.length) return;
    const headings = content.toc.map((item) => document.getElementById(item.id)).filter((heading) => heading !== null);
    function locate() {
      const top = element!.getBoundingClientRect().top + 70;
      let active = headings[0];
      for (const heading of headings) {
        if (heading.getBoundingClientRect().top > top) break;
        active = heading;
      }
      setActiveHeading(active?.id ?? "");
    }
    const observer = new IntersectionObserver(locate, { root: element, rootMargin: "0px 0px -35% 0px" });
    headings.forEach((heading) => observer.observe(heading));
    element.addEventListener("scroll", locate, { passive: true });
    locate();
    return () => { observer.disconnect(); element.removeEventListener("scroll", locate); };
  }, [content, editing, page?.id]);

  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k"
        && !creating && !snapshots && !deleting && !preview) {
        event.preventDefault();
        focusSearch();
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [mobile, directoryCollapsed, creating, snapshots, deleting, preview]);
  useEffect(() => {
    if (!searchRequested.current || !search.current) return;
    searchRequested.current = false;
    search.current.focus();
  }, [directoryPanel, directoryCollapsed]);

  function focusSearch() {
    if (search.current) { search.current.focus(); return; }
    searchRequested.current = true;
    setDirectoryCollapsed(false);
    if (mobile) setDirectoryPanel(true);
  }
  function retainHomePage() {
    if (route.kind === "home" && page) navigate({ kind: "page", id: page.id }, true);
  }
  function openPage(id: number, edit = false) {
    if (route.kind === "home" && page?.id !== id) retainHomePage();
    if (navigate({ kind: "page", id, edit })) {
      setCreating(undefined);
      setDirectoryPanel(false);
      setInfoPanel(false);
      setPreview(undefined);
    }
  }
  function openGraph(focus?: number) {
    retainHomePage();
    if (navigate({ kind: "graph", focus })) {
      setDirectoryPanel(false);
      setInfoPanel(false);
    }
  }
  function openSourceConversation(id: number) {
    retainHomePage();
    setInfoPanel(false);
    openConversation(id);
  }
  function jump(id: string) {
    setInfoPanel(false);
    requestAnimationFrame(() => document.getElementById(id)?.scrollIntoView({
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
      block: "start",
    }));
  }
  function create(target = "") {
    const slash = target.indexOf("/");
    setCreating({ title: target.slice(slash + 1), space: slash > 0 ? target.slice(0, slash) : scope || page?.space_slug || "" });
    setDirectoryPanel(false);
  }
  function refresh() {
    bump((value) => value + 1);
    changed();
  }
  async function write(method: "PUT" | "DELETE", patch?: object, after?: () => void) {
    if (!page || pending.current) return;
    pending.current = true;
    setSaving(true);
    setOperationError("");
    try {
      const result = await wikiRequest<WikiPage>(api, `wiki/${page.id}`, method, patch);
      pending.current = false;
      if (method === "PUT") {
        dirty.current = false;
        setDetail({ id: page.id, page: result });
      } else {
        cache.current.delete(page.id);
        setDetail(undefined);
        setCatalog((current) => current?.filter((entry) => entry.id !== page.id));
        setGraph((current) => current && {
          ...current,
          nodes: current.nodes.filter((node) => node.id !== page.id),
          edges: current.edges.filter((edge) => edge.source !== page.id && edge.target !== page.id),
        });
        setLastPage(0);
        localStorage.removeItem("neko.wiki.last-page");
      }
      after?.();
      refresh();
    } catch (error) {
      setOperationError((error as Error).message);
    } finally {
      pending.current = false;
      setSaving(false);
    }
  }


  const sidebar = <WikiSidebar spaces={spaces} pages={visiblePages} index={index} current={pageId}
    issues={issues} query={query} setQuery={setQuery} scope={scope} setScope={setScope} searchRef={search}
    status={libraryError || lintError || (searchTerm && !searchResult ? "正在检索…" : searchResult?.error || (!visiblePages.length
      ? catalog ? "没有找到专页。" : "正在读取专页…" : ""))}
    create={() => create()} snapshots={() => { setDirectoryPanel(false); setSnapshots(true); }} openPage={openPage} />;
  const inspector = page && <WikiInspector page={page} nodes={index.byId} edges={(graph ?? emptyGraph).edges}
    toc={content.toc} active={activeHeading} jump={jump} openPage={openPage}
    openGraph={() => openGraph(page.id)} openConversation={openSourceConversation}
    issues={issues} />;
  const bodyProps = { index, openPage, previewNode: setPreview, create };

  return <div className="wiki-workspace">
    <div className="wiki-toolbar">
      {mobile && <button type="button" aria-label="打开主导航" onClick={openNavigation}><Menu size={18} /></button>}
      <button type="button" aria-label={directoryCollapsed || mobile ? "打开目录" : "折叠目录"} onClick={() =>
        mobile ? route.kind === "home" ? focusSearch() : setDirectoryPanel(true) : setDirectoryCollapsed(!directoryCollapsed)}><ListTree size={17} />目录</button>
      <div className="wiki-mode" role="group" aria-label="知识库模式">
        <button aria-pressed={!graphMode} onClick={() => {
          if (graphMode) lastPage ? openPage(lastPage) : navigate({ kind: "home" });
        }}><BookOpen size={15} />阅读</button>
        <button aria-pressed={graphMode} onClick={() => { if (!graphMode) openGraph(); }}><Network size={15} />图谱</button>
      </div>
      <button type="button" aria-label="搜索 Wiki 目录" title="搜索 Wiki（⌘/Ctrl+K）" onClick={focusSearch}><Search size={18} /></button>
      <span className="wiki-toolbar-title">{page?.title ?? "知识库"}</span>
      {page && !editing && <button className="wiki-inspect-toggle" onClick={() => setInfoPanel(true)}>
        <Waypoints size={17} />关联与大纲{page.backlinks?.length ? ` · ${page.backlinks.length}` : ""}
      </button>}
    </div>
    <div className={`wiki-columns${directoryCollapsed ? " is-directory-collapsed" : ""}${graphMode ? " is-graph" : ""}${page && !editing ? " has-inspector" : ""}`}>
      {!mobile && !directoryCollapsed && <aside className="wiki-sidebar" aria-label="知识库目录">{sidebar}</aside>}
      {graphMode ? <div className="wiki-global-slot">
        {graphError && <p role="alert">{graphError} <button onClick={() => bump((value) => value + 1)}>重试</button></p>}
        {graph ? <Suspense fallback={<p role="status">正在加载图谱…</p>}>
          <WikiGlobalGraph key={`${route.space ?? ""}/${route.focus ?? ""}`} data={graph} space={route.space} focus={route.focus} mobile={mobile}
            selectSpace={(space) => navigate({ kind: "graph", space })} openPage={openPage} />
        </Suspense> : !graphError && <p role="status">正在读取图谱…</p>}
      </div> : mobile && route.kind === "home" ? <div className="wiki-home-directory">{sidebar}</div> :
        <div className={`wiki-center${editing ? " is-editing" : ""}`} ref={reader}>
          {operationError && !deleting && <p className="wiki-error" role="alert">{operationError}</p>}
          {page ? editing ? <Suspense fallback={<p role="status">正在加载编辑器…</p>}>
            <WikiEditor key={page.id} page={page} index={index} saving={saving || dialogBusy}
              onDirty={(value) => { dirty.current = value; }}
              cancel={() => navigate({ kind: "page", id: page.id }, true)}
              save={(draft, baseline) => {
                const original = baseline;
                const patch = Object.fromEntries((Object.keys(draft) as (keyof WikiDraft)[])
                  .filter((key) => draft[key] !== original[key]).map((key) => [key, draft[key]]));
                if (!Object.keys(patch).length) {
                  dirty.current = false;
                  navigate({ kind: "page", id: page.id }, true);
                  return;
                }
                void write("PUT", patch, () => {
                  navigate({ kind: "page", id: page.id }, true);
                  notify("已保存 Wiki 专页");
                });
              }}
              preview={(draft) => <WikiReader page={{ ...page, ...draft, edit_lock: "manual_body" }} spaceName={page.space_slug}>
                <WikiBody content={parseWikiMarkdown(draft.conclusions, "wiki-preview")} {...bodyProps} />
              </WikiReader>} />
          </Suspense> : <>
            <div className="wiki-page-actions">
              <button onClick={() => openGraph(page.id)}>在图谱中定位 ↗</button>
              <button aria-pressed={Boolean(page.pinned)} disabled={saving} onClick={() => void write("PUT", { pinned: !page.pinned })}>{page.pinned ? "取消置顶" : "置顶"}</button>
              <button onClick={() => setSnapshots(true)}>快照历史</button>
              <button onClick={() => openPage(page.id, true)}>编辑</button>
              <button className="wiki-warn" onClick={() => { setOperationError(""); setDeleting(true); }}>删除</button>
            </div>
            <WikiReader page={page} spaceName={spaces.find((space) => space.slug === page.space_slug)?.name ?? page.space_slug}>
              {page.conclusions && <WikiBody content={content} {...bodyProps} />}
              {mobile && <div className="wiki-inline-inspector"><WikiInspector page={page} nodes={index.byId}
                edges={(graph ?? emptyGraph).edges} toc={content.toc} active={activeHeading} jump={jump} openPage={openPage}
                openGraph={() => openGraph(page.id)} openConversation={openSourceConversation} issues={issues} compact /></div>}
            </WikiReader>
          </> : <div className="wiki-placeholder">
            <BookOpen size={28} />
            <p role={pageError ? "alert" : "status"}>{pageError || (pageId ? "正在打开专页…" : catalog ? "从目录选择或新建专页。" : "正在打开知识库…")}</p>
            {pageError && <button onClick={() => navigate({ kind: "home" })}>返回目录</button>}
          </div>}
        </div>}
      {page && !editing && <aside className="wiki-inspector" aria-label="关联与大纲">{inspector}</aside>}
    </div>
    {mobile && page && !editing && <div className="wiki-bottom">
      <button onClick={() => setDirectoryPanel(true)}>目录</button>
      <button onClick={() => setInfoPanel(true)}>大纲与关联</button>
      <button onClick={() => openPage(page.id, true)}>编辑</button>
      <button onClick={() => setSnapshots(true)}>快照</button>
    </div>}
    {mobile && directoryPanel && route.kind !== "home" && <WikiDialog title="知识库目录" variant="wiki-directory-sheet" onDismiss={() => setDirectoryPanel(false)}>{sidebar}</WikiDialog>}
    {page && infoPanel && <WikiDialog title="关联与大纲" variant="wiki-inspector-sheet" onDismiss={() => setInfoPanel(false)}>{inspector}</WikiDialog>}
    {preview && <WikiDialog title={preview.title} variant="wiki-node-sheet" onDismiss={() => setPreview(undefined)}>
      <WikiNodeSummary node={preview} />
      <button className="primary" onClick={() => openPage(preview.id)}>打开专页 →</button>
    </WikiDialog>}
    {creating && <WikiCreateDialog api={api} spaces={spaces} pages={pages} initial={creating} onPending={dialogPending} onDismiss={() => setCreating(undefined)}
      onCreate={(created) => {
        setCreating(undefined);
        setDetail({ id: created.id, page: created });
        refresh();
        openPage(created.id);
        notify("Wiki 专页已写入");
      }} />}
    {snapshots && <WikiSnapshotsDialog api={api} onDismiss={() => setSnapshots(false)}
      onPending={dialogPending}
      allowRollback={() => !dirty.current || window.confirm("回滚成功后会丢弃当前未保存的 Wiki 修订。继续回滚？")}
      onRollback={(count) => {
        dirty.current = false;
        if (editing && route.kind === "page") navigate({ kind: "page", id: route.id }, true);
        cache.current.clear();
        setDetail(undefined);
        setGraph(undefined);
        setCatalog(undefined);
        setIssues([]);
        setSnapshots(false);
        refresh();
        notify(`知识库已回滚 · ${count} 篇专页`);
      }} />}
    {deleting && page && <WikiDialog title="删除专页" onDismiss={() => setDeleting(false)} busy={saving}>
      <p>删除「{page.title}」？原件仍保留。</p>
      {operationError && <p role="alert">{operationError}</p>}
      <div className="wiki-action-row">
        <button disabled={saving} onClick={() => setDeleting(false)}>取消</button>
        <button disabled={saving} className="wiki-danger" onClick={() => void write("DELETE", undefined, () => {
          setDeleting(false);
          navigate({ kind: "home" }, true);
          notify("Wiki 专页已删除");
        })}>确认删除</button>
      </div>
    </WikiDialog>}
  </div>;
}
