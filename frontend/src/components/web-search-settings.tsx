import { SettingsSection } from "./settings-section";
import { tr } from "../i18n/index.ts";
import { useEffect, useState } from "react";
import { permissionDescription, permissionLabel, type ExecutionPermissionMode } from "../lib/execution-permissions";

export type WebSearchPreferences = {
  trusted_event_source?: string;
  trusted_event_repos?: string;
  trusted_event_authors?: string;
  event_review_sources?: Record<string, string>;
  execution_permission_mode?: string;
  intranet_access?: string;
  intranet_allowlist?: string;
  web_search_mode?: string;
  web_search_provider?: string;
  web_search_searxng_base_url?: string;
  web_search_tavily_api_key_configured?: boolean;
  web_search_brave_api_key_configured?: boolean;
};

export function WebSearchSettings({
  settings,
  busy,
  save,
}: {
  settings?: WebSearchPreferences;
  busy: boolean;
  save: (patch: Record<string, string>) => Promise<boolean>;
}) {
  const initialAccess = settings?.execution_permission_mode === "full_access" ? "full_access" : "standard";
  const initialLocal = settings?.intranet_access || (initialAccess === "full_access" ? "allow_all" : "off");
  const [access, setAccess] = useState<ExecutionPermissionMode>(initialAccess);
  const [local, setLocal] = useState(initialLocal);
  const [hosts, setHosts] = useState(settings?.intranet_allowlist || "");
  const [source, setSource] = useState(settings?.trusted_event_source || "");
  const [repos, setRepos] = useState(settings?.trusted_event_repos || "");
  const [authors, setAuthors] = useState(settings?.trusted_event_authors || "");
  useEffect(() => {
    setSource(settings?.trusted_event_source || "");
    setRepos(settings?.trusted_event_repos || "");
    setAuthors(settings?.trusted_event_authors || "");
  }, [settings?.trusted_event_source, settings?.trusted_event_repos, settings?.trusted_event_authors]);
  const [mode, setMode] = useState(settings?.web_search_mode ?? "auto");
  const [provider, setProvider] = useState(settings?.web_search_provider ?? "duckduckgo");
  const [url, setUrl] = useState(settings?.web_search_searxng_base_url ?? "");
  const [key, setKey] = useState("");
  // Reconcile changed server values, not each new snapshot object or unrelated setting.
  useEffect(() => {
    setAccess(initialAccess);
    setLocal(initialLocal);
    setHosts(settings?.intranet_allowlist || "");
  }, [initialAccess, initialLocal, settings?.intranet_allowlist]);
  useEffect(() => {
    setMode(settings?.web_search_mode ?? "auto");
    setProvider(settings?.web_search_provider ?? "duckduckgo");
    setUrl(settings?.web_search_searxng_base_url ?? "");
    setKey("");
  }, [settings?.web_search_mode, settings?.web_search_provider, settings?.web_search_searxng_base_url]);
  const keyField = provider === "tavily" ? "web_search_tavily_api_key" : "web_search_brave_api_key";
  const hasKey = provider === "tavily"
    ? settings?.web_search_tavily_api_key_configured
    : settings?.web_search_brave_api_key_configured;
  const editable = mode === "auto" || mode === "builtin";
  const usesKey = provider === "tavily" || provider === "brave";

  async function submit(clearKey = false) {
    const patch: Record<string, string> = {
      web_search_mode: mode,
      web_search_provider: provider,
    };
    if (!clearKey && (access !== initialAccess || local !== initialLocal || hosts !== (settings?.intranet_allowlist || ""))) {
      patch.execution_permission_mode = access;
      patch.intranet_access = local;
      patch.intranet_allowlist = hosts;
    }
    if (!clearKey) {
      if (source !== (settings?.trusted_event_source || "")) patch.trusted_event_source = source;
      if (repos !== (settings?.trusted_event_repos || "")) patch.trusted_event_repos = repos;
      if (authors !== (settings?.trusted_event_authors || "")) patch.trusted_event_authors = authors;
    }
    if (editable && provider === "searxng") patch.web_search_searxng_base_url = url.trim();
    if (editable && usesKey && (key.trim() || clearKey)) patch[keyField] = clearKey ? "" : key.trim();
    if (await save(patch)) setKey("");
  }

  const savedMode = settings?.web_search_mode;
  const network = savedMode === "off" ? tr("离线") : savedMode === "native" ? tr("原生搜索")
    : savedMode === "builtin" ? tr("内置搜索") : tr("自动联网");
  const permission = permissionLabel(initialAccess);
  return <SettingsSection id="web-search" label={tr("访问权限与联网")} value={`${permission} · ${network}`}>
    <form className="card web-search-settings" onSubmit={(event) => {
      event.preventDefault();
      void submit();
    }}>
      <label>
        <span>{tr("执行权限模式")}</span>
        <select value={access} onChange={event => {
          const next = event.target.value === "full_access" ? "full_access" : "standard";
          setAccess(next);
          setLocal(next === "full_access" ? "allow_all" : "off");
        }}>
          <option value="standard">{permissionLabel("standard")}</option>
          <option value="full_access">{permissionLabel("full_access")}</option>
        </select>
      </label>
      <p>{permissionDescription(access)}</p>
      <label>
        <span>{tr("内置工具：内网与回环访问")}</span>
        <select value={local} onChange={event => setLocal(event.target.value)}>
          <option value="off">{tr("关闭")}</option>
          <option value="allowlist">{tr("仅允许可信地址")}</option>
          <option value="allow_all">{tr("允许所有内网与回环地址")}</option>
        </select>
      </label>
      {local === "allowlist" && <label>
        <span>{tr("可信域名或 IP（逗号分隔，不含端口）")}</span>
        <input value={hosts} maxLength={4096} onChange={event => setHosts(event.target.value)} />
      </label>}
      <label>
        <span>{tr("联网模式")}</span>
        <select value={mode} onChange={(event) => setMode(event.target.value)}>
          <option value="auto">{tr("优先用模型自带搜索")}</option>
          <option value="native">{tr("仅用模型自带搜索")}</option>
          <option value="builtin">{tr("仅让 Neko 代为搜索")}</option>
          <option value="off">{tr("关闭")}</option>
        </select>
      </label>
      <p>{tr("模型自带搜索由模型服务提供；Neko 也可以通过下方选定的服务代为搜索网页。")}</p>
      {editable && <>
        <label>
          <span>{tr("Neko 使用的搜索服务")}</span>
          <select value={provider} onChange={(event) => {
            setProvider(event.target.value);
            setKey("");
          }}>
            <option value="duckduckgo">{tr("DuckDuckGo · 无需密钥")}</option>
            <option value="searxng">SearXNG</option>
            <option value="tavily">Tavily</option>
            <option value="brave">Brave</option>
          </select>
        </label>
        {provider === "searxng" && <label>
          <span>{tr("自建 SearXNG 搜索服务的地址")}</span>
          <input type="url" value={url} onChange={(event) => setUrl(event.target.value)}
            placeholder="https://search.example.org" maxLength={2048} required />
        </label>}
        {usesKey && <>
          <label>
            <span>{tr("搜索服务密钥")}</span>
            <input type="password" autoComplete="new-password" value={key}
              maxLength={512} onChange={(event) => setKey(event.target.value)}
              placeholder={hasKey ? tr("已配置，留空保留") : tr("粘贴搜索服务提供的密钥")} />
          </label>
          <a href={provider === "tavily" ? "https://app.tavily.com/" : "https://brave.com/search/api/"}
            target="_blank" rel="noopener noreferrer">{tr("前往")} {provider === "tavily" ? "Tavily" : "Brave"} {tr("官网获取密钥 ↗")}</a>
        </>}
      </>}
      <details>
        <summary>{tr("可信 PR 的只读联网评审")}</summary>
        <p>{tr("默认关闭。仅信任所选插件版本中精确匹配的 GitHub.com 来源仓库或 PR 作者。工具只能读取公开资料，不能读取私有源码或执行本机命令。搜索词和抓取地址可能泄露评审内容；请勿对私有或敏感 PR 启用，包括通过作者名单匹配的 PR。")}</p>
        {!editable && <p>{tr("请将联网模式设为「优先用模型自带搜索」或「仅让 Neko 代为搜索」，可信 PR 才能使用内置联网工具。")}</p>}
        <label><span>{tr("评审来源")}</span><select value={source} onChange={e => setSource(e.target.value)}>
          <option value="">{tr("关闭")}</option>
          {source && !settings?.event_review_sources?.[source] && <option value={source}>{tr("来源已更改，请重新选择")}</option>}
          {Object.entries(settings?.event_review_sources || {}).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select></label>
        <label><span>{tr("可信来源仓库（逗号分隔）")}</span><input value={repos} maxLength={4096} placeholder="owner/repo" onChange={e => setRepos(e.target.value)} /></label>
        <label><span>{tr("可信 PR 作者（逗号分隔）")}</span><input value={authors} maxLength={4096} onChange={e => setAuthors(e.target.value)} /></label>
      </details>
      <div className="web-search-actions">
        <button type="submit" className="primary" disabled={busy}>{tr("保存联网设置")}</button>
        {editable && usesKey && hasKey &&
          <button type="button" disabled={busy} onClick={() => void submit(true)}>{tr("清除密钥")}</button>}
      </div>
    </form>
  </SettingsSection>;
}
