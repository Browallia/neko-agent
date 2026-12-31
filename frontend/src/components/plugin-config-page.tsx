import { tr } from "../i18n/index.ts";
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
  get disabled() { return tr("已停用"); },
  get needs_config() { return tr("待配置"); },
  get active() { return tr("运行中"); },
  get degraded() { return tr("运行异常"); },
};

const eventLabels: EnumLabels = {
  get "subtask.completed"() { return tr("后台子任务完成"); },
  get "subtask.failed"() { return tr("后台子任务失败"); },
  get "subtask.stalled"() { return tr("子任务卡住提醒"); },
  get "subtask.*"() { return tr("所有子任务事件"); },
  get "echo.due"() { return tr("复盘(Echo)到期"); },
  get "todo.due"() { return tr("待办到期"); },
  get "approval.required"() { return tr("需要安全审批"); },
  get "decision.required"() { return tr("需要用户决策"); },
  get "dreaming.report_ready"() { return tr("梦境报告已生成"); },
  get "briefing.morning"() { return tr("每日早报已生成"); },
  get "briefing.weekly_ready"() { return tr("每周报告已生成"); },
};

const capabilityLabels: EnumLabels = {
  get api() { return tr("插件接口"); },
  get attention() { return tr("主会话提醒"); },
  get channel() { return tr("消息通道"); },
  get hooks() { return tr("事件响应"); },
  get tools() { return tr("助手工具"); },
  get runtime_provider() { return tr("自定义执行器"); },
  get ui_slots() { return tr("界面扩展"); },
  get webhooks() { return tr("接收外部回调"); },
  get service() { return tr("后台服务"); },
  get skills() { return tr("内置 Skill"); },
  get briefing() { return tr("每日/每周简报"); },
  get digest() { return tr("摘要与 Dreaming"); },
  get views() { return tr("交互式看板"); },
};

const permissionLabels: EnumLabels = {
  get "continuation:signal"() { return tr("当关注的条件满足时，可通知 Neko 继续你事先安排的操作"); },
  get "network:outbound"() { return tr("可向外部服务发起网络请求"); },
  get "network:outbound:*"() { return tr("可向任意域名发起网络请求"); },
  get "network:loopback"() { return tr("可连接与 Neko 在同一台设备上运行的服务"); },
  get "network:private"() { return tr("可向局域网或私有 VPN 发起 HTTPS 请求"); },
  get "secrets:own"() { return tr("可读取和管理此插件自己的密钥与令牌"); },
  get "attention:publish"() { return tr("可向主会话发布提醒和待确认事项"); },
  get "runtime:repository"() { return tr("可查看本机 Git 仓库的分支、提交和修改状态"); },
  get "runtime:codex_history"() { return tr("可查阅本机 Codex 会话历史和工作目录"); },
  get "runtime:owner"() { return tr("可在独立会话中派发任务、查看进度并接收结果"); },
  get "runtime:invoke"() { return tr("可使用已配置的 AI 模型执行任务"); },
  get "runtime:provider"() { return tr("可注册模型执行器"); },
  get "runtime:codex_profile"() { return tr("可使用隔离的 Codex 配置"); },
  get "storage:own"() { return tr("可读写此插件自己的本地数据"); },
  get "host:info"() { return tr("可查看 Neko 的运行信息"); },
  get "http:webhook"() { return tr("可通过专用回调地址接收外部请求"); },
  get "webhooks:ingress"() { return tr("可通过专用回调地址接收外部请求"); },
};

function getLabel(labels: EnumLabels | undefined, key: string) {
  const label = labels && Object.hasOwn(labels, key) ? labels[key] : undefined;
  return typeof label === "string" ? label.trim() : "";
}

function optionLabel(field: Field, option: Scalar) {
  const key = String(option);
  const label = getLabel(field["x-enum-labels"], key) || getLabel(field.items?.["x-enum-labels"], key);
  if (label) return label;
  if (typeof option === "boolean") return option ? tr("开启") : tr("关闭");
  return getLabel(eventLabels, key) || getLabel(capabilityLabels, key) || key || tr("关闭");
}

