import { digestSensitivityLabels, type DigestSensitivity } from "../lib/dream-types.ts";
import { currentResolvedTheme } from "../lib/theme";
import { ArrowLeft, BookOpen, LockKeyhole, ShieldCheck, X } from "lucide-react";
import { useEffect, useId, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode } from "react";
import { hasPluginDiagnostics, PluginStatusPanel } from "./plugin-status-panel";
import { PluginDocsPanel, matchesConfig } from "./plugin-docs-drawer";
import { PluginCopyItems, PluginSetupGuide } from "./plugin-setup-guide";
import type { PluginViewCardData } from "../lib/chat-types";
import { PluginViewCard, type ViewRenderFetcher } from "./plugin-view-card";
import type {
  Api,
  EnumLabels,
  Field,
  Patch,
  Plugin,
  PluginHostPreferences,
  PluginViewItemPref,
  PluginViewMeta,
  Scalar,
  Value,
} from "./plugins";

export const emptyPatch: Patch = { config: {}, clear_secrets: [] };

export function effectiveConfig(plugin?: Plugin, patch = emptyPatch) {
  const config = { ...plugin?.config, ...patch.config };
  for (const [key, field] of Object.entries(plugin?.manifest.config_schema?.properties ?? {})) {
    if (!(key in config) && field.default !== undefined) config[key] = field.default;
  }
  return config;
}

export function dirty(patch: Patch) {
  return Object.keys(patch.config).length > 0 || patch.clear_secrets.length > 0;
}

const statusLabels = {
  disabled: "已停用",
  needs_config: "待配置",
  active: "运行中",
  degraded: "运行异常",
};

const eventLabels: EnumLabels = {
  "subtask.completed": "后台子任务完成",
  "subtask.failed": "后台子任务失败",
  "subtask.stalled": "子任务卡住提醒",
  "subtask.*": "所有子任务事件",
  "echo.due": "复盘(Echo)到期",
  "todo.due": "待办到期",
  "approval.required": "需要安全审批",
  "decision.required": "需要用户决策",
  "dreaming.report_ready": "梦境报告已生成",
  "briefing.morning": "每日早报已生成",
  "briefing.weekly_ready": "每周报告已生成",
};

const capabilityLabels: EnumLabels = {
  api: "插件接口",
  attention: "主会话提醒",
  channel: "消息通道",
  hooks: "事件响应",
  tools: "助手工具",
  runtime_provider: "自定义执行器",
  ui_slots: "界面扩展",
  webhooks: "接收外部回调",
  service: "后台服务",
  skills: "内置技能",
  briefing: "每日/每周简报",
  digest: "摘要与 Dreaming 事实",
  views: "交互式看板",
};

const permissionLabels: EnumLabels = {
  "network:outbound": "可向外部服务发起网络请求",
  "network:outbound:*": "可向任意域名发起网络请求",
  "network:loopback": "可访问本机回环地址（127.0.0.1 / localhost）",
  "network:private": "可向局域网或私有 VPN 发起 HTTPS 请求",
  "secrets:own": "可读取和管理此插件自己的密钥与令牌",
  "attention:publish": "可向主会话发布提醒和待确认事项",
  "runtime:invoke": "可调用宿主的模型运行时执行任务",
  "runtime:provider": "可注册模型执行器",
  "runtime:codex_profile": "可使用隔离的 Codex 配置",
  "storage:own": "可读写此插件自己的本地数据",
  "host:info": "可读取 Neko 宿主运行信息",
  "http:webhook": "可通过专用回调地址接收外部请求",
  "webhooks:ingress": "可通过专用回调地址接收外部请求",
};

function getLabel(labels: EnumLabels | undefined, key: string) {
  const label = labels && Object.hasOwn(labels, key) ? labels[key] : undefined;
  return typeof label === "string" ? label.trim() : "";
}

function optionLabel(field: Field, option: Scalar) {
  const key = String(option);
  const label = getLabel(field["x-enum-labels"], key) || getLabel(field.items?.["x-enum-labels"], key);
  if (label) return label;
  if (typeof option === "boolean") return option ? "开启" : "关闭";
  return getLabel(eventLabels, key) || getLabel(capabilityLabels, key) || key || "关闭";
}

export function permissionLabel(permission: string) {
  const label = getLabel(permissionLabels, permission);
  if (label) return label;
  const [category, action, target] = permission.split(":");
  switch (`${category}:${action}`) {
    case "network:outbound": return `可向 ${target} 发起网络请求`;
    case "events:subscribe": return `可订阅事件「${getLabel(eventLabels, target) || target}」`;
    case "process:spawn": return target === "*" ? "可启动外部程序" : `可启动 ${target} 程序`;
    default: return "插件声明的其他权限";
  }
}

function fieldHeading(name: string, field: Field, required: boolean) {
  const title = field.title?.trim() || name;
  return <>{title}{required && <span className="plugin-required">必填</span>}</>;
}

function fieldDescription(field: Field, id: string) {
  if (!field.description) return null;
  return <small className="plugin-field-description" id={id}>{field.description}</small>;
}

