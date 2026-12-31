import { tr } from "../i18n/index.ts";
import type { DigestSensitivity } from "../lib/dream-types";
import { Bell, ShieldCheck, TriangleAlert, BookOpen, Cloud, FolderGit2, CodeXml, LayoutDashboard, Puzzle, Search, Send, Sunrise, Palette as PaletteIcon, RotateCcw } from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type RefObject } from "react";
import { isPluginHash, isPluginImportHash, pluginImportRoute } from "../hooks/use-plugin-history";
import type { PluginNavEvent, SubscribeEvents } from "../hooks/use-events";
import { workspaceSlots, type WorkspaceNavSlot } from "../plugin-views/registry";
import type { StatusPanel } from "./plugin-status-panel";
import { matchesConfig, type DocsMeta, type Match } from "./plugin-docs-drawer";
import { PluginConfigPage, PluginHealth, PluginSwitch, PluginTabs, dirty, effectiveConfig,
  emptyPatch, permissionLabel } from "./plugin-config-page";
import { clearPluginUiStorage, prunePluginUiStorage, type WorkbenchIsolation } from "../plugin-views/host-bridge.ts";
import { ModalDialog, SheetHandle } from "./modal-dialog";
import { paletteLabels, ThemeSwatches } from "./appearance-picker.tsx";
import { currentResolvedTheme } from "../lib/theme.ts";
import type { PluginTheme, ThemeChoice, ThemeOverrides } from "../lib/theme-runtime";
import "./plugins.css";

const ThemeConfigPage = lazy(() => import("./theme-config-page.tsx").then(module => ({ default: module.ThemeConfigPage })));

export type Scalar = string | boolean | number;
export type Value = Scalar | Scalar[];
export type EnumLabels = Record<string, string>;
export type Field = {
  type: "string" | "boolean" | "integer" | "number" | "array";
  title?: string;
  description?: string;
  default?: Value;
  enum?: Scalar[];
  minimum?: number;
  maximum?: number;
  maxLength?: number;
  pattern?: string;
  items?: { enum?: Scalar[]; "x-enum-labels"?: EnumLabels };
  "x-secret"?: boolean;
  "x-widget"?: string;
  "x-group"?: string;
  "x-collapsed"?: boolean;
  "x-placeholder"?: string;
  "x-visible-when"?: Match;
  "x-required-when"?: Match;
  "x-tier"?: "primary" | "advanced";
  "x-enum-labels"?: EnumLabels;
};
type PluginAction = {
  id: string;
  style?: string;
  "x-visible-when"?: Match;
  visible_when?: Match;
  tier?: "primary" | "secondary";
};
export type PluginViewItemPref = {
  enabled: boolean;
  live_render: boolean;
  quick_entry: boolean;
};

export type PluginViewMeta = {
  id: string;
  title: string;
  description?: string;
  mode: "declarative" | "sandbox_html";
  quick_entry: boolean;
  quick_entry_label?: string;
  icon?: string;
  default_live_render: boolean;
  enabled_by_default?: boolean;
  default_params?: Record<string, unknown>;
  surfaces?: string[];
  enabled: boolean;
  live_render: boolean;
  quick_entry_active: boolean;
  quick_entry_pref: boolean;
  ready: boolean;
};

export type PluginHostPreferences = {
  owner_tools?: { enabled: boolean };
  briefing: {
    daily_enabled: boolean;
    weekly_enabled: boolean;
    density: "compact" | "detailed";
    show_metrics: boolean;
    show_highlights: boolean;
    show_alerts: boolean;
    show_sparkline: boolean;
  };
  digest?: PluginHostPreferences["briefing"] & { dreaming_enabled: boolean; allow_cloud_dreaming: boolean };
  views: {
    quick_entry_enabled: boolean;
    default_renderer: "auto" | "declarative" | "sandbox_html";
    items?: Record<string, PluginViewItemPref>;
  };
};
export type PluginBundledSkillItem = {
  slug: string;
  local_slug: string;
  title: string;
  trigger: string;
  executor: string;
  priority: number;
  enabled: boolean;
  active: boolean;
  overridden_by_user: boolean;
};
export type Plugin = {
  manifest: {
    id: string;
    schema_version?: "1.0" | "2.0";
    name: string;
    version: string;
    description: string;
    permissions: string[];
    event_labels?: Record<string, string>;
    capabilities?: string[];
    briefing?: {
      daily?: { enabled_by_default?: boolean; title?: string; target_offset_days?: number; supports_history?: boolean };
      weekly?: { enabled_by_default?: boolean; title?: string; supports_history?: boolean };
      supports_daily?: boolean;
      supports_weekly?: boolean;
    };
    digest?: { scopes: {
      daily?: { enabled_by_default: boolean };
      weekly?: { enabled_by_default: boolean };
      dreaming?: { enabled_by_default: boolean; sensitivity: DigestSensitivity };
    } };
    bundled_skills?: (string | { slug?: string; path: string; priority?: number })[];
    views?: {
      id: string;
      title?: string;
      description?: string;
      mode?: "declarative" | "sandbox_html";
      renderer?: "declarative" | "sandbox_html";
      quick_entry?: boolean | { enabled?: boolean; label?: string; icon?: string; default_params?: Record<string, unknown> };
      default_live_render?: boolean;
      default_params?: Record<string, unknown>;
    }[];
    ui_slots?: { slot?: string; id?: string; isolation?: WorkbenchIsolation; actions?: PluginAction[] }[];
    config_schema?: { properties?: Record<string, Field>; required?: string[] };
  };
  config: Record<string, Value>;
  theme?: PluginTheme;
  host_preferences?: PluginHostPreferences;
  bundled_skills?: PluginBundledSkillItem[];
  views?: PluginViewMeta[];
  workspace_nav?: WorkspaceNavSlot[];
  has_docs?: boolean;
  docs_meta?: DocsMeta;
  enabled: boolean;
  status: "disabled" | "needs_config" | "active" | "degraded";
  trust_level: "official" | "local";
  requires_trust: boolean;
  permission_diff?: string[];
  fingerprint: string;
  update_source: SourceKind | null;
  status_panel: StatusPanel | null;
  actions: Record<string, string>;
  actions_without_config: string[];
  missing: string[];
};
type AvailablePlugin = Pick<Plugin["manifest"], "id" | "name" | "version" | "description">;
type SourceKind = "github" | "registry" | "local" | "archive";
type MarketSource = SourceKind | "official";
type RegistryEntry = AvailablePlugin & { latest_version?: string; min_pa_version?: string | null; runtime_type?: "static_theme" };
type OfficialRegistryEntry = RegistryEntry & {
  author?: string | { name?: string };
  permissions?: string[];
  capabilities?: string[];
  sha256: string;
  installed: boolean;
  installed_version?: string;
  newer_version_available?: boolean;
};
type InstallSource = { kind: SourceKind; location: string; plugin_id: string | null }
  | { source: "official"; plugin_id: string; sha256: string };