export function permissionLabel(permission: string, labels?: Record<string, string>) {
  const label = getLabel(permissionLabels, permission);
  if (label) return label;
  const [category, action, target] = permission.split(":");
  const eventLabel = getLabel(eventLabels, target) || (labels && getLabel(labels, target));
  switch (`${category}:${action}`) {
    case "network:outbound": return tr("可向 {0} 发起网络请求", target);
    case "events:subscribe": return tr("可订阅事件「{0}」", eventLabel || target);
    case "events:publish": {
      const friendly = eventLabel;
      if (friendly) return tr("可向其他插件发送联动通知「{0}」", friendly);
      if (target && target.endsWith(".*")) {
        return tr("可向其他插件发送联动通知（范围：{0} 的全部类型）", target.slice(0, -2));
      }
      const scope = target ? target.split(".")[0] : tr("本插件");
      return tr("可向其他插件发送联动通知（范围：{0}）", scope);
    }
    case "process:spawn": return target === "*" ? tr("可启动外部程序") : tr("可启动 {0} 程序", target);
    default: return tr("插件声明的其他权限");
  }
}

function fieldHeading(name: string, field: Field, required: boolean) {
  const title = field.title?.trim() || name;
  return <>{title}{required && <span className="plugin-required">{tr("必填")}</span>}</>;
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
          {selected < 0 && <option value="" disabled>{value == null ? tr("请选择") : tr("原选项已不可用，请重新选择")}</option>}
          {options.map((option, index) => (
            <option key={JSON.stringify(option)} value={index}>{optionLabel(field, option)}</option>
          ))}
        </select>
      ) : field.type === "boolean" ? (
        <input {...accessible} type="checkbox" checked={value === true}
          onChange={(event) => onChange(event.target.checked)} />
      ) : field.type === "array" ? (
        <textarea {...accessible} value={arrayText?.canonical === canonicalArrayText ? arrayText.text : canonicalArrayText} placeholder={placeholder || tr("每行一项")}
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
    const group = field["x-group"]?.trim() || (target === advanced ? "" : tr("基本配置"));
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
              placeholder={clear.includes(name) ? tr("保存后清除") : plugin.config[name + "_configured"] ? tr("已配置") : field["x-placeholder"]}
              onChange={(event) => changeSecret(name, event.target.value)} />
            {plugin.config[name + "_configured"] && (
              <button type="button" className="pill" onClick={() => changeSecret(name, "", true)}>
                {clear.includes(name) ? tr("撤销清除") : tr("清除凭证")}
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
          <span className="plugin-unsaved">{tr("有未保存的更改")}</span>
          <button type="button" className="pill" disabled={busy} onClick={reset}>{tr("重置")}</button>
          {missing.length > 0 && <small>{tr("待填写：{0}", missing.map(([name, field]) => field.title || name).join(tr("、")))}</small>}
        </>}
        {feedback}
        {blockedAction && <small className="plugin-feedback" role="alert">{tr("请先保存配置，再执行此操作")}</small>}
      </div>
      <div className="plugin-actions">
        {primary}
        {(configurable || hasDraft) && <button type="submit" className="primary" disabled={busy || !hasDraft}>
          {tr("保存配置")}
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
          {!configurable && <p className="plugin-group plugin-empty">{tr("此插件无需额外配置，开启即可使用")}</p>}
          {configurable && plugin.status === "needs_config" && !hasDraft && missing.length > 0 &&
            <p className="plugin-config-notice">{tr("待填写：{0}", missing.map(([name, field]) => field.title || name).join(tr("、")))}</p>}
          {renderFields(segmented)}
          {Array.from(groups, ([group, fields]) => {
            const title = group.replace(/\bAdvanced\b/gi, tr("高级"));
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
            <summary>{tr("高级设置")}</summary>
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
      aria-label={tr("启用 {0}", plugin.manifest.name)} aria-checked={plugin.enabled}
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
      {tab.label}{tab.attention && <span className="plugin-tab-alert" aria-label={tr("有异常")} />}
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
  owner_tools?: { enabled: boolean };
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

const routeLabels = { get local() { return tr("本地"); }, get cloud() { return tr("云端"); }, get offline() { return tr("未配置"); }, get unknown() { return tr("无法确认"); } } as const;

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
        if (!response.ok) throw new Error(tr("无法读取模型路由"));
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
    <h4><ShieldCheck aria-hidden="true" />{tr("Dreaming 隐私")}</h4>
    <label className="plugin-pref-row plugin-dream-switch">
      <span>
        <strong>{tr("参与 Dreaming 夜间复盘")}</strong>
        <small>{tr("每次整理最多参考 5 条、共 320 字的插件记录，不会直接放入聊天中。只影响之后的整理。")}</small>
      </span>
      <input type="checkbox" role="switch" aria-label={tr("参与 Dreaming 夜间复盘")} checked={enabled}
        disabled={busy || !savePreferences} onChange={e => update({ dreaming_enabled: e.target.checked })} />
    </label>
    <p className="plugin-field-description">
      {tr("数据隐私级别：")} <span className="plugin-digest-sensitivity" data-sensitivity={scope.sensitivity}>
        {digestSensitivityLabels[scope.sensitivity]}{scope.sensitivity === "sensitive" && tr(" · 默认关闭")}
      </span>
      <span className="plugin-privacy-description">{scope.sensitivity === "normal" ? tr("常规记录可由本机或云端模型处理。") :
        scope.sensitivity === "personal" ? tr("发送给云端前会移除文件路径、邮箱、网址中的附加信息和密钥等凭证。") : tr("敏感记录默认不发给云端模型。你可以在下方单独授权。")}</span>
    </p>
    <div className="plugin-dream-route">
      <div className="plugin-dream-route-head"><span><LockKeyhole aria-hidden="true" />{tr("夜间隐私保护")}</span>
        <small>{tr("Dreaming 使用：")}{route ? routeLabels[route] : tr("读取中")}</small>
      </div>
      <label className="plugin-pref-row plugin-dream-switch">
        <span>
          <strong>{tr("允许云端模型处理敏感记录")}</strong>
          <small>{allowCloud
            ? tr("没设置 Dreaming 模型时，会跳过敏感记录。启用后，敏感记录也可能发给云端模型。")
            : tr("没设置 Dreaming 模型时，会跳过敏感记录。关闭后，仅本机模型可处理敏感记录。若使用云端模型，报告会注明跳过了哪些来源。")}</small>
        </span>
        <input type="checkbox" role="switch" aria-label={tr("允许云端模型处理敏感记录")} checked={allowCloud}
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
  const hasViews = declaredViews.length > 0;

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
      throw new Error(tr("视图渲染失败"));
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
          setPreviewError(err instanceof Error ? err.message : tr("实时预览加载失败"));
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

  if (!hasBriefing && !hasSkills && !hasViews && !digestScopes?.dreaming && !plugin.host_preferences?.owner_tools) return null;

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
    <section className="plugin-group plugin-display-prefs" aria-label={tr("展示与能力偏好")}>
      <h3>{tr("展示与能力偏好")}</h3>
      <p className="plugin-field-description">
        {tr("选择此插件是否参与简报和 Dreaming 夜间复盘，以及如何使用它的内置 Skill 和看板。")}
      </p>

      {plugin.host_preferences?.owner_tools && <div className="plugin-pref-block">
        <label className="plugin-pref-row">
          <span>
            <strong>{tr("允许独立会话使用本机工具")}</strong>
            <small>{tr("适用于此插件的所有项目。仅在工作台直接发送的消息可请求执行命令、读写文件、读取技能和调用已授权的工具。外部动态和任务回执无此权限。")}</small>
          </span>
          <input type="checkbox" checked={plugin.host_preferences.owner_tools.enabled}
            disabled={busy || !savePreferences}
            onChange={e => void savePreferences?.({ owner_tools: { enabled: e.currentTarget.checked } }).catch(() => {})} />
        </label>
      </div>}

      {hasBriefing && (
        <div className="plugin-pref-block">
          <h4>{tr("简报参与与展示")}</h4>
          <div className="plugin-pref-switches">
            {supportsDaily && (
              <label className="plugin-pref-row">
                <span>
                  <strong>{tr("参与每日简报（昨日总结）")}</strong>
                  <small>{tr("在每日早报与按日历史回看中展示该插件的昨日总结卡片")}</small>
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
                  <strong>{tr("参与每周报告")}</strong>
                  <small>{tr("在每周报告与历史周回看中聚合该插件的周度趋势卡片")}</small>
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
              <div className="plugin-pref-density" role="radiogroup" aria-label={tr("简报卡片展示密度")}>
                <span className="plugin-pref-label">{tr("展示模式")}</span>
                <div className="plugin-segmented">
                  <label>
                    <input
                      type="radio"
                      name={`briefing-density-${plugin.manifest.id}`}
                      checked={briefingPrefs.density === "compact"}
                      disabled={busy || !savePreferences}
                      onChange={() => updateBriefing({ density: "compact" })}
                    />
                    <span>{tr("简洁摘要")}</span>
                  </label>
                  <label>
                    <input
                      type="radio"
                      name={`briefing-density-${plugin.manifest.id}`}
                      checked={briefingPrefs.density !== "compact"}
                      disabled={busy || !savePreferences}
                      onChange={() => updateBriefing({ density: "detailed" })}
                    />
                    <span>{tr("展开指标细节")}</span>
                  </label>
                </div>
              </div>

              <div className="plugin-pref-checklist" aria-label={tr("简报卡片展示内容")}>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_metrics}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_metrics: e.target.checked })}
                  />
                  {tr("关键指标卡")}
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_highlights}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_highlights: e.target.checked })}
                  />
                  {tr("亮点条目")}
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_alerts}
                    disabled={busy || !savePreferences}
                    onChange={(e) => updateBriefing({ show_alerts: e.target.checked })}
                  />
                  {tr("异常与提醒条")}
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={briefingPrefs.show_sparkline}
                    disabled={busy || !savePreferences || briefingPrefs.density === "compact"}
                    onChange={(e) => updateBriefing({ show_sparkline: e.target.checked })}
                  />
                  {tr("趋势迷你图")}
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
          <h4>{tr("内置 Skill")}</h4>
          <p className="plugin-field-description">
            {tr("开关状态与「Dreaming 记忆 → Skills」一致。关闭后，主对话不会再自动使用这项 Skill。")}
          </p>
          <ul className="plugin-skill-pref-list">
            {bundledSkills.map((sk) => (
              <li key={sk.slug} className="plugin-pref-row">
                <span>
                  <strong>
                    {sk.title}
                    {sk.overridden_by_user && (
                      <small className="plugin-skill-tag">{tr("已被自定义覆盖")}</small>
                    )}
                    {!sk.active && (
                      <small className="plugin-skill-tag">{tr("插件未就绪")}</small>
                    )}
                  </strong>
                  {sk.trigger && <small>{sk.trigger}</small>}
                </span>
                <input
                  type="checkbox"
                  aria-label={tr("启用内置 Skill {0}", sk.title)}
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
      {hasViews && <div className="plugin-pref-block plugin-views-pref-slot" data-has-views={hasViews}>
        <h4>{tr("插件看板偏好")}</h4>
        <div className="plugin-pref-switches">
          <label className="plugin-pref-row">
            <span>
              <strong>{tr("在 Dreaming 记忆中显示看板入口")}</strong>
              <small>{tr("开启后，可选哪些看板显示在「Dreaming 记忆」顶部。")}</small>
            </span>
            <input
              type="checkbox"
              checked={viewsPrefs.quick_entry_enabled}
              disabled={busy || !savePreferences}
              onChange={(e) => updateViews({ quick_entry_enabled: e.target.checked })}
            />
          </label>

          <ul className="plugin-view-pref-list" aria-label={tr("插件视图列表")}>
            {declaredViews.map((v) => (
              <li key={v.id} className="plugin-view-pref-item" data-view-id={v.id}>
                <div className="plugin-view-pref-head">
                  <div className="plugin-view-pref-info">
                    <strong>{v.title}</strong>
                    {v.description && <small>{v.description}</small>}
                  </div>
                  <button
                    type="button"
                    className={`pill plugin-view-preview-pick${activePreviewId === v.id ? " is-active" : ""}`}
                    onClick={() => setPreviewViewId(v.id)}
                  >
                    {activePreviewId === v.id ? tr("正在预览") : tr("实时预览")}
                  </button>
                </div>
                <div className="plugin-view-pref-controls">
                  <label>
                    <input
                      type="checkbox"
                      aria-label={tr("展示视图 {0}", v.title)}
                      checked={v.enabled}
                      disabled={busy || !savePreferences}
                      onChange={(e) => updateViewItem(v.id, { enabled: e.target.checked })}
                    />
                    <span>{tr("是否展示")}</span>
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      aria-label={tr("默认直接显示 {0}", v.title)}
                      checked={v.live_render}
                      disabled={busy || !savePreferences || !v.enabled}
                      onChange={(e) => updateViewItem(v.id, { live_render: e.target.checked })}
                    />
                    <span>{v.live_render ? tr("默认直接显示") : tr("点击后再加载")}</span>
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      aria-label={tr("Dreaming 快捷入口 {0}", v.title)}
                      checked={v.quick_entry_pref}
                      disabled={
                        busy ||
                        !savePreferences ||
                        !v.enabled ||
                        !viewsPrefs.quick_entry_enabled
                      }
                      onChange={(e) => updateViewItem(v.id, { quick_entry: e.target.checked })}
                    />
                    <span>{tr("Dreaming 快捷入口")}</span>
                  </label>
                </div>
              </li>
            ))}
          </ul>

          {activePreviewMeta && (
            <div className="plugin-view-preview-box" aria-label={tr("视图实时预览")}>
              <div className="plugin-view-preview-bar">
                <strong>{tr("实时预览 ·")} {activePreviewMeta.title}</strong>
                <span className="plugin-field-description">
                  {activePreviewMeta.live_render ? tr("默认直接显示") : tr("点击后再加载")}
                </span>
              </div>
              {!activePreviewMeta.enabled ? (
                <p className="plugin-field-description plugin-views-slot-hint">
                  {tr("该视图已关闭展示，勾选「是否展示」后即可实时预览。")}
                </p>
              ) : !activePreviewMeta.ready ? (
                <p className="plugin-field-description plugin-views-slot-hint">
                  {tr("请先启用插件并完成必填配置，保存后将基于插件真实数据实时预览此视图。")}
                </p>
              ) : previewLoading && !previewCard ? (
                <p className="plugin-field-description plugin-views-slot-hint">
                  {tr("正在加载最新数据以供预览…")}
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
  const tabs: Parameters<typeof PluginTabs<ConfigTab>>[0]["tabs"] = [{ id: "config", label: tr("配置") }];
  if (hasDiagnostics) tabs.push({ id: "diagnostics", label: tr("运行与诊断"), attention: plugin.status === "degraded"
    || (Array.isArray(panel?.alerts) && panel.alerts.some((alert) => alert?.tone === "error" || alert?.tone === "warn"))
    || (Array.isArray(panel?.checklist) && panel.checklist.some((check) => check?.status === "fail" || check?.status === "warn")) });
  tabs.push({ id: "manage", label: tr("权限与管理") });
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
          <span><ArrowLeft size={14} aria-hidden="true" /> {tr("插件中心")}</span>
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
            <span><BookOpen size={14} aria-hidden="true" /> {tr("图文教程")}</span>
          </button>}
          <PluginSwitch plugin={plugin} disabled={busy} toggle={toggle} />
        </div>
      </div>
      <PluginTabs label={tr("插件配置分区")} tabs={tabs} active={activeTab} setActive={setTab} prefix={prefix} />
    </header>
    <div className="plugin-workspace" data-companion={Boolean(docs && wide)}>
      <div className="plugin-workspace-main">
        <div {...tabPanel("config")} className="plugin-config-content" hidden={activeTab !== "config"}>
          <PluginConfigForm formVersion={formVersion} plugin={plugin} busy={busy} save={save} patch={patch} setPatch={setPatch}
            primary={primary} secondary={secondary} feedback={feedback} reset={reset} blockedAction={blockedAction}>
            {plugin.status === "degraded" && <p className="plugin-config-notice" data-tone="error">
              {panel?.summary || tr("插件运行异常")}
              {hasDiagnostics && <button type="button" className="pill" onClick={() => {
                setTab("diagnostics");
                document.getElementById(prefix + "diagnostics")?.focus();
              }}>{tr("查看诊断")}</button>}
            </p>}
            {!meta && panel?.setup_guide && <PluginSetupGuide guide={panel.setup_guide} folded onAction={runAction} canAct={canAct} />}
            {actionCopies != null && showCopies && <div className="plugin-group plugin-action-result">
              <button type="button" className="pill" aria-label={tr("关闭操作结果")} onClick={() => setShowCopies(false)}>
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
        {activeTab !== "config" && blockedAction && <p className="plugin-feedback" role="alert">{tr("请先保存配置，再执行此操作")}</p>}
        {hasDiagnostics && <div {...tabPanel("diagnostics")} className="plugin-diagnostic-content" hidden={activeTab !== "diagnostics"}>
          {activeTab === "diagnostics" && panel && <PluginStatusPanel panel={panel} description={plugin.manifest.description}
            fallbackBadge={<PluginHealth plugin={plugin} />} onAction={runAction} canAct={canAct} />}
        </div>}
        <div {...tabPanel("manage")} className="plugin-management" hidden={activeTab !== "manage"}>
          {activeTab === "manage" && <>
            <section className="plugin-group">
              <h3>{tr("插件信息")}</h3>
              <dl>
                <dt>{tr("版本")}</dt><dd>v{plugin.manifest.version}</dd>
                <dt>{tr("来源")}</dt><dd>{source}</dd>
              </dl>
              <details>
                <summary>{tr("核对来源")}</summary>
                <dl><dt>{tr("文件校验指纹")}</dt><dd><code title={plugin.fingerprint}>{plugin.fingerprint}</code></dd></dl>
              </details>
              {plugin.update_source && <button type="button" className="pill" disabled={busy} onClick={update}>{tr("检查并更新")}</button>}
            </section>
            {(capabilities.length > 0 || permissions.length > 0) && <section className="plugin-group">
              <h3>{tr("能力与权限")}</h3>
              {capabilities.length > 0 && <ul className="plugin-capabilities" aria-label={tr("插件能力")}>
                {capabilities.map((capability) => <li key={capability}>
                  {getLabel(capabilityLabels, capability) || tr("其他能力")}
                </li>)}
              </ul>}
              {permissions.length > 0 && <ul className="plugin-permissions" aria-label={tr("插件声明的权限")}>
                {permissions.map((permission) => <li key={permission}>{permissionLabel(permission, plugin.manifest.event_labels)}</li>)}
              </ul>}
            </section>}
            <section className="plugin-group plugin-danger-zone" data-neko-protected="plugin-controls">
              <h3>{tr("卸载")}</h3>
              <p>{tr("卸载会清除插件凭证，并保留普通配置。")}</p>
              <button type="button" className="pill danger-btn" disabled={busy} onClick={uninstall}>{tr("卸载插件")}</button>
            </section>
          </>}
        </div>
      </div>
      {docs && <PluginDocsPanel {...docs} id={docsId} close={closeDocs} companion={wide}
        onInputModality={(keyboard) => { restoreTutorialFocus.current = keyboard; }} />}
    </div>
  </section>;
}