function OptionField({ name, field, required, value, onChange }: {
  name: string;
  field: Field;
  required: boolean;
  value: Value | undefined;
  onChange: (value: Value) => void;
}) {
  const id = useId();
  const heading = fieldHeading(name, field, required);
  const widget = field["x-widget"];
  const placeholder = field["x-placeholder"];
  const canonicalArrayText = Array.isArray(value) ? value.join("\n") : "";
  const [arrayText, setArrayText] = useState<{ text: string; canonical: string }>();
  useEffect(() => {
    setArrayText((previous) => previous?.canonical === canonicalArrayText ? previous : undefined);
  }, [canonicalArrayText]);
  const descriptionId = field.description ? id + "-description" : undefined;
  const description = descriptionId && fieldDescription(field, descriptionId);
  const accessible = {
    id,
    "aria-describedby": descriptionId,
  };
  if (field.type === "array" && field.items?.enum) {
    const checked = Array.isArray(value) ? value : [];
    return (
      <fieldset className="plugin-options" aria-describedby={descriptionId}>
        <legend>{heading}</legend>
        {description}
        <div className="plugin-option-list">
          {field.items.enum.map((option) =>
            <label key={JSON.stringify(option)}>
              <input type="checkbox" checked={checked.includes(option)}
                onChange={(event) => onChange(event.target.checked
                  ? [...checked, option] : checked.filter((item) => item !== option))} />
              {optionLabel(field, option)}
            </label>
          )}
        </div>
      </fieldset>
    );
  }
  const options = field.enum;
  const selected = options?.findIndex((option) => option === value) ?? -1;
  if (widget === "segmented" && options) {
    return <fieldset className="plugin-options plugin-scheme" aria-describedby={descriptionId}>
      <legend>{heading}</legend>
      {description}
      <div className="plugin-segmented">
        {options.map((option, index) => (
          <label key={JSON.stringify(option)}>
            <input type="radio" name={id} checked={selected === index}
              onChange={() => onChange(option)} />
            <span>{optionLabel(field, option)}</span>
          </label>
        ))}
      </div>
    </fieldset>;
  }
  const number = field.type === "number" || field.type === "integer";
  return (
    <div className="plugin-field">
      <label htmlFor={id}>{heading}</label>
      {description}
      {options ? (
        <select {...accessible} value={selected < 0 ? "" : String(selected)}
          onChange={(event) => onChange(options[Number(event.target.value)])}>
          {selected < 0 && <option value="" disabled>{value == null ? "请选择" : "原选项已不可用，请重新选择"}</option>}
          {options.map((option, index) => (
            <option key={JSON.stringify(option)} value={index}>{optionLabel(field, option)}</option>
          ))}
        </select>
      ) : field.type === "boolean" ? (
        <input {...accessible} type="checkbox" checked={value === true}
          onChange={(event) => onChange(event.target.checked)} />
      ) : field.type === "array" ? (
        <textarea {...accessible} value={arrayText?.canonical === canonicalArrayText ? arrayText.text : canonicalArrayText} placeholder={placeholder || "每行一项"}
          onChange={(event) => {
            const text = event.target.value;
            const items = text.split("\n").filter(Boolean);
            setArrayText({ text, canonical: items.join("\n") });
            onChange(items);
          }} />
      ) : widget === "textarea" ? (
        <textarea {...accessible} value={String(value ?? "")} placeholder={placeholder}
          maxLength={field.maxLength} onChange={(event) => onChange(event.target.value)} />
      ) : (
        <input {...accessible} type={number ? "number" : widget === "time" || widget === "url" ? widget : "text"}
          value={String(value ?? "")} placeholder={placeholder} maxLength={field.maxLength}
          min={field.minimum} max={field.maximum} step={field.type === "number" ? "any" : 1}
          pattern={field.pattern}
          onChange={(event) => onChange(number && event.target.value !== ""
            ? event.target.valueAsNumber : event.target.value)} />
      )}
    </div>
  );
}

