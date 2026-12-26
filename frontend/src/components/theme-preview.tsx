import { tr } from "../i18n/index.ts";
import { ArrowUp, Cat, ShieldCheck, Sparkles } from "lucide-react";
import type { ReactNode, Ref } from "react";
import { areaKeys, areaLabel, type Area, type Textures } from "../lib/theme-textures.ts";
import type { ResolvedTheme } from "../lib/theme.ts";
import { areaFinish, areaIcons } from "./theme-texture-editor.tsx";

export function ThemePreview({ previewRef, mode, setMode, area, expanded, textures, previewId, styles, asset,
  name, line, cat, warning, message, wallpaper, scope, compare }: {
  previewRef: Ref<HTMLDivElement>; mode: ResolvedTheme; setMode: (mode: ResolvedTheme) => void;
  area: Area; expanded: boolean; textures: Textures; previewId: string; styles: string;
  asset: (slot: string) => string | undefined; name: string; line?: string; cat: boolean;
  warning: boolean; message: string;
  wallpaper: boolean; scope: "chat" | "window";
  compare?: { mode: ResolvedTheme; wallpaper: boolean; veil?: number };
}) {
  function sample(key: Area, children: ReactNode, primary = true) {
    const active = primary && expanded && area === key;
    return <div className={`theme-mini-target theme-mini-target-${key}`} data-preview-active={active || undefined}>
      {active && <span className="theme-mini-tag"><Sparkles size={11} />{tr("正在调整：")}{areaLabel(key)}</span>}
      {children}
    </div>;
  }
  function stage(mode: ResolvedTheme, id: string, wallpaper: boolean, primary: boolean) {
    return <div className="theme-preview-stage" data-theme-preview={id} data-neko-theme-preview="" data-resolved-theme={mode} data-mini-wallpaper={wallpaper ? scope : undefined}>
        {sample("canvas", <div className="theme-mini-shell" data-neko-part="shell">
          {wallpaper && scope === "window" && <div className="neko-wallpaper" aria-hidden="true" />}
          {sample("sidebar", <div className="theme-mini-sidebar" data-neko-part="sidebar">
            <div className="theme-mini-brand"><img src={asset("avatar")} alt="" />Neko</div>
            <span className="theme-mini-current">{tr("会议")}</span><span>{tr("灵感")}</span>
            <img className="theme-mini-cat" src={asset(mode === "dark" ? "sidebar_rest_dark" : "sidebar_rest_light")} alt="" />
          </div>, primary)}
          <div className="theme-mini-chat" data-neko-part="chat-thread">
            {wallpaper && scope === "chat" && <div className="neko-wallpaper" aria-hidden="true" />}
            <div className="theme-mini-header" data-neko-part="header"><strong>{tr("Neko 聊天窗口")}</strong><small>{name}</small></div>
            {sample("bubbles", <div className="theme-mini-bubbles">
              {wallpaper && <time>{tr("今天 14:32")}</time>}
              <p className="theme-mini-user" data-neko-part="bubble-user">{tr("帮我整理下午的会议要点。")}</p>
              <div className="theme-mini-reply"><img src={asset("avatar")} alt="" />
                <div className="theme-mini-assistant" data-neko-part="bubble-assistant">
                  <p className="theme-preview-thinking" data-neko-part="thinking">{cat && <Cat size={13} />}{line || tr("理清思路，马上给你答复…")}</p>
                  <div data-neko-part="md-root"><p>{tr("好的，已整理出 3 条结论和待跟进事项。")}</p></div>
                </div>
              </div>
            </div>, primary)}
            {primary && expanded && (area === "cards" || textures.cards) && sample("cards", <div className="theme-mini-card" data-neko-part="viz-card">{tr("会议纪要 · 3 项待跟进")}</div>)}
            {sample("composer", <div className="theme-mini-composer" data-neko-part="composer"><span>{tr("给 Neko 发消息…")}</span><i aria-hidden="true"><ArrowUp size={13} /></i></div>, primary)}
          </div>
        </div>, primary)}
      </div>;
  }
  return <div className="theme-preview-column" ref={previewRef}>
    <section className="theme-preview" aria-label={tr("即时预览")}>
      <div className="theme-preview-bar"><strong><Sparkles size={16} />{tr("即时预览")}</strong>
        <div className="theme-segment">{(["light", "dark"] as const).map(id =>
          <button type="button" key={id} aria-pressed={id === mode} onClick={() => setMode(id)}>{id === "light" ? tr("浅色") : tr("深色")}</button>)}</div>
      </div>
      {expanded && <div className="theme-preview-focus" role="status"><span>{tr("当前高亮：")}{areaLabel(area)}</span><strong>{areaFinish(area, textures)}</strong></div>}
      {expanded && !!textures[area]?.blur && <p className="theme-preview-motion-note">{tr("系统已关闭模糊效果，其他质感仍可预览。")}</p>}
      <style>{styles}</style>
      {stage(mode, previewId, wallpaper, true)}
      <div className="theme-preview-contrast" data-warning={warning || undefined} aria-live="polite"><span>{message}</span>{wallpaper && <small>{tr("已开启自动底板")}</small>}</div>
    </section>
    {compare && <section className="theme-preview theme-wallpaper-compare" aria-label={tr("另一种模式预览")}>
      <div className="theme-preview-bar"><strong>{compare.mode === "dark" ? tr("深色") : tr("浅色")}{tr("模式效果")}</strong>
        {compare.wallpaper && <small>{tr("背景遮罩 ·")} {compare.veil}%</small>}</div>
      {stage(compare.mode, previewId + "compare", compare.wallpaper, false)}
    </section>}
    {expanded && <div className="texture-overview">
      <section className="theme-form-group"><h3>{tr("各部位质感一览")}</h3>
        <ul>{areaKeys.map(key => {
          const Icon = areaIcons[key];
          return <li key={key} data-active={area === key || undefined}><Icon size={14} />{areaLabel(key)}<small>{areaFinish(key, textures)}</small></li>;
        })}</ul>
      </section>
      <p><ShieldCheck size={16} /><span><strong>{tr("放心调，不会弄坏页面")}</strong><br />{tr("预览不会改动当前外观。随时可以还原，也可以切回默认主题。")}</span></p>
    </div>}
  </div>;
}
