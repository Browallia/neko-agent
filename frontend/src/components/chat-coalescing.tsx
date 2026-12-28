import { tr, getLocale } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import { Info } from "lucide-react";
import type { CoalesceWindow } from "../lib/batch-d";
import "./chat-coalescing.css";

const choices = () => [[0, getLocale() === "en" ? tr("关闭合并") : tr("关闭"), tr("发完立刻回") + " · " + tr("推荐")], [2500, tr("2.5 秒"), ""], [4000, tr("4 秒"), tr("从容补充")]] as const;

export function ChatCoalescingSettings({ value, busy, save }: {
  value: CoalesceWindow; busy: boolean; save: (value: CoalesceWindow) => Promise<boolean>;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);
  const pending = useRef(false);
  const lastEnabled = useRef<2500 | 4000>(2500);
  if (value) lastEnabled.current = value;

  async function choose(ms: CoalesceWindow) {
    if (pending.current || value === ms) return;
    pending.current = true;
    setSaving(true);
    setError(false);
    try { setError(!await save(ms)); } catch { setError(true); }
    finally { pending.current = false; setSaving(false); }
  }

  return <section className="card chat-wait-settings" aria-label={tr("连发短消息合并")}>
    <header>
      <div><strong>{tr("连发短消息合并")}</strong>
        <p>{tr("连发几句短话时稍等一下，再一起回。不必赶在一句话里写完。")}</p></div>
      <button type="button" className="chat-wait-switch" role="switch" aria-label={tr("连发消息时稍等一下")}
        aria-checked={value !== 0} disabled={busy || saving} onClick={() => void choose(value ? 0 : lastEnabled.current)}>
        <span aria-hidden="true" />
      </button>
    </header>
    <fieldset disabled={busy || saving}>
      <legend>{tr("等待时长")}</legend>
      <div className="chat-wait-options">{choices().map(([ms, title, hint]) => <button key={ms} type="button"
        aria-pressed={value === ms} onClick={() => void choose(ms)}><strong>{title}</strong><small>{hint}</small></button>)}</div>
    </fieldset>
    <p className="chat-wait-footnote"><Info aria-hidden="true" />{tr("长段落或引用旧消息不用等，发完立刻回。")}</p>
    {error && <p role="alert">{tr("没能保存，请再试一次")}</p>}
    {saving && <span className="chat-wait-sr" role="status">{tr("正在保存")}</span>}
  </section>;
}

export function ChatWait({ until, flush }: { until: number; flush: () => void }) {
  const [now, setNow] = useState(Date.now);
  const deadline = useRef(Math.min(until, now + 8000)).current;
  useEffect(() => {
    const timer = setInterval(() => {
      setNow(Date.now());
      if (Date.now() >= deadline) clearInterval(timer);
    }, 100);
    return () => clearInterval(timer);
  }, [deadline]);
  if (now >= deadline) return null;
  return <div className="chat-wait" role="status">{tr("等待补充")} · <span aria-hidden="true">{((deadline - now) / 1000).toFixed(1)}s</span>
    <button type="button" onClick={flush}>{tr("立即发送")}</button></div>;
}