function PluginConfigForm({ plugin, busy, save, formVersion, patch, setPatch, primary, secondary, feedback, reset, blockedAction, children }: {
  plugin: Plugin;
  busy: boolean;
  save: (patch: Patch) => Promise<void>;
  savePreferences?: (patch: PreferencesPatch) => Promise<void>;
  toggleBundledSkill?: (slug: string, enabled: boolean) => Promise<void>;
  formVersion: number;
  patch: Patch;
  setPatch: (change: (previous: Patch) => Patch) => void;
  primary: ReactNode;
  secondary: ReactNode;
  feedback: ReactNode;
  reset: () => void;
  blockedAction: boolean;
  children: ReactNode;
}) {
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => {
    const element = form.current;
    const scrollport = element?.closest("main");
    if (!element || !scrollport || typeof ResizeObserver === "undefined") return;

    let previousHeight = scrollport.clientHeight;
    // The app shell tracks the visual viewport, including keyboard-only resizes.
    const observer = new ResizeObserver(() => {
      const height = scrollport.clientHeight;
      const shrank = height < previousHeight;
      previousHeight = height;
      const field = element.ownerDocument.activeElement;
      if (!shrank || !field || !element.contains(field)
        || !field.matches(".plugin-field :is(input:not([type=checkbox]), textarea)")) return;

      const bounds = field.getBoundingClientRect();
      const top = scrollport.getBoundingClientRect().top;
      if (bounds.top < top || bounds.bottom > top + height) {
        scrollport.scrollTop += (bounds.top + bounds.bottom) / 2 - (top + height / 2);
      }
    });
    observer.observe(scrollport);
    return () => observer.disconnect();
  }, []);

  const { config: changes, clear_secrets: clear } = patch;
  const config = effectiveConfig(plugin, patch);
  const prefix = useId();
  const schema = plugin.manifest.config_schema;
  const properties = schema?.properties ?? {};
  const required = new Set(schema?.required);
  const advanced = new Map<string, [string, Field][]>();
  const groups = new Map<string, [string, Field][]>();
  const segmented: [string, Field][] = [];
  for (const entry of Object.entries(properties)) {
    const [name, field] = entry;
    if (!matchesConfig(field["x-visible-when"], config)) continue;
    const condition = field["x-required-when"];
    if (condition && matchesConfig(condition, config)) required.add(name);
    if (field["x-widget"] === "segmented" && field["x-tier"] !== "advanced") {
      segmented.push(entry);
      continue;
    }
    const target = field["x-tier"] === "advanced" ? advanced : groups;
    const group = field["x-group"]?.trim() || (target === advanced ? "" : "基本配置");
    target.set(group, [...(target.get(group) ?? []), entry]);
  }
  const missing = segmented.concat(...groups.values(), ...advanced.values())
    .filter(([name, field]) => {
      if (!required.has(name)) return false;
      if (field["x-secret"]) return !(String(changes[name] ?? "").trim()
        || (!clear.includes(name) && plugin.config[name + "_configured"]));
      return config[name] === undefined || (typeof config[name] === "string" && !config[name].trim());
    });

  function change(name: string, value: Value) {
    const saved = plugin.config[name] ?? properties[name]?.default;
    const unchanged = Array.isArray(value) && Array.isArray(saved)
      ? value.length === saved.length && value.every((item, index) => item === saved[index])
      : value === saved;
    setPatch((previous) => {
      const config = { ...previous.config };
      if (unchanged) delete config[name];
      else config[name] = value;
      return { ...previous, config };
    });
  }

  function changeSecret(name: string, value: string, toggleClear = false) {
    setPatch((previous) => {
      const config = { ...previous.config };
      if (value) config[name] = value;
      else delete config[name];
      const clear_secrets = previous.clear_secrets.filter((key) => key !== name);
      if (toggleClear && !previous.clear_secrets.includes(name)) clear_secrets.push(name);
      return { config, clear_secrets };
    });
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!busy && dirty(patch)) void save(patch).catch(() => {
      // The parent shows the request error and preserves the unsaved fields.
    });
  }

  function renderFields(fields: [string, Field][]) {
    return fields.map(([name, field]) => {
      if (!field["x-secret"]) {
        return <OptionField key={field.type === "array" && !field.items?.enum ? `${name}:${formVersion}` : name} name={name} field={field} required={required.has(name)}
          value={config[name]}
          onChange={(value) => change(name, value)} />;
      }
      const id = prefix + name;
      const descriptionId = field.description ? id + "-description" : undefined;
      return (
        <div className="plugin-field" key={name}>
          <label htmlFor={id}>{fieldHeading(name, field, required.has(name))}</label>
          {descriptionId && fieldDescription(field, descriptionId)}
          <div className="plugin-secret-input">
            <input id={id} type="password" autoComplete="new-password" autoCapitalize="none"
              spellCheck={false} data-1p-ignore="" data-lpignore="true"
              aria-describedby={descriptionId}
              maxLength={field.maxLength} value={String(changes[name] ?? "")}
              placeholder={clear.includes(name) ? "保存后清除" : plugin.config[name + "_configured"] ? "已配置" : field["x-placeholder"]}
              onChange={(event) => changeSecret(name, event.target.value)} />
            {plugin.config[name + "_configured"] && (
              <button type="button" className="pill" onClick={() => changeSecret(name, "", true)}>
                {clear.includes(name) ? "撤销清除" : "清除凭证"}
              </button>
            )}
          </div>
        </div>
      );
    });
  }

  const configurable = segmented.length > 0 || groups.size > 0 || advanced.size > 0;
  const hasDraft = dirty(patch);
  const actionsOnly = !configurable && !hasDraft;
  const saveBar = (configurable || primary || hasDraft || feedback || blockedAction) &&
    <div className="plugin-save-bar" data-actions-only={actionsOnly}>
      <div className="plugin-save-state">
        {hasDraft && <>
          <span className="plugin-unsaved">有未保存的更改</span>
          <button type="button" className="pill" disabled={busy} onClick={reset}>重置</button>
          {missing.length > 0 && <small>待填写：{missing.map(([name, field]) => field.title || name).join("、")}</small>}
        </>}
        {feedback}
        {blockedAction && <small className="plugin-feedback" role="alert">请先保存配置，再执行此操作</small>}
      </div>
      <div className="plugin-actions">
        {primary}
        {(configurable || hasDraft) && <button type="submit" className="primary" disabled={busy || !hasDraft}>
          保存配置
        </button>}
      </div>
    </div>;
  return (
    <form ref={form} className="plugin-config-form" onSubmit={submit} onInvalidCapture={(event) => {
      for (let node = (event.target as HTMLElement).parentElement; node; node = node.parentElement) {
        if (node.tagName === "DETAILS") (node as HTMLDetailsElement).open = true;
      }
    }}>
      <div className="plugin-config-body">
        {children}
        <fieldset disabled={busy} className="plugin-config">
          {!configurable && <p className="plugin-group plugin-empty">此插件无需额外配置，开启即可使用</p>}
          {configurable && plugin.status === "needs_config" && !hasDraft && missing.length > 0 &&
            <p className="plugin-config-notice">待填写：{missing.map(([name, field]) => field.title || name).join("、")}</p>}
          {renderFields(segmented)}
          {Array.from(groups, ([group, fields]) => {
            const title = group.replace(/\bAdvanced\b/gi, "高级");
            const collapsed = !fields.some(([, field]) => field["x-tier"] === "primary") && (
              fields.find(([, field]) => typeof field["x-collapsed"] === "boolean")?.[1]["x-collapsed"]
                ?? /高级|历史|进阶|advanced/i.test(group)
            );
            const content = <div className="plugin-group-fields">{renderFields(fields)}</div>;
            return collapsed ? (
              <details key={group} className="plugin-group">
                <summary>{title}</summary>
                {content}
              </details>
            ) : (
              <section key={group} className="plugin-group" aria-label={title}>
                <h3>{title}</h3>
                {content}
              </section>
            );
          })}
          {(advanced.size > 0 || secondary) && <details className="plugin-group plugin-advanced">
            <summary>高级设置</summary>
            {Array.from(advanced, ([group, fields]) => (
              <fieldset key={group} className="plugin-group-fields">
                {group && <legend>{group}</legend>}
                {renderFields(fields)}
              </fieldset>
            ))}
            {secondary && <div className="plugin-actions">{secondary}</div>}
          </details>}
        </fieldset>
      </div>
      {saveBar}
    </form>
  );
}

export function PluginHealth({ plugin }: { plugin: Plugin }) {
  const badge = plugin.status_panel?.badge;
  const label = typeof badge?.label === "string" && badge.label.trim();
  return <span className="plugin-health" data-status={plugin.status} data-tone={label ? badge?.tone : undefined}>
    {label || statusLabels[plugin.status]}
  </span>;
}

export function PluginSwitch({ plugin, disabled, toggle }: {
  plugin: Plugin;
  disabled: boolean;
  toggle: () => void;
}) {
  return (
    <button className="plugin-switch" data-neko-protected="plugin-controls" type="button" role="switch"
      aria-label={`启用 ${plugin.manifest.name}`} aria-checked={plugin.enabled}
      disabled={disabled} onClick={toggle} />
  );
}

