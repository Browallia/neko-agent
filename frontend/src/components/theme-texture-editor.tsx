import { tr } from "../i18n/index.ts";
import { Check, ChevronRight, Copy, Image, MessageSquare, PanelLeft, PenLine, RotateCcw, Sparkles, TextCursorInput } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { areaKeys, areaLabel, areas, clean, currentPreset, editTexture, presets, type Area, type Texture, type Textures } from "../lib/theme-textures.ts";
import { safeCompiledCss, type ThemeOverrides } from "../lib/theme-runtime.ts";
import type { Api } from "./plugins.tsx";

type Preview = { package_preview: string; hand_preview: string; assets: string[] };
const empty: Preview = { package_preview: "", hand_preview: "", assets: [] };

export function useStylePreview(api: Api, pluginId: string, fingerprint: string, paletteId: string,
  hasPackage: boolean, { custom_css = "", disable_package_styles = false, textures = {} }: ThemeOverrides[string]) {
  const identity = `${pluginId}:${fingerprint}:${paletteId}`;
  const body = JSON.stringify({ palette_id: paletteId, fingerprint, css: custom_css, disable_package_styles, textures });
  const required = Boolean(custom_css.trim() || (hasPackage && !disable_package_styles));
  const [retry, setRetry] = useState(0);
  const key = `${identity}:${retry}:${body}`;
  const [result, setResult] = useState<{ key: string; error?: string; retryable?: boolean }>();
  const [last, setLast] = useState<{ identity: string; preview: Preview; hand: string }>();
  useEffect(() => {
    if (!required) {
      setLast(undefined);
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const timer = window.setTimeout(async () => {
      try {
        const response = await api(`plugins/${encodeURIComponent(pluginId)}/theme/validate-css`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body, signal,
        });
        if (!response.ok) throw Object.assign(new Error(), { status: response.status });
        const data = await response.json();
        if (signal.aborted) return;
        if (data.ok === false) {
          const { line, message } = data.diagnostic;
          setResult({ key, error: `${Number.isInteger(line) ? tr("第 {0} 行：", line) : ""}${message}` });
          return;
        }
        if (data.ok !== true || ![data.package_preview, data.hand_preview].every(css => css === "" || safeCompiledCss(css))
            || !Array.isArray(data.assets) || !data.assets.every((path: unknown) => typeof path === "string")) throw Error();
        setLast({ identity, preview: data, hand: custom_css });
        setResult({ key });
      } catch (error) {
        if (signal.aborted) return;
        const status = error instanceof Error && "status" in error ? error.status : undefined;
        if (status === 409) setResult({ key, error: tr("主题已更新，请重新打开设置。") });
        else if (status === 404) setResult({ key, error: tr("找不到这套主题配色，请重新打开设置。") });
        else setResult({ key, error: tr("暂时无法检查，请重试。"), retryable: true });
      }
    }, 400);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [api, identity, body, key, pluginId, required]);
  const now = result?.key === key ? result : undefined;
  const preview = required && last?.identity === identity ? last.preview : empty;
  return {
    preview: {
      package_preview: disable_package_styles ? "" : preview.package_preview,
      assets: disable_package_styles ? [] : preview.assets,
      hand_preview: custom_css.trim() ? preview.hand_preview : "",
    },
    lastHand: last?.identity === identity ? last.hand : "",
    pending: required && !now,
    error: required ? now?.error : undefined,
    retry: required && now?.retryable ? () => setRetry(attempt => attempt + 1) : undefined,
  };
}

export const areaIcons = { bubbles: MessageSquare, sidebar: PanelLeft, composer: TextCursorInput, canvas: Image, cards: Copy };
const hints = { get bubbles() { return tr("Neko 和你的消息框"); }, get sidebar() { return tr("左侧会话与导航"); }, get composer() { return tr("底部打字与发送框"); }, get canvas() { return tr("聊天页整体底色"); }, get cards() { return tr("对话里的信息小卡片"); } };
const edgeChoices = () => [["fine", tr("极细浅边")], ["tide", tr("清透微光")], ["warm", tr("暖色细边")]] as const;

export function areaFinish(area: Area, textures: Textures) {
  return !textures[area] ? tr("沿用默认") : currentPreset(area, textures[area])?.label ?? tr("已微调");
}

function Slider({ label, ends, max, value, set }: {
  label: string; ends: [string, string]; max: number; value: number; set: (value: number) => void;
}) {
  const id = useId();
  const text = !value ? ends[0] : value < max * .4 ? tr("轻微") : value < max * .75 ? tr("柔和") : ends[1];
  return <div className="texture-slider">
    <label htmlFor={id}>{label}<span aria-hidden="true">{text}</span></label>
    <input id={id} type="range" min={0} max={max} value={value} aria-valuetext={text}
      onChange={event => set(event.target.valueAsNumber)} />
    <div aria-hidden="true"><span>{ends[0]}</span><span>{ends[1]}</span></div>
  </div>;
}

export function TextureEditor({ expanded, setExpanded, area, setArea, delta, change, validation, hasPackage, busy, showPreview }: {
  expanded: boolean; setExpanded: (value: boolean) => void; area: Area; setArea: (area: Area) => void;
  delta: ThemeOverrides[string]; change: (override: ThemeOverrides[string]) => void;
  validation: ReturnType<typeof useStylePreview>; hasPackage: boolean; busy: boolean; showPreview: () => void;
}) {
  const [writing, setWriting] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const textures = delta.textures ?? {};
  const hand = delta.custom_css ?? "";
  const { label, role } = areas[area];
  const value = textures[area] ?? clean;
  const preset = currentPreset(area, value);
  const custom = Object.keys(textures).length > 0 || Boolean(hand || delta.disable_package_styles);
  const panel = useId(), drawer = useId(), notice = useId();
  const setTexture = (value?: Texture) => change({ textures: editTexture(textures, area, value) });
  const starter = (name: string) => `${name} {\n  \n}`;
  const append = (text: string) => hand.trimEnd() ? `${hand.trimEnd()}\n\n${text}` : text;

  function pick(key: Area, fill = false) {
    setArea(key);
    if (fill) {
      const heading = areas[key].label;
      const block = `${heading} {`;
      const existing = hand.indexOf(block);
      const text = existing < 0 ? append(starter(heading)) : hand;
      if (text !== hand) change({ custom_css: text });
      const bodyStart = (existing < 0 ? text.lastIndexOf(block) : existing) + block.length;
      const indent = text.slice(bodyStart).match(/^[ \t]*(?:\r?\n[ \t]*)?/)?.[0].length ?? 0;
      const cursor = bodyStart + indent;
      // Focus during the tap; place the cursor after React updates the textarea value.
      editor.current?.focus();
      requestAnimationFrame(() => { editor.current?.setSelectionRange(cursor, cursor); });
    }
  }
  const snippets = [
    ...(areas[area].blur ? [[tr("毛玻璃效果"), "backdrop-filter: blur(14px);"]] : []),
    [tr("柔和渐变"), "background-image: linear-gradient(145deg, #a8d2c355, transparent);"],
    ...(role === "canvas" ? [] : [[tr("细细描边"), role === "panel" ? "border-right: 1px solid #599c8a33;" :
      area === "bubbles" ? "border: 1px solid #599c8a33;" : "border-color: #599c8a33;"]]),
  ];

  return <section className="texture-panel" data-open={expanded || undefined}>
    <div className="texture-heading">
      <button type="button" className="texture-toggle" aria-expanded={expanded} aria-controls={panel} onClick={() => setExpanded(!expanded)}>
        <span className="texture-badge"><Sparkles size={19} /></span>
        <span><strong>{tr("进阶质感与微调")}</strong><small>{tr("想加点柔雾、光影，或换个气泡边框？")}</small></span>
        <ChevronRight size={17} className="texture-chevron" />
      </button>
    </div>
    <div id={panel} hidden={!expanded} className="texture-body">
      <fieldset disabled={busy}>
        <div className="texture-step">
          <h3><b>1</b> {tr("选你要改的部位")}</h3>
          <button type="button" className="pill texture-view-link" onClick={showPreview}>{tr("查看预览")}</button>
        </div>
        <div className="texture-areas" role="group" aria-label={tr("选择部位")}>{areaKeys.map(key => {
          const Icon = areaIcons[key];
          return <button type="button" key={key} aria-pressed={area === key} onClick={() => pick(key)}>
            <span className="texture-area-icon"><Icon size={15} /></span>{area === key && <Check className="texture-check" size={14} />}
            <strong>{areaLabel(key)}</strong><small>{hints[key]}</small>
          </button>;
        })}</div>
        <div className="texture-settings">
          <div className="texture-step"><h3><b>2</b> {role === "canvas" ? tr("给背景换个风格") : tr("一键套风格，或拖滑块细调")}</h3><strong>{areaLabel(area)}</strong></div>
          <div className="texture-presets" role="group" aria-label={tr("质感预设")}>{presets.map(item =>
            <button type="button" key={item.id} aria-pressed={preset?.id === item.id} onClick={() => setTexture(item.value)}>
              <span aria-hidden="true" className={`texture-swatch texture-swatch-${item.id}`}><i /></span>
              <strong>{item.label}</strong><small>{item.hint}</small>
            </button>)}</div>
          {role === "canvas" ? <p className="texture-area-note">{tr("背景只调底色和氛围，不加边框或阴影。")}</p> : <div className="texture-sliders">
            <Slider label={tr("毛玻璃模糊度")} max={16} value={value.blur} ends={[tr("清晰"), tr("浓雾")]}
              set={blur => setTexture({ ...value, blur })} />
            <Slider label={tr("背景透亮度")} max={38} value={value.light} ends={[tr("实心不透"), tr("轻盈通透")]}
              set={light => setTexture({ ...value, light })} />
            {role === "surface" && <Slider label={tr("阴影深浅")} max={20} value={value.shadow} ends={[tr("平贴画面"), tr("立体柔光")]}
              set={shadow => setTexture({ ...value, shadow })} />}
            <div className="texture-slider texture-edge">
              <button type="button" role="switch" aria-checked={value.edge !== "off"} onClick={() => setTexture({ ...value, edge: value.edge === "off" ? "tide" : "off" })}>
                <strong>{area === "bubbles" ? tr("气泡描边") : role === "panel" ? tr("右侧分隔线") : tr("细边框")}</strong><i aria-hidden="true" />
              </button>
              <div role="group" aria-label={tr("描边风格")}>{edgeChoices().map(([edge, text]) =>
                <button type="button" key={edge} aria-pressed={value.edge === edge} onClick={() => setTexture({ ...value, edge })}>{text}</button>)}</div>
            </div>
          </div>}
          <div className="texture-resets">
            <button type="button" title={tr("只还原这个部位的滑块和预设")} className="pill" disabled={!textures[area]} onClick={() => setTexture()}><RotateCcw size={14} />{tr("还原此部位")}</button>
            <button type="button" className="pill" disabled={!custom} onClick={() => change({ textures: {}, custom_css: "", disable_package_styles: false })}>{tr("还原全部质感")}</button>
          </div>
        </div>
        {hasPackage && <label className="texture-package"><input type="checkbox" checked={!delta.disable_package_styles}
          onChange={event => change({ disable_package_styles: !event.target.checked })} />{tr("保留主题自带效果")}</label>}
        <div className="texture-drawer">
          <button type="button" className="texture-drawer-toggle" aria-expanded={writing} aria-controls={drawer} onClick={() => setWriting(!writing)}>
            <PenLine size={15} /><strong>{tr("自己写样式")}</strong><ChevronRight size={15} className="texture-chevron" />
          </button>
          <div id={drawer} hidden={!writing} className="texture-drawer-body">
            {writing && <>
              <p>{tr("点选部位填好开头，也可以直接加入常用效果。手写效果通过检查后会显示在预览里，也可能盖过同一部位的滑块效果。")}</p>
              <div className="texture-chips" role="group" aria-label={tr("填入部位开头")}>{areaKeys.map(key =>
                <button type="button" className="pill" key={key} aria-pressed={area === key} onClick={() => pick(key, true)}>{areaLabel(key)}</button>)}</div>
              <div className="texture-chips" role="group" aria-label={tr("常用效果")}>{snippets.map(([text, declaration]) =>
                <button type="button" className="pill" key={text} onClick={() => {
                  const empty = starter(label), block = `${label} {\n  ${declaration}\n}`;
                  change({ custom_css: hand.includes(empty) ? hand.replace(empty, block) : append(block) });
                }}>＋ {text}</button>)}</div>
              <label className="texture-editor-label" htmlFor={drawer + "-text"}>{tr("当前编写部位：")}{areaLabel(area)}</label>
              <textarea id={drawer + "-text"} ref={editor} rows={6} value={hand} spellCheck={false} maxLength={16384}
                placeholder={starter(label)} aria-describedby={notice} aria-invalid={Boolean(validation.error)}
                onChange={event => change({ custom_css: event.target.value })} />
              <div className="texture-chips">
                <button type="button" className="pill" disabled={!hand} onClick={() => change({ custom_css: "" })}>{tr("清空手写")}</button>
                {validation.error && validation.lastHand && validation.lastHand !== hand &&
                  <button type="button" className="pill" onClick={() => change({ custom_css: validation.lastHand })}>{tr("撤回未通过的改动")}</button>}
              </div>
            </>}
          </div>
        </div>
        {(writing || validation.error || validation.pending) && <p id={notice} role="status" className="texture-notice" data-warning={!!validation.error || undefined}>
          {validation.error ?? (validation.pending ? tr("正在检查效果…") : hand.trim() ? tr("检查通过，已同步到预览。") : tr("登录和确认等重要操作不受这些改动影响。"))}
          {validation.retry && <button type="button" className="pill" onClick={validation.retry}>{tr("重试")}</button>}
        </p>}
      </fieldset>
    </div>
  </section>;
}
