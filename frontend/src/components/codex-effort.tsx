import { tr } from "../i18n/index.ts";
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Gauge } from "lucide-react";
import { formatModelDisplay, PROVIDER_META, type ProviderKey } from "../lib/model-meta";

export type ProviderEfforts = Record<string, Record<string, string[]>>;

const descriptions: Record<string, string> = {
  get ""() { return tr("跟随模型默认"); },
  get minimal() { return tr("最少推理开销"); },
  get low() { return tr("日常问答，快速响应"); },
  get medium() { return tr("兼顾速度和推理深度"); },
  get high() { return tr("复杂分析与多步任务"); },
  get xhigh() { return tr("深入分析与复杂推理"); },
  get max() { return tr("最高推理强度"); },
  get ultra() { return tr("最高推理强度"); },
};

export function effortLabel(value: string) {
  if (!value) return tr("默认");
  if (value === "xhigh") return "XHigh";
  return value[0].toUpperCase() + value.slice(1);
}

function effortTone(value: string) {
  if (["ultra", "max", "xhigh"].includes(value)) return " tone-xhigh";
  if (value === "minimal") return " tone-low";
  if (["high", "medium", "low"].includes(value)) return ` tone-${value}`;
  return "";
}

type EffortProps = {
  options?: string[];
  value?: string;
  onChange: (effort: string) => unknown;
  disabled?: boolean;
};

function selectedEffort({ options, value }: Pick<EffortProps, "options" | "value">) {
  return value && options?.includes(value) ? value : "";
}

export function EffortSelector({
  options, value, onChange, disabled, variant = "pills",
}: EffortProps & { variant?: "pills" | "menu" }) {
  if (!options?.length) return null;
  const selected = selectedEffort({ options, value });
  return (
    <div className={variant === "menu" ? "effort-menu" : "effort-pills"} role="group" aria-label={tr("推理强度")}>
      {variant === "pills" && <span>{tr("推理强度")}</span>}
      {["", ...options.filter(Boolean)].map((level) => (
        <button
          type="button"
          key={level}
          title={descriptions[level]}
          aria-pressed={selected === level}
          disabled={disabled}
          onClick={() => onChange(level)}
        >
          {effortLabel(level)}
          {variant === "menu" && (
            <>
              {descriptions[level] && <small>{descriptions[level]}</small>}
              {selected === level && <Check size={14} aria-hidden="true" />}
            </>
          )}
        </button>
      ))}
    </div>
  );
}

export { EffortSelector as CodexEffort };

export type MainEffortProps = EffortProps & {
  provider?: string;
  model?: string | null;
  automatic?: boolean;
};

function embeddedEffort(provider?: string, model?: string | null) {
  const embedded = ["agy", "claude"].includes(provider || "")
    ? model?.match(/[-:](none|minimal|low|medium|high|xhigh|max|ultra)$/i)?.[1].toLowerCase()
    : undefined;
  return embedded ? effortLabel(embedded) : undefined;
}

export function mainEffortLabel(props: MainEffortProps) {
  return props.options?.length ? effortLabel(selectedEffort(props)) : embeddedEffort(props.provider, props.model);
}

export function MainEffortControl({ provider, model, automatic, ...props }: MainEffortProps) {
  const meta = PROVIDER_META[provider as ProviderKey];
  const display = meta && model ? formatModelDisplay(provider!, model) : null;
  const embedded = embeddedEffort(provider, model);
  return (
    <>
      {automatic && display && (
        <small className="main-effort-hint">{tr("自动选用 ·")} {meta.name} / {display.title}</small>
      )}
      {props.options?.length ? (
        <EffortSelector {...props} />
      ) : (
        <small className="main-effort-hint">
          {embedded
            ? tr("推理强度由模型档位决定（{0}）", embedded)
            : tr("当前模型不支持自定义推理强度")}
        </small>
      )}
    </>
  );
}

export function EffortQuickTrigger({ options, value = "", onChange, disabled, provider, model, automatic }: MainEffortProps) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const popover = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState<{ top: number; left: number } | null>(null);
  const open = position !== null;
  const meta = PROVIDER_META[provider as ProviderKey];
  const route = automatic && meta && model ? tr(" · 自动选用 {0} / {1}", meta.name, formatModelDisplay(provider!, model).title) : "";
  const label = tr("推理强度 · {0}{1}", effortLabel(value), route);

  useEffect(() => {
    if (!open) return;
    popover.current?.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus();
    function onOutside(event: PointerEvent) {
      if (!popover.current?.contains(event.target as Node) && !trigger.current?.contains(event.target as Node)) {
        setPosition(null);
      }
    }
    function onEscape(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.preventDefault();
        setPosition(null);
        trigger.current?.focus();
      }
    }
    const close = () => {
      if (popover.current?.contains(document.activeElement)) trigger.current?.focus({ preventScroll: true });
      setPosition(null);
    };
    const onScroll = (event: Event) => {
      if (!(event.target instanceof Node) || !popover.current?.contains(event.target)) close();
    };
    document.addEventListener("pointerdown", onOutside, true);
    window.addEventListener("keydown", onEscape);
    window.addEventListener("resize", close);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      document.removeEventListener("pointerdown", onOutside, true);
      window.removeEventListener("keydown", onEscape);
      window.removeEventListener("resize", close);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [open]);

  if (!options?.length) return null;

  return (
    <div className="effort-quick-root">
      <button
        ref={trigger}
        type="button"
        className={`effort-quick-trigger${effortTone(value)}`}
        aria-label={label}
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-haspopup="dialog"
        title={label}
        disabled={disabled}
        onClick={(event) => {
          const rect = event.currentTarget.getBoundingClientRect();
          setPosition(open ? null : {
            top: rect.bottom + 8,
            left: Math.max(8, Math.min(rect.left, window.innerWidth - 226 - 8)),
          });
        }}
      >
        <Gauge aria-hidden="true" />
        {effortLabel(value)}
        <ChevronDown aria-hidden="true" />
      </button>
      {position && createPortal(
        <div ref={popover} id={id} role="dialog" aria-label={tr("选择推理强度")} className="effort-quick-popover" style={position}>
          <EffortSelector options={options} value={value} disabled={disabled} variant="menu" onChange={(effort) => {
            setPosition(null);
            trigger.current?.focus();
            if (effort !== value) onChange(effort);
          }} />
        </div>,
        document.body,
      )}
    </div>
  );
}
