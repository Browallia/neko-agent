import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowRightLeft,
  CheckCircle2,
  Loader2,
  Minimize2,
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
  estimated_tokens: number;
  context_window?: number;
  keep_recent_turns: number;
  auto_compact_turns: number;
  auto_compact_chars: number;
  needs_compact: boolean;
  compaction: CompactionRecord | null;
  handoff: HandoffRecord | null;
};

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
  if (mode === "auto") return "自动压缩";
  if (mode === "handoff") return "切模型交接";
  return "手动压缩";
}

export function ContextCompactControl({
  state,
  open,
  onOpenChange,
  compacting,
  disabled,
  onCompact,
}: {
  state?: ContextState;
  open: boolean;
  onOpenChange: (next: boolean) => void;
  compacting: boolean;
  disabled?: boolean;
  onCompact: () => void;
}) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const [coords, setCoords] = useState<{
    top: number;
    left: number;
    maxHeight: number;
  }>({ top: 56, left: 16, maxHeight: 460 });

  useLayoutEffect(() => {
    if (!open) return;
    function updatePos() {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const width = Math.min(368, vw - 20);
      const left = Math.max(10, Math.min(rect.right - width, vw - width - 10));
      const top = rect.bottom + 8;
      const maxHeight = Math.max(240, Math.min(520, vh - top - 16));
      setCoords({ top, left, maxHeight });
    }
    updatePos();
    window.addEventListener("resize", updatePos);
    window.addEventListener("scroll", updatePos, true);
    return () => {
      window.removeEventListener("resize", updatePos);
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

  const uncompacted = state?.uncompacted_turns ?? 0;
  const threshold = state?.auto_compact_turns ?? 16;
  const ratio = Math.min(
    100,
    Math.round(
      Math.max(
        (uncompacted / Math.max(1, threshold)) * 100,
        state?.context_window ? (state.estimated_tokens / state.context_window) * 100 : 0,
        ((state?.uncompacted_chars ?? 0) /
          Math.max(1, state?.auto_compact_chars ?? 10000)) *
          100,
      ),
    ),
  );
  const warmWarn = ratio >= 75;
  const comp = state?.compaction;

  const popover = open
    ? createPortal(
        <div
          ref={popRef}
          className="cc-popover"
          role="dialog"
          aria-label="会话上下文压缩"
          style={{
            top: coords.top,
            left: coords.left,
            maxHeight: coords.maxHeight,
          }}
        >
          <div className="cc-head">
            <div className="cc-head-title">
              <Minimize2 />
              <span>上下文压缩</span>
            </div>
            <span className="cc-badge">
              {comp ? `已覆盖 ${comp.source_count} 轮` : "尚未压缩"}
            </span>
          </div>

          <div className="cc-meter">
            <div className="cc-meter-row">
              <span>
                未压缩 <b>{uncompacted}</b> / {threshold} 轮
              </span>
              <small>
                约 {(state?.estimated_tokens ?? 0).toLocaleString()}
                {state?.context_window ? " / " + state.context_window.toLocaleString() : ""} tokens
              </small>
            </div>
            <div className="cc-meter-track">
              <div
                className={"cc-meter-fill" + (warmWarn ? " warn" : "")}
                style={{ width: `${Math.max(4, ratio)}%` }}
              />
            </div>
            <small className="cc-meter-hint">
              超过 {threshold} 轮或{" "}
              {Math.round((state?.auto_compact_chars ?? 10000) / 1000)}k
              字自动压缩，始终保留最近 {state?.keep_recent_turns ?? 4} 轮原文
            </small>
          </div>

          <div className="cc-summary-box">
            <div className="cc-summary-head">
              <span>当前结构化摘要</span>
              {comp && (
                <small>
                  {formatModeLabel(comp.mode)} ·{" "}
                  {new Date(comp.created_at).toLocaleTimeString("zh-CN", {
                    hour: "2-digit",
                    minute: "2-digit",
                    hour12: false,
                  })}
                </small>
              )}
            </div>
            {comp?.summary ? (
              <div className="cc-summary-body">
                <Markdown text={comp.summary} />
              </div>
            ) : (
              <div className="cc-summary-empty">
                压缩后会自动提炼当前目标、关键事实、决策与待跟进事项；切换模型时自动注入新模型。
              </div>
            )}
          </div>

          <div className="cc-actions">
            <button
              type="button"
              className="primary cc-btn"
              disabled={disabled || compacting || !state?.active_turns}
              onClick={onCompact}
            >
              {compacting ? (
                <>
                  <Loader2 className="spin" />
                  正在提炼摘要…
                </>
              ) : (
                <>
                  <Sparkles />
                  {comp ? "重新压缩上下文" : "立即压缩上下文"}
                </>
              )}
            </button>
            <small className="cc-slash-hint">也支持在输入框发送 /compact</small>
          </div>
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
          (warmWarn ? " warn" : "") +
          (comp ? " has-summary" : "")
        }
        aria-label="会话上下文压缩"
        aria-expanded={open}
        title={`上下文压缩 · 未压缩 ${uncompacted}/${threshold} 轮（也可输入 /compact）`}
        disabled={disabled}
        onClick={() => onOpenChange(!open)}
      >
        {compacting ? <Loader2 className="spin" /> : <Minimize2 />}
        <span className="cc-trigger-label">压缩</span>
        {uncompacted > 0 && (
          <span className="cc-trigger-count">{uncompacted}</span>
        )}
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
            最近 {keepRecent} 轮关键对话 + 记忆规则将自动注入新模型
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
          aria-label="关闭交接提示"
          onClick={onDismiss}
        >
          <X />
        </button>
      </div>
    </div>
  );
}
