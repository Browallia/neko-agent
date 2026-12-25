import { ArrowUp, Cat, ShieldCheck, Sparkles } from "lucide-react";
import type { ReactNode, Ref } from "react";
import { areaKeys, areas, type Area, type Textures } from "../lib/theme-textures.ts";
import type { ResolvedTheme } from "../lib/theme.ts";
import { areaFinish, areaIcons } from "./theme-texture-editor.tsx";

export function ThemePreview({ previewRef, mode, setMode, area, expanded, textures, previewId, styles, asset,
  name, line, cat, warning, message }: {
  previewRef: Ref<HTMLDivElement>; mode: ResolvedTheme; setMode: (mode: ResolvedTheme) => void;
  area: Area; expanded: boolean; textures: Textures; previewId: string; styles: string;
  asset: (slot: string) => string | undefined; name: string; line?: string; cat: boolean;
  warning: boolean; message: string;
}) {
  function sample(key: Area, children: ReactNode) {
    const active = expanded && area === key;
    return <div className={`theme-mini-target theme-mini-target-${key}`} data-preview-active={active || undefined}>
      {active && <span className="theme-mini-tag"><Sparkles size={11} />正在调整：{areas[key].label}</span>}
      {children}
    </div>;
  }
  return <div className="theme-preview-column" ref={previewRef}>
    <section className="theme-preview" aria-label="即时预览">
      <div className="theme-preview-bar"><strong><Sparkles size={16} />即时预览</strong>
        <div className="theme-segment">{(["light", "dark"] as const).map(id =>
          <button type="button" key={id} aria-pressed={id === mode} onClick={() => setMode(id)}>{id === "light" ? "浅色" : "深色"}</button>)}</div>
      </div>
      {expanded && <div className="theme-preview-focus" role="status"><span>当前高亮：{areas[area].label}</span><strong>{areaFinish(area, textures)}</strong></div>}
      {expanded && !!textures[area]?.blur && <p className="theme-preview-motion-note">系统已关闭模糊效果，其他质感仍可预览。</p>}
      <style>{styles}</style>
      <div className="theme-preview-stage" data-theme-preview={previewId} data-neko-theme-preview="" data-resolved-theme={mode}>
        {sample("canvas", <div className="theme-mini-shell" data-neko-part="shell">
          {sample("sidebar", <div className="theme-mini-sidebar" data-neko-part="sidebar">
            <div className="theme-mini-brand"><img src={asset("avatar")} alt="" />Neko</div>
            <span className="theme-mini-current">会议</span><span>灵感</span>
            <img className="theme-mini-cat" src={asset(mode === "dark" ? "sidebar_rest_dark" : "sidebar_rest_light")} alt="" />
          </div>)}
          <div className="theme-mini-chat" data-neko-part="chat-thread">
            <div className="theme-mini-header" data-neko-part="header"><strong>Neko 聊天窗口</strong><small>{name}</small></div>
            {sample("bubbles", <div className="theme-mini-bubbles">
              <p className="theme-mini-user" data-neko-part="bubble-user">帮我整理下午的会议要点。</p>
              <div className="theme-mini-reply"><img src={asset("avatar")} alt="" />
                <div className="theme-mini-assistant" data-neko-part="bubble-assistant">
                  <p className="theme-preview-thinking" data-neko-part="thinking">{cat && <Cat size={13} />}{line || "理清思路，马上给你答复…"}</p>
                  <div data-neko-part="md-root"><p>好的，已整理出 3 条结论和待跟进事项。</p></div>
                </div>
              </div>
            </div>)}
            {expanded && (area === "cards" || textures.cards) && sample("cards", <div className="theme-mini-card" data-neko-part="viz-card">会议纪要 · 3 项待跟进</div>)}
            {sample("composer", <div className="theme-mini-composer" data-neko-part="composer"><span>给 Neko 发消息…</span><i aria-hidden="true"><ArrowUp size={13} /></i></div>)}
          </div>
        </div>)}
      </div>
      <div className="theme-preview-contrast" data-warning={warning || undefined} aria-live="polite">{message}</div>
    </section>
    {expanded && <div className="texture-overview">
      <section className="theme-form-group"><h3>各部位质感一览</h3>
        <ul>{areaKeys.map(key => {
          const Icon = areaIcons[key];
          return <li key={key} data-active={area === key || undefined}><Icon size={14} />{areas[key].label}<small>{areaFinish(key, textures)}</small></li>;
        })}</ul>
      </section>
      <p><ShieldCheck size={16} /><span><strong>放心调，不会弄坏页面</strong><br />预览不会改动当前外观。随时可以还原，也可以切回默认主题。</span></p>
    </div>}
  </div>;
}
