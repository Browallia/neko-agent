import { MainEffortControl, type MainEffortProps } from "./codex-effort";
import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Cloud,
  Feather,
  Laptop,
  MessageSquare,
  Sparkles,
  Terminal,
  Wand2,
} from "lucide-react";
import {
  resolveProviderMeta,
  providerOrder,
  type DynamicProviders,
  formatModelDisplay,
  type CodexChannels,
  type ModelDisplay,
  type ProviderKey,
} from "../lib/model-meta";

// Local SVGs from @lobehub/icons-static-svg 1.107.0 (see assets/brands/LICENSE).
import antigravity from "../assets/brands/antigravity-color.svg";
import claude from "../assets/brands/claude-color.svg";
import codex from "../assets/brands/codex-color.svg";
import deepseek from "../assets/brands/deepseek-color.svg";
import gemini from "../assets/brands/gemini-color.svg";
import ollama from "../assets/brands/ollama.svg";
import openai from "../assets/brands/openai.svg";
import qwen from "../assets/brands/qwen-color.svg";

function modelLogo(provider: ProviderKey, model?: string | null) {
  const id = model?.trim().toLowerCase().split("/").pop();
  if (!id || id === "default") {
    if (provider === "agy") return antigravity;
    if (provider === "codex") return codex;
    if (provider === "claude") return claude;
    if (provider === "deepseek" || provider === "dsh") return deepseek;
  }
  if (id?.startsWith("gemini")) return gemini;
  if (id?.startsWith("claude")) return claude;
  if (id?.startsWith("deepseek")) return deepseek;
  if (id?.startsWith("qwen")) return qwen;
  if (id?.startsWith("codex")) return codex;
  if (/^(gpt|openai|o[134])([-.:_]|$)/.test(id || "")) return openai;
  if (provider === "ollama") return ollama;
}

export type ModelPickerProps = {
  codexChannels?: CodexChannels;
  dynamicProviders?: DynamicProviders;
  provider: string;
  currentModel?: string | null;
  autoModel?: string;
  modelsByProvider: Record<string, string | null>;
  providerNotices?: Record<string, string>;
  selectableModels: Record<string, string[]>;
  mainEffort: MainEffortProps;
  autoProvider?: string;
  disabled?: boolean;
  onSelect: (provider: ProviderKey, model?: string) => void;
};

export const PROVIDER_ICONS: Record<ProviderKey, typeof Sparkles> = {
  auto: Wand2,
  agy: Sparkles,
  codex: Terminal,
  claude: MessageSquare,
  dsh: Terminal,
  deepseek: Cloud,
  ollama: Laptop,
  local: Feather,
};

