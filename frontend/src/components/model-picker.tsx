import { tr, getLocale } from "../i18n/index.ts";
import { mainEffortLabel, MainEffortControl, type MainEffortProps } from "./codex-effort";
import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Check,
  ChevronDown,
  ChevronRight,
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

import { ModelBrand } from "./model-brand";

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
        title: tr("智能自动"),
        tier: label || undefined,
        tierTone: "default" as const,
        tooltip: tr("智能自动 · {0}", label || tr("跟随服务端")),
      };
    }
    if (activeProvider === "local" || activeProvider === "ollama") {
      return {
        prefix: "",
        title: meta.name,
        tier:
          activeProvider === "ollama"
            ? modelsByProvider.ollama || undefined
            : tr("离线"),
        tierTone: "default" as const,
        tooltip: `${meta.name} · ${(activeProvider === "ollama" && modelsByProvider.ollama) || meta.tagline}`,
      };
    }
    const effectiveModel = currentModel || modelsByProvider[activeProvider];
    const fmt = formatModelDisplay(activeProvider, effectiveModel,
      activeProvider === "codex" && effectiveModel ? codexChannels?.[effectiveModel] : undefined);
    return {
      prefix: fmt.channel || meta.name,
      channel: fmt.channel,
      title: fmt.raw === "default" ? tr("默认模型") : fmt.title,
      tier: fmt.raw === "default" ? undefined : fmt.tier,
      tierTone: fmt.tierTone,
      tooltip: [meta.name, fmt.channel, fmt.title, fmt.tier].filter(Boolean).join(" · "),
    };
  }, [activeProvider, autoModel, autoProvider, currentModel, modelsByProvider, dynamicProviders, codexChannels, getLocale()]);

  const tooltip = triggerDisplay.tooltip;
  const effortBar = (
    <div className="mp-effort-bar">
      <MainEffortControl {...mainEffort} />
    </div>
  );

  const effort = mainEffortLabel(mainEffort);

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
        title={modelId === "default" ? undefined : modelId}
        type="button"
        aria-pressed={isSelected}
        disabled={disabled}
        className={"mp-model-item" + (isSelected ? " selected" : "")}
        onClick={() => handlePick(p, modelId)}
      >
        <ModelBrand provider={p} model={modelId} />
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
          aria-label={tr("选择主会话模型")}
          style={{
            top: coords.top,
            left: coords.left,
            maxHeight: coords.maxHeight,
          }}
        >
          {/* Desktop Split-Pane View */}
          <div className="mp-split">
            <div className="mp-rail" role="group" aria-label={tr("模型来源")}>
              <div className="mp-section-label">{tr("模型来源")}</div>
              {providerOrder(dynamicProviders).map((key, index) => {
                const meta = resolveProviderMeta(key, dynamicProviders);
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
                        <ModelBrand provider={key} />
                      </span>
                      <span className="mp-provider-text">
                        <span className="mp-provider-name">{meta.name}</span>
                        <small>
                          {configured
                            ? multi
                              ? tr("{0} 个模型", getModels(key).length)
                              : key === "auto"
                                ? tr("服务端默认")
                                : key === "local"
                                  ? tr("离线记事")
                                  : tr("本机运行")
                            : key === "dsh" ? tr("在模型与额度中检测环境") : tr("未配置")}
                        </small>
                      </span>
                      {isActive && (
                        <span
                          className="mp-active-dot"
                          style={{ background: meta.color }}
                          aria-label={tr("当前使用")}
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
                      ? tr("按你的偏好自动选择模型。当前使用：{0}", autoModel ? formatModelDisplay(autoProvider || "auto", autoModel).title : tr("尚未选择"))
                      : focusedProvider === "local"
                        ? tr("完全离线运行，不消耗任何订阅或云端余额，适合快速分类记事与待办管理。")
                        : focusedConfigured
                          ? tr("本机私有模型运行（{0}），数据不离开本机。", modelsByProvider.ollama)
                          : tr("此来源还不能使用。请到「模型与额度」登录账号或填写服务密钥。")}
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
                          <Check /> {tr("当前已启用")} {focusedMeta.name}
                        </>
                      ) : (
                        <>{tr("切换至")} {focusedMeta.name}</>
                      )}
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Mobile Single-Column Grouped Accordion View */}
          <div className="mp-accordion">
            <div className="mp-section-label">{tr("选择主会话模型")}</div>
            <div className="mp-current">{tr("当前 ·")} {tooltip}</div>
            {effortBar}
            {providerOrder(dynamicProviders).map((key) => {
              const meta = resolveProviderMeta(key, dynamicProviders);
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
                      <ModelBrand provider={key} />
                    </span>
                    <span className="mp-provider-text">
                      <span className="mp-provider-name">{meta.name}</span>
                      <small>
                        {configured ? meta.tagline : providerNotices?.[key] || tr("未配置")}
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
        aria-label={tr("切换主会话模型，当前 {0}{1}", tooltip, effort ? tr("，推理强度 {0}", effort) : "")}
        aria-expanded={open}
        aria-haspopup="dialog"
        title={tooltip}
        disabled={disabled}
        onClick={() => !disabled && setOpen((v) => !v)}
      >
        <ModelBrand provider={activeProvider === "auto" ? autoProvider || "auto" : activeProvider}
          model={activeProvider === "auto" ? autoModel : currentModel || modelsByProvider[activeProvider]} />
        {effort && <span className="mp-mobile-effort">{effort}</span>}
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