type Catalog = { items: Plugin[]; available: AvailablePlugin[]; default_registry_url?: string };
export type Api = (path: string, options?: RequestInit) => Promise<Response>;
export type Patch = { config: Record<string, Value>; clear_secrets: string[] };

function applyBadge(catalog: Catalog, event: PluginNavEvent): Catalog {
  const plugin = catalog.items.find(item => item.manifest.id === event.plugin_id);
  const slot = plugin?.workspace_nav?.find(nav => nav.id === event.nav_id && nav.plugin_id === event.plugin_id);
  if (!slot || !plugin?.enabled || plugin.status !== "active") return catalog;
  const { badge_count, badge_label, badge_tone } = event;
  return { ...catalog, items: catalog.items.map(item => item !== plugin ? item : {
    ...item, workspace_nav: item.workspace_nav?.map(nav => nav !== slot ? nav : {
      ...nav, badge_count, badge_label, badge_tone,
    }),
  }) };
}

export function usePluginCatalog(enabled: boolean, api: Api, subscribeEvents: SubscribeEvents) {
  const [catalog, setCatalog] = useState<Catalog>();
  const [workbenchRevisions, setWorkbenchRevisions] = useState(() => new Map<string, number>());
  const [loadError, setLoadError] = useState("");
  const scheduleRef = useRef<() => void>(() => {});
  const refresh = useCallback(() => scheduleRef.current(), []);

  useEffect(() => {
    if (!enabled) {
      setCatalog(undefined);
      setLoadError("");
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let request: AbortController | undefined;
    // Replay only badge changes that could have raced the current snapshot.
    let pending: Map<string, PluginNavEvent> | undefined;
    const changed = new Set<string>();
    function schedule() {
      if (timer !== undefined) return;
      request?.abort();
      const badges = new Map<string, PluginNavEvent>();
      pending = badges;
      timer = setTimeout(async () => {
        timer = undefined;
        const controller = new AbortController();
        request = controller;
        try {
          const response = await api("plugins", { signal: controller.signal });
          const data: Catalog = await response.json();
          if (controller.signal.aborted) return;
          prunePluginUiStorage(new Set(data.items.map(item => item.manifest.id)));
          setCatalog([...badges.values()].reduce(applyBadge, data));
          if (changed.size) {
            const affected = [...changed];
            changed.clear();
            setWorkbenchRevisions(previous => {
              const next = new Map(previous);
              for (const id of affected) next.set(id, (next.get(id) ?? 0) + 1);
              return next;
            });
          }
          setLoadError("");
        } catch (err) {
          if (!controller.signal.aborted) {
            setLoadError(err instanceof Error ? err.message : tr("插件请求失败"));
          }
        } finally {
          if (pending === badges) pending = undefined;
        }
      }, 100);
    }
    scheduleRef.current = schedule;
    schedule();
    const unsubscribe = subscribeEvents(event => {
      if (event.type === "plugin_nav") {
        pending?.set(JSON.stringify([event.plugin_id, event.nav_id]), event);
        setCatalog(previous => previous && applyBadge(previous, event));
      } else if (event.type === "plugins" || event.type === "skills" || event.type === "sync") {
        if (event.type === "plugins" && typeof event.id === "string") changed.add(event.id);
        schedule();
      }
    });
    return () => {
      unsubscribe();
      clearTimeout(timer);
      request?.abort();
      scheduleRef.current = () => {};
    };
  }, [api, enabled, subscribeEvents]);

  const workspaceNav = useMemo(() => enabled && catalog ? workspaceSlots(catalog.items) : undefined, [enabled, catalog]);
  return { enabled, catalog, setCatalog, loadError, refresh, workspaceNav, workbenchRevisions };
}

export function WorkspaceNav({ slots, active, go, mobile = false }: {
  slots?: WorkspaceNavSlot[];
  active?: string;
  go: (route: string) => void;
  mobile?: boolean;
}) {
  if (!slots?.length) return null;
  const buttons = slots.map(slot => {
    const Icon = slot.icon === "folder-git-2" ? FolderGit2 : slot.icon === "book-open" ? BookOpen : Puzzle;
    const badge = slot.badge_count > 0 ? String(slot.badge_count) : slot.badge_label;
    const label = [slot.label, slot.badge_count > 0 && slot.badge_count, slot.badge_label].filter(Boolean).join(" · ");
    return <button type="button" key={slot.route_hash} onClick={() => go(slot.route_hash)}
      className={mobile ? "workspace-mobile-nav" : "nav primary-nav workspace-nav"}
      title={label} aria-label={label} aria-current={active === slot.route_hash ? "page" : undefined}>
      <Icon aria-hidden />
      {!mobile && <span>{slot.label}</span>}
      {badge && <strong className="workspace-badge" data-tone={slot.badge_tone} aria-hidden>{badge}</strong>}
    </button>;
  });
  return mobile ? <div className="workspace-mobile-group">{buttons}</div> : <>{buttons}</>;
}

export function PluginNav({ catalog, loadError, active, onClick }: {
  catalog?: Catalog;
  loadError: string;
  active: boolean;
  onClick: () => void;
}) {
  const installed = catalog?.items.length ?? 0;
  const enabled = catalog?.items.filter((item) => item.enabled).length ?? 0;
  const summary = catalog ? tr("已安装 {0} · 启用 {1}", installed, enabled)
    : loadError ? tr("暂无法读取状态") : tr("正在读取状态");
  const attention = catalog?.items.some((item) => item.status === "needs_config" || item.status === "degraded");
  const notice = loadError ? tr("状态更新失败") : attention ? tr("有插件待配置或运行异常") : "";
  const description = catalog && notice ? tr("{0}，{1}", summary, notice) : summary;

  return (
    <button className="nav primary-nav plugin-nav" type="button" aria-label={tr("插件中心，{0}", description)}
      title={tr("插件中心 · {0}", description)} aria-current={active ? "page" : undefined} onClick={onClick}>
      <Puzzle aria-hidden="true" />
      <span aria-hidden="true">{tr("插件中心")}</span>
      {installed > 0 && (
        <small className="plugin-nav-status" data-enabled={enabled > 0 || undefined} aria-hidden="true">
          <span>{enabled > 0 ? tr("{0} 启用", enabled) : tr("已装 {0}", installed)}</span>
        </small>
      )}
    </button>
  );
}

const sourceLabels: Record<SourceKind, string> = {
  get github() { return tr("GitHub 仓库"); },
  get registry() { return tr("自选插件来源"); },
  get local() { return tr("本地目录"); },
  get archive() { return tr("本地安装包 (.tar.gz)"); },
};

function jsonPost(body: object): RequestInit {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

function trustTier(item: Plugin): WorkbenchIsolation | undefined {
  const levels = item.manifest.ui_slots?.filter(slot => slot.slot === "workspace.nav").map(slot =>
    slot.isolation ?? (item.manifest.schema_version === "2.0" ? "sandbox_iframe" : "trusted_esm"));
  return levels?.includes("trusted_esm") ? "trusted_esm" : levels?.includes("sandbox_iframe") ? "sandbox_iframe" : undefined;
}

function PluginTrustDialog({ item, confirm, dismiss }: { item: Plugin; confirm(): void; dismiss(): void }) {
  const heading = useId();
  const tier = trustTier(item);
  const high = tier === "trusted_esm";
  const [acknowledged, setAcknowledged] = useState(false);
  const Icon = high || (!tier && !item.theme) ? TriangleAlert : ShieldCheck;
  return <ModalDialog className="plugin-trust" data-neko-protected="plugin-trust-dialog" sheet data-risk={high ? "high" : "standard"}
    aria-labelledby={heading} onDismiss={dismiss}>
    <header data-sheet-header>
      <SheetHandle />
      <Icon size={22} aria-hidden="true" />
      <div><h2 id={heading}>{tr("启用「{0}」", item.manifest.name)}</h2>
        {tier && <span className="plugin-trust-tier">{high ? tr("可访问主界面与登录状态") : tr("插件页面隔离运行")}</span>}
      </div>
    </header>
    <div className="plugin-trust-body">
      {high ? <p>{tr("插件页面可读取主界面和浏览器保存的登录信息。")}<strong>{tr("只在信任插件作者和来源时启用。")}</strong></p>
        : tier && <p>{tr("插件页面独立运行，无法直接读取主界面或登录信息，也不能直接联网，但仍可使用 Neko 提供的本插件功能。")}</p>}
      {item.theme ? <p>{tr("仅改变界面外观，不运行后台程序，也不能联网。")}</p>
        : <p>{tr("插件的后台程序会在 Neko 中运行，不受页面隔离限制。")}</p>}
      <div><strong>{tr("插件申请的权限")}</strong>
        {item.manifest.permissions?.length ? <ul>{item.manifest.permissions.map(permission =>
          <li key={permission}>{permissionLabel(permission, item.manifest.event_labels)}</li>)}</ul> : <p>{tr("无")}</p>}
      </div>
      {!!item.permission_diff?.length && <div><strong>{tr("新增授权")}</strong>
        <ul>{item.permission_diff.map(grant => <li key={grant}><code>{grant}</code></li>)}</ul></div>}
      <div className="plugin-trust-fingerprint">
        <span>{tr("来源：")}{item.update_source ? sourceLabels[item.update_source] : item.trust_level === "official" ? tr("内置") : tr("本地")}</span>
        <details>
          <summary>{tr("核对来源")}</summary>
          {tier && <p>{tr("页面运行方式：")}{high ? tr("与主界面共享访问权限") : tr("独立运行")}</p>}
          <span>{tr("文件校验指纹")}</span><code>{item.fingerprint}</code>
        </details>
      </div>
      {high && <label className="plugin-trust-ack">
        <input type="checkbox" checked={acknowledged} onChange={e => setAcknowledged(e.target.checked)} />
        {tr("我了解插件可以读取登录信息，并信任此插件来源。")}
      </label>}
    </div>
    <footer>
      <button type="button" className="pill" onClick={dismiss}>{high ? tr("暂不启用") : tr("取消")}</button>
      <button type="button" className="primary" disabled={high && !acknowledged} onClick={confirm}>
        {high ? tr("确认风险并启用") : tr("信任并启用")}</button>
    </footer>
  </ModalDialog>;
}

function ExternalInstaller({ api, busy, defaultRegistry, installedIds, installExternal, themesOnly, setThemesOnly }: {
  api: Api;
  busy: boolean;
  defaultRegistry?: string;
  installedIds: Set<string>;
  themesOnly: boolean;
  setThemesOnly: (value: boolean) => void;
  installExternal: (kind: SourceKind, address: string, id: string | null) => Promise<void>;
}) {
  const sourceId = useId();
  const [source, setSource] = useState<MarketSource>("official");
  const [location, setLocation] = useState("");
  const [pluginId, setPluginId] = useState("");
  const [entries, setEntries] = useState<{ address: string; items: RegistryEntry[] }>();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const mode = source === "official" && !defaultRegistry ? "registry" : source;
  const kind = mode === "official" ? "registry" : mode;
  const address = mode === "official" ? defaultRegistry ?? "" : location.trim();
  const items = entries?.address === address ? entries.items.filter(item => !themesOnly || item.runtime_type === "static_theme") : undefined;

  const request = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => request.current?.abort(), []);

  async function perform(operation: (signal: AbortSignal) => Promise<void>, reading = false) {
    if (request.current || busy) return;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    setPending(true);
    setError("");
    try {
      await operation(signal);
    } catch (err) {
      if (signal.aborted) return;
      const detail = err instanceof Error ? err.message : tr("插件请求失败");
      setError(reading && mode === "official"
        ? tr("暂时无法读取官方插件市场（{0}）。可改用其他插件来源，或从本机文件夹安装。", detail)
        : detail);
    } finally {
      if (!signal.aborted) {
        request.current = null;
        setPending(false);
      }
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (kind === "registry") {
      void perform(async (signal) => {
        const response = await api("plugins/registry", { ...jsonPost({ location: address }), signal });
        const items = await response.json();
        if (!signal.aborted) setEntries({ address, items });
      }, true);
    } else {
      void perform(() => installExternal(kind, address, pluginId.trim() || null));
    }
  }

  const inputLabels = {
    github: tr("GitHub 项目地址"),
    registry: tr("插件来源地址或本机文件路径"),
    local: tr("本机文件夹路径"),
    archive: tr("本机安装包路径"),
  };
  const placeholders = {
    github: "https://github.com/owner/repo",
    registry: "https://example.org/registry.json",
    local: "/path/to/plugin",
    archive: "/path/to/plugin.tar.gz",
  };

  return (
    <form onSubmit={submit}>
      <fieldset className="plugin-group plugin-external" disabled={busy || pending}>
        <legend>{tr("官方插件市场")}</legend>
        <div className="plugin-field">
          <label htmlFor={sourceId}>{tr("来源")}</label>
          <select id={sourceId} value={mode} onChange={(event) => {
            setSource(event.target.value as MarketSource);
            setLocation("");
            setPluginId("");
            setEntries(undefined);
            setError("");
          }}>
            {defaultRegistry && <option value="official">{tr("官方插件源")}</option>}
            {Object.entries(sourceLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </div>
        {mode !== "official" && (
          <label className="plugin-field">{inputLabels[kind]}
            <input required value={location} maxLength={2048} placeholder={placeholders[kind]}
              onChange={(event) => {
                setLocation(event.target.value);
                setEntries(undefined);
                setError("");
              }} />
          </label>
        )}
        {kind !== "registry" && (
          <label className="plugin-field">{tr("指定插件（来源包含多个插件时必填）")}
            <input value={pluginId} placeholder={tr("填来源中列出的插件标识")} maxLength={48} onChange={(event) => setPluginId(event.target.value)} />
          </label>
        )}
        {kind === "registry" && <div role="group" className="theme-categories" aria-label={tr("插件市场筛选")}>
          <button type="button" className="pill" aria-pressed={!themesOnly} onClick={() => setThemesOnly(false)}>{tr("全部插件")}</button>
          <button type="button" className="pill" aria-pressed={themesOnly} onClick={() => setThemesOnly(true)}>{tr("仅外观主题")}</button>
        </div>}
        <button className="primary" type="submit" disabled={!address}>
          {kind !== "registry" ? tr("安装") : items ? tr("刷新插件列表") : mode === "official" ? tr("浏览官方插件") : tr("查看插件列表")}
        </button>
        {pending && <small role="status">{tr("正在处理…")}</small>}
        {error && <p className="plugin-feedback" role="alert">{error}</p>}
        {items?.length === 0 && <small>{themesOnly ? tr("此来源暂无外观主题") : tr("此来源暂无插件")}</small>}
        {!!items?.length && (
          <ul className="plugin-grid" aria-label={tr("可安装插件")}>
            {items.map((item) => (
              <li key={item.id} className="plugin-market-item">
                <strong>{item.name} {item.runtime_type === "static_theme" && <span className="theme-static">{tr("外观主题")}</span>}</strong>
                {item.description && <p>{item.description}</p>}
                <small>v{item.latest_version ?? item.version}{item.min_pa_version && tr(" · 需要 Neko {0} 或更新版本", item.min_pa_version)}</small>
                {installedIds.has(item.id) ? <small>{tr("已安装")}</small> : (
                  <button type="button" className="pill" aria-label={tr("安装 {0}", item.name)}
                    onClick={() => void perform(() => installExternal(kind, address, item.id))}>
                    {tr("安装")}
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </fieldset>
    </form>
  );
}

function importId(hash: string) {
  const query = hash.slice(pluginImportRoute.length + 1);
  if (query.startsWith("?") || query.split("&").length !== 2) return;
  const params = new URLSearchParams(query);
  const id = params.get("id");
  if (params.size === 2 && params.get("source") === "official" && id && /^[a-z0-9][a-z0-9-]{2,47}$/.test(id)) return id;
}

function PluginImportDialog({ hash, api, busy, installedIds, install, dismiss }: {
  hash: string; api: Api; busy: boolean; installedIds: Set<string>;
  install: (entry: OfficialRegistryEntry) => Promise<void>; dismiss: () => void;
}) {
  const heading = useId();
  const id = importId(hash);
  const [preview, setPreview] = useState<OfficialRegistryEntry | "missing" | "failed">();
  const [installFailed, setInstallFailed] = useState(false);
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    const { signal } = controller;
    void api("plugins/registry", { signal })
      .then(response => response.json() as Promise<OfficialRegistryEntry[]>)
      .then(items => {
        const entry = items.find(item => item.id === id);
        if (signal.aborted) return;
        if (!entry) setPreview("missing");
        else setPreview(/^[a-f0-9]{64}$/.test(entry.sha256) ? entry : "failed");
      }).catch(() => { if (!signal.aborted) setPreview("failed"); });
    return () => controller.abort();
  }, [api, id]);
  const entry = typeof preview === "object" ? preview : undefined;
  const author = typeof entry?.author === "string" ? entry.author : entry?.author?.name;
  const installed = entry && (entry.installed || installedIds.has(entry.id));
  const error = !id ? tr("插件导入链接无效。请从喵喵当铺重新打开。")
    : preview === "missing" ? tr("官方插件市场中没有找到此插件。")
      : preview === "failed" ? tr("无法读取官方插件预览，请稍后重新打开链接。") : "";
  return <ModalDialog className="plugin-trust plugin-import" data-neko-protected="plugin-import-dialog" sheet
    aria-labelledby={heading} onDismiss={dismiss} onCancel={event => { if (busy) event.preventDefault(); }}>
    <header data-sheet-header><SheetHandle /><Puzzle size={22} aria-hidden="true" />
      <h2 id={heading}>{tr("插件导入确认")}</h2>
    </header>
    <div className="plugin-trust-body">
      {error ? <p role="alert">{error}</p> : entry ? <>
        <p><strong>{entry.name}</strong> · v{entry.latest_version ?? entry.version}</p>
        <p>{tr("作者：{0}", typeof author === "string" && author ? author : tr("未提供"))}</p>
        {entry.description && <p>{entry.description}</p>}
        <div><strong>{tr("声明权限（预览）")}</strong>
          {entry.permissions?.length ? <ul>{Array.from(new Set(entry.permissions), permission =>
            <li key={permission}>{permissionLabel(permission)} <code>{permission}</code></li>)}</ul>
            : <p>{entry.permissions ? tr("无") : tr("目录未提供权限信息")}</p>}
        </div>
        <div className="plugin-trust-fingerprint">
          <span>{tr("Neko 通过 HTTPS 下载，并核对以下 SHA-256。实际权限以安装包清单为准；安装后默认停用。")}</span>
          <code>{entry.sha256}</code>
        </div>
        {installed && <p role="status">{entry.installed_version
          ? tr("已安装版本：{0}。", entry.installed_version) : tr("此插件已安装。")}{" "}
          {entry.newer_version_available && tr("官方市场有更新版本。此链接不会覆盖已安装的插件。")}</p>}
        {installFailed && <p role="alert">{tr("安装未完成，请关闭此卡片并重新打开链接以刷新预览。")}</p>}
      </> : <p role="status">{tr("正在读取官方插件预览…")}</p>}
    </div>
    <footer>
      <button type="button" className="pill" disabled={busy} onClick={dismiss}>{tr("关闭")}</button>
      {entry && !installed && <button type="button" className="primary" disabled={busy || installFailed}
        onClick={() => void install(entry).catch(() => setInstallFailed(true))}>{busy ? tr("正在安装…") : tr("确认安装")}</button>}
    </footer>
  </ModalDialog>;
}

function pluginFromHash(hash: string) {
  if (isPluginImportHash(hash)) return "";
  if (!hash.startsWith("#plugins/")) return "";
  try {
    return decodeURIComponent(hash.slice("#plugins/".length));
  } catch {
    return "";
  }
}

function pluginHash(id: string) {
  return id ? "#plugins/" + encodeURIComponent(id) : "#plugins";
}

type HubTab = "installed" | "market";
export type PluginHubNavigation = { themeTab?: HubTab };
type HubFilters = { tab: HubTab; category: "all" | "function" | "theme"; themesOnly: boolean };

function hubFilters(navigation?: PluginHubNavigation): HubFilters {
  const themeTab = navigation?.themeTab;
  return { tab: themeTab ?? "installed", category: themeTab ? "theme" : "all", themesOnly: Boolean(themeTab) };
}

function PluginMark({ manifest }: { manifest: Plugin["manifest"] }) {
  const has = (name: string) => manifest.capabilities?.includes(name);
  const Icon = has("theme") ? PaletteIcon : has("briefing") ? Sunrise : has("runtime_provider") ? CodeXml : has("channel") ? Send
    : has("hooks") ? Bell : has("views") ? LayoutDashboard : has("service") ? Cloud : Puzzle;
  return <Icon size={20} aria-hidden="true" />;
}

function RecommendedThemes({ api, registry, busy, install, market, installed }: {
  api: Api; registry: string; busy: boolean; installed: Set<string>;
  install: (kind: SourceKind, address: string, id: string) => Promise<void>; market: () => void;
}) {
  const [entries, setEntries] = useState<RegistryEntry[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    void api("plugins/registry", { ...jsonPost({ location: registry }), signal: controller.signal })
      .then(response => response.json() as Promise<RegistryEntry[]>)
      .then(items => {
        if (!controller.signal.aborted) setEntries(items.filter(item => item.runtime_type === "static_theme"));
      }).catch(() => {});
    return () => controller.abort();
  }, [api, registry]);
  const featured = entries.filter(item => !installed.has(item.id)).slice(0, 2);
  return <section className="theme-recommendations" aria-label={tr("推荐外观主题")}>
    <div className="theme-recommendation-heading">
      <h3>{tr("推荐外观主题（来自插件市场）")}</h3>
      <button type="button" className="pill" onClick={market}>{tr("查看全部 →")}</button>
    </div>
    {featured.length > 0 && <ul>{featured.map(item => <li className="plugin-group" key={item.id}>
      <div><strong>{item.name}</strong> <small>v{item.latest_version ?? item.version}</small></div>
      {item.description && <p>{item.description}</p>}
      <div className="theme-recommendation-heading">
        <small>{tr("仅改变界面外观")}</small>
        <button type="button" className="pill" disabled={busy} aria-label={tr("安装 {0}", item.name)}
          onClick={() => void install("registry", registry, item.id).catch(() => {})}>{tr("安装")}</button>
      </div>
    </li>)}</ul>}
  </section>;
}

function PluginHub({ catalog, busy, api, open, toggle, install, installExternal,
  focusOnReturn, filters, setFilters, currentTheme, useTheme, restoreTheme }: {
  catalog: Catalog;
  busy: boolean;
  api: Api;
  open: (id: string, docs?: boolean) => void;
  toggle: (item: Plugin, activate?: string) => void;
  install: (id: string) => void;
  installExternal: (kind: SourceKind, address: string, id: string | null) => Promise<void>;
  focusOnReturn: boolean;
  filters: HubFilters;
  setFilters: (filters: HubFilters) => void;
  currentTheme?: ThemeChoice;
  useTheme: (key: string) => void;
  restoreTheme: () => void;
}) {
  const { tab, category, themesOnly } = filters;
  const [query, setQuery] = useState("");
  const term = query.trim().toLowerCase();
  const themeCount = catalog.items.filter(item => item.theme).length;
  const installed = catalog.items.filter(({ manifest, theme }) =>
    (category === "all" || (category === "theme") === Boolean(theme)) &&
    [manifest.name, manifest.id, manifest.description].some(text => text?.toLowerCase().includes(term)));
  const prefix = useId();
  const hub = useRef<HTMLElement>(null);
  const enabled = catalog.items.filter((item) => item.enabled).length;
  const needsConfig = catalog.items.filter((item) => item.status === "needs_config").length;
  function changeTab(next: HubTab, themeFilter = themesOnly) {
    if (!busy) setFilters({ ...filters, tab: next, themesOnly: themeFilter });
  }

  useEffect(() => {
    if (!focusOnReturn) return;
    hub.current?.closest("main")?.scrollTo(0, 0);
    hub.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus({ preventScroll: true });
  }, [focusOnReturn]);

  return <section ref={hub} className="plugin-hub">
    <header className="plugin-hub-header">
      <PluginTabs label={tr("插件中心分区")} prefix={prefix} active={tab} setActive={changeTab} tabs={[
        { id: "installed", label: tr("已安装 ({0})", catalog.items.length) }, { id: "market", label: tr("插件市场") },
      ]} />
      <div className="plugin-hub-controls">
        {tab === "installed" && <>
          {catalog.items.length > 0 && <small>{enabled} {tr("个已启用 ·")} {themeCount ? tr("{0} 个外观主题", themeCount) : tr("{0} 个待配置", needsConfig)}</small>}
          <button type="button" className="pill" disabled={busy} onClick={() => changeTab("market")}>{tr("+ 安装插件")}</button>
        </>}
        <a className="pill plugin-bazaar-link" href="https://browallia.github.io/plugins/" target="_blank" rel="noopener noreferrer">
          {tr("逛喵喵当铺 ↗")}
        </a>
      </div>
    </header>
    <div role="tabpanel" id={prefix + tab + "-panel"} aria-labelledby={prefix + tab}>
      {tab === "installed" ? (catalog.items.length === 0 ?
        <div className="plugin-group plugin-hub-empty">
          <Puzzle size={26} aria-hidden="true" />
          <p>{tr("还没有安装插件")}</p>
          <button type="button" className="primary" disabled={busy} onClick={() => changeTab("market")}>{tr("浏览插件市场")}</button>
        </div> :
        <div className="plugin-installed">
          <div className="theme-plugin-filter">
            <label className="plugin-search"><Search size={15} aria-hidden="true" />
              <input aria-label={tr("搜索已安装插件")} type="search" placeholder={themeCount ? tr("搜索已安装插件或主题…") : tr("搜索已安装插件")} value={query}
                onChange={event => setQuery(event.target.value)} />
            </label>
            {(themeCount > 0 || category !== "all") && <div className="theme-categories" aria-label={tr("插件分类")}>
              {([["all", tr("全部"), catalog.items.length], ["function", tr("功能插件"), catalog.items.length - themeCount],
                ["theme", tr("外观主题"), themeCount]] as const).map(([key, name, count]) =>
                <button key={key} type="button" className="pill" aria-pressed={category === key} onClick={() => setFilters({ ...filters, category: key })}>
                  {key === "theme" && <PaletteIcon size={14} aria-hidden="true" />}{name} ({count})</button>)}
            </div>}
          </div>
          {category === "theme" && <div className="theme-section-banner">
            <strong><ShieldCheck size={17} />{tr("外观主题")}</strong>
            <span>{tr("仅改变界面外观，不运行后台程序或联网。停用正在使用的主题，即可切回默认外观。")}</span>
          </div>}
          {!installed.length && <p role="status">{tr("没有匹配的插件")}</p>}
          <ul className={category === "theme" ? "theme-plugin-list" : "plugin-grid"}>
            {installed.map((item) => {
              const active = currentTheme?.pluginId === item.manifest.id;
              const theme = active ? currentTheme : item.theme?.palettes[0];
              if (theme) return <li key={item.manifest.id} className="plugin-group theme-plugin-tile" data-current={active || undefined}>
                <div className="theme-tile-icon"><PaletteIcon size={21} aria-hidden="true" /></div>
                <div className="theme-tile-copy">
                  <div className="theme-tile-name"><h3>{item.manifest.name}</h3><small>v{item.manifest.version}</small>
                    <ThemeSwatches colors={theme.swatches[currentResolvedTheme()]} />
                    {theme.contrast_warnings.length > 0 && <span className="theme-warning"><TriangleAlert size={12} />{tr("文字可能偏淡")}</span>}
                  </div>
                  <p>{item.manifest.description}</p>
                  <div className="theme-tile-details">
                    {active && <span className="theme-use-status">{tr("当前正在使用")}</span>}
                    <small>{tr("基础风格：")}{paletteLabels[theme.extends][0]} {paletteLabels[theme.extends][1]} · {item.enabled ? tr("已就绪") : tr("已停用")}</small>
                  </div>
                </div>
                <div className="theme-tile-actions">
                  {active ? <button type="button" className="pill" onClick={restoreTheme}><RotateCcw size={14} />{tr("恢复默认")}</button>
                    : <button type="button" className="primary" disabled={busy}
                      onClick={() => item.enabled ? useTheme(`plugin:${item.manifest.id}:${theme.id}`) : toggle(item, theme.id)}>{tr("一键启用")}</button>}
                  <button type="button" className="pill" onClick={() => open(item.manifest.id)}>{tr("配置")}</button>
                  <PluginSwitch plugin={item} disabled={busy} toggle={() => toggle(item)} />
                </div>
              </li>;
              return <li key={item.manifest.id} className="plugin-group plugin-tile">
              <div className="plugin-tile-heading">
                <PluginMark manifest={item.manifest} />
                <div><h3>{item.manifest.name}</h3><small>v{item.manifest.version}</small></div>
                <PluginSwitch plugin={item} disabled={busy} toggle={() => toggle(item)} />
              </div>
              <PluginHealth plugin={item} />
              <p className="plugin-tile-summary">{item.status_panel?.summary || item.manifest.description}</p>
              <div className="plugin-actions">
                <button className={item.status === "needs_config" ? "primary plugin-select" : "pill plugin-select"}
                  type="button" disabled={busy} onClick={() => open(item.manifest.id)}>
                  {item.status === "needs_config" ? tr("去配置") : tr("配置")}
                </button>
                {item.has_docs && item.docs_meta && <button type="button" className="pill plugin-hub-tutorial"
                  disabled={busy} onClick={() => open(item.manifest.id, true)}>
                  <BookOpen size={15} aria-hidden="true" /> {tr("教程")}
                </button>}
              </div>
            </li>;
            })}
          </ul>
          {category === "theme" && (catalog.default_registry_url
            ? <RecommendedThemes api={api} registry={catalog.default_registry_url} busy={busy} install={installExternal}
              market={() => changeTab("market", true)} installed={new Set(catalog.items.map(item => item.manifest.id))} />
            : <button type="button" className="pill theme-market-link" onClick={() => changeTab("market", true)}>
              {tr("浏览插件市场更多主题 →")}
            </button>)}
        </div>) : <div className="plugin-market">
        {catalog.available.length > 0 && <section aria-labelledby={prefix + "-available"}>
          <h3 id={prefix + "-available"}>{tr("内置可安装")}</h3>
          <ul className="plugin-grid">
            {catalog.available.map((item) => <li key={item.id} className="plugin-group plugin-tile">
              <div className="plugin-tile-heading">
                <Puzzle size={20} aria-hidden="true" />
                <div><h3>{item.name}</h3><small>{tr("内置 · v")}{item.version}</small></div>
              </div>
              <p className="plugin-tile-summary">{item.description}</p>
              <button className="pill" type="button" disabled={busy} aria-label={tr("安装 {0}", item.name)}
                onClick={() => install(item.id)}>{tr("安装")}</button>
            </li>)}
          </ul>
        </section>}
        <ExternalInstaller api={api} busy={busy} defaultRegistry={catalog.default_registry_url}
          installedIds={new Set(catalog.items.map((item) => item.manifest.id))}
          installExternal={installExternal} themesOnly={themesOnly}
          setThemesOnly={value => setFilters({ ...filters, themesOnly: value })} />
      </div>}
    </div>
  </section>;
}

export function PluginsView({ api, themeApi = api, themeUploadsApi = api, baseline = false, directory, navigationGuard, writeHash, currentTheme, selectTheme = () => {}, hubNavigation, onThemePage }: {
  onThemePage?: (name: string) => void;
  themeApi?: Api;
  themeUploadsApi?: Api;
  baseline?: boolean;
  api: Api;
  directory: ReturnType<typeof usePluginCatalog>;
  navigationGuard: RefObject<((hash: string) => boolean) | null>;
  writeHash: (hash: string, replace?: boolean) => void;
  currentTheme?: ThemeChoice;
  selectTheme?: (key: string) => void;
  hubNavigation?: PluginHubNavigation;
}) {
  const { enabled, catalog, setCatalog, loadError, refresh } = directory;
  const [filters, setFilters] = useState(() => hubFilters(hubNavigation));
  // Apply each navigation once, even if the catalog or a detail page currently hides the hub.
  useLayoutEffect(() => setFilters(hubFilters(hubNavigation)), [hubNavigation]);
  const [selected, setSelected] = useState(() => pluginFromHash(window.location.hash));
  const [importHash, setImportHash] = useState(() => isPluginImportHash(window.location.hash) ? window.location.hash : "");
  const [trustCandidate, setTrustCandidate] = useState<Plugin>();
  const [activateAfterTrust, setActivateAfterTrust] = useState<string>();
  const [themeDirty, setThemeDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const [formVersion, setFormVersion] = useState(0);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [blockedAction, setBlockedAction] = useState(false);
  const [actionCopies, setActionCopies] = useState<{ id: string; items: unknown }>();
  const [draft, setDraft] = useState<{ fingerprint: string; patch: Patch }>();
  const [openDocs, setOpenDocs] = useState(false);
  const focusHub = useRef(false);

  const plugin = catalog?.items.find((item) => item.manifest.id === selected);
  const themePage = plugin?.theme ? plugin.manifest.name : "";
  useLayoutEffect(() => {
    onThemePage?.(themePage);
    return () => onThemePage?.("");
  }, [onThemePage, themePage]);
  const patch = draft && draft.fingerprint === plugin?.fingerprint ? draft.patch : emptyPatch;
  const hasDraft = dirty(patch) || themeDirty;
  const config = effectiveConfig(plugin, patch);

  useLayoutEffect(() => {
    if (request.current?.signal.aborted) {
      request.current = null;
      setBusy(false);
    }
    return () => request.current?.abort();
  }, [selected, plugin?.fingerprint]);
  useEffect(() => {
    if (!hasDraft) setBlockedAction(false);
  }, [hasDraft]);

  const select = useCallback((id: string, docs = false) => {
    request.current?.abort();
    request.current = null;
    setBusy(false);
    focusHub.current = !id;
    setSelected(id);
    setImportHash("");
    setTrustCandidate(undefined);
    setActivateAfterTrust(undefined);
    setThemeDirty(false);
    setDraft(undefined);
    setOpenDocs(docs);
    setBlockedAction(false);
    setActionCopies(undefined);
    setError("");
    setStatus("");
  }, []);

  function open(id: string, docs = false) {
    writeHash(pluginHash(id));
    select(id, docs);
  }

  const confirmLeave = useCallback(() => !hasDraft
    || window.confirm(tr("当前配置有未保存改动，离开将丢失修改，确定离开？")), [hasDraft]);

  function returnToHub() {
    writeHash(pluginHash(""), true);
    select("");
  }

  useLayoutEffect(() => {
    navigationGuard.current = (hash) => {
      const next = pluginFromHash(hash);
      const nextImport = isPluginImportHash(hash) ? hash : "";
      if (isPluginHash(hash) && next === selected && nextImport === importHash) return true;
      if (request.current || !confirmLeave()) return false;
      select(next);
      setImportHash(nextImport);
      return true;
    };
    return () => { navigationGuard.current = null; };
  }, [confirmLeave, importHash, navigationGuard, select, selected]);

  useLayoutEffect(() => {
    if (catalog && selected && !plugin) {
      writeHash(pluginHash(""), true);
      select("");
    }
  }, [catalog, plugin, select, selected, writeHash]);

  useEffect(() => {
    if (!hasDraft) return;
    function onUnload(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", onUnload);
    return () => window.removeEventListener("beforeunload", onUnload);
  }, [hasDraft]);

  useEffect(() => {
    if (status !== tr("配置已保存")) return;
    const timer = setTimeout(() => setStatus(""), 3000);
    return () => clearTimeout(timer);
  }, [status]);

  async function mutate(run: (signal: AbortSignal) => Promise<void>, showError = true) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    setBusy(true);
    setStatus("");
    setError("");
    setActionCopies(undefined);
    setBlockedAction(false);
    try {
      await run(signal);
    } catch (err) {
      if (signal.aborted) return;
      if (showError) setError(err instanceof Error ? err.message : tr("插件请求失败"));
      throw err;
    } finally {
      if (!signal.aborted) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  function update(id: string, suffix: string, options: RequestInit, activate?: string) {
    return mutate(async (signal) => {
      const response = await api("plugins/" + encodeURIComponent(id) + suffix, { ...options, signal }).catch(error => {
        if (plugin?.theme && suffix === "/config") throw Error(tr("没有保存成功，请检查各套配色的设置后重试。"));
        throw error;
      });
      if (signal.aborted) return;
      if (options.method === "DELETE") {
        clearPluginUiStorage(id);
        setCatalog((previous) => previous && {
          ...previous, items: previous.items.filter((item) => item.manifest.id !== id),
        });
        returnToHub();
        setStatus(tr("插件已卸载"));
        refresh();
        return;
      }
      const result = await response.json();
      if (signal.aborted) return;
      if (suffix.startsWith("/actions/")) {
        refresh();
        if (result?.ok === false) throw Error(result.error || result.message || tr("插件动作执行失败"));
        if (Array.isArray(result?.data?.copy_items)) setActionCopies({ id, items: result.data.copy_items });
        setStatus(result?.message || (result?.skipped_reason ? tr("操作已跳过") : tr("操作已完成")));
        return;
      }
      setCatalog((previous) => {
        if (!previous) return previous;
        const items = previous.items.some((item) => item.manifest.id === id)
          ? previous.items.map((item) => item.manifest.id === id ? result : item)
          : [...previous.items, result];
        return { ...previous, items, available: previous.available.filter((item) => item.id !== id) };
      });
      if (suffix === "/update") setStatus(result.fingerprint === plugin?.fingerprint
        ? tr("插件已是来源中的当前版本") : tr("插件已更新，请确认信任后启用"));
      if (activate && result.enabled) selectTheme(`plugin:${id}:${activate}`);
      if (suffix === "/enable") setStatus(tr("插件已启用"));
      if (suffix === "/config") {
        resetDraft();
        setStatus(tr("配置已保存"));
      }
      if (suffix === "/preferences") {
        setStatus(tr("展示偏好已保存"));
      }
      if (suffix === "/install") {
        open(id);
        setStatus(tr("插件已安装"));
        refresh();
      }
    });
  }

  function installExternal(kind: SourceKind, location: string, pluginId: string | null) {
    return installPackage({ kind, location, plugin_id: pluginId });
  }

  function installPackage(source: InstallSource) {
    const fromImport = "source" in source;
    return mutate(async (signal) => {
      const response = await api("plugins/install", { ...jsonPost(source), signal });
      const item: Plugin = await response.json();
      if (signal.aborted) return;
      setCatalog((previous) => previous && {
        ...previous,
        items: [...previous.items.filter((existing) => existing.manifest.id !== item.manifest.id), item],
        available: previous.available.filter((available) => available.id !== item.manifest.id),
      });
      if (fromImport) {
        writeHash(pluginHash(item.manifest.id), true);
        select(item.manifest.id);
      } else {
        open(item.manifest.id);
      }
      if ((fromImport || source.kind === "registry") && (item.requires_trust || trustTier(item) === "trusted_esm")) setTrustCandidate(item);
      setStatus(item.enabled ? tr("插件已安装并启用") : tr("插件已安装，可在配置页启用"));
      refresh();
    }, false);
  }

  function resetDraft() {
    setDraft(undefined);
    setBlockedAction(false);
    setError("");
    setFormVersion((version) => version + 1);
  }

  function toggle(item: Plugin, activate?: string) {
    if (!item.enabled && (item.requires_trust || trustTier(item) === "trusted_esm")) {
      setTrustCandidate(item);
      setActivateAfterTrust(activate);
      return;
    }
    const options = item.enabled ? { method: "POST" } : jsonPost({ fingerprint: item.fingerprint });
    void update(item.manifest.id, item.enabled ? "/disable" : "/enable", options, activate).catch(() => {});
  }

  function uninstall(item: Plugin) {
    const usage = item.theme?.upload_usage;
    const cleanup = usage?.count ? tr("同时移除你为这个主题上传的 {0} 张图片（共 {1} MB）。", usage.count, (usage.used_bytes / 1024 ** 2).toFixed(1)) : "";
    if (!confirmLeave() || !window.confirm(tr("卸载「{0}」？{1}普通配置将保留。", item.manifest.name, cleanup))) return;
    void update(item.manifest.id, "", { method: "DELETE" }).catch(() => {});
  }

  const feedback = error ? <p className="plugin-feedback" role="alert">{error}</p>
    : status ? <p className="plugin-feedback" role="status">{status}</p> : null;
  const actionSpecs = new Map(plugin?.manifest.ui_slots?.flatMap((slot) =>
    slot.actions?.map((action) => [action.id, action] as const) ?? []));
  function canAct(id: string) {
    if (!plugin?.enabled || busy || !Object.hasOwn(plugin.actions, id)) return false;
    const action = actionSpecs.get(id);
    return matchesConfig(action?.["x-visible-when"] ?? action?.visible_when, config)
      && (dirty(patch) || !plugin.missing.length || plugin.actions_without_config.includes(id));
  }
  function runAction(id: string) {
    if (!canAct(id)) return;
    if (dirty(patch)) {
      setStatus("");
      setError("");
      setBlockedAction(true);
      return;
    }
    void update(selected, "/actions/" + encodeURIComponent(id), { method: "POST" }).catch(() => {});
  }
  function actionButtons(tier: "primary" | "secondary") {
    const buttons = Object.entries(plugin?.actions ?? {}).filter(([id]) => {
      const action = actionSpecs.get(id);
      return (action?.tier ?? "primary") === tier
        && matchesConfig(action?.["x-visible-when"] ?? action?.visible_when, config);
    }).map(([id, label]) => (
      <button key={id} className={actionSpecs.get(id)?.style === "primary" ? "primary" : "pill"} type="button"
        disabled={!canAct(id)} onClick={() => runAction(id)}>{label}</button>
    ));
    return buttons.length ? buttons : null;
  }

  return (
    <section className="plugins-view" aria-label={tr("插件工作台")}>
      {importHash && enabled && <PluginImportDialog key={importHash} hash={importHash} api={api} busy={busy}
        installedIds={new Set(catalog?.items.map(item => item.manifest.id))}
        dismiss={returnToHub} install={entry => {
          if (request.current || window.location.hash !== importHash) return Promise.resolve();
          writeHash(pluginHash(""), true);
          return installPackage({ source: "official", plugin_id: entry.id, sha256: entry.sha256 });
        }} />}
      {trustCandidate && <PluginTrustDialog key={trustCandidate.manifest.id + trustCandidate.fingerprint}
        item={trustCandidate} dismiss={() => { setTrustCandidate(undefined); setActivateAfterTrust(undefined); }} confirm={() => {
          const { manifest, fingerprint } = trustCandidate;
          setTrustCandidate(undefined);
          setActivateAfterTrust(undefined);
          void update(manifest.id, "/enable", jsonPost({ fingerprint }), activateAfterTrust).catch(() => {});
        }} />}
      {loadError && (
        <p className="plugin-feedback" role="alert">
          {loadError} <button type="button" className="pill" onClick={refresh}>{tr("重试")}</button>
        </p>
      )}
      {!plugin && feedback}
      {!catalog && !loadError && <p role="status">{tr("正在加载插件…")}</p>}
      {catalog && (plugin?.theme ? <Suspense fallback={<p role="status">{tr("正在打开主题设置…")}</p>}><ThemeConfigPage key={selected + ":" + plugin.fingerprint}
        plugin={plugin} api={api} assetApi={themeApi} uploadsApi={themeUploadsApi} baseline={baseline} refresh={refresh} busy={busy} activePalette={currentTheme?.pluginId === selected ? currentTheme.id : undefined}
        leave={() => { if (!request.current && confirmLeave()) returnToHub(); }}
        toggle={() => toggle(plugin)} setDirty={setThemeDirty}
        useTheme={id => selectTheme(`plugin:${selected}:${id}`)} restoreTheme={() => selectTheme("tide")}
        save={(overrides: ThemeOverrides, activate) => update(selected, "/config", {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ config: { palettes: overrides } }),
        }, activate)}
        update={() => { if (confirmLeave()) void update(selected, "/update", { method: "POST" }).catch(() => {}); }}
        reload={() => { if (confirmLeave()) void update(selected, "/reload", { method: "POST" }).catch(() => {}); }}
        uninstall={() => uninstall(plugin)} feedback={feedback}
        source={plugin.update_source ? sourceLabels[plugin.update_source] : plugin.trust_level === "official" ? tr("内置") : tr("本地")} /></Suspense>
        : plugin ? <PluginConfigPage key={selected + ":" + plugin.fingerprint}
        plugin={plugin} api={api} busy={busy} leave={() => {
          if (!request.current && confirmLeave()) returnToHub();
        }}
        toggle={() => toggle(plugin)} initiallyOpenDocs={openDocs}
        patch={patch} setPatch={(change) => setDraft((previous) => ({
          fingerprint: plugin.fingerprint,
          patch: change(previous?.fingerprint === plugin.fingerprint ? previous.patch : emptyPatch),
        }))}
        reset={resetDraft} formVersion={formVersion}
        save={(patch) => update(selected, "/config", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        })}
        savePreferences={(prefsPatch) => update(selected, "/preferences", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(prefsPatch),
        })}
        toggleBundledSkill={(canonicalSlug, enabled) => mutate(async (signal) => {
          await api("skills/" + encodeURIComponent(canonicalSlug) + "/toggle", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled }),
            signal,
          });
          if (signal.aborted) return;
          setCatalog((previous) => previous && {
            ...previous,
            items: previous.items.map((item) => item.manifest.id !== selected ? item : {
              ...item,
              bundled_skills: item.bundled_skills?.map((sk) =>
                sk.slug === canonicalSlug ? { ...sk, enabled } : sk,
              ),
            }),
          });
          setStatus(enabled ? tr("已启用插件内置 Skill") : tr("已停用插件内置 Skill"));
        })}
        primary={actionButtons("primary")} secondary={actionButtons("secondary")}
        feedback={feedback} blockedAction={blockedAction && hasDraft}
        actionCopies={actionCopies?.id === selected ? actionCopies.items : undefined}
        runAction={runAction} canAct={canAct}
        source={plugin.update_source ? sourceLabels[plugin.update_source] : plugin.trust_level === "official" ? tr("内置") : tr("本地")}
        update={() => {
          if (confirmLeave()) void update(selected, "/update", { method: "POST" }).catch(() => {});
        }}
        uninstall={() => uninstall(plugin)} /> :
        <PluginHub catalog={catalog} busy={busy} api={api}
          open={open} toggle={toggle} focusOnReturn={focusHub.current} installExternal={installExternal}
          filters={filters} setFilters={setFilters} currentTheme={currentTheme} useTheme={selectTheme} restoreTheme={() => selectTheme("tide")}
          install={(id) => void update(id, "/install", { method: "POST" }).catch(() => {})} />)}
    </section>
  );
}
