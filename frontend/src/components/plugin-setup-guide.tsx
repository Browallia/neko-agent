import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";

type CopyItem = { id?: string; label: string; value: string; hint?: string; multiline?: boolean; collapsed?: boolean };
type GuideAction = { id: string; label: string; style?: "primary" | "secondary" };
type GuideStep = {
  id: string;
  title: string;
  status?: "done" | "current" | "pending" | "warn";
  summary?: string;
  bullets?: string[];
  copy_items?: CopyItem[];
  links?: { label: string; url: string; description?: string }[];
  action?: GuideAction;
  actions?: GuideAction[];
};
export type SetupGuide = { title?: string; subtitle?: string; collapsed_when_ready?: boolean; steps: GuideStep[] };

export function httpsUrl(value: unknown) {
  if (typeof value !== "string" || !/^https:\/\//i.test(value) || /[\\\s\u0000-\u001f]/.test(value) || value.length > 1024) return "";
  try {
    const url = new URL(value);
    if (!url.username && !url.password && url.href.length <= 1024) return url.href;
  } catch {
    // Ignore invalid URLs returned by a plugin.
  }
  return "";
}

function CopyCard({ item, masked }: { item: CopyItem; masked: boolean }) {
  const [feedback, setFeedback] = useState("");
  const details = useRef<HTMLDetailsElement>(null);
  const content = useRef<HTMLElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const copyAttempt = useRef(0);
  useEffect(() => {
    setFeedback("");
    if (details.current) details.current.open = false;
    return () => {
      copyAttempt.current += 1;
      clearTimeout(timer.current);
    };
  }, [item.value, item.label]);

  async function copy() {
    const attempt = ++copyAttempt.current;
    clearTimeout(timer.current);
    setFeedback("");
    try {
      await navigator.clipboard.writeText(item.value);
      if (attempt !== copyAttempt.current) return;
      setFeedback(tr("已复制"));
    } catch {
      if (attempt !== copyAttempt.current) return;
      if (details.current) details.current.open = true;
      if (content.current) {
        const range = document.createRange();
        range.selectNodeContents(content.current);
        const selection = window.getSelection();
        selection?.removeAllRanges();
        selection?.addRange(range);
      }
      setFeedback(tr("剪贴板不可用，请手动复制"));
    }
    timer.current = setTimeout(() => setFeedback(""), 1800);
  }

  return (
    <div className="plugin-copy-card">
      <div className="plugin-copy-heading">
        <strong>{item.label}</strong>
        <button type="button" className="pill" aria-label={tr("复制 {0}", item.label)} onClick={() => void copy()}>{tr("复制")}</button>
      </div>
      {typeof item.hint === "string" && <small>{item.hint}</small>}
      {masked || (item.multiline === true && item.collapsed === true)
        ? <details ref={details}><summary>{masked ? tr("显示凭证 ••••••••") : tr("查看内容")}</summary><pre ref={(node) => { content.current = node; }}>{item.value}</pre></details>
        : <code ref={(node) => { content.current = node; }} className={item.multiline === true ? "plugin-copy-code" : undefined}>{item.value}</code>}
      {feedback && <small role="status">{feedback}</small>}
    </div>
  );
}

export function PluginCopyItems({ items, masked = false }: { items: unknown; masked?: boolean }) {
  if (!Array.isArray(items)) return null;
  return items.slice(0, 24).map((item) =>
    typeof item?.label === "string" && typeof item.value === "string"
      ? <CopyCard key={typeof item.id === "string" ? item.id : item.label} item={item} masked={masked} /> : null);
}

const statusLabels = { get done() { return tr("已完成"); }, get current() { return tr("进行中"); }, get pending() { return tr("待完成"); }, get warn() { return tr("需检查"); } };

export function PluginSetupGuide({ guide, onAction, canAct, folded = false }: {
  guide: SetupGuide;
  folded?: boolean;
  onAction?: (id: string) => void;
  canAct?: (id: string) => boolean;
}) {
  const steps = Array.isArray(guide?.steps) ? guide.steps.slice(0, 16).filter(
    (step) => typeof step?.id === "string" && typeof step.title === "string",
  ) : [];
  if (!steps.length) return null;
  const title = typeof guide.title === "string" ? guide.title : tr("配置向导");
  const ready = guide.collapsed_when_ready === true && steps.every((step) => step.status === "done");
  const body = <>
    {typeof guide.subtitle === "string" && <p>{guide.subtitle}</p>}
    <ol className="plugin-guide-steps">
      {steps.map((step) => (
        <li key={step.id} aria-current={step.status === "current" ? "step" : undefined}>
          <div className="plugin-guide-title">
            <strong>{step.title}</strong>
            {step.status && Object.hasOwn(statusLabels, step.status) && (
              <small data-tone={step.status}>{statusLabels[step.status]}</small>
            )}
          </div>
          {typeof step.summary === "string" && <p>{step.summary}</p>}
          {Array.isArray(step.bullets) && <ul>{step.bullets.slice(0, 5).map((bullet, i) =>
            typeof bullet === "string" && <li key={i}>{bullet}</li>)}</ul>}
          <PluginCopyItems items={step.copy_items} />
          {Array.isArray(step.links) && step.links.slice(0, 8).map((link, i) => {
            const url = httpsUrl(link?.url);
            return url && typeof link.label === "string" && (
              <div key={i}>
                <a href={url} target="_blank" rel="noopener noreferrer">{link.label}</a>
                {typeof link.description === "string" && <small> {link.description}</small>}
              </div>
            );
          })}
          {onAction && <div className="plugin-guide-actions">
            {[step.action, ...(Array.isArray(step.actions) ? step.actions.slice(0, 8) : [])].map((action, i) =>
              typeof action?.id === "string" && typeof action.label === "string" && (
                <button key={i} type="button" className={action.style === "primary" ? "primary" : "pill"}
                  disabled={!canAct?.(action.id)} onClick={() => onAction(action.id)}>{action.label}</button>
              ))}
          </div>}
        </li>
      ))}
    </ol>
  </>;
  return ready || folded
    ? <details key={title} className="plugin-guide"><summary>{title}{ready && tr("（已完成）")}</summary>{body}</details>
    : <section key={title} className="plugin-guide" aria-label={title}><h4>{title}</h4>{body}</section>;
}