export function PluginTabs<T extends string>({ label, tabs, active, setActive, prefix }: {
  label: string;
  tabs: { id: T; label: string; attention?: boolean }[];
  active: T;
  setActive: (tab: T) => void;
  prefix: string;
}) {
  return <div className="plugin-tabs" role="tablist" aria-label={label}>
    {tabs.map((tab, index) => <button key={tab.id} type="button" role="tab"
      id={prefix + tab.id} aria-controls={prefix + tab.id + "-panel"}
      aria-selected={active === tab.id} tabIndex={active === tab.id ? 0 : -1}
      onClick={() => setActive(tab.id)} onKeyDown={(event) => {
        const key = event.key;
        let next: number;
        if (key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
        else if (key === "ArrowRight") next = (index + 1) % tabs.length;
        else if (key === "Home") next = 0;
        else if (key === "End") next = tabs.length - 1;
        else return;
        event.preventDefault();
        setActive(tabs[next].id);
        document.getElementById(prefix + tabs[next].id)?.focus();
      }}>
      {tab.label}{tab.attention && <span className="plugin-tab-alert" aria-label="有异常" />}
    </button>)}
  </div>;
}

const wideDocsQuery = "(min-width: 1160px)";
function subscribeWideDocs(notify: () => void) {
  const media = window.matchMedia(wideDocsQuery);
  media.addEventListener("change", notify);
  return () => media.removeEventListener("change", notify);
}
function wideDocsSnapshot() {
  return window.matchMedia(wideDocsQuery).matches;
}

type ConfigTab = "config" | "diagnostics" | "manage";


type PreferencesPatch = {
  briefing?: Partial<PluginHostPreferences["briefing"]>;
  digest?: Partial<NonNullable<PluginHostPreferences["digest"]>>;
  views?: {
    quick_entry_enabled?: boolean;
    default_renderer?: "auto" | "declarative" | "sandbox_html";
    items?: Record<string, Partial<PluginViewItemPref>>;
  };
};

function normalizeDeclaredViews(plugin: Plugin): PluginViewMeta[] {
  if (Array.isArray(plugin.views) && plugin.views.length > 0) {
    return plugin.views;
  }
  const itemsPrefs = plugin.host_preferences?.views?.items ?? {};
  const quickAll = plugin.host_preferences?.views?.quick_entry_enabled !== false;
  const ready = plugin.enabled && plugin.status === "active";
  return (plugin.manifest.views ?? []).map((raw) => {
    const mode = raw.mode || raw.renderer || "declarative";
    const defaultQuick =
      typeof raw.quick_entry === "object"
        ? raw.quick_entry.enabled !== false
        : Boolean(raw.quick_entry);
    const defaultLive = raw.default_live_render !== false;
    const saved = itemsPrefs[raw.id];
    const enabled = saved?.enabled ?? true;
    const live_render = saved?.live_render ?? defaultLive;
    const quick_entry_pref = saved?.quick_entry ?? defaultQuick;
    return {
      id: raw.id,
      title: raw.title || raw.id,
      description: raw.description || "",
      mode,
      quick_entry: defaultQuick,
      quick_entry_label:
        (typeof raw.quick_entry === "object" && raw.quick_entry.label) || raw.title || raw.id,
      default_live_render: defaultLive,
      default_params: raw.default_params || {},
      enabled,
      live_render,
      quick_entry_pref,
      quick_entry_active: quickAll && enabled && quick_entry_pref,
      ready,
    };
  });
}

const routeLabels = { local: "本地", cloud: "云端", offline: "未配置", unknown: "无法确认" } as const;

function PluginDreamingPrivacy({ plugin, scope, api, busy, savePreferences }: {
  plugin: Plugin;
  scope: { enabled_by_default: boolean; sensitivity: DigestSensitivity };
  api: Api;
  busy: boolean;
  savePreferences?: (patch: PreferencesPatch) => Promise<void>;
}) {
  const [route, setRoute] = useState<keyof typeof routeLabels | null>(null);
  useEffect(() => {
    const request = new AbortController();
    void api("plugins/dreaming-route", { signal: request.signal })
      .then(async response => {
        if (!response.ok) throw new Error("无法读取模型路由");
        const { kind } = await response.json();
        if (!request.signal.aborted) setRoute(kind === "local" || kind === "cloud" || kind === "offline" ? kind : "unknown");
      })
      .catch(() => { if (!request.signal.aborted) setRoute("unknown"); });
    return () => request.abort();
  }, [api]);
  const prefs = plugin.host_preferences?.digest;
  const enabled = prefs?.dreaming_enabled ?? scope.enabled_by_default;
  const allowCloud = prefs?.allow_cloud_dreaming === true;
  function update(digest: NonNullable<PreferencesPatch["digest"]>) {
    if (!busy && savePreferences) void savePreferences({ digest }).catch(() => {});
  }
  return <div className="plugin-pref-block plugin-dreaming-privacy">
    <h4><ShieldCheck aria-hidden="true" />摘要与 Dreaming 隐私控制</h4>
    <label className="plugin-pref-row plugin-dream-switch">
      <span>
        <strong>参与 Dreaming 夜间复盘</strong>
        <small>每次最多采纳 5 条、320 字插件事实，不加入主会话上下文。设置只影响后续复盘。</small>
      </span>
      <input type="checkbox" role="switch" aria-label="参与 Dreaming 夜间复盘" checked={enabled}
        disabled={busy || !savePreferences} onChange={e => update({ dreaming_enabled: e.target.checked })} />
    </label>
    <p className="plugin-field-description">
      清单敏感度 <span className="plugin-digest-sensitivity" data-sensitivity={scope.sensitivity}>
        {scope.sensitivity} · {digestSensitivityLabels[scope.sensitivity]}{scope.sensitivity === "sensitive" && " · 默认关闭"}
      </span>
      <span className="plugin-privacy-description">{scope.sensitivity === "normal" ? "常规事实可由本地或云端模型处理。" :
        scope.sensitivity === "personal" ? "发送前移除路径、邮箱、链接查询参数与片段，以及凭证。" : "敏感事实默认不发往云端；以下开关可单独授权。"}</span>
    </p>
    <div className="plugin-dream-route">
      <div className="plugin-dream-route-head"><span><LockKeyhole aria-hidden="true" />夜间模型门禁</span>
        <small>首选路由：{route ? routeLabels[route] : "读取中"}</small>
      </div>
      <label className="plugin-pref-row plugin-dream-switch">
        <span>
          <strong>允许云端处理敏感事实</strong>
          <small>首选路由未配置时，敏感事实不参与复盘。{allowCloud ? "允许云端 · 敏感事实也可能发往云端模型。" :
            "仅本地模型 · 首选路由为云端时，报告标注跳过的敏感来源。"}</small>
        </span>
        <input type="checkbox" role="switch" aria-label="允许云端处理敏感事实" checked={allowCloud}
          disabled={busy || !savePreferences || (!enabled && !allowCloud)} onChange={e => update({ allow_cloud_dreaming: e.target.checked })} />
      </label>
    </div>
  </div>;
}

function PluginDisplayPreferences({
  plugin,
  api,
  busy,
  savePreferences,
  toggleBundledSkill,
}: {
  plugin: Plugin;
  api: Api;
  busy: boolean;
  savePreferences?: (patch: PreferencesPatch) => Promise<void>;
  toggleBundledSkill?: (slug: string, enabled: boolean) => Promise<void>;
}) {
  const capabilities = plugin.manifest.capabilities ?? [];
  const digestScopes = capabilities.includes("digest") ? plugin.manifest.digest?.scopes : undefined;
  const legacyBriefing = capabilities.includes("briefing") ? plugin.manifest.briefing : undefined;
  const supportsDaily = Boolean(
    digestScopes?.daily || legacyBriefing?.daily || legacyBriefing?.supports_daily,
  );
  const supportsWeekly = Boolean(
    digestScopes?.weekly || legacyBriefing?.weekly || legacyBriefing?.supports_weekly,
  );
  const hasBriefing = supportsDaily || supportsWeekly;
  const bundledSkills = plugin.bundled_skills ?? [];
  const hasSkills = capabilities.includes("skills") && bundledSkills.length > 0;
  const declaredViews = normalizeDeclaredViews(plugin);
  const hasViews = capabilities.includes("views") || declaredViews.length > 0;

  const [previewViewId, setPreviewViewId] = useState<string>(declaredViews[0]?.id ?? "");
  const [previewCard, setPreviewCard] = useState<PluginViewCardData | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const activePreviewId = declaredViews.some((v) => v.id === previewViewId)
    ? previewViewId
    : declaredViews[0]?.id ?? "";
  const activePreviewMeta = declaredViews.find((v) => v.id === activePreviewId);

  const renderViewViaApi: ViewRenderFetcher = async (pluginId, viewId, params, opts) => {
    const response = await api(`plugins/${pluginId}/views/${viewId}/render`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        params: params ?? {},
        theme: opts?.theme ?? "light",
        viewport: opts?.viewport ?? "desktop",
        surface: opts?.surface ?? "plugin_preview",
        allow_disabled: opts?.allow_disabled ?? true,
      }),
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data?.detail || "视图渲染失败");
    }
    return data.view as PluginViewCardData;
  };

  useEffect(() => {
    if (!hasViews || !activePreviewId || !activePreviewMeta) {
      setPreviewCard(null);
      setPreviewError("");
      return;
    }
    if (!activePreviewMeta.enabled || !activePreviewMeta.ready) {
      setPreviewCard(null);
      setPreviewError("");
      return;
    }
    if (!activePreviewMeta.live_render) {
      setPreviewCard({
        plugin_id: plugin.manifest.id,
        plugin_name: plugin.manifest.name,
        view_id: activePreviewMeta.id,
        title: activePreviewMeta.title,
        subtitle: activePreviewMeta.description,
        mode: activePreviewMeta.mode,
        params: activePreviewMeta.default_params ?? {},
        live_render: false,
        rendered: false,
      });
      setPreviewError("");
      return;
    }
    let cancelled = false;
    setPreviewLoading(true);
    setPreviewError("");
    void renderViewViaApi(
      plugin.manifest.id,
      activePreviewId,
      activePreviewMeta.default_params ?? {},
      { theme: currentResolvedTheme(), surface: "plugin_preview", allow_disabled: true },
    )
      .then((card) => {
        if (!cancelled) setPreviewCard({ ...card, live_render: true, rendered: true });
      })
      .catch((err) => {
        if (!cancelled) {
          setPreviewCard(null);
          setPreviewError(err instanceof Error ? err.message : "实时预览加载失败");
        }
      })
      .finally(() => {
        if (!cancelled) setPreviewLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    hasViews,
    plugin.manifest.id,
    plugin.manifest.name,
    plugin.status,
    plugin.enabled,
    activePreviewId,
    activePreviewMeta?.enabled,
    activePreviewMeta?.live_render,
    activePreviewMeta?.ready,
  ]);

  if (!hasBriefing && !hasSkills && !hasViews && !digestScopes?.dreaming) return null;

  const briefingPrefs: PluginHostPreferences["briefing"] = plugin.host_preferences?.digest ?? plugin.host_preferences?.briefing ?? {
    daily_enabled: digestScopes?.daily?.enabled_by_default ?? legacyBriefing?.daily?.enabled_by_default ?? supportsDaily,
    weekly_enabled: digestScopes?.weekly?.enabled_by_default ?? legacyBriefing?.weekly?.enabled_by_default ?? supportsWeekly,
    density: "detailed",
    show_metrics: true,
    show_highlights: true,
    show_alerts: true,
    show_sparkline: true,
  };
  const viewsPrefs: PluginHostPreferences["views"] = plugin.host_preferences?.views ?? {
    quick_entry_enabled: true,
    default_renderer: "auto",
  };
  const anyBriefingEnabled =
    (supportsDaily && briefingPrefs.daily_enabled) ||
    (supportsWeekly && briefingPrefs.weekly_enabled);

  function updateBriefing(patch: Partial<PluginHostPreferences["briefing"]>) {
    if (!savePreferences || busy) return;
    void savePreferences(digestScopes ? { digest: patch } : { briefing: patch }).catch(() => {});
  }

  function updateViews(patch: NonNullable<PreferencesPatch["views"]>) {
    if (!savePreferences || busy) return;
    void savePreferences({ views: patch }).catch(() => {});
  }

  function updateViewItem(viewId: string, patch: Partial<PluginViewItemPref>) {
    if (!savePreferences || busy) return;
    void savePreferences({ views: { items: { [viewId]: patch } } }).catch(() => {});
  }

  return (
    <section className="plugin-group plugin-display-prefs" aria-label="展示与能力偏好">
      <h3>展示与能力偏好</h3>
      <p className="plugin-field-description">
        按插件设置简报、夜间复盘、内置 Skill 与看板偏好。
      </p>

      {hasBriefing && (
        <div className="plugin-pref-block">
          <h4>简报参与与展示</h4>
          <div className="plugin-pref-switches">
            {supportsDaily && (
              <label className="plugin-pref-row">
                <span>
                  <strong>参与每日简报（昨日总结）</strong>
                  <small>在每日早报与按日历史回看中展示该插件的昨日总结卡片</small>
                </span>
                <input
                  type="checkbox"
                  checked={briefingPrefs.daily_enabled}
                  disabled={busy || !savePreferences}
                  onChange={(e) => updateBriefing({ daily_enabled: e.target.checked })}
                />
              </label>
            )}
            {supportsWeekly && (
              <label className="plugin-pref-row">
                <span>
                  <strong>参与每周报告</strong>
                  <small>在每周报告与历史周回看中聚合该插件的周度趋势卡片</small>
                </span>
                <input
                  type="checkbox"
                  checked={briefingPrefs.weekly_enabled}
                  disabled={busy || !savePreferences}
                  onChange={(e) => updateBriefing({ weekly_enabled: e.target.checked })}
                />
              </label>
            )}
          </div>

          {anyBriefingEnabled && (
            <div className="plugin-pref-detail">
              <div className="plugin-pref-density" role="radiogroup" aria-label="简报卡片展示密度">
                <span className="plugin-pref-label">展示模式</span>
                <div className="plugin-segmented">
                  <label>
                    <input
                      type="radio"
                      name={`briefing-density-${plugin.manifest.id}`}
                      checked={briefingPrefs.density === "compact"}
                      disabled={busy || !savePreferences}
                      onChange={() => updateBriefing({ density: "compact" })}
                    />
                    <span>简洁摘要</span>
                  </label>
                  <label>
                    <input
                      type="radio"
                      name={`briefing-density-${plugin.manifest.id}`}
                      checked={briefingPrefs.density !== "compact"}
                      disabled={busy || !savePreferences}
                      onChange={() => updateBriefing({ density: "detailed" })}
                    />
                    <span>展开指标细节</span>
                  </label>
                </div>
              </div>

              <div className="plugin-pref-checklist" aria-label="简报卡片展示内容">
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_metrics}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_metrics: e.target.checked })}
                  />
                  关键指标卡
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_highlights}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_highlights: e.target.checked })}
                  />
                  亮点条目
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_alerts}
                    disabled={busy || !savePreferences}
                    onChange={(e) => updateBriefing({ show_alerts: e.target.checked })}
                  />
                  异常与提醒条
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_sparkline}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_sparkline: e.target.checked })}
                  />
                  趋势迷你图
                </label>
              </div>
            </div>
          )}
        </div>
      )}

      {digestScopes?.dreaming && <PluginDreamingPrivacy plugin={plugin} scope={digestScopes.dreaming}
        api={api} busy={busy} savePreferences={savePreferences} />}

      {hasSkills && (
        <div className="plugin-pref-block">
          <h4>内置 Skill 开关</h4>
          <p className="plugin-field-description">
            与「Dreaming 记忆 → Skills」列表状态实时同步；停用后不再注入主对话系统提示词。
          </p>
          <ul className="plugin-skill-pref-list">
            {bundledSkills.map((sk) => (
              <li key={sk.slug} className="plugin-pref-row">
                <span>
                  <strong>
                    {sk.title}
                    {sk.overridden_by_user && (
                      <small className="plugin-skill-tag">已被自定义覆盖</small>
                    )}
                    {!sk.active && (
                      <small className="plugin-skill-tag">插件未就绪</small>
                    )}
                  </strong>
                  {sk.trigger && <small>{sk.trigger}</small>}
                </span>
                <input
                  type="checkbox"
                  aria-label={`开关内置 Skill ${sk.title}`}
                  checked={sk.enabled}
                  disabled={busy || !toggleBundledSkill}
                  onChange={(e) => {
                    if (toggleBundledSkill) {
                      void toggleBundledSkill(sk.slug, e.target.checked).catch(() => {});
                    }
                  }}
                />
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Phase 2 views configuration + live preview */}
      {(hasViews || !digestScopes?.dreaming) && <div className="plugin-pref-block plugin-views-pref-slot" data-has-views={hasViews}>
        <h4>插件看板偏好</h4>
        {hasViews ? (
          <div className="plugin-pref-switches">
            <label className="plugin-pref-row">
              <span>
                <strong>启用该插件的 Dreaming 快捷入口</strong>
                <small>开启后，可将该插件的视图添加到 Dreaming 记忆抽屉顶部</small>
              </span>
              <input
                type="checkbox"
                checked={viewsPrefs.quick_entry_enabled}
                disabled={busy || !savePreferences}
                onChange={(e) => updateViews({ quick_entry_enabled: e.target.checked })}
              />
            </label>

            <ul className="plugin-view-pref-list" aria-label="插件视图列表">
              {declaredViews.map((v) => (
                <li key={v.id} className="plugin-view-pref-item" data-view-id={v.id}>
                  <div className="plugin-view-pref-head">
                    <div className="plugin-view-pref-info">
                      <strong>
                        {v.title}
                        <small className="plugin-skill-tag">
                          {v.mode === "sandbox_html" ? "沙箱 HTML" : "原生积木"}
                        </small>
                      </strong>
                      {v.description && <small>{v.description}</small>}
                    </div>
                    <button
                      type="button"
                      className={`pill plugin-view-preview-pick${activePreviewId === v.id ? " is-active" : ""}`}
                      onClick={() => setPreviewViewId(v.id)}
                    >
                      {activePreviewId === v.id ? "正在预览" : "实时预览"}
                    </button>
                  </div>
                  <div className="plugin-view-pref-controls">
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`展示视图 ${v.title}`}
                        checked={v.enabled}
                        disabled={busy || !savePreferences}
                        onChange={(e) => updateViewItem(v.id, { enabled: e.target.checked })}
                      />
                      <span>是否展示</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`实时渲染 ${v.title}`}
                        checked={v.live_render}
                        disabled={busy || !savePreferences || !v.enabled}
                        onChange={(e) => updateViewItem(v.id, { live_render: e.target.checked })}
                      />
                      <span>{v.live_render ? "实时渲染" : "点击展开"}</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        aria-label={`Dreaming 快捷入口 ${v.title}`}
                        checked={v.quick_entry_pref}
                        disabled={
                          busy ||
                          !savePreferences ||
                          !v.enabled ||
                          !viewsPrefs.quick_entry_enabled
                        }
                        onChange={(e) => updateViewItem(v.id, { quick_entry: e.target.checked })}
                      />
                      <span>Dreaming 快捷入口</span>
                    </label>
                  </div>
                </li>
              ))}
            </ul>

            {activePreviewMeta && (
              <div className="plugin-view-preview-box" aria-label="视图实时预览">
                <div className="plugin-view-preview-bar">
                  <strong>实时预览 · {activePreviewMeta.title}</strong>
                  <span className="plugin-field-description">
                    {activePreviewMeta.live_render ? "实时渲染模式" : "点击展开模式"}
                  </span>
                </div>
                {!activePreviewMeta.enabled ? (
                  <p className="plugin-field-description plugin-views-slot-hint">
                    该视图已关闭展示，勾选「是否展示」后即可实时预览。
                  </p>
                ) : !activePreviewMeta.ready ? (
                  <p className="plugin-field-description plugin-views-slot-hint">
                    请先启用插件并完成必填配置，保存后将基于插件真实数据实时预览此视图。
                  </p>
                ) : previewLoading && !previewCard ? (
                  <p className="plugin-field-description plugin-views-slot-hint">
                    正在基于插件实时数据渲染预览…
                  </p>
                ) : previewError ? (
                  <p className="plugin-config-notice" data-tone="error" role="alert">
                    {previewError}
                  </p>
                ) : previewCard ? (
                  <PluginViewCard
                    card={previewCard}
                    renderView={renderViewViaApi}
                    surface="plugin_preview"
                    compact
                    allowDisabled
                  />
                ) : null}
              </div>
            )}
          </div>
        ) : (
          <p className="plugin-field-description plugin-views-slot-hint">
            当前插件未声明看板视图（views）。声明后，可在此配置视图展示、渲染方式、Dreaming 快捷入口并实时预览。
          </p>
        )}
      </div>}
    </section>
  );
}