export function ModelPicker({
  codexChannels,
  dynamicProviders,
  provider,
  currentModel,
  autoModel,
  modelsByProvider,
  providerNotices,
  selectableModels,
  mainEffort,
  autoProvider,
  disabled,
  onSelect,
}: ModelPickerProps) {
  const [open, setOpen] = useState(false);
  const activeProvider = (
    providerOrder(dynamicProviders).includes(provider as ProviderKey) ? provider : "auto"
  ) as ProviderKey;
  const [focusedProvider, setFocusedProvider] =
    useState<ProviderKey>(activeProvider);
  const [expandedMobile, setExpandedMobile] =
    useState<ProviderKey>(activeProvider);
  const [coords, setCoords] = useState<{
    top: number;
    left: number;
    maxHeight: number;
  }>({ top: 56, left: 16, maxHeight: 460 });

  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const isConfigured = (key: ProviderKey) => {
    if (!providerOrder(dynamicProviders).includes(key)) return false;
    if (key === "auto") return Boolean(autoModel);
    if (key === "local") return true;
    if (dynamicProviders?.[key]) return !providerNotices?.[key] && Boolean(selectableModels[key]?.length);
    return !providerNotices?.[key] && Boolean(modelsByProvider[key] || selectableModels[key]?.length);
  };

  const getModels = (key: ProviderKey): string[] => {
    const list = selectableModels[key] || [];
    if (dynamicProviders?.[key]) return list;
    const current = modelsByProvider[key];
    if (current && !list.includes(current)) {
      return [current, ...list];
    }
    return list;
  };

  useEffect(() => {
    if (open) {
      setFocusedProvider(activeProvider);
      setExpandedMobile(activeProvider);
    }
  }, [open, activeProvider]);

  useLayoutEffect(() => {
    if (!open) return;
    function updatePosition() {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const isCompact = vw < 640;
      const menuW = isCompact
        ? Math.min(360, vw - 20)
        : Math.min(496, vw - 24);
      const left = Math.max(10, Math.min(rect.left, vw - menuW - 10));
      const top = rect.bottom + 8;
      const maxHeight = Math.min(500, vh - top - 16);
      setCoords({ top, left, maxHeight });
    }
    updatePosition();
    window.addEventListener("resize", updatePosition);
    window.addEventListener("scroll", updatePosition, true);
    return () => {
      window.removeEventListener("resize", updatePosition);
      window.removeEventListener("scroll", updatePosition, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: PointerEvent) {
      const target = e.target as Node;
      if (
        !triggerRef.current?.contains(target) &&
        !menuRef.current?.contains(target)
      ) {
        setOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
        triggerRef.current?.focus();
      }
    }
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const triggerDisplay = useMemo(() => {
    const meta = resolveProviderMeta(activeProvider, dynamicProviders);
    if (activeProvider === "auto") {
      const sub = autoModel ? formatModelDisplay(autoProvider || "auto", autoModel,
        autoProvider === "codex" ? codexChannels?.[autoModel] : undefined) : null;
      const label = sub && [sub.channel, sub.title].filter(Boolean).join(" · ");
      return {
        prefix: "",
        title: "智能自动",
        tier: label || undefined,
        tierTone: "default" as const,
        tooltip: `智能自动 · ${label || "跟随服务端"}`,
      };
    }
    if (activeProvider === "local" || activeProvider === "ollama") {
      return {
        prefix: "",
        title: meta.name,
        tier:
          activeProvider === "ollama"
            ? modelsByProvider.ollama || undefined
            : "离线",
        tierTone: "default" as const,
        tooltip: `${meta.name} · ${modelsByProvider[activeProvider] || meta.tagline}`,
      };
    }
    const effectiveModel = currentModel || modelsByProvider[activeProvider];
    const fmt = formatModelDisplay(activeProvider, effectiveModel,
      activeProvider === "codex" && effectiveModel ? codexChannels?.[effectiveModel] : undefined);
    return {
      prefix: fmt.channel || meta.name,
      channel: fmt.channel,
      title: fmt.raw === "default" ? "默认模型" : fmt.title,
      tier: fmt.raw === "default" ? undefined : fmt.tier,
      tierTone: fmt.tierTone,
      tooltip: [meta.name, fmt.channel, fmt.title, fmt.tier].filter(Boolean).join(" · "),
    };
  }, [activeProvider, autoModel, autoProvider, currentModel, modelsByProvider, dynamicProviders, codexChannels]);

  const tooltip = triggerDisplay.tooltip;
  const effortBar = (
    <div className="mp-effort-bar">
      <MainEffortControl {...mainEffort} />
    </div>
  );

  const logo = modelLogo(
    activeProvider,
    activeProvider === "auto"
      ? autoModel
      : currentModel || modelsByProvider[activeProvider],
  );
  const FallbackIcon = PROVIDER_ICONS[activeProvider] || PROVIDER_ICONS.auto;

  function handlePick(p: ProviderKey, model?: string) {
    if (disabled || !isConfigured(p)) return;
    onSelect(p, model);
    setOpen(false);
    triggerRef.current?.focus();
  }

  function renderModels(p: ProviderKey, ids: string[]) {
    const rows = ids.map(id => formatModelDisplay(p, id, p === "codex" ? codexChannels?.[id] : undefined));
    const grouped = new Set(rows.map(row => row.channel).filter(Boolean)).size > 1;
    return rows.map((row, i) => (
      <Fragment key={row.raw}>
        {grouped && row.channel && row.channel !== rows[i - 1]?.channel && (
          <div className="mp-channel-group-head">{row.channel}</div>
        )}
        {renderModelRow(p, row)}
      </Fragment>
    ));
  }

  function renderModelRow(p: ProviderKey, fmt: ModelDisplay) {
    const modelId = fmt.raw;
    const activeForProvider = modelsByProvider[p] || getModels(p)[0];
    const isSelected = activeProvider === p && activeForProvider === modelId;
    return (
      <button
        key={modelId}
        type="button"
        aria-pressed={isSelected}
        disabled={disabled}
        className={"mp-model-item" + (isSelected ? " selected" : "")}
        onClick={() => handlePick(p, modelId)}
      >
        <div className="mp-model-main">
          <div className="mp-model-top">
            {fmt.channel && (
              <span className="model-channel" data-tone={fmt.channelTone} title={fmt.channel}>
                {fmt.channel}
              </span>
            )}
            <span className="mp-model-title">{fmt.title}</span>
            {fmt.tier && (
              <span
                className={
                  "model-tier" + (fmt.tierTone ? " tone-" + fmt.tierTone : "")
                }
              >
                {fmt.tier}
              </span>
            )}
          </div>
          {fmt.description !== fmt.raw && (
            <div className="mp-model-desc">{fmt.description}</div>
          )}
          {fmt.raw !== "default" && fmt.channelTone !== "api" && (
            <div className="mp-model-raw">{fmt.raw}</div>
          )}
        </div>
        <span className="mp-check-slot">{isSelected && <Check />}</span>
      </button>
    );

  }

  const focusedMeta = resolveProviderMeta(focusedProvider, dynamicProviders);
  const focusedModels = getModels(focusedProvider);
  const focusedConfigured = isConfigured(focusedProvider);

  const popover = open
    ? createPortal(
        <div
          ref={menuRef}
          className="mp-popover"
          role="dialog"
          aria-label="选择主会话模型"
          style={{
            top: coords.top,
            left: coords.left,
            maxHeight: coords.maxHeight,
          }}
        >
          {/* Desktop Split-Pane View */}
          <div className="mp-split">
            <div className="mp-rail" role="group" aria-label="模型来源">
              <div className="mp-section-label">模型来源</div>
              {providerOrder(dynamicProviders).map((key, index) => {
                const meta = resolveProviderMeta(key, dynamicProviders);
                const Icon = PROVIDER_ICONS[key] || PROVIDER_ICONS.auto;
                const configured = isConfigured(key);
                const isActive = activeProvider === key;
                const isFocused = focusedProvider === key;
                const multi = Boolean(meta.multiModel && getModels(key).length);
                const needsDivider = index === 1 || key === "deepseek";
                return (
                  <div key={key}>
                    {needsDivider && <div className="mp-divider" />}
                    <button
                      type="button"
                      disabled={!configured}
                      title={providerNotices?.[key]}
                      className={
                        "mp-provider-btn" +
                        (isFocused ? " focused" : "") +
                        (isActive ? " active" : "")
                      }
                      onMouseEnter={() => configured && setFocusedProvider(key)}
                      onFocus={() => configured && setFocusedProvider(key)}
                      onClick={() => {
                        if (!configured) return;
                        if (multi) {
                          setFocusedProvider(key);
                        } else {
                          handlePick(key);
                        }
                      }}
                    >
                      <span
                        className="mp-provider-icon"
                        style={{
                          color: configured ? meta.color : undefined,
                          background: configured ? meta.soft : undefined,
                        }}
                      >
                        <Icon />
                      </span>
                      <span className="mp-provider-text">
                        <span className="mp-provider-name">{meta.name}</span>
                        <small>
                          {configured
                            ? multi
                              ? `${getModels(key).length} 个模型`
                              : key === "auto"
                                ? "服务端默认"
                                : key === "local"
                                  ? "离线记事"
                                  : "本机运行"
                            : key === "dsh" ? "在模型与额度中检测环境" : "未配置"}
                        </small>
                      </span>
                      {isActive && (
                        <span
                          className="mp-active-dot"
                          style={{ background: meta.color }}
                          aria-label="当前使用"
                        />
                      )}
                      {multi && configured && (
                        <ChevronRight className="mp-arrow" />
                      )}
                    </button>
                  </div>
                );
              })}
            </div>

            <div className="mp-detail">
              {effortBar}
              <div className="mp-detail-head">
                <span
                  className="ui-dot"
                  style={{ background: focusedMeta.color }}
                />
                <div className="mp-detail-head-text">
                  <span className="mp-detail-title">{focusedMeta.name}</span>
                  <small>{focusedMeta.tagline}</small>
                </div>
              </div>
              {focusedConfigured && focusedMeta.multiModel && focusedModels.length > 0 ? (
                <div className="mp-model-list">
                  {renderModels(focusedProvider, focusedModels)}
                </div>
              ) : (
                <div className="mp-single-card">
                  <p>
                    {focusedProvider === "auto"
                      ? `自动跟随路由规则 (instructions.md) 与服务端配置。当前解析为：${autoModel || "未配置"}`
                      : focusedProvider === "local"
                        ? "完全离线运行，不消耗任何订阅或云端余额，适合快速分类记事与待办管理。"
                        : focusedConfigured
                          ? `本机私有模型运行（${modelsByProvider.ollama}），数据不离开本机。`
                          : "当前来源未配置，请在「账号与额度」中完成 CLI 登录或绑定 API Key。"}
                  </p>
                  {focusedConfigured && (
                    <button
                      type="button"
                      className={
                        "mp-single-select" +
                        (activeProvider === focusedProvider ? " selected" : "")
                      }
                      onClick={() => handlePick(focusedProvider)}
                    >
                      {activeProvider === focusedProvider ? (
                        <>
                          <Check /> 当前已启用 {focusedMeta.name}
                        </>
                      ) : (
                        <>切换至 {focusedMeta.name}</>
                      )}
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Mobile Single-Column Grouped Accordion View */}
          <div className="mp-accordion">
            <div className="mp-section-label">选择主会话模型</div>
            <div className="mp-current">当前 · {tooltip}</div>
            {effortBar}
            {providerOrder(dynamicProviders).map((key) => {
              const meta = resolveProviderMeta(key, dynamicProviders);
              const Icon = PROVIDER_ICONS[key] || PROVIDER_ICONS.auto;
              const configured = isConfigured(key);
              const isActive = activeProvider === key;
              const models = getModels(key);
              const multi = Boolean(meta.multiModel && models.length > 0);
              const expanded = expandedMobile === key;
              return (
                <div
                  key={key}
                  className={"mp-acc-group" + (expanded ? " expanded" : "")}
                >
                  <button
                    type="button"
                    disabled={!configured}
                    className={
                      "mp-acc-head" + (isActive ? " active" : "")
                    }
                    onClick={() => {
                      if (!configured) return;
                      if (multi) {
                        setExpandedMobile(expanded ? ("" as ProviderKey) : key);
                      } else {
                        handlePick(key);
                      }
                    }}
                  >
                    <span
                      className="mp-provider-icon"
                      style={{
                        color: configured ? meta.color : undefined,
                        background: configured ? meta.soft : undefined,
                      }}
                    >
                      <Icon />
                    </span>
                    <span className="mp-provider-text">
                      <span className="mp-provider-name">{meta.name}</span>
                      <small>
                        {configured ? meta.tagline : providerNotices?.[key] || "未配置"}
                      </small>
                    </span>
                    {isActive && !multi && <Check className="mp-acc-check" />}
                    {multi && configured && (
                      <ChevronDown className="mp-acc-chevron" />
                    )}
                  </button>
                  {multi && configured && expanded && (
                    <div className="mp-acc-body">
                      {renderModels(key, models)}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>,
        document.body,
      )
    : null;

  return (
    <div className="mp-root">
      <button
        ref={triggerRef}
        type="button"
        className={"mp-trigger" + (open ? " open" : "")}
        data-channel={triggerDisplay.channel}
        aria-label={`切换主会话模型，当前 ${tooltip}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        title={tooltip}
        disabled={disabled}
        onClick={() => !disabled && setOpen((v) => !v)}
      >
        <span className="mp-brand" aria-hidden="true">
          {logo ? (
            <img
              src={logo}
              alt=""
              className={logo === openai || logo === ollama ? "mono" : undefined}
            />
          ) : (
            <FallbackIcon />
          )}
        </span>
        <span className="mp-trigger-title">
          {triggerDisplay.prefix && (
            <span className="mp-trigger-prefix">{triggerDisplay.prefix} · </span>
          )}
          {triggerDisplay.title}
        </span>
        {triggerDisplay.tier && (
          <span
            className={
              "model-tier" +
              (triggerDisplay.tierTone ? " tone-" + triggerDisplay.tierTone : "")
            }
          >
            {triggerDisplay.tier}
          </span>
        )}
        <ChevronDown className="mp-trigger-chevron" />
      </button>
      {popover}
    </div>
  );
}
