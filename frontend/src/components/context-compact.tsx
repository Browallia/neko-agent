import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowRightLeft,
  CheckCircle2,
  Loader2,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";
import { Markdown } from "./markdown";
import {
  PROVIDER_META,
  formatModelDisplay,
  type ProviderKey,
} from "../lib/model-meta";

export type CompactionRecord = {
  id: number;
  upto_message_id: number;
  source_count: number;
  char_count_before: number;
  summary: string;
  mode: "manual" | "auto" | "handoff" | string;
  created_at: string;
  status: "active" | "staged" | "superseded";
  quality: "llm" | "rule";
  trigger_reason: string;
  session_epoch: number;
};

export type HandoffRecord = {
  id: number;
  from_provider: string;
  from_model: string;
  to_provider: string;
  to_model: string;
  at_message_id: number;
  compaction_id: number | null;
  consumed: number;
  created_at: string;
};

export type ContextState = {
  active_turns: number;
  uncompacted_turns: number;
  uncompacted_chars: number;
  context_tokens: number;
  rotate_limit_tokens: number;
  soft_limit_tokens: number;
  usage_pct: number;
  token_source: "measured" | "estimated";
  session_mode: "native_thread" | "stateless_window";
  rotation_state: "idle" | "precomputing" | "ready_to_rotate";
  pending_summary: { upto_message_id: number; quality: string; created_at: string; ready: boolean } | null;
  estimated_tokens: number;
  context_window: number;
  keep_recent_turns: number;
  auto_compact_turns: number;
  auto_compact_chars: number;
  needs_compact: boolean;
  compaction: CompactionRecord | null;
  handoff: HandoffRecord | null;
};

export type ContextSettings = {
  context_rotate_max_tokens: string;
  context_idle_rotate_hours: string;
};

export function contextLevel(state?: ContextState): "normal" | "high" | "critical" {
  if (!state) return "normal";
  const usage = contextUsagePercent(state);
  if (state.needs_compact || usage >= 90) return "critical";
  if (state.context_tokens >= state.soft_limit_tokens || usage >= 70) return "high";
  return "normal";
}

export function contextUsagePercent(state?: ContextState): number {
  const usage = state?.usage_pct;
  return usage !== undefined && Number.isFinite(usage) ? Math.min(100, Math.max(0, usage)) : 0;
}

export function litContextSegments(state?: ContextState): number {
  return Math.ceil(contextUsagePercent(state) * 6 / 100);
}