export function PluginConfigPage({ plugin, api, busy, leave, toggle, initiallyOpenDocs,
  patch, setPatch, reset, formVersion, save, savePreferences, toggleBundledSkill,
  primary, secondary, feedback, blockedAction, actionCopies,
  canAct, runAction, source, update, uninstall }: {
  plugin: Plugin;
  api: Api;
  busy: boolean;
  leave: () => void;
  toggle: () => void;
  initiallyOpenDocs: boolean;
  patch: Patch;
  setPatch: (change: (previous: Patch) => Patch) => void;
  reset: () => void;
  formVersion: number;
  save: (patch: Patch) => Promise<void>;
  savePreferences?: (patch: PreferencesPatch) => Promise<void>;
  toggleBundledSkill?: (slug: string, enabled: boolean) => Promise<void>;
  primary: ReactNode;
  secondary: ReactNode;
  feedback: ReactNode;
  blockedAction: boolean;
  actionCopies?: unknown;
  canAct: (id: string) => boolean;
  runAction: (id: string) => void;
  source: string;
  update: () => void;
  uninstall: () => void;
}) {
  const [tab, setTab] = useState<ConfigTab>("config");
  const [docsOpen, setDocsOpen] = useState(initiallyOpenDocs);
  const [showCopies, setShowCopies] = useState(true);
  const prefix = useId();
  const back = useRef<HTMLButtonElement>(null);
  const tutorialButton = useRef<HTMLButtonElement>(null);
  const restoreTutorialFocus = useRef(initiallyOpenDocs);
  const wide = useSyncExternalStore(subscribeWideDocs, wideDocsSnapshot);
  const panel = plugin.status_panel;
  const hasDiagnostics = hasPluginDiagnostics(panel);
  const activeTab = tab === "diagnostics" && !hasDiagnostics ? "config" : tab;
  const tabs: Parameters<typeof PluginTabs<ConfigTab>>[0]["tabs"] = [{ id: "config", label: "配置" }];
  if (hasDiagnostics) tabs.push({ id: "diagnostics", label: "运行与诊断", attention: plugin.status === "degraded"
    || (Array.isArray(panel?.alerts) && panel.alerts.some((alert) => alert?.tone === "error" || alert?.tone === "warn"))
    || (Array.isArray(panel?.checklist) && panel.checklist.some((check) => check?.status === "fail" || check?.status === "warn")) });
  tabs.push({ id: "manage", label: "权限与管理" });
  const meta = plugin.has_docs ? plugin.docs_meta : undefined;
  const docs = docsOpen && meta && { pluginId: plugin.manifest.id, meta, config: effectiveConfig(plugin, patch), api };
  const docsId = prefix + "-docs";
  const capabilities = plugin.manifest.capabilities ?? [];
  const permissions = plugin.manifest.permissions;

  useEffect(() => {
    back.current?.closest("main")?.scrollTo(0, 0);
    back.current?.focus({ preventScroll: true });
  }, []);
  useEffect(() => { setShowCopies(true); }, [actionCopies]);
  useEffect(() => { if (tab !== activeTab) setTab(activeTab); }, [tab, activeTab]);

  function closeDocs() {
    setDocsOpen(false);
    if (restoreTutorialFocus.current) tutorialButton.current?.focus({ preventScroll: true });
  }

  function tabPanel(id: ConfigTab) {
    return { role: "tabpanel", id: prefix + id + "-panel", "aria-labelledby": prefix + id };
  }

  return <section className="plugin-config-page" aria-labelledby={prefix + "-title"}>
    <header className="plugin-config-header">
      <div className="plugin-toolbar">
        <button ref={back} className="pill plugin-back" type="button" disabled={busy} onClick={leave}>
          <span><ArrowLeft size={14} aria-hidden="true" /> 插件中心</span>
        </button>
        <div className="plugin-heading">
          <div>
            <h2 id={prefix + "-title"}>{plugin.manifest.name}</h2>
            <small>v{plugin.manifest.version} · {source}</small>
          </div>
          <PluginHealth plugin={plugin} />
        </div>
        <div className="plugin-header-controls">
          {meta && <button ref={tutorialButton} className="pill plugin-tutorial" type="button"
            aria-expanded={Boolean(docs)} aria-controls={docs ? docsId : undefined} onClick={(event) => {
              restoreTutorialFocus.current = event.detail === 0;
              if (docs) closeDocs();
              else {
                // Pointer activation should not leave a focus ring after the drawer closes.
                if (restoreTutorialFocus.current) event.currentTarget.focus({ preventScroll: true });
                setDocsOpen(true);
              }
            }}>
            <span><BookOpen size={14} aria-hidden="true" /> 图文教程</span>
          </button>}
          <PluginSwitch plugin={plugin} disabled={busy} toggle={toggle} />
        </div>
      </div>
      <PluginTabs label="插件配置分区" tabs={tabs} active={activeTab} setActive={setTab} prefix={prefix} />
    </header>
    <div className="plugin-workspace" data-companion={Boolean(docs && wide)}>
      <div className="plugin-workspace-main">
        <div {...tabPanel("config")} className="plugin-config-content" hidden={activeTab !== "config"}>
          <PluginConfigForm formVersion={formVersion} plugin={plugin} busy={busy} save={save} patch={patch} setPatch={setPatch}
            primary={primary} secondary={secondary} feedback={feedback} reset={reset} blockedAction={blockedAction}>
            {plugin.status === "degraded" && <p className="plugin-config-notice" data-tone="error">
              {panel?.summary || "插件运行异常"}
              {hasDiagnostics && <button type="button" className="pill" onClick={() => {
                setTab("diagnostics");
                document.getElementById(prefix + "diagnostics")?.focus();
              }}>查看诊断</button>}
            </p>}
            {!meta && panel?.setup_guide && <PluginSetupGuide guide={panel.setup_guide} folded onAction={runAction} canAct={canAct} />}
            {actionCopies != null && showCopies && <div className="plugin-group plugin-action-result">
              <button type="button" className="pill" aria-label="关闭操作结果" onClick={() => setShowCopies(false)}>
                <X size={16} aria-hidden="true" />
              </button>
              <PluginCopyItems items={actionCopies} masked />
            </div>}
          </PluginConfigForm>
          <PluginDisplayPreferences
            plugin={plugin}
            api={api}
            busy={busy}
            savePreferences={savePreferences}
            toggleBundledSkill={toggleBundledSkill}
          />
        </div>
        {activeTab !== "config" && feedback}
        {activeTab !== "config" && blockedAction && <p className="plugin-feedback" role="alert">请先保存配置，再执行此操作</p>}
        {hasDiagnostics && <div {...tabPanel("diagnostics")} className="plugin-diagnostic-content" hidden={activeTab !== "diagnostics"}>
          {activeTab === "diagnostics" && panel && <PluginStatusPanel panel={panel} description={plugin.manifest.description}
            fallbackBadge={<PluginHealth plugin={plugin} />} onAction={runAction} canAct={canAct} />}
        </div>}
        <div {...tabPanel("manage")} className="plugin-management" hidden={activeTab !== "manage"}>
          {activeTab === "manage" && <>
            <section className="plugin-group">
              <h3>插件信息</h3>
              <dl>
                <dt>插件 ID</dt><dd><code>{plugin.manifest.id}</code></dd>
                <dt>版本</dt><dd>v{plugin.manifest.version}</dd>
                <dt>来源</dt><dd>{source}</dd>
                <dt>SHA-256 指纹</dt><dd><code title={plugin.fingerprint}>{plugin.fingerprint}</code></dd>
              </dl>
              {plugin.update_source && <button type="button" className="pill" disabled={busy} onClick={update}>检查并更新</button>}
            </section>
            {(capabilities.length > 0 || permissions.length > 0) && <section className="plugin-group">
              <h3>能力与权限</h3>
              {capabilities.length > 0 && <ul className="plugin-capabilities" aria-label="插件能力">
                {capabilities.map((capability) => <li key={capability} title={capability}>
                  {getLabel(capabilityLabels, capability) || "其他能力"}
                </li>)}
              </ul>}
              {permissions.length > 0 && <ul className="plugin-permissions" aria-label="插件声明的权限">
                {permissions.map((permission) => <li key={permission}>{permissionLabel(permission)}<small>{permission}</small></li>)}
              </ul>}
            </section>}
            <section className="plugin-group plugin-danger-zone" data-neko-protected="plugin-controls">
              <h3>卸载</h3>
              <p>卸载会清除插件凭证，并保留普通配置。</p>
              <button type="button" className="pill danger-btn" disabled={busy} onClick={uninstall}>卸载插件</button>
            </section>
          </>}
        </div>
      </div>
      {docs && <PluginDocsPanel {...docs} id={docsId} close={closeDocs} companion={wide}
        onInputModality={(keyboard) => { restoreTutorialFocus.current = keyboard; }} />}
    </div>
  </section>;
}
