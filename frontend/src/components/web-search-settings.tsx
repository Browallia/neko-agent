import { tr } from "../i18n/index.ts";
import { useState } from "react";

export type WebSearchPreferences = {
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
  const [mode, setMode] = useState(settings?.web_search_mode ?? "auto");
  const [provider, setProvider] = useState(settings?.web_search_provider ?? "duckduckgo");
  const [url, setUrl] = useState(settings?.web_search_searxng_base_url ?? "");
  const [key, setKey] = useState("");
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
    if (editable && provider === "searxng") patch.web_search_searxng_base_url = url.trim();
    if (editable && usesKey && (key.trim() || clearKey)) patch[keyField] = clearKey ? "" : key.trim();
    if (await save(patch)) setKey("");
  }

  return (
    <form className="card web-search-settings" onSubmit={(event) => {
      event.preventDefault();
      void submit();
    }}>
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
      <div className="web-search-actions">
        <button type="submit" className="primary" disabled={busy}>{tr("保存联网设置")}</button>
        {editable && usesKey && hasKey &&
          <button type="button" disabled={busy} onClick={() => void submit(true)}>{tr("清除密钥")}</button>}
      </div>
    </form>
  );
}
