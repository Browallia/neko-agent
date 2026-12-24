import { lazy, Suspense, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { BookOpen, ChevronDown, ChevronRight, Ellipsis, Folder, History, ListTree, Menu, Moon, PanelLeft, PanelRight, Pencil, Pin, Search, Sun, Trash2, Waypoints } from "lucide-react";
import type { Space } from "../library";
import type { AppEvent } from "../../hooks/use-events";
import { resolveThemeAsset, subscribeThemeAssets, themeAssetRevision } from "../../lib/theme-assets.ts";
import type { WikiGraphData, WikiGraphNode } from "../../lib/wiki/wiki-types";
import { matchesWiki, wikiIndex } from "../../lib/wiki/wiki-index";
import { parseWikiMarkdown } from "../../lib/wiki/wiki-markdown";
import { allowWikiNavigation, wikiHash, type WikiRoute } from "../../lib/wiki/wiki-route";
import { readDraft, wikiRequest, type WikiApi, type WikiCatalogPage, type WikiDraft, type WikiIssue, type WikiPage } from "../../lib/wiki/wiki-types";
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
const lastPageKey = "neko.wiki.last-page";

function readLastPage() {
  try {
    const id = Number(localStorage.getItem(lastPageKey));
    if (Number.isSafeInteger(id) && id > 0) return id;
  } catch { /* Storage may be unavailable. */ }
}

function rememberPage(id?: number) {
  try {
    if (id === undefined) localStorage.removeItem(lastPageKey);
    else localStorage.setItem(lastPageKey, String(id));
  } catch { /* Storage may be unavailable. */ }
}

type Props = {
  api: WikiApi;
  route: WikiRoute;
  spaces: Space[];
  navigate: (route: WikiRoute, replace?: boolean) => boolean;
  navigationGuard: React.RefObject<((hash: string) => boolean) | null>;
  subscribeEvents: (listener: (event: AppEvent) => void) => () => void;
  changed: () => void;
  notify: (message: string) => void;
  returnToMain: () => void;
  openConversation: (id: number) => void;
  openNavigation: () => void;
  toggleTheme: () => void;
};

export default function WikiWorkspace({ api, route, spaces, navigate, navigationGuard, subscribeEvents,
  changed, notify, returnToMain, openConversation, openNavigation, toggleTheme }: Props) {
  useSyncExternalStore(subscribeThemeAssets, themeAssetRevision);
  const [mobile, setMobile] = useState(() => matchMedia(mobileQuery).matches);
  const [directoryPanel, setDirectoryPanel] = useState(false);
  const [dialogBusy, setDialogBusy] = useState(false);
  const [directoryCollapsed, setDirectoryCollapsed] = useState(false);
  const [graphDirectory, setGraphDirectory] = useState(false);
  const [inspectorCollapsed, setInspectorCollapsed] = useState(false);
  const [infoPanel, setInfoPanel] = useState(false);
  const [snapshots, setSnapshots] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [creating, setCreating] = useState<{ title: string; space: string }>();
  const [preview, setPreview] = useState<WikiGraphNode>();
  const [version, setVersion] = useState(0);
  const revision = useRef(0);
  const [catalog, setCatalog] = useState<WikiCatalogPage[]>();
  const [graph, setGraph] = useState<WikiGraphData>();
  const [issues, setIssues] = useState<WikiIssue[]>([]);
  const [libraryError, setLibraryError] = useState("");
  const [lintError, setLintError] = useState("");
  const [graphError, setGraphError] = useState("");
  const [operationError, setOperationError] = useState("");
  const [detail, setDetail] = useState<{ id: number; page?: WikiPage; latest?: WikiPage; error?: string }>();
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState("");
  const [result, setResult] = useState<{ key: string; rows?: WikiCatalogPage[]; error?: string }>();
  const [activeHeading, setActiveHeading] = useState("");
  const [saving, setSaving] = useState(false);
  const [lastPage, setLastPage] = useState(readLastPage);
  const dirty = useRef(false);
  const pending = useRef(false);
  function dialogPending(value: boolean) {
    pending.current = value;
    setDialogBusy(value);
  }
  const cache = useRef(new Map<number, { version: number; page: WikiPage }>());
  const detailRequest = useRef<AbortController | null>(null);
  const reader = useRef<HTMLDivElement>(null);
  const readingOffsets = useRef(new Map<number, number>());
  const search = useRef<HTMLInputElement>(null);
  const searchRequested = useRef(false);
  const index = useMemo(() => wikiIndex(graph?.nodes ?? []), [graph]);
  const editing = route.kind === "page" && Boolean(route.edit);
  const graphMode = route.kind === "graph";
  const hideDirectory = graphMode ? !graphDirectory : directoryCollapsed;
  const more = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      if (more.current && !more.current.contains(event.target as Node)) more.current.open = false;
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, []);

  const pages = useMemo(() => {
    const all = new Map<number, WikiCatalogPage>(graph?.nodes.map((node) => [node.id, {
      ...node, conflict_note: node.has_conflict ? "待核对" : "",
    }]));
    for (const page of catalog ?? []) all.set(page.id, page);
    return [...all.values()];
  }, [catalog, graph]);
  const [homePage, setHomePage] = useState<number>();
  const defaultPage = pages.find((page) => page.id === homePage)
    ?? pages.find((page) => page.id === lastPage)
    ?? pages.reduce<WikiCatalogPage | undefined>((best, page) => {
      if (!best || Number(Boolean(page.pinned)) > Number(Boolean(best.pinned))
        || (Boolean(page.pinned) === Boolean(best.pinned) && page.updated_at > best.updated_at)) return page;
      return best;
    }, undefined);
  const pageId = route.kind === "page" ? route.id : route.kind === "home" && !mobile ? defaultPage?.id : undefined;
  const page = detail && detail.id === pageId ? detail.page : undefined;
  const pageError = detail && detail.id === pageId ? detail.error : undefined;
  const spaceName = page && (spaces.find((space) => space.slug === page.space_slug)?.name ?? page.space_slug);
  const latest = detail?.id === pageId ? detail?.latest : undefined;
  const editorChanged = editing && page && latest && JSON.stringify(readDraft(page)) !== JSON.stringify(readDraft(latest));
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
      timer = window.setTimeout(() => refreshData(), 150);
    });
    return () => { unsubscribe(); window.clearTimeout(timer); };
  }, [subscribeEvents]);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    async function load<T>(path: string, apply: (data: T) => void, fail: (message: string) => void) {
      try {
        const data: T = await (await api(path, { signal })).json();
        if (!signal.aborted && version === revision.current) apply(data);
      } catch (error) {
        if (!signal.aborted && version === revision.current) fail((error as Error).message);
      }
    }
    void load<WikiCatalogPage[]>("wiki", (data) => { setCatalog(data); setLibraryError(""); }, setLibraryError);
    void load<WikiGraphData>("wiki/graph", (data) => { setGraph(data); setGraphError(""); }, setGraphError);
    void load<{ issues: WikiIssue[] }>("wiki/lint", (data) => { setIssues(data.issues); setLintError(""); }, setLintError);
    return () => controller.abort();
  }, [api, version]);

  useLayoutEffect(() => {
    setHomePage(route.kind === "home" ? pageId : undefined);
  }, [route.kind, pageId]);

  useLayoutEffect(() => {
    if (pageId === undefined) return;
    function apply(next: WikiPage) {
      setDetail((previous) => editing && previous?.id === next.id && previous.page
        ? { id: next.id, page: previous.page, latest: next }
        : { id: next.id, page: next });
    }
    const cached = cache.current.get(pageId);
    if (cached?.version === version) {
      cache.current.delete(pageId);
      cache.current.set(pageId, cached);
      apply(cached.page);
      return;
    }
    const controller = new AbortController();
    detailRequest.current = controller;
    api(`wiki/${pageId}`, { signal: controller.signal })
      .then((response) => response.json())
      .then((page: WikiPage) => {
        if (controller.signal.aborted || version !== revision.current) return;
        if (page.id !== pageId) throw new Error("专页不存在或已删除。");
        cachePage(page, version);
        apply(page);
      })
      .catch((error: Error) => {
        if (controller.signal.aborted || version !== revision.current) return;
        setDetail((previous) => ({ id: pageId,
          page: editing && previous?.id === pageId ? previous.page : undefined, error: error.message }));
      });
    return () => {
      controller.abort();
      detailRequest.current = null;
    };
  }, [api, pageId, version, editing]);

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
    const origin = wikiHash(route);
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
    setCreating(undefined);
    setPreview(undefined);
    setOperationError("");
    reader.current?.scrollTo(0, 0);
  }, [pageId, editing, graphMode]);

  // Keep reading positions within this workspace, never in the editor or across accounts.
  useLayoutEffect(() => {
    const element = reader.current;
    const id = page?.id;
    if (editing || id === undefined || !element) return;
    element.scrollTop = readingOffsets.current.get(id) ?? 0;
    const remember = () => readingOffsets.current.set(id, element.scrollTop);
    element.addEventListener("scroll", remember, { passive: true });
    return () => element.removeEventListener("scroll", remember);
  }, [editing, page?.id]);

  useEffect(() => {
    if (route.kind === "page" && page?.id === route.id) {
      rememberPage(route.id);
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

  const searchShortcut = useEffectEvent((event: KeyboardEvent) => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k"
      && !creating && !snapshots && !deleting && !preview) {
      event.preventDefault();
      focusSearch();
    }
  });
  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => searchShortcut(event);
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, []);
  useEffect(() => {
    if (!searchRequested.current || !search.current) return;
    searchRequested.current = false;
    search.current.focus();
  }, [directoryPanel, hideDirectory]);

  function focusSearch() {
    if (search.current) { search.current.focus(); return; }
    searchRequested.current = true;
    if (mobile) setDirectoryPanel(true);
    else if (graphMode) setGraphDirectory(true);
    else setDirectoryCollapsed(false);
  }
  function retainHomePage() {
    if (route.kind === "home" && page) navigate({ kind: "page", id: page.id }, true);
  }
  function openPage(id: number, edit = false) {
    if (route.kind === "home" && page?.id !== id) retainHomePage();
    if (!navigate({ kind: "page", id, edit })) return false;
    setCreating(undefined);
    setDirectoryPanel(false);
    setInfoPanel(false);
    setPreview(undefined);
    return true;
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
    if (pending.current || (dirty.current && !window.confirm("创建成功后将离开编辑页并放弃未保存的 Wiki 修订。继续创建？"))) return;
    const slash = target.indexOf("/");
    setCreating({ title: target.slice(slash + 1), space: slash > 0 ? target.slice(0, slash) : scope || page?.space_slug || "" });
    setDirectoryPanel(false);
  }
  function cachePage(page: WikiPage, atVersion: number) {
    cache.current.delete(page.id);
    cache.current.set(page.id, { page, version: atVersion });
    const oldest = cache.current.keys().next();
    if (cache.current.size > 15 && !oldest.done) cache.current.delete(oldest.value);
  }
  function refreshData(saved?: WikiPage) {
    const next = ++revision.current;
    cache.current.clear();
    if (saved) cachePage(saved, next);
    setVersion(next);
  }
  function refresh(saved?: WikiPage) {
    refreshData(saved);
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
      detailRequest.current?.abort();
      if (method === "PUT") {
        dirty.current = false;
        setDetail({ id: page.id, page: result });
      } else {
        setDetail(undefined);
        setCatalog((current) => current?.filter((entry) => entry.id !== page.id));
        setGraph((current) => current && {
          ...current,
          nodes: current.nodes.filter((node) => node.id !== page.id),
          edges: current.edges.filter((edge) => edge.source !== page.id && edge.target !== page.id),
        });
        setLastPage(undefined);
        rememberPage();
      }
      after?.();
      refresh(method === "PUT" ? result : undefined);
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
      <div className="wiki-brand">
        <button type="button" className="wiki-nav" aria-label="打开主导航" title="打开主导航" onClick={openNavigation}>
          {mobile ? <Menu /> : <><span>Wiki</span><ChevronDown /></>}
        </button>
        <button type="button" className="wiki-return" aria-label="返回主会话" title="返回主会话" onClick={returnToMain}>
          <img src={resolveThemeAsset("avatar")} alt="" />{!mobile && <strong>Neko</strong>}
        </button>
        <button type="button" className="wiki-tree-toggle" aria-label={hideDirectory || mobile ? "打开目录" : "折叠目录"}
          title={hideDirectory || mobile ? "打开目录" : "折叠目录"} onClick={() => {
            if (mobile) route.kind === "home" ? focusSearch() : setDirectoryPanel(true);
            else if (graphMode) setGraphDirectory(!graphDirectory);
            else setDirectoryCollapsed(!directoryCollapsed);
          }}>{graphMode ? <ListTree /> : <PanelLeft />}</button>
      </div>
      <div className="wiki-crumb">
        {graphMode ? <><Waypoints /><strong>知识图谱</strong></> : <><Folder />{spaceName}<ChevronRight />
          <span className="wiki-toolbar-title" title={page?.title}>{page?.title ?? "Wiki"}</span></>}
      </div>
      <div className="wiki-mode" data-graph={graphMode} role="group" aria-label="Wiki 模式">
        <button type="button" aria-pressed={!graphMode} onClick={() => {
          if (graphMode) lastPage ? openPage(lastPage) : navigate({ kind: "home" });
        }}><BookOpen />阅读</button>
        <button type="button" aria-pressed={graphMode} onClick={() => { if (!graphMode) openGraph(); }}><Waypoints />图谱</button>
      </div>
      <div className="wiki-page-actions">
        {(mobile || hideDirectory) && <button type="button" aria-label="搜索 Wiki 目录" title="搜索 Wiki（⌘/Ctrl+K）" onClick={focusSearch}><Search /></button>}
        <button type="button" className="wiki-theme" data-neko-protected="appearance-picker" aria-label="切换日夜主题" title="切换日夜主题" onClick={toggleTheme}><Sun /><Moon /></button>
        {!mobile && <button type="button" className="wiki-history" onClick={() => setSnapshots(true)}><History />快照历史</button>}
        {page && !editing && <>
          {!mobile && <button type="button" className="primary" onClick={() => openPage(page.id, true)}><Pencil />编辑</button>}
          <details ref={more} className="wiki-more" key={page.id}
            onBlur={(event) => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}
            onKeyDown={event => { if (event.key === "Escape") {
              event.currentTarget.open = false;
              event.currentTarget.querySelector("summary")?.focus();
            } }}>
            <summary aria-label="更多专页操作" title="更多专页操作"><Ellipsis /></summary>
            <div onClick={() => { if (more.current) more.current.open = false; }}>
              <button type="button" onClick={() => openGraph(page.id)}><Waypoints />在图谱中定位 ↗</button>
              <button type="button" aria-pressed={Boolean(page.pinned)} disabled={saving} onClick={() => void write("PUT", { pinned: !page.pinned })}><Pin />{page.pinned ? "取消置顶" : "置顶"}</button>
              <button type="button" className="wiki-danger" onClick={() => { setOperationError(""); setDeleting(true); }}><Trash2 />删除</button>
            </div>
          </details>
          {!mobile && <button type="button" aria-label="关联与大纲" title="关联与大纲" onClick={() => {
            if (matchMedia("(min-width: 1200px)").matches) setInspectorCollapsed(!inspectorCollapsed);
            else setInfoPanel(true);
          }}><PanelRight /></button>}
        </>}
      </div>
    </div>
    <div className={`wiki-columns${hideDirectory ? " is-directory-collapsed" : ""}${page && !editing && !inspectorCollapsed ? " has-inspector" : ""}`}>
      {!mobile && !hideDirectory && <aside className="wiki-sidebar" aria-label="Wiki 目录">{sidebar}</aside>}
      {graphMode ? <div className="wiki-global-slot">
        {graphError && <p role="alert">{graphError} <button type="button" onClick={() => refreshData()}>重试</button></p>}
        {graph ? <Suspense fallback={<p role="status">正在加载图谱…</p>}>
          <WikiGlobalGraph data={graph} space={route.space} focus={route.focus} lastPage={lastPage} mobile={mobile}
            selectSpace={(space) => navigate({ kind: "graph", space })} openPage={openPage} />
        </Suspense> : !graphError && <p role="status">正在读取图谱…</p>}
      </div> : mobile && route.kind === "home" ? <div className="wiki-home-directory">{sidebar}</div> :
        <div className={`wiki-center${editing ? " is-editing" : ""}`} ref={reader}>
          {operationError && !deleting && <p className="wiki-error" role="alert">{operationError}</p>}
          {editing && page && pageError && <p className="wiki-error" role="alert">无法同步专页：{pageError}。草稿仍保留。</p>}
          {editorChanged && <p className="wiki-error" role="status">后台已更新专页。草稿仍保留，保存时会检查本次修改的字段。</p>}
          {page ? editing ? <Suspense fallback={<p role="status">正在加载编辑器…</p>}>
            <WikiEditor key={page.id} page={page} index={index} saving={saving || dialogBusy || Boolean(creating)}
              onDirty={(value) => { dirty.current = value; }}
              cancel={() => navigate({ kind: "page", id: page.id }, true)}
              save={(draft, baseline) => {
                const fields = (Object.keys(draft) as (keyof WikiDraft)[]).filter((key) => draft[key] !== baseline[key]);
                if (!fields.length) {
                  dirty.current = false;
                  navigate({ kind: "page", id: page.id }, true);
                  return;
                }
                const patch = Object.fromEntries(fields.map((key) => [key, draft[key]]));
                const expected = Object.fromEntries(fields.map((key) => [key, baseline[key]]));
                void write("PUT", { ...patch, expected }, () => {
                  navigate({ kind: "page", id: page.id }, true);
                  notify("已保存 Wiki 专页");
                });
              }}
              preview={(draft) => <WikiReader page={{ ...page, ...draft, edit_lock: "manual_body" }} spaceName={spaceName ?? page.space_slug}>
                <WikiBody content={parseWikiMarkdown(draft.conclusions, "wiki-preview")} {...bodyProps} />
              </WikiReader>} />
          </Suspense> : <>
            <WikiReader key={page.id} page={page} spaceName={spaceName ?? page.space_slug}>
              {page.conclusions && <WikiBody content={content} {...bodyProps} />}
              {mobile && <div className="wiki-inline-inspector"><WikiInspector page={page} nodes={index.byId}
                edges={(graph ?? emptyGraph).edges} toc={content.toc} active={activeHeading} jump={jump} openPage={openPage}
                openGraph={() => openGraph(page.id)} openConversation={openSourceConversation} issues={issues} compact /></div>}
            </WikiReader>
          </> : <div className="wiki-placeholder">
            <BookOpen size={28} />
            <p role={pageError ? "alert" : "status"}>{pageError || (pageId ? "正在打开专页…" : catalog ? "从目录选择或新建专页。" : "正在打开 Wiki…")}</p>
            {pageError && <button type="button" onClick={() => navigate({ kind: "home" })}>返回目录</button>}
          </div>}
        </div>}
      {page && !editing && !inspectorCollapsed && <aside className="wiki-inspector" aria-label="关联与大纲">{inspector}</aside>}
    </div>
    {mobile && page && !editing && <div className="wiki-bottom">
      <button type="button" onClick={() => setDirectoryPanel(true)}><ListTree size={15} />目录</button>
      <button type="button" aria-label="大纲与关联" onClick={() => setInfoPanel(true)}><Waypoints size={15} />关联</button>
      <button type="button" className="wiki-edit-action" onClick={() => openPage(page.id, true)}><Pencil size={14} aria-hidden="true" />编辑</button>
      <button type="button" onClick={() => setSnapshots(true)}><History size={15} />快照</button>
    </div>}
    {mobile && directoryPanel && route.kind !== "home" && <WikiDialog title="Wiki 目录" variant="wiki-directory-sheet" onDismiss={() => setDirectoryPanel(false)}>{sidebar}</WikiDialog>}
    {page && infoPanel && <WikiDialog title="关联与大纲" variant="wiki-inspector-sheet" onDismiss={() => setInfoPanel(false)}>{inspector}</WikiDialog>}
    {preview && <WikiDialog title={preview.title} variant="wiki-node-sheet" onDismiss={() => setPreview(undefined)}>
      <WikiNodeSummary node={preview} />
      <button type="button" className="primary" onClick={() => openPage(preview.id)}>打开专页 →</button>
    </WikiDialog>}
    {creating && <WikiCreateDialog api={api} spaces={spaces} pages={pages} initial={creating} onPending={dialogPending} onDismiss={() => setCreating(undefined)}
      onCreate={(created) => {
        setCreating(undefined);
        const wasDirty = dirty.current;
        dirty.current = false;
        if (openPage(created.id)) {
          detailRequest.current?.abort();
          setDetail({ id: created.id, page: created });
        } else {
          dirty.current = wasDirty;
        }
        refresh(created);
        notify("Wiki 专页已写入");
      }} />}
    {snapshots && <WikiSnapshotsDialog api={api} onDismiss={() => setSnapshots(false)}
      onPending={dialogPending}
      allowRollback={() => !dirty.current || window.confirm("回滚成功后会丢弃当前未保存的 Wiki 修订。继续回滚？")}
      onRollback={(count) => {
        dirty.current = false;
        if (editing && route.kind === "page") navigate({ kind: "page", id: route.id }, true);
        detailRequest.current?.abort();
        setDetail(undefined);
        setGraph(undefined);
        setCatalog(undefined);
        readingOffsets.current.clear();
        setIssues([]);
        setSnapshots(false);
        refresh();
        notify(`Wiki 已回滚 · ${count} 篇专页`);
      }} />}
    {deleting && page && <WikiDialog title="删除专页" onDismiss={() => setDeleting(false)} busy={saving}>
      <p>删除「{page.title}」？原件仍保留。</p>
      {operationError && <p role="alert">{operationError}</p>}
      <div className="wiki-action-row">
        <button type="button" disabled={saving} onClick={() => setDeleting(false)}>取消</button>
        <button type="button" disabled={saving} className="wiki-danger" onClick={() => void write("DELETE", undefined, () => {
          setDeleting(false);
          navigate({ kind: "home" }, true);
          notify("Wiki 专页已删除");
        })}>确认删除</button>
      </div>
    </WikiDialog>}
  </div>;
}