export function contextSettingsChanged(maxTokens: string, idleHours: string, settings?: ContextSettings): boolean {
  return settings !== undefined &&
    (Number(maxTokens) !== Number(settings.context_rotate_max_tokens) ||
      Number(idleHours) !== Number(settings.context_idle_rotate_hours));
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function count(value?: number) {
  return value != null && Number.isFinite(value) ? value.toLocaleString() : "—";
}

function formatEndpointLabel(provider: string, model: string) {
  const meta = PROVIDER_META[provider as ProviderKey];
  const pName = meta?.name || provider;
  if (!model || model === "default" || model === "本地规则") {
    return pName;
  }
  const fmt = formatModelDisplay(provider, model);
  if (fmt.raw === "default") return pName;
  return `${pName} · ${fmt.title}${fmt.tier ? " " + fmt.tier : ""}`;
}

function formatModeLabel(mode: string) {
  if (mode === "auto") return "自动整理";
  if (mode === "handoff") return "切模型交接";
  return "手动整理";
}

export function ContextCompactControl({
  state,
  settings,
  open,
  onOpenChange,
  compacting,
  disabled,
  onCompact,
  onSaveSettings,
  onRefresh,
}: {
  state?: ContextState;
  settings?: ContextSettings;
  open: boolean;
  onOpenChange: (next: boolean) => void;
  compacting: boolean;
  disabled?: boolean;
  onCompact: () => Promise<void>;
  onSaveSettings: (settings: { context_rotate_max_tokens: number; context_idle_rotate_hours: number }) => Promise<void>;
  onRefresh: () => Promise<void>;
}) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const [maxTokens, setMaxTokens] = useState("");
  const [idleHours, setIdleHours] = useState("");
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [actionError, setActionError] = useState("");
  const onRefreshRef = useRef(onRefresh);
  onRefreshRef.current = onRefresh;
  const openRefresh = useRef(0);
  const submittedSettings = useRef<{ max: number; idle: number } | null>(null);
  const [coords, setCoords] = useState<{
    top: number;
    left: number;
    maxHeight: number;
  }>({ top: 56, left: 16, maxHeight: 460 });

  useEffect(() => {
    if (!open) return;
    const request = ++openRefresh.current;
    submittedSettings.current = null;
    setDirty(false);
    setMaxTokens(settings?.context_rotate_max_tokens ?? "");
    setIdleHours(settings?.context_idle_rotate_hours ?? "");
    setActionError("");
    void onRefreshRef.current().catch((error) => {
      if (openRefresh.current === request) setActionError(errorMessage(error));
    });
    return () => { openRefresh.current++; };
  }, [open]);

  useEffect(() => {
    if (!open || saving) return;
    const submitted = submittedSettings.current;
    if (submitted &&
      submitted.max === Number(settings?.context_rotate_max_tokens) &&
      submitted.idle === Number(settings?.context_idle_rotate_hours)) {
      submittedSettings.current = null;
      setDirty(false);
      setMaxTokens(settings?.context_rotate_max_tokens ?? "");
      setIdleHours(settings?.context_idle_rotate_hours ?? "");
    } else if (!dirty) {
      setMaxTokens(settings?.context_rotate_max_tokens ?? "");
      setIdleHours(settings?.context_idle_rotate_hours ?? "");
    }
  }, [open, settings?.context_rotate_max_tokens, settings?.context_idle_rotate_hours, dirty, saving]);

  useLayoutEffect(() => {
    if (!open) return;
    popRef.current?.querySelector<HTMLButtonElement>(".cc-close")?.focus({ preventScroll: true });
    function updatePos() {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth;
      const vh = window.visualViewport?.height ?? window.innerHeight;
      const width = Math.min(320, vw - 20);
      const left = Math.max(10, Math.min((vw <= 768 ? vw : rect.right) - width, vw - width - 10));
      const top = rect.bottom + 4;
      const maxHeight = Math.max(100, Math.min(530, vh - top - 10));
      setCoords({ top, left, maxHeight });
    }
    updatePos();
    window.addEventListener("resize", updatePos);
    window.visualViewport?.addEventListener("resize", updatePos);
    window.addEventListener("scroll", updatePos, true);
    return () => {
      window.removeEventListener("resize", updatePos);
      window.visualViewport?.removeEventListener("resize", updatePos);
      window.removeEventListener("scroll", updatePos, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: PointerEvent) {
      const target = e.target as Node;
      if (
        !triggerRef.current?.contains(target) &&
        !popRef.current?.contains(target)
      ) {
        onOpenChange(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        onOpenChange(false);
        triggerRef.current?.focus();
      }
    }
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onOpenChange]);

  const level = contextLevel(state);
  const segments = litContextSegments(state);
  const usage = contextUsagePercent(state);
  const status = level === "critical" ? "临界" : level === "high" ? "偏高" : "正常";
  const label = state ? `对话记忆${status}，已用 ${usage}%` : "正在读取对话记忆容量";
  const comp = state?.compaction;
  const limit = Number.isFinite(state?.rotate_limit_tokens) ? state!.rotate_limit_tokens : 0;
  const used = Number.isFinite(state?.context_tokens) ? state!.context_tokens : 0;
  const available = Math.max(0, Math.min(limit, Number.isFinite(state?.soft_limit_tokens) ? state!.soft_limit_tokens : limit) - used);
  const reserve = Math.max(0, limit - used - available);
  const maxValue = Number(maxTokens);
  const idleValue = Number(idleHours);
  const validSettings = maxTokens.trim() !== "" && idleHours.trim() !== "" &&
    Number.isInteger(maxValue) && maxValue >= 4096 &&
    Number.isInteger(idleValue) && idleValue >= 0 && idleValue <= 8760;
  const changedSettings = contextSettingsChanged(maxTokens, idleHours, settings);

  async function saveSettings() {
    if (!validSettings || !changedSettings || saving) return;
    openRefresh.current++;
    setSaving(true);
    setActionError("");
    try {
      await onSaveSettings({ context_rotate_max_tokens: maxValue, context_idle_rotate_hours: idleValue });
      submittedSettings.current = { max: maxValue, idle: idleValue };
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setSaving(false);
    }
  }

  async function compact() {
    openRefresh.current++;
    setActionError("");
    try { await onCompact(); }
    catch (error) { setActionError(errorMessage(error)); }
  }

  const popover = open
    ? createPortal(
        <div
          ref={popRef}
          className="cc-popover"
          role="dialog"
          aria-label="对话记忆管理"
          style={{
            top: coords.top,
            left: coords.left,
            maxHeight: coords.maxHeight,
          }}
        >
          <div className="cc-head">
            <div className="cc-head-title">
              <SlidersHorizontal />
              <span>对话记忆</span>
            </div>
            <div className="cc-meter-row">
              <span title="当前用量"><b className={`cc-level-${level}`}>{status}</b></span>
              <strong>{state ? `${usage}%` : "—"}</strong>
            </div>
            <button type="button" className="cc-close" aria-label="关闭对话记忆管理" title="关闭对话记忆管理"
              onClick={() => { onOpenChange(false); triggerRef.current?.focus(); }}><X /></button>
          </div>

          <div className="cc-meter">
            <div className="cc-meter-track" role="progressbar" aria-label="对话记忆容量" aria-valuenow={usage} aria-valuemin={0} aria-valuemax={100}>
              <div className={`cc-meter-fill cc-level-${level}`} style={{ transform: `scaleX(${usage / 100})` }} />
              {limit > 0 && <span className="cc-reserve" style={{ width: `${reserve / limit * 100}%` }} />}
            </div>
            <small className="cc-meter-hint">
              {state ? `${state.token_source === "measured" ? "实测" : "估算"} ${count(state.context_tokens)} / ${count(state.rotate_limit_tokens)} tokens` : "正在读取对话记忆容量…"}
            </small>
          </div>

          {state && limit > 0 && <dl className="cc-breakdown">
            <dt>{state.token_source === "measured" ? "实测" : "估算"}已用</dt><dd>{used.toLocaleString()}</dd>
            <dt>还可继续聊</dt><dd>{available.toLocaleString()}</dd>
            <dt>自动整理预留</dt><dd>{reserve.toLocaleString()}</dd>
            <dt>尚未整理的对话</dt><dd>{count(state.uncompacted_turns)} 轮 · {count(state.uncompacted_chars)} 字符</dd>
          </dl>}
          <div className="cc-rotation-status">
            <span>整理状态</span>
            <strong>{state?.rotation_state === "precomputing" ? "正在整理摘要" : state?.rotation_state === "ready_to_rotate" ? "摘要已备好，下次对话时沿用" : "正常"}</strong>
          </div>

          <div className="cc-summary-box">
            <div className="cc-summary-head">
              <span>当前摘要</span>
              {comp && (
                <small>
                  {formatModeLabel(comp.mode)} · 覆盖 {count(comp.source_count)} 轮
                </small>
              )}
            </div>
            {comp?.summary ? (
              <div className="cc-summary-body">
                <Markdown text={comp.summary} />
              </div>
            ) : (
              <div className="cc-summary-empty">
                暂无摘要。整理会提炼对话要点，之后聊天时会沿用这些要点。
              </div>
            )}
          </div>

          <details>
            <summary className="cc-section-title">高级设置</summary>
            <div className="cc-settings">
              <label>Token 上限<input type="number" min="4096" step="1" value={maxTokens} onChange={(e) => { submittedSettings.current = null; setMaxTokens(e.target.value); setDirty(true); }} disabled={saving || disabled} /></label>
              <label>无对话多久后整理（小时）<input type="number" min="0" max="8760" step="1" value={idleHours} onChange={(e) => { submittedSettings.current = null; setIdleHours(e.target.value); setDirty(true); }} disabled={saving || disabled} /></label>
              <small>填 0 表示不按闲置时间自动整理。整理容量也受模型能记住的内容量限制。</small>
            </div>
          </details>

          <div className="cc-actions">
            <button type="button" className="cc-save" disabled={!settings || !validSettings || !changedSettings || saving || disabled} onClick={() => void saveSettings()}>{saving ? "保存中…" : "保存设置"}</button>
            <button
              type="button"
              className="primary cc-btn"
              disabled={disabled || compacting || !state?.active_turns}
              onClick={() => void compact()}
            >
              {compacting ? (
                <>
                  <Loader2 className="spin" />
                  正在提炼摘要…
                </>
              ) : (
                <>
                  <Sparkles />
                  现在整理对话
                </>
              )}
            </button>
            <small className="cc-slash-hint">保留最近 {state?.keep_recent_turns ?? 4} 轮原文</small>
          </div>
          {actionError && <div className="cc-error" role="alert">{actionError}</div>}
        </div>,
        document.body,
      )
    : null;

  return (
    <div className="cc-root">
      <button
        ref={triggerRef}
        type="button"
        className={
          "cc-trigger" +
          (open ? " open" : "") +
          ` cc-level-${level}`
        }
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={label}
        onClick={() => onOpenChange(!open)}
      >
        <span className="cc-segments" aria-hidden="true">
          {Array.from({ length: 6 }, (_, index) => (
            <span key={index} className={index < segments ? "lit" : ""}>
              <i style={{ transform: `scaleX(${Math.max(0, Math.min(1, usage * 6 / 100 - index))})` }} />
            </span>
          ))}
        </span>
      </button>
      {popover}
    </div>
  );
}

export function HandoffBanner({
  handoff,
  compaction,
  keepRecent,
  onInspectSummary,
  onDismiss,
}: {
  handoff: HandoffRecord;
  compaction: CompactionRecord | null;
  keepRecent: number;
  onInspectSummary: () => void;
  onDismiss: () => void;
}) {
  const fromMeta = PROVIDER_META[handoff.from_provider as ProviderKey];
  const toMeta = PROVIDER_META[handoff.to_provider as ProviderKey];
  const fromLabel = formatEndpointLabel(
    handoff.from_provider,
    handoff.from_model,
  );
  const toLabel = formatEndpointLabel(handoff.to_provider, handoff.to_model);

  return (
    <div className="handoff-banner" role="note" aria-live="polite">
      <div className="handoff-icon" aria-hidden="true">
        <ArrowRightLeft />
      </div>
      <div className="handoff-body">
        <div className="handoff-title">
          <span className="handoff-tag">无缝交接</span>
          <span className="handoff-endpoint">
            <span
              className="ui-dot"
              style={{ background: fromMeta?.color || "var(--text-tertiary)" }}
            />
            {fromLabel}
          </span>
          <span className="handoff-arrow">→</span>
          <span className="handoff-endpoint target">
            <span
              className="ui-dot"
              style={{ background: toMeta?.color || "var(--accent-primary)" }}
            />
            {toLabel}
          </span>
        </div>
        <div className="handoff-sub">
          <CheckCircle2 />
          <span>
            已就绪：
            {compaction
              ? `会话摘要（覆盖 ${compaction.source_count} 轮）+ `
              : ""}
            最近 {keepRecent} 轮关键对话 + 记忆规则将自动带入新模型
          </span>
        </div>
      </div>
      <div className="handoff-actions">
        <button
          type="button"
          className="handoff-link"
          onClick={onInspectSummary}
        >
          查看摘要
        </button>
        <button
          type="button"
          className="handoff-close"
          aria-label="关闭交接提示" title="关闭交接提示"
          onClick={onDismiss}
        >
          <X />
        </button>
      </div>
    </div>
  );
}
